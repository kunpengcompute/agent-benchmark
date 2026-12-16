"""Shared backend infrastructure: backend status enum, creation metrics, and the
lifecycle template the e2b/docker managers inherit.

Two things are identical across the e2b and docker backends and therefore live
here rather than in each backend's package:

1. **Backend status + creation metrics.** Both backends track the same creation
   states (PENDING/CREATING/CREATED/PORT_READY/.../KILLED) and the same timing
   fields (submit_time, port_ready_time, port_wait_elapsed, ...). The
   workflow-neutral contract status in :mod:`env_provider` (READY/READY_FAILED)
   is a *different* enum the adapters translate into via ``_STATUS_MAP``.

2. **The lifecycle skeleton.** ``create_all`` (paced dispatch: global
   ``create_batch.interval_sec`` spacing + ``create_batch.size`` in-flight cap,
   the same knobs exec_ephemeral uses), ``detect_existing`` (list → attach →
   ready-check → set status), and ``cleanup_all`` (iterate → kill → set flags)
   are byte-for-byte identical except for the SDK calls. The base owns them; a
   subclass supplies the SDK seams via a handful of abstract methods + class
   attrs.

Readiness itself is delegated to :class:`env_provider._ready.ReadyChecker`,
constructed by the base from the subclass's ``_exec_probe`` and the
provider-transparent ``_ready_config`` (shared workflow constants).
"""
from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from enum import Enum
from threading import Event
from typing import Any, Protocol

from env_provider._pace import CreateGate
from env_provider._ready import BROWSER_REQUIRED_PORTS, READY_INTERVAL, READY_MAX_WAIT, ReadyChecker

logger = logging.getLogger(__name__)

# Bounded wait at cleanup for sandboxes from timed-out creates whose outcome was
# still unknown at the reconcile deadline. Each poll lists once and kills any
# sandbox tagged with a pending ``bench_attempt`` token; the driver's next
# `--cleanup` remains the backstop for anything that lands after this window.
_PENDING_SWEEP_SEC = 30.0
_PENDING_SWEEP_POLL_SEC = 5.0


class BackendSandboxStatus(Enum):
    """Backend-granular sandbox status (shared by e2b and docker).

    More granular than the contract's workflow-neutral
    :class:`env_provider.SandboxStatus` (which collapses PORT_READY→READY,
    PORT_FAILED→READY_FAILED): the manager sets these during creation/detect,
    and the adapter's ``_STATUS_MAP`` (keyed by ``.value``) translates out.
    """

    PENDING = "pending"  # Waiting for creation
    CREATING = "creating"  # Creating in progress
    CREATED = "created"  # create succeeded, waiting for readiness probe
    PORT_READY = "port_ready"  # Readiness probe passed, can execute tasks
    ACTIVE = "active"  # Active, executing tasks
    FAILED = "failed"  # Creation failed
    PORT_FAILED = "port_failed"  # Readiness probe failed
    OFFLINE = "offline"  # Runtime offline
    KILLED = "killed"  # Killed/removed


@dataclass
class BackendCreationMetrics:
    """Backend creation/readiness timing (shared by e2b and docker).

    The adapter maps ``port_ready_time``→contract ``ready_time`` and
    ``port_wait_elapsed``→``ready_check_elapsed``.
    """

    submit_time: float = 0.0  # Creation submit time
    create_ready_time: float = 0.0  # create success time (excluding readiness wait)
    port_ready_time: float = 0.0  # Readiness probe passed time
    create_elapsed: float = 0.0  # create elapsed time (seconds)
    port_wait_elapsed: float = 0.0  # Readiness-wait elapsed time (seconds)
    total_elapsed: float = 0.0  # Total = create_elapsed + port_wait_elapsed
    status: BackendSandboxStatus = BackendSandboxStatus.PENDING
    error_msg: str = ""
    port_check_error: str = ""  # Readiness-probe error message


class BackendState(Protocol):
    """The per-sandbox state fields the base lifecycle touches.

    Both :class:`env_provider.e2b.schemas.SandboxState` and
    :class:`env_provider.docker.schemas.ContainerState` satisfy this
    structurally. The handle is reached via ``setattr``/``getattr`` on
    :attr:`BaseSandboxManager._handle_attr` (the handle attr name differs:
    ``sandbox_obj`` vs ``docker_container``), so it is not on this Protocol.
    """

    creation_metrics: BackendCreationMetrics
    is_alive: bool
    stopped_by_cleanup: bool
    torn_down: bool


