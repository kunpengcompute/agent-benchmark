from __future__ import annotations

import http.client
import json
import logging
import os
import re
import shlex
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any
from urllib import error, request

from template_builder.contracts import BuildContext, PhaseOutcome, TemplateCase

logger = logging.getLogger(__name__)

ARCHES = {"arm64": ("linux/arm64", "arm64 linux"), "x86": ("linux/amd64", "amd64 linux")}


def redact(message: object, sensitive_values: Sequence[str] = ()) -> str:
    text = str(message)
    for value in sensitive_values:
        if value:
            text = text.replace(value, "[redacted]")
    for name in ("E2B_ACCESS_TOKEN", "E2B_API_KEY", "CUBE_API_KEY", "AENV_API_KEY"):
        if value := os.getenv(name):
            text = text.replace(value, "[redacted]")
    return re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s'\",<>]*@", r"\1[redacted]@", text)


@contextmanager
def _stream_log(path, tail=None, *, docker_build=False, sensitive_values=()):
    """Drain child output continuously, filtering credentials before writing."""
    with path.open("a", encoding="utf8", buffering=1) as output:
        reader, writer = os.pipe()
        failures = []

        def drain():
            with os.fdopen(reader, encoding="utf8", errors="replace") as lines:
                try:
                    apt_error = ""
                    for line in lines:
                        clean = redact(line, sensitive_values)
                        output.write(clean)
                        if tail is not None:
                            tail[0] = (tail[0] + clean)[-1024:]
                            # Legacy Docker echoes the entire failed RUN script after apt's diagnostic.
                            if docker_build and not apt_error and re.match(r"^(?:#\d+\s+[\d.]+\s+)?E: ", clean):
                                apt_error = clean.strip()[-400:]
                    if apt_error:
                        tail[0] = apt_error
                except OSError as error:
                    failures.append(error)

        thread = threading.Thread(target=drain)
        thread.start()
        try:
            with os.fdopen(writer, "wb") as pipe:
                yield pipe
        finally:
            thread.join()
        if failures:
            raise failures[0]


