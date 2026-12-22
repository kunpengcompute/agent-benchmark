"""E2B sandbox manager (SDK seams over :class:`BaseSandboxManager`).

The workflow-agnostic create/detect/cleanup skeleton is inherited from
:class:`env_provider._base.BaseSandboxManager`; this module supplies only the
e2b SDK seams (Sandbox.create / list / connect / kill + the exec probe) and the
two e2b-specific methods the base can't own: ``detect_from_file`` (ID-file
matching) and ``check_alive`` (exec-based liveness). Readiness probing is
delegated to :class:`env_provider._ready.ReadyChecker` via the base.
"""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
import time
import uuid
from contextlib import nullcontext
from threading import Event, Lock
from typing import Any

try:
    from e2b import Sandbox
except ImportError:
    # Mock for development/testing without E2B SDK
    class Sandbox:
        @staticmethod
        def create(  # noqa: ARG001 - mock ignores args
            template, timeout=86400, envs=None, metadata=None, allow_internet_access=True, **kwargs
        ):
            class MockSandbox:
                sandbox_id = "mock_sandbox_id"

                class MockCommands:
                    def run(self, cmd, timeout=60, user="root"):
                        class Result:
                            exit_code = 0
                            stdout = ""

                        return Result()

                commands = MockCommands()

                def kill(self):
                    pass

            return MockSandbox()

        @staticmethod
        def kill(sandbox_id):
            pass

        @staticmethod
        def list():
            """Mock list() for testing - returns Paginator-like object"""

            class MockPaginator:
                has_next = True
                _items = [type("MockListedSandbox", (), {"sandbox_id": "mock_sandbox_1"})()]

                def next_items(self):
                    if self.has_next:
                        self.has_next = False
                        return self._items
                    return []

            return MockPaginator()

        @staticmethod
        def connect(sandbox_id):
            """Mock connect() for testing"""

            class MockSandbox:
                sandbox_id = sandbox_id

                class MockCommands:
                    def run(self, cmd, timeout=60, user="root"):
                        class Result:
                            exit_code = 0
                            stdout = ""

                        return Result()

                commands = MockCommands()

            return MockSandbox()


from env_provider._base import BackendSandboxStatus, BaseSandboxManager

from .config import Config, numa_node_for_index
from .schemas import SandboxState

logger = logging.getLogger(__name__)

# Minimum reconciliation window after a timed-out create. The server's create
# is cancellation-safe, so the sandbox typically appears shortly after the
# client's request timeout; 30s covers a slow but still-progressing launch
# without parking a slot for the full create budget.
_RECONCILE_MIN_SEC = 30.0
_RECONCILE_MAX_POLL_SEC = 10.0

# ``dns_fail_fast``: /etc/resolv.conf content written into every fresh sandbox
# (as root, before its readiness probe). 127.0.0.1 has no resolver listening,
# so a lookup is refused at once (~1-3 ms) instead of retrying an unreachable
# nameserver until the client timeout (~8 s per lookup in our image).
DNS_FAIL_FAST_NAMESERVER = "127.0.0.1"
DNS_FAIL_FAST_RESOLV_CONF = f"nameserver {DNS_FAIL_FAST_NAMESERVER}\n"
# Single-line portable printf (no embedded newline) + read-back verification.
_DNS_FAIL_FAST_CMD = (
    f"printf 'nameserver %s\\n' '{DNS_FAIL_FAST_NAMESERVER}' > /etc/resolv.conf && cat /etc/resolv.conf"
)
_DNS_FAIL_FAST_EXEC_TIMEOUT = 30
_DNS_FAIL_FAST_MAX_ATTEMPTS = 3
_DNS_FAIL_FAST_RETRY_INTERVAL = 1.0