class BaseSandboxManager(ABC):
    """Lifecycle template for a backend sandbox manager.

    Owns the workflow-agnostic create/detect/cleanup skeleton. A subclass
    supplies the backend SDK seams (abstract methods) + a few class attrs.
    Readiness is delegated to a :class:`ReadyChecker` built from the subclass's
    ``_exec_probe`` and the base's provider-transparent ``_ready_config``
    (shared workflow constants -- no per-backend readiness knobs).
    """

    # State attribute name on the backend State (``sandbox_obj`` / ``docker_container``).
    _handle_attr: str = ""
    # Log noun (``"Sandbox"`` / ``"Container"``).
    _noun: str = "Sandbox"
    # Identifier attribute name on the backend State (``sandbox_id`` /
    # ``container_id``), used for log labels when only the state (not the index)
    # is in hand.
    _id_attr: str = "sandbox_id"
    # Whether cleanup_all sets status=KILLED. e2b is False (keeps the original
    # creation status for stats); docker is True.
    _set_killed_on_cleanup: bool = False

    def __init__(self, kernel_config: Any, stop_event: Event) -> None:
        self.kernel_config = kernel_config
        self.stop_event = stop_event
        self.kernel_config.validate()
        self._states: dict[int, BackendState] = {}
        # Sandboxes whose per-trajectory kill was never confirmed and whose slot
        # was then reused. Dropping them with the slot would drop the only
        # handle to a live backend sandbox, so cleanup_all retries them.
        self._orphans: list[BackendState] = []
        # ``bench_attempt`` tokens of timed-out creates whose server-side
        # outcome was still unknown when the slot retired. The sandbox may
        # appear later; cleanup_all sweeps these by metadata before the trial
        # ends.
        self._pending_create_tokens: set[str] = set()
        self._slot_templates: dict[int, str | None] = {}  # 1-based index -> resolved template (for _to_instance)
        self._ready: ReadyChecker | None = None  # built lazily by _ready_checker()

    # ------------------------------------------------------------------ ready
    def _ready_checker(self) -> ReadyChecker:
        """The lazily-built :class:`ReadyChecker` (uses subclass seams)."""
        if self._ready is None:
            max_wait, interval, ports = self._ready_config()
            self._ready = ReadyChecker(
                self.stop_event,
                self._exec_probe,
                max_wait=max_wait,
                interval=interval,
                ports=ports,
            )
        return self._ready

    # ------------------------------------------------------------- create_all
    def create_all(self, *, templates: dict[int, str | None] | None = None) -> dict[int, BackendState]:
        """Create the fleet, paced by ``create_batch.interval_sec`` / capped by ``size``.

        These are the same two knobs exec_ephemeral reads (per-trajectory
        ``create_one``): ``interval_sec`` is the global spacing between
        consecutive create STARTS (no catch-up), ``size`` caps concurrent
        in-flight creates (None = ``total_count``). There is no batch barrier
        between waves -- a fast create never waits for its peers.
        """
        total = self.kernel_config.total_count
        interval_sec = self.kernel_config.create_batch_interval_sec or 0.0
        max_inflight = self.kernel_config.create_batch_size
        max_workers = min(total, max_inflight) if max_inflight and max_inflight > 0 else max(1, total)

        logger.info(f"\n{'=' * 60}")
        logger.info(f"Creating {self._noun}s")
        for extra in self._create_header_extras():
            logger.info(f"  {extra}")
        logger.info(f"  Total: {total} {self._noun.lower()}s")
        logger.info(f"  Max in-flight: {max_workers}")
        if interval_sec > 0:
            logger.info(f"  Launch interval: {interval_sec}s ({1.0 / interval_sec:.2f}/s global)")
        else:
            logger.info("  Launch interval: none (burst up to max in-flight)")
        logger.info(f"{'=' * 60}")

        gate = CreateGate(interval_sec)

        def _create_paced(state: BackendState, template: str | None) -> dict | None:
            if not gate.wait_turn(self.stop_event):
                return None
            return self._create_single(state, template=template)

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {}
            for i in range(total):
                if self.stop_event.is_set():
                    logger.info("Stop event detected, aborting creation")
                    break
                index = i + 1
                state = self._new_state(index, batch_id=0)
                self._states[index] = state
                slot_template = templates.get(i) if templates else None
                future = executor.submit(_create_paced, state, slot_template)
                futures[future] = index

            for future in as_completed(futures):
                index = futures[future]
                state = self._states[index]
                label = f"{self._noun}{index}"
                try:
                    result = future.result()
                    if result is None:
                        # stop_event fired while waiting for the launch slot;
                        # no sandbox was created for this slot.
                        self._states.pop(index, None)
                        continue
                    self._slot_templates[index] = result.get("template")
                    if result["success"]:
                        logger.info(f"[{label}] Created in {result['create_elapsed']:.1f}s, checking ready...")
                        ready = self._ready_checker().check(
                            self._handle_of(state),
                            self.kernel_config.workflow_type,
                            label,
                        )
                        self._apply_ready(state, ready, create_elapsed=result["create_elapsed"])
                    else:
                        state.creation_metrics.status = BackendSandboxStatus.FAILED
                        state.creation_metrics.error_msg = result["error"]
                        logger.error(f"[{label}] Failed: {result['error'][:80]}")
                except Exception as e:
                    state.creation_metrics.status = BackendSandboxStatus.FAILED
                    state.creation_metrics.error_msg = str(e)
                    logger.error(f"[{label}] Exception: {str(e)[:80]}")

        return self._states

    # ---------------------------------------------------------- detect_existing
    def detect_existing(self) -> dict[int, BackendState]:
        """List running sandboxes, attach, ready-check, set status."""
        logger.info(f"\n{'=' * 60}")
        logger.info(f"Detecting Existing {self._noun}s")
        logger.info(f"{'=' * 60}")

        try:
            listed = self._list_existing()
            logger.info(f"  Found {len(listed)} running {self._noun.lower()}s")
        except Exception as e:
            logger.error(f"  Failed to list {self._noun.lower()}s: {e}")
            return {}

        if not listed:
            logger.info(f"  No existing {self._noun.lower()}s found")
            return {}

        return self._detect_each(listed, word="all")

    def _detect_each(
        self,
        listed: list,
        *,
        word: str = "matched",
        id_to_template: dict[str, str | None] | None = None,
    ) -> dict[int, BackendState]:
        """Per-item detect loop: attach + ready-check + status mapping.

        Shared by :meth:`detect_existing` (``word="all"``) and a backend's own
        detect variant: e2b's ``detect_from_file`` filters the running list
        itself, then calls this with ``word="matched"``. Reuses
        :meth:`_apply_ready` (``create_elapsed=None`` -- no creation timing on
        detect) so the create and detect paths share one ready->status mapping.

        ``id_to_template`` recovers the create-time template binding (multi-
        template replay) so affinity routing survives the create->detect
        boundary; only ``detect_from_file`` supplies it (the IDs file carries
        the template). ``detect_existing`` has no source -> template stays
        None (legacy single-template path).
        """
        logger.info(f"  Processing {word}...")
        for i, item in enumerate(listed):
            index = i + 1
            ext_id = self._external_id(item)
            label = f"{self._noun}{index}"
            state = self._new_state(index, external_id=ext_id)
            self._states[index] = state

            if id_to_template is not None:
                self._slot_templates[index] = id_to_template.get(ext_id)

            logger.info(f"\n[{label}] {ext_id}...")

            try:
                handle = self._attach(item)
                setattr(state, self._handle_attr, handle)
                state.creation_metrics.status = BackendSandboxStatus.CREATED
                logger.info(f"[{label}] Attached successfully")

                ready = self._ready_checker().check(handle, self.kernel_config.workflow_type, label)
                self._apply_ready(state, ready)
            except Exception as e:
                state.creation_metrics.status = BackendSandboxStatus.FAILED
                state.creation_metrics.error_msg = str(e)
                logger.error(f"[{label}] {str(e)[:80]}")
        return self._states

    # ------------------------------------------------------------- cleanup_all
    def cleanup_all(self) -> None:
        """Kill every tracked sandbox, plus orphans from unconfirmed kills.

        States already ``torn_down`` (a successful server-side kill -- e.g. an
        ephemeral mode's per-round ``kill_one``) are skipped: re-killing them
        only produces misleading "not found" warnings and wasted HTTP calls.
        A failed per-trajectory kill leaves its state ``torn_down`` False; if
        the slot was reused, that state now lives in ``_orphans`` (see
        :meth:`_replace_tracked_state`) and is retried here. Survivors of the
        first pass get one more attempt: under control-plane pressure a kill
        can fail while the server is still finishing the previous teardown.
        """
        logger.info(f"\nKilling all {self._noun.lower()}s...")
        killed = 0
        skipped = 0
        pending: list[BackendState] = []
        for state in self._states.values():
            if not self._handle_of(state):
                continue
            if state.torn_down:
                skipped += 1
                continue
            pending.append(state)
        orphans = [state for state in self._orphans if not state.torn_down and self._handle_of(state) is not None]
        if orphans:
            logger.info(f"Retrying {len(orphans)} orphan {self._noun.lower()}(s) from unconfirmed per-round kills")
            pending.extend(orphans)
        for state in pending:
            killed += self._kill_tracked(state)
        survivors = [state for state in pending if not state.torn_down]
        if survivors:
            logger.warning(
                f"{len(survivors)} {self._noun.lower()}(s) survived the first cleanup pass; retrying once..."
            )
            time.sleep(2.0)
            killed += sum(1 for state in survivors if self._kill_tracked(state))
            survivors = [state for state in survivors if not state.torn_down]
        # Keep only orphans that are still alive for a later cleanup attempt.
        self._orphans = [state for state in self._orphans if not state.torn_down]
        if skipped:
            logger.info(f"Skipped {skipped} already torn down (per-round ephemeral kills)")
        logger.info(f"Killed {killed} {self._noun.lower()}s")
        if survivors:
            logger.error(
                f"{len(survivors)} {self._noun.lower()}(s) still alive after cleanup; retry `bench-core --cleanup`"
            )
        self._sweep_pending_creates()

    def _sweep_pending_creates(self) -> None:
        """Reap sandboxes from timed-out creates that surfaced after the slot retired.

        A create whose client request timed out is reconciled by its
        ``bench_attempt`` metadata token; if the outcome is still unknown at the
        reconcile deadline the slot retires and the token is remembered here.
        The server may finish that launch later, leaving a running sandbox with
        no handle and no owning slot. Sweep by token for a bounded window so the
        trial ends clean (the driver's next pre-trial cleanup is the backstop).
        Tokens are scoped to THIS manager, so on a shared host the sweep only
        touches sandboxes this run created.
        """
        tokens = set(self._pending_create_tokens)
        if not tokens:
            return
        deadline = time.monotonic() + _PENDING_SWEEP_SEC
        killed = 0
        while True:
            try:
                listed = self._list_existing()
            except Exception as e:  # noqa: BLE001 - best-effort sweep
                logger.warning(f"pending-create sweep list failed: {str(e)[:80]}")
                listed = []
            for item in listed:
                token = (getattr(item, "metadata", None) or {}).get("bench_attempt")
                if token not in tokens:
                    continue
                ext_id = self._external_id(item)
                try:
                    handle = self._attach(item)
                    state = self._new_state(0, external_id=ext_id)
                    setattr(state, self._handle_attr, handle)
                    self._kill_one(state)
                    tokens.discard(token)
                    killed += 1
                    logger.warning(f"reaped late timed-out create {ext_id} (attempt {token[:8]})")
                except Exception as e:  # noqa: BLE001 - retried next poll
                    logger.warning(f"pending-create sweep kill failed for {ext_id}: {str(e)[:80]}")
            if not tokens or time.monotonic() >= deadline:
                break
            time.sleep(_PENDING_SWEEP_POLL_SEC)
        self._pending_create_tokens = tokens
        if killed:
            logger.info(f"Pending-create sweep reaped {killed} late {self._noun.lower()}(s)")
        if tokens:
            logger.warning(
                f"{len(tokens)} timed-out create(s) still unresolved after sweep; next `--cleanup` will retry"
            )

    def _replace_tracked_state(self, index: int, state: BackendState) -> None:
        """Track ``state`` as slot ``index``, preserving an unconfirmed predecessor.

        exec_ephemeral reuses a slot index for every new trajectory. If the
        previous sandbox's kill was never confirmed (a slow / 5xx DELETE, the
        normal failure mode under memory pressure), overwriting its state would
        drop the only handle to a live backend sandbox and no later cleanup
        could reap it. Move such predecessors to ``_orphans`` first.
        """
        previous = self._states.get(index)
        if (
            previous is not None
            and previous is not state
            and not previous.torn_down
            and self._handle_of(previous) is not None
        ):
            self._orphans.append(previous)
        self._states[index] = state

    def _kill_tracked(self, state: BackendState) -> bool:
        """Kill one tracked sandbox + flag bookkeeping. Returns True on success.

        Extracted from :meth:`cleanup_all` so a backend that kills through a
        bounded worker pool (cubesandbox) reuses the exact flag transitions
        instead of re-implementing them.
        """
        try:
            was_alive = state.is_alive
            self._kill_one(state)
            state.is_alive = False
            # Server-side kill succeeded: later cleanup passes skip this state
            # (re-killing a dead sandbox only yields "not found" noise).
            state.torn_down = True
            # Only explain the transition when the sandbox was alive before
            # this intentional kill (preserve genuine offline states).
            if was_alive:
                state.stopped_by_cleanup = True
            if self._set_killed_on_cleanup:
                state.creation_metrics.status = BackendSandboxStatus.KILLED
            return True
        except Exception as e:
            logger.warning(f"[{self._label(state)}] Kill error: {str(e)[:50]}")
            return False

    # ----------------------------------------------------------- cleanup_existing
    def cleanup_existing(self) -> int:
        """List running sandboxes and kill them all (standalone ``--cleanup``).

        Unlike :meth:`cleanup_all` (which kills only sandboxes tracked in this
        manager's ``_states``), this lists live sandboxes fresh, attaches each,
        and kills it -- so it tears down sandboxes a prior ``--create-only`` /
        ``--detect`` run left running, and any sandbox whose handle was lost.
        The readiness probe is deliberately skipped: we are tearing them down,
        not running tasks, so a dead sandbox or a browser container whose
        services never came up must not stall the teardown on the port/command
        wait. Reuses the same SDK seams (``_list_existing`` / ``_external_id``
        / ``_attach`` / ``_kill_one``) as detect + cleanup, so no new abstract
        method.

        The final line ``Cleanup residual: N`` reports kills that were not
        confirmed (``unknown`` when the backend could not be listed). The sweep
        driver re-runs this command -- which re-lists from scratch -- until it
        sees 0, so a DELETE that failed while the server was still finishing the
        previous teardown gets another pass. Returns the number killed.
        """
        logger.info(f"\n{'=' * 60}")
        logger.info(f"Cleaning up existing {self._noun.lower()}s")
        logger.info(f"{'=' * 60}")
        try:
            listed = self._list_existing()
        except Exception as e:
            logger.error(f"  Failed to list {self._noun.lower()}s: {e}")
            logger.info("Cleanup residual: unknown")
            return 0
        logger.info(f"  Found {len(listed)} running {self._noun.lower()}s")
        killed = 0
        failed = 0
        for i, item in enumerate(listed, start=1):
            ext_id = self._external_id(item)
            label = f"{self._noun}{i}"
            try:
                handle = self._attach(item)
                # _kill_one reads the handle off a state via _handle_attr, so
                # build a throwaway state and set the handle on it. _new_state's
                # other fields are unused on the kill path.
                state = self._new_state(i, external_id=ext_id)
                setattr(state, self._handle_attr, handle)
                self._kill_one(state)
                killed += 1
                logger.info(f"[{label}] Killed {ext_id}")
            except Exception as e:
                failed += 1
                logger.warning(f"[{label}] Kill error: {str(e)[:80]}")
        logger.info(f"Killed {killed} {self._noun.lower()}s")
        logger.info(f"Cleanup residual: {failed}")
        return killed

    # ----------------------------------------------------------------- helpers
    def _handle_of(self, state: BackendState) -> Any:
        """The SDK handle on a state (``sandbox_obj`` / ``docker_container``)."""
        return getattr(state, self._handle_attr, None)

    def _label(self, state: BackendState) -> str:
        """Log label for a state (``Sandbox3`` / ``Container2``) via ``_id_attr``."""
        return f"{self._noun}{getattr(state, self._id_attr, '?')}"

    def _apply_ready(self, state: BackendState, ready: dict, *, create_elapsed: float | None = None) -> None:
        """Map a ReadyChecker result onto a state's creation_metrics.

        On the create path pass ``create_elapsed`` so ``total_elapsed`` is set
        and the log line includes the total; on the detect path leave it None
        (no creation timing) and only the readiness wait is recorded.
        """
        label = self._label(state)
        if ready["success"]:
            state.creation_metrics.status = BackendSandboxStatus.PORT_READY
            state.creation_metrics.port_wait_elapsed = ready["wait_elapsed"]
            state.creation_metrics.port_ready_time = time.time()
            if create_elapsed is not None:
                state.creation_metrics.total_elapsed = create_elapsed + ready["wait_elapsed"]
                logger.info(
                    f"[{label}] Ready in {ready['wait_elapsed']:.1f}s, "
                    f"total {state.creation_metrics.total_elapsed:.1f}s"
                )
            else:
                logger.info(f"[{label}] Ready in {ready['wait_elapsed']:.1f}s")
        else:
            state.creation_metrics.status = BackendSandboxStatus.PORT_FAILED
            state.creation_metrics.port_check_error = ready["error"]
            logger.warning(f"[{label}] Ready check failed: {ready['error'][:50]}")

    # --------------------------------------------------------- subclass seams
    def list_states(self) -> dict[str, int]:
        """Count listed sandboxes by state -> ``{"running": n, "paused": m, ...}``.

        One backend list call, no readiness probe, no handle attach -- safe to
        poll on the monitor thread during stress. State names are normalized to
        lowercase last-dot segments (``SandboxState.RUNNING`` -> ``"running"``)
        so backends that return enums and backends that return JSON strings
        land on the same keys.
        """
        counts: dict[str, int] = {}
        for listed in self._list_existing():
            state = self._state_of(listed)
            counts[state] = counts.get(state, 0) + 1
        return counts

    def _state_of(self, listed: Any) -> str:
        """Normalized backend state of one listed sandbox (see :meth:`list_states`)."""
        state = listed.get("state", "unknown") if isinstance(listed, dict) else getattr(listed, "state", "unknown")
        return str(state).split(".")[-1].lower()

    @abstractmethod
    def _new_state(self, index: int, *, batch_id: int = -1, external_id: str = "") -> BackendState:
        """Build a fresh per-sandbox State (backend dataclass)."""

    @abstractmethod
    def _create_single(self, state: BackendState, *, template: str | None = None) -> dict:
        """Backend SDK create. Returns ``{success, create_elapsed, error, template}``
        (``template`` = the resolved template actually used) and must set the
        handle on ``state`` + the creation timing fields."""

    @abstractmethod
    def _list_existing(self) -> list:
        """List running sandboxes (e2b paginator flattened; docker prefix-filtered)."""

    @abstractmethod
    def _external_id(self, listed: Any) -> str:
        """The stable external id of a listed sandbox (e2b sandbox_id / docker name)."""

    @abstractmethod
    def _attach(self, listed: Any) -> Any:
        """Obtain the SDK handle for a listed sandbox. docker returns the listed
        container; e2b connects via ``Sandbox.connect``."""

    @abstractmethod
    def _kill_one(self, state: BackendState) -> None:
        """Backend SDK kill/remove of one sandbox's handle."""

    @abstractmethod
    def _exec_probe(self, handle: Any, cmd: str, timeout: int) -> tuple[int, str, str]:
        """Run a probe command in a sandbox handle -> (exit_code, stdout, stderr)."""

    def _ready_config(self) -> tuple[int, int, list[int]]:
        """Ready-check tuning: (max_wait, interval, ports).

        Provider-transparent: readiness is a workflow concern (browser ports
        / coding uname / document validate -- see :class:`ReadyChecker`), so the
        tuning is the same shared constants for every backend. A backend with a
        genuine reason to differ (e.g. a slow-to-boot image) may override, but
        e2b and docker do not -- hence this lives on the base, not as an
        abstract seam. ``ports`` are only consulted by the browser probe.
        """
        return (READY_MAX_WAIT, READY_INTERVAL, [p for p, _ in BROWSER_REQUIRED_PORTS])

    def _create_header_extras(self) -> list[str]:
        """Extra header lines for the create banner (docker: image/spec; e2b: none)."""
        return []