class Runner:
    """Echo + run external commands; dry-run only echoes."""

    def __init__(
        self,
        *,
        dry_run: bool = False,
        echo: Callable[[str], None] | None = None,
        sensitive_values: Sequence[str] = (),
    ):
        self.dry_run = dry_run
        self._sensitive_values = tuple(sensitive_values)
        self._echo = echo or (print if dry_run else logger.info)
        self.cancelled = threading.Event()
        self._procs: set[subprocess.Popen] = set()
        self._lock = threading.Lock()

    def run(
        self,
        args: Sequence[str],
        *,
        capture: bool = False,
        env: Mapping[str, str] | None = None,
        log_path: Path | None = None,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        argv = [str(a) for a in args]
        line = redact(f"$ {shlex.join(argv)}", self._sensitive_values)
        self._echo(line)
        if log_path is not None and not self.dry_run:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        if self.dry_run:
            return subprocess.CompletedProcess(argv, 0, "", "")
        # Stream long-running builds directly to disk so operators can follow
        # progress and large Docker outputs never accumulate in the parent.
        stream = log_path is not None and not capture
        tail = [""]
        with (
            _stream_log(
                log_path, tail, docker_build=argv[:2] == ["docker", "build"], sensitive_values=self._sensitive_values
            )
            if stream
            else nullcontext() as log
        ):
            with self._lock:
                if self.cancelled.is_set() and argv[:2] != ["docker", "rm"]:
                    raise InterruptedError("build cancelled")
                proc = subprocess.Popen(
                    argv,
                    text=True,
                    env={**os.environ, **env} if env is not None else None,
                    errors="replace",
                    stdout=subprocess.PIPE if capture else log,
                    stderr=subprocess.PIPE if capture else log,
                )
                self._procs.add(proc)
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
                result = subprocess.CompletedProcess(argv, proc.returncode, stdout or "", stderr or "")
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate()
                result = subprocess.CompletedProcess(
                    argv, 124, stdout or "", (stderr or "") + f"timeout after {timeout}s"
                )
            except KeyboardInterrupt:
                proc.kill()
                proc.wait()
                raise
            finally:
                with self._lock:
                    self._procs.discard(proc)
        if log_path and (result.stdout or result.stderr):
            with log_path.open("a", encoding="utf8") as handle:
                handle.write(redact(result.stdout + result.stderr, self._sensitive_values))
        if stream and result.returncode:
            result.stderr = (tail[0] + result.stderr).strip() or f"{argv[0]} exited {result.returncode}, see {log_path}"
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode, argv, result.stdout, redact(result.stderr, self._sensitive_values)
            )
        return result

    def pipe(self, source, destination, log_path):
        """Stream a binary Docker export without buffering the filesystem in memory."""
        self._echo(redact(f"$ {shlex.join(source)} | {shlex.join(destination)}", self._sensitive_values))
        if self.dry_run:
            return
        log_path.parent.mkdir(parents=True, exist_ok=True)
        tail = [""]
        failure = None
        with _stream_log(log_path, tail, sensitive_values=self._sensitive_values) as log:
            processes = []
            try:
                with self._lock:
                    if self.cancelled.is_set():
                        raise InterruptedError("build cancelled")
                    producer = subprocess.Popen(source, stdout=subprocess.PIPE, stderr=log)
                    processes.append(producer)
                    self._procs.add(producer)
                    try:
                        consumer = subprocess.Popen(destination, stdin=producer.stdout, stdout=log, stderr=log)
                    finally:
                        producer.stdout.close()
                    processes.append(consumer)
                    self._procs.add(consumer)
                for proc in reversed(processes):
                    if proc.wait():
                        failure = proc
                        break
            finally:
                for proc in processes:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()
                with self._lock:
                    self._procs.difference_update(processes)
        if failure is not None:
            raise subprocess.CalledProcessError(
                failure.returncode, failure.args, stderr=tail[0].strip() or f"see {log_path}"
            )

    def cancel_all(self) -> None:
        self.cancelled.set()
        with self._lock:
            procs = list(self._procs)
        for proc in procs:
            try:
                proc.terminate()
            except OSError:
                pass

        deadline = time.monotonic() + 2
        for proc in procs:
            try:
                proc.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()

    def default_target_ref(self, case: TemplateCase, options: Mapping[str, Any]) -> str:
        return default_target_ref(case, options)


def default_target_ref(case: TemplateCase, options: Mapping[str, Any]) -> str:
    registry = options.get("registry")
    if not registry:
        raise ValueError("registry is required (use --registry or build.yaml)")
    registry = str(registry).rstrip("/")
    basename = case.remote.rsplit("/", 1)[-1]
    return f"{registry}/{basename}"


def platform_for(arch: str) -> str:
    if arch not in ARCHES:
        raise ValueError(f"Unsupported architecture: {arch}")
    return ARCHES[arch][0]


def expected_arch_os(arch: str) -> str:
    if arch not in ARCHES:
        raise ValueError(f"Unsupported architecture: {arch}")
    return ARCHES[arch][1]


def arch_ok(ref: str, arch: str, executor: Runner) -> bool:
    result = executor.run(
        ["docker", "image", "inspect", "--format", "{{.Architecture}} {{.Os}}", ref],
        capture=True,
        timeout=30,
    )
    if result.returncode == 124:
        raise TimeoutError(f"docker image inspect timed out for {ref}")
    return result.returncode == 0 and result.stdout.strip() == expected_arch_os(arch)


class RegistryUnreachable(ValueError):
    """A registry alias may be routable only from the backend."""