def _exception_exit_code(exc: BaseException) -> int | None:
    """Return the integer command exit code on an SDK exit exception, or None.

    Real E2B SDK ``commands.run`` raises ``CommandExitException`` on non-zero
    exit (carrying ``exit_code``), whereas ``aenv-go`` returns a result object.
    Intentionally excludes generic ``.code`` so HTTP/gRPC status codes (e.g.
    502/503) remain classified as retryable transport errors rather than shell
    exit failures.
    """
    for attr in ("exit_code", "return_code", "exit_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


class SandboxManager(BaseSandboxManager):
    """E2B sandbox lifecycle: SDK seams over the shared lifecycle template.

    Shared stress params (total_count, create_batch_*, workflow_type) are read
    from ``engine_config``; backend knobs (template, create_timeout, numa_bind)
    from ``e2b_config``. Readiness is delegated to :class:`ReadyChecker` via the
    base (provider-transparent ``_ready_config`` -- no e2b readiness knobs).
    """

    _handle_attr = "sandbox_obj"
    _noun = "Sandbox"
    # Keep the original creation status for stats; don't overwrite with KILLED.
    _set_killed_on_cleanup = False

    def __init__(self, engine_config, e2b_config: Config, stop_event: Event,
                 *, sandbox_cls: type | None = None) -> None:
        super().__init__(engine_config, stop_event)
        self.config = e2b_config
        # Client-swap seam (instance-scoped, NOT a module global): the class
        # backing create/list/connect. None -> the module-level e2b ``Sandbox``
        # (identical behavior for e2b/aenv providers). A provider with its
        # own client (aenv-go's Go worker shim) passes its class here so two
        # provider instances in one process cannot cross-route through
        # whichever shim bound last, and teardown needs no restore.
        self.sandbox_cls = sandbox_cls
        # Serializes create+pin when pin_cpus is set so pgrep -fn reliably returns
        # THIS sandbox's just-spawned FC (see _pin_and_verify_fc). Inert otherwise.
        self._pin_lock = Lock()
        if e2b_config.dns_fail_fast and e2b_config.allow_internet_access:
            logger.warning(
                "dns_fail_fast=true with allow_internet_access=true: guest DNS lookups will fail "
                "even though outbound internet is allowed (intended for offline sandboxes)"
            )

    # --------------------------------------------------------- subclass seams
    def _new_state(self, index: int, *, batch_id: int = -1, external_id: str = "") -> SandboxState:
        return SandboxState(
            sandbox_id=index,
            batch_id=batch_id,
            workflow_type=self.engine_config.workflow_type,
        )

    def _create_single(
        self, state: SandboxState, *, metadata: dict[str, str] | None = None, template: str | None = None
    ) -> dict:
        """Create one sandbox; preserve the handle in ``state.sandbox_obj``.

        Records submit→create timing; the base runs the readiness probe after
        this returns success and maps the result onto ``creation_metrics``.

        ``metadata`` is forwarded to the SDK (labels only). A unique
        ``bench_attempt`` token is added so a client-side DELETE/response
        timeout can be reconciled: the server keeps building a create whose
        caller gave up (create is cancellation-safe server-side), producing a
        RUNNING sandbox nobody has the id of. On a timeout this method lists
        sandboxes by that token, kills any match, and reports ``unconfirmed``
        when the outcome still cannot be decided, so the caller can retire the
        slot instead of letting live sandboxes exceed the slot count.

        When ``pin_cpus`` is set, create+pin run under ``_pin_lock``: concurrent
        ``_create_single`` calls would otherwise both ``pgrep -fn firecracker``
        the same globally-newest FC, so one would pin/verify/print the WRONG pid
        and the other's actual FC would be left unpinned. The lock guarantees no
        other FC spawns between this sandbox's create-return and its pgrep.
        Serializing is correct here -- pin_cpus is single-FC cold-start perf
        mode, not oversub concurrency (which leaves pin_cpus unset).
        """
        state.creation_metrics.status = BackendSandboxStatus.CREATING
        state.creation_metrics.submit_time = time.time()

        resolved = template or self.config.template
        pin_cpus = self.config.pin_cpus
        lock = self._pin_lock if pin_cpus else nullcontext()
        attempt = uuid.uuid4().hex
        merged_metadata = {**(metadata or {}), "bench_attempt": attempt}

        try:
            with lock:
                # Build envs with NUMA binding if configured. numa_bind is a
                # normalized list of nodes (or None); round-robin across them by
                # sandbox index so sandboxes spread evenly.
                numa_node = numa_node_for_index(state.sandbox_id - 1, self.config.numa_bind)
                envs: dict[str, str] = {}
                if numa_node is not None:
                    envs["FC_BIND"] = str(numa_node)

                sbx = (self.sandbox_cls or Sandbox).create(
                    resolved,
                    timeout=self.config.create_timeout,
                    envs=envs if envs else None,
                    metadata=merged_metadata,
                    allow_internet_access=self.config.allow_internet_access,
                    request_timeout=self.config.create_request_timeout,
                )
                state.sandbox_obj = sbx
                state.creation_metrics.create_ready_time = time.time()
                state.creation_metrics.create_elapsed = (
                    state.creation_metrics.create_ready_time - state.creation_metrics.submit_time
                )
                state.creation_metrics.status = BackendSandboxStatus.CREATED
                pin_err = self._pin_and_verify_fc() if pin_cpus else None
            if pin_err:
                return {
                    "success": False,
                    "create_elapsed": state.creation_metrics.create_elapsed,
                    "error": f"firecracker cpu pin not verified: {pin_err}",
                    "template": resolved,
                }
            dns_err = self._apply_dns_fail_fast(state)
            if dns_err:
                # The sandbox exists but cannot be put into the requested
                # condition: tear it down so a failed create leaks nothing.
                self._kill_tracked(state)
                return {
                    "success": False,
                    "create_elapsed": state.creation_metrics.create_elapsed,
                    "error": dns_err,
                    "template": resolved,
                }
            return {
                "success": True,
                "create_elapsed": state.creation_metrics.create_elapsed,
                "error": "",
                "template": resolved,
            }
        except Exception as e:
            state.creation_metrics.create_ready_time = time.time()
            unconfirmed = False
            if self._is_create_timeout(e):
                unconfirmed = not self._reconcile_create_attempt(attempt)
                if unconfirmed:
                    # The launch may still complete server-side after this slot
                    # retires; cleanup_all sweeps the token at trial end.
                    self._pending_create_tokens.add(attempt)
            return {
                "success": False,
                "create_elapsed": 0.0,
                "error": str(e),
                "template": resolved,
                "unconfirmed": unconfirmed,
            }

    @staticmethod
    def _is_create_timeout(exc: BaseException) -> bool:
        """True when a create error means the server may still finish the launch.

        Only client-side timeouts qualify: the server's create is
        cancellation-safe, so the VM keeps building after the caller gave up.
        Other errors (4xx validation, connection refused) did not start anything;
        a 5xx response is the request completing with an error, not a lost id.
        """
        text = str(exc).lower()
        return any(marker in text for marker in ("timed out", "timeout", "deadline exceeded"))

    def _reconcile_create_attempt(self, attempt: str) -> bool:
        """Find + kill the sandbox a timed-out create may have started.

        The server keeps building a create whose client timed out, so the
        sandbox appears (tagged with ``bench_attempt``) some time after the
        error. Returns True when the attempt is resolved (no such sandbox, or
        every match was killed), False when the outcome stays unknown after
        ``max(_RECONCILE_MIN_SEC, create_request_timeout)`` -- the caller must
        then retire the slot so a late-arriving orphan cannot push the live
        count past the slot count.
        """
        deadline = time.monotonic() + max(_RECONCILE_MIN_SEC, self.config.create_request_timeout)
        poll_sec = 0.5
        while True:
            try:
                matches = [
                    item
                    for item in self._list_existing()
                    if (getattr(item, "metadata", None) or {}).get("bench_attempt") == attempt
                ]
            except Exception as e:  # noqa: BLE001 - reconcile is best-effort
                matches = []
                logger.warning(f"create reconcile list failed: {str(e)[:80]}")
            if matches:
                for item in matches:
                    ext_id = self._external_id(item)
                    try:
                        handle = self._attach(item)
                        state = self._new_state(0, external_id=ext_id)
                        setattr(state, self._handle_attr, handle)
                        self._kill_one(state)
                        logger.warning(f"reaped timed-out create {ext_id} (attempt {attempt[:8]})")
                    except Exception as e:  # noqa: BLE001 - unresolved; cleanup_all sweeps the pending token
                        logger.warning(f"reconcile kill failed for {ext_id}: {str(e)[:80]}")
                        return False
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_sec)
            poll_sec = min(poll_sec * 2, _RECONCILE_MAX_POLL_SEC)

    # ----------------------------------------------------- offline dns fail-fast
    def _create_header_extras(self) -> list[str]:
        extras: list[str] = []
        if not self.config.allow_internet_access:
            extras.append("Internet access: disabled (allow_internet_access=false)")
        if self.config.dns_fail_fast:
            extras.append(f"DNS fail-fast: enabled (/etc/resolv.conf -> {DNS_FAIL_FAST_NAMESERVER})")
        return extras

    def _apply_dns_fail_fast(self, state: SandboxState) -> str | None:
        """Point a fresh sandbox's resolver at a nameserver that refuses queries.

        No-op unless ``config.dns_fail_fast`` is set. Runs as root through the
        ``_exec_probe`` seam and verifies the read-back contains exclusively the
        target ``nameserver`` entry, so a read-only or partially rewritten
        ``/etc/resolv.conf`` fails the create instead of silently measuring the
        slow-DNS path.

        Because this runs inside ``_create_single`` (concurrently, before
        ``ReadyChecker``), a freshly created sandbox's ``envd`` service may
        still be coming online under burst concurrency. Transport exceptions
        (no command exit code) are retried briefly while honoring
        ``stop_event``; a completed command that exited non-zero (including E2B
        SDK ``CommandExitException``) fails immediately without retrying.
        """
        if not self.config.dns_fail_fast:
            return None
        expected_line = f"nameserver {DNS_FAIL_FAST_NAMESERVER}"
        last_error = ""
        for attempt in range(_DNS_FAIL_FAST_MAX_ATTEMPTS):
            try:
                code, out, err = self._exec_probe(
                    self._handle_of(state), _DNS_FAIL_FAST_CMD, _DNS_FAIL_FAST_EXEC_TIMEOUT
                )
            except Exception as exc:
                exit_code = _exception_exit_code(exc)
                if exit_code is not None:
                    out = getattr(exc, "stdout", "") or ""
                    err = getattr(exc, "stderr", "") or str(exc)
                    return (
                        f"dns fail-fast preparation failed: exit={exit_code} "
                        f"stdout={out.strip()[:80]!r} stderr={err.strip()[:120]!r}"
                    )
                last_error = f"dns fail-fast preparation failed: {exc}"
                if attempt + 1 >= _DNS_FAIL_FAST_MAX_ATTEMPTS:
                    return last_error
                if self.stop_event.wait(_DNS_FAIL_FAST_RETRY_INTERVAL):
                    return f"{last_error} (aborted by stop event)"
                continue
            # Check nameserver lines specifically: rejects stale/appended
            # nameserver entries while tolerating login-shell banner lines.
            ns_lines = [line.strip() for line in out.splitlines() if line.strip().startswith("nameserver")]
            if code == 0 and ns_lines == [expected_line]:
                return None
            return (
                f"dns fail-fast preparation failed: exit={code} "
                f"stdout={out.strip()[:80]!r} stderr={err.strip()[:120]!r}"
            )
        return last_error  # pragma: no cover

    # ----------------------------------------------------- fc cpu pin (aenv cold-start perf)
    @staticmethod
    def _parse_cpulist(s: str) -> set[int]:
        """Parse a CPU list ('2,3' / '2-3' / '0,2-3') into a set of ints."""
        out: set[int] = set()
        for part in s.strip().split(","):
            if not part:
                continue
            if "-" in part:
                a, b = part.split("-", 1)
                out.update(range(int(a), int(b) + 1))
            else:
                out.add(int(part))
        return out

    @staticmethod
    def _mask_to_cpus(hexmask: str) -> set[int]:
        """taskset hex affinity mask -> set of cpu ints.

        taskset prints comma-separated 32-bit hex words, little-endian (first
        word = cpus 0-31). '0c' -> {2,3}; '0000000c,00000000' -> {2,3};
        '00000000,0000000c' -> {34,35}.
        """
        cpus: set[int] = set()
        for word_idx, w in enumerate(hexmask.replace(" ", "").split(",")):
            v = int(w, 16)
            for bit in range(32):
                if v & (1 << bit):
                    cpus.add(word_idx * 32 + bit)
        return cpus

    def _pin_and_verify_fc(self) -> str | None:
        """Pin the just-created Firecracker process to ``config.pin_cpus`` and verify.

        Cold-start create blocks until envd ready, so vCPU threads already
        exist at the moment this runs (immediate verify). ``taskset -a -pc``
        sets all current threads + future vCPU threads (inheritance); then
        ``taskset -ap`` reads every thread's mask back and asserts each equals
        the requested set. Returns None on verified success (logs pid for
        perf/devkit attach) or an error string on failure -- the caller returns
        ``success=False`` so ``--create-only`` aborts before any ``--detect``
        stress runs on an unpinned FC.

        ``pin_cmd_prefix`` ("ssh user@host" remote, "" local) routes commands.

        The caller (_create_single) holds ``_pin_lock`` across create+pin, so no
        other FC can spawn between this sandbox's create-return and the pgrep ->
        ``pgrep -fn firecracker`` reliably returns THIS sandbox's just-spawned FC
        even though _create_single otherwise runs on a ThreadPoolExecutor.
        """
        cpus = self.config.pin_cpus
        if not cpus:
            return None
        prefix = shlex.split(self.config.pin_cmd_prefix or "")
        where = self.config.pin_cmd_prefix or "local"
        want = self._parse_cpulist(cpus)

        def _run(args: list[str], timeout: float = 10) -> str:
            return subprocess.run(prefix + args, capture_output=True, text=True, timeout=timeout).stdout.strip()

        try:
            pid = _run(["pgrep", "-fn", "firecracker"])  # -f cmdline, -n newest
            if not pid.isdigit():
                return f"pgrep firecracker -> {pid[:80]!r}, no PID"
            _run(["taskset", "-a", "-pc", cpus, pid])  # -a: all threads + inherit
        except Exception as e:
            return f"pin cmd failed: {e}"

        # Verify: every thread's affinity mask == requested set. Poll briefly
        # in case vCPU threads are still coming up on a slow boot.
        deadline = time.time() + 10
        while True:
            try:
                out = _run(["taskset", "-ap", pid])
            except Exception as e:
                return f"verify read failed: {e}"
            masks = [line.rsplit(":", 1)[1].strip() for line in out.splitlines() if "affinity mask:" in line]
            sets = [self._mask_to_cpus(m) for m in masks]
            if sets and all(s == want for s in sets) and len(sets) >= 2:
                logger.info(
                    "[aenv-pin] PINNED OK pid=%s cpus=%s threads=%d (%s); attach perf: perf stat -p %s ...",
                    pid,
                    cpus,
                    len(sets),
                    where,
                    pid,
                )
                return None
            if time.time() >= deadline:
                got = ", ".join(sorted({str(s) for s in sets})) or "<none>"
                logger.error(
                    "[aenv-pin] PIN FAILED pid=%s want=%s got=[%s] threads=%d (%s); recheck: taskset -ap %s",
                    pid,
                    cpus,
                    got,
                    len(sets),
                    where,
                    pid,
                )
                return f"verify failed: want {cpus}, got [{got}] ({len(sets)} threads)"
            time.sleep(0.5)

    def _list_existing(self) -> list:
        """List running sandboxes (flatten the E2B paginator)."""
        paginator = (self.sandbox_cls or Sandbox).list()
        listed: list = []
        while paginator.has_next:
            listed.extend(paginator.next_items())
        return listed

    def _external_id(self, listed: Any) -> str:
        return listed.sandbox_id if hasattr(listed, "sandbox_id") else str(listed)

    def _attach(self, listed: Any) -> Any:
        return (self.sandbox_cls or Sandbox).connect(self._external_id(listed))

    def _kill_one(self, state: SandboxState) -> None:
        state.sandbox_obj.kill()

    def _exec_probe(self, handle: Any, cmd: str, timeout: int) -> tuple[int, str, str]:
        result = handle.commands.run(cmd, user="root", timeout=timeout)
        return result.exit_code, result.stdout, result.stderr

    # ----------------------------------------------------- e2b-specific methods
    def detect_from_file(self, ids_file: str) -> dict[int, SandboxState]:
        """Detect sandboxes from an ID file: list running, match, attach.

        Reuses the base's per-item loop (:meth:`_detect_each`) for the
        attach→ready-check→status mapping; only the ID-file matching is e2b.
        """
        logger.info(f"\n{'=' * 60}")
        logger.info("Detect Sandboxes from ID File")
        logger.info(f"{'=' * 60}")
        logger.info(f"  ID file: {ids_file}")

        if not os.path.exists(ids_file):
            raise FileNotFoundError(f"Sandbox IDs file not found: {ids_file}")

        target_ids: set[str] = set()
        id_to_template: dict[str, str | None] = {}
        with open(ids_file) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                # "<id>\t<template>" (multi-template replay) or bare "<id>".
                if "\t" in line:
                    sid, _, template = line.partition("\t")
                    sid = sid.strip()
                    template = template.strip() or None
                else:
                    sid, template = line, None
                if sid:
                    target_ids.add(sid)
                    id_to_template[sid] = template

        if not target_ids:
            logger.warning(f"  No IDs found in {ids_file}")
            return {}

        logger.info(f"  Target IDs from file: {len(target_ids)}")

        try:
            running = self._list_existing()
            logger.info(f"  Running sandboxes: {len(running)}")
        except Exception as e:
            logger.error(f"  Failed to list sandboxes: {e}")
            return {}

        if not running:
            logger.info("  No running sandboxes found")
            return {}

        # Match: only keep sandboxes in both sets.
        matched: list = []
        found_ids: set[str] = set()
        for listed in running:
            e2b_id = self._external_id(listed)
            if e2b_id in target_ids:
                matched.append(listed)
                found_ids.add(e2b_id)

        not_found = target_ids - found_ids
        if not_found:
            logger.warning(f"  {len(not_found)} IDs not found or stopped")
            for sid in list(not_found)[:5]:
                logger.info(f"    - {sid}")
            if len(not_found) > 5:
                logger.info(f"    ... and {len(not_found) - 5} more")

        logger.info(f"  Matched sandboxes: {len(matched)}")
        if not matched:
            logger.info("  No matched sandboxes to benchmark")
            return {}

        return self._detect_each(matched, id_to_template=id_to_template)

    def check_alive(self, state: SandboxState) -> bool:
        """Liveness via an exec probe (e2b has no container.reload)."""
        sbx = state.sandbox_obj
        if not sbx or not state.is_alive:
            return False
        try:
            result = sbx.commands.run("echo alive", timeout=10, user="root")
            return result.exit_code == 0
        except Exception:
            return False

    # ----------------------------------------------------- adapter alias (state)
    @property
    def sandbox_states(self) -> dict[int, SandboxState]:
        """Adapter-facing alias for the base state registry."""
        return self._states