def published_digest(publisher, backend, ctx, expected_config=None):
    def lookup(ref):
        if expected_config is None:
            return registry_digest(ref, ctx)
        return registry_digest(ref, ctx, expected_config)

    if publisher == backend:
        return lookup(backend)
    verified = {}
    for ref in (backend, publisher):
        try:
            verified[ref] = lookup(ref)
        except RegistryUnreachable:
            logger.warning("Cannot reach %s from builder, checking alternate registry address", ref)
    if not verified:
        raise RegistryUnreachable("neither registry address is reachable")
    if len(set(verified.values())) != 1:
        raise ValueError(f"registry digest mismatch between {publisher} and {backend}")
    return next(iter(verified.values()))


class _NoRegistryRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def registry_hint(ctx):
    return "" if ctx.options.get("registry_http") else "; for a trusted plain HTTP registry, pass --registry-http"


def _check_registry_https(ref):
    """Docker 25 can report a TLS mismatch as a missing tag. Never retry over HTTP."""
    host, sep, _ = ref.partition("/")
    if not sep or not ("." in host or ":" in host or host == "localhost"):
        return  # Unqualified Docker Hub reference.
    if not re.fullmatch(r"[\w.-]+(?::\d+)?|\[[\da-fA-F:]+\](?::\d+)?", host):
        raise ValueError("invalid registry host")
    # Probe the API root only. Do not send Docker credentials or follow redirects.
    opener = request.build_opener(_NoRegistryRedirect)
    try:
        with opener.open(f"https://{host}/v2/", timeout=5) as response:
            if response.status != 200:
                raise ValueError(f"unexpected HTTPS registry response from {host}: {response.status}")
    except error.HTTPError as exc:
        exc.close()
        if exc.code != 401:
            raise ValueError(f"cannot verify HTTPS registry {host}/v2/: HTTP {exc.code}") from exc
    except (OSError, http.client.HTTPException) as exc:
        reason = exc.reason if isinstance(exc, error.URLError) else exc
        if isinstance(reason, ssl.SSLError) and getattr(reason, "reason", None) in (
            "WRONG_VERSION_NUMBER",
            "HTTP_REQUEST",
        ):
            raise ValueError(
                f"{host} appears to be a plain HTTP registry; pass --registry-http only if trusted"
            ) from exc
        raise ValueError(f"cannot verify HTTPS registry {host}/v2/: {reason}") from exc


def _registry_manifest(ref, ctx, *, verbose):
    result = ctx.runner.run(
        [
            "docker",
            "manifest",
            "inspect",
            *(["--verbose"] if verbose else []),
            *(["--insecure"] if ctx.options.get("registry_http", False) else []),
            ref,
        ],
        capture=True,
        timeout=120,
    )
    if result.returncode:
        if result.returncode == 124:
            raise RegistryUnreachable(f"docker manifest inspect timed out for {ref}")
        if "http response to https client" in result.stderr.lower():
            raise ValueError(f"cannot inspect {ref}: HTTP response to HTTPS client{registry_hint(ctx)}")
        if re.search(r"no such manifest", result.stderr, re.I):
            if not ctx.options.get("registry_http"):
                _check_registry_https(ref)
            return None
        if re.search(r"manifest unknown|manifest_unknown|404 not found", result.stderr, re.I):
            return None
        if re.search(
            r"connection refused|no such host|network is unreachable|no route to host|i/o timeout|dial tcp.*timeout",
            result.stderr,
            re.I,
        ):
            raise RegistryUnreachable(f"cannot reach {ref}")
        raise ValueError(f"cannot inspect {ref}: {result.stderr[-300:]}")
    return json.loads(result.stdout)


def index_contains(ref, digest, ctx):
    """Confirm membership using the immutable index, not the mutable tag."""
    index = _registry_manifest(ref, ctx, verbose=False)
    if not isinstance(index, dict):
        return False
    os_name, cpu = platform_for(ctx.arch).split("/")
    for item in index.get("manifests") or []:
        platform = item.get("platform") or {}
        if item.get("digest") == digest and platform.get("os") == os_name and platform.get("architecture") == cpu:
            return True
    return False


def matches_local(refs, repository, remote, sha, ctx):
    if repository + "@" + sha in refs:
        return True
    for ref in refs:
        name, _, parent = ref.partition("@")
        if name != repository or not re.fullmatch(r"sha256:[0-9a-f]{64}", parent):
            continue
        try:
            matches = index_contains(ref, sha, ctx)
        except RegistryUnreachable:
            if remote == repository:
                raise
            matches = index_contains(remote + "@" + parent, sha, ctx)
        if matches:
            return True
    return False


def registry_digest(ref: str, ctx: BuildContext, expected_config: str | None = None) -> str | None:
    """Return a matching manifest digest, never infer architecture from a tag."""
    records = _registry_manifest(ref, ctx, verbose=True)
    if records is None:
        return None
    if not isinstance(records, list):
        records = [records]
    os_name, cpu = platform_for(ctx.arch).split("/")
    for item in records:
        descriptor = item.get("Descriptor", {})
        platform = descriptor.get("platform") or {}
        if platform.get("os") == os_name and platform.get("architecture") == cpu and descriptor.get("digest"):
            if expected_config is not None:
                manifest = item.get("SchemaV2Manifest") or item.get("OCIManifest")
                if not manifest:
                    pinned = ref.rsplit(":", 1)[0] + "@" + descriptor["digest"]
                    manifest = _registry_manifest(pinned, ctx, verbose=False)
                if not manifest or manifest.get("config", {}).get("digest") != expected_config:
                    raise ValueError(f"published config differs from source {ref}; verify the tag and push again")
            return descriptor["digest"]
    raise ValueError(f"{ref} has no verified {os_name}/{cpu} manifest; check --arch or rebuild with --force")


def pull_handler(case: TemplateCase, ctx: BuildContext) -> PhaseOutcome:
    if not ctx.dry_run and not ctx.force and arch_ok(case.remote, ctx.arch, ctx.runner):
        return PhaseOutcome(2)
    result = ctx.runner.run(
        ["docker", "pull", "--platform", platform_for(ctx.arch), case.remote],
        log_path=None if ctx.dry_run else ctx.log_path(case),
    )
    return PhaseOutcome(0 if result.returncode == 0 else 1, error=result.stderr[-400:] if result.returncode else "")


def tag_handler(case: TemplateCase, ctx: BuildContext) -> PhaseOutcome:
    target = ctx.target(case)
    if not ctx.dry_run and not arch_ok(case.remote, ctx.arch, ctx.runner):
        return PhaseOutcome(1, error=f"{case.remote}: expected {expected_arch_os(ctx.arch)}; run the pull phase first")
    if not ctx.dry_run and not ctx.force:
        ids = ctx.runner.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", case.remote, target], capture=True, timeout=30
        )
        if ids.returncode == 124:
            raise TimeoutError(f"docker image inspect timed out for {target}")
        pair = ids.stdout.splitlines()
        if ids.returncode == 0 and len(pair) == 2 and pair[0] == pair[1]:
            return PhaseOutcome(2)
    result = ctx.runner.run(
        ["docker", "tag", case.remote, target],
        log_path=None if ctx.dry_run else ctx.log_path(case),
    )
    return PhaseOutcome(0 if result.returncode == 0 else 1, error=result.stderr[-400:] if result.returncode else "")


def push_handler(case: TemplateCase, ctx: BuildContext) -> PhaseOutcome:
    if not ctx.dry_run and not arch_ok(ctx.target(case), ctx.arch, ctx.runner):
        return PhaseOutcome(1, error="missing target or architecture mismatch")
    result = ctx.runner.run(
        ["docker", "push", ctx.target(case)],
        log_path=None if ctx.dry_run else ctx.log_path(case),
    )
    return PhaseOutcome(0 if result.returncode == 0 else 1, error=result.stderr[-400:] if result.returncode else "")


def generic_handlers() -> dict[str, Callable[[TemplateCase, BuildContext], PhaseOutcome]]:
    return {"pull": pull_handler, "tag": tag_handler, "push": push_handler}
