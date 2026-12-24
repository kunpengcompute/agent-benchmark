"""Build an envd image and resume CubeMaster template registration."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from template_builder import runner
from template_builder.contracts import BuildContext, PhaseOutcome, TemplateCase
from template_builder.providers.common import ApiError, api_json, positive_int, save_json, valid_url, validate
from template_builder.providers.network import APT, PROXY_OPTIONS, docker_network, validate_network

logger = logging.getLogger(__name__)
PHASES = DEFAULT_PHASES = ("pull", "build", "smoke", "push", "cube")
BUILD_PHASE = "cube"
DEFAULTS = dict(
    registry=None,
    cpu=2,
    memory=4096,
    timeout=1800,
    cube_url=None,
    cube_registry=None,
    envd_image="ghcr.io/tencentcloud/cubesandbox-base:2026.16",
    build_network="default",
    build_proxy=True,
    **dict.fromkeys(PROXY_OPTIONS),
    apt_mirror=None,
    apt_base_only=False,
    pull_registry=None,
    writable_layer_size="10G",
    image_suffix="cube-envd",
    cube_node=[],
    registry_http=False,
    http_timeout=30.0,
    poll_interval=2.0,
    smoke_timeout=30.0,
    build_dir=None,
)
ENV_DEFAULTS = {"cube_url": "CUBE_MASTER_URL"}
DOCKERFILE = (
    """ARG SOURCE_IMAGE
ARG ENVD_IMAGE
FROM ${ENVD_IMAGE} AS base
FROM ${SOURCE_IMAGE}
USER root
COPY --from=base /usr/bin/envd /usr/bin/envd
ARG APT_MIRROR
ARG APT_BASE_ONLY
RUN """
    + json.dumps(
        [
            "/bin/sh",
            "-ec",
            "test -x /bin/bash && command -v curl >/dev/null && "
            "test -s /etc/ssl/certs/ca-certificates.crt && "
            "(id user >/dev/null 2>&1 || command -v useradd >/dev/null) && exit 0\n"
            + APT
            + "bash curl ca-certificates passwd",
        ]
    )
    + """
RUN id user || useradd -m -s /bin/bash user
EXPOSE 49983
ENTRYPOINT ["/usr/bin/envd"]
CMD []
"""
)


def add_cli_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("CubeSandbox", argument_default=argparse.SUPPRESS)
    for flag in ("cube-registry", "cube-url", "envd-image", "build-dir", "image-suffix", "writable-layer-size"):
        group.add_argument("--" + flag)
    for flag in ("http-timeout", "poll-interval", "smoke-timeout"):
        group.add_argument("--" + flag, type=float)
    group.add_argument("--template-timeout", type=positive_int, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    group.add_argument("--cube-node", action="append")


def validate_options(options: Mapping[str, Any]) -> list[str]:
    return validate_phases(options, DEFAULT_PHASES)


def needs_registry(options: Mapping[str, Any], phases: Sequence[str]) -> bool:
    return bool(set(phases) - {"pull"})


def validate_phases(options: Mapping[str, Any], phases: Sequence[str]) -> list[str]:
    nullable = ("build_dir", "cube_url", "cube_registry", "apt_mirror", *PROXY_OPTIONS)
    if not needs_registry(options, phases):
        nullable += ("registry",)
    errors = validate(options, DEFAULTS, nullable)
    image = options.get("envd_image")
    if (
        not isinstance(image, str)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*(?:@sha256:[a-f0-9]{64})?", image)
        or "://" in image
    ):
        errors.append("envd_image must be an image reference without credentials")
    if options.get("cube_registry"):
        errors.extend(validate({"registry": options["cube_registry"]}, DEFAULTS))
    if BUILD_PHASE in phases and not valid_url(options.get("cube_url") or os.getenv("CUBE_MASTER_URL")):
        errors.append("cube_url or CUBE_MASTER_URL must be a bare HTTP(S) URL")
    errors.extend(validate_network(options))
    if options.get("cube_registry") and options.get("pull_registry"):
        errors.append("choose one of --cube-registry and --pull-registry")
    if not re.fullmatch("[a-zA-Z0-9_.-]+", str(options.get("image_suffix", ""))):
        errors.append("invalid image_suffix")
    return errors


def preflight(cases: list[TemplateCase], ctx: BuildContext) -> list[str]:
    problems = [] if shutil.which("docker") else ["docker not found"]
    if BUILD_PHASE in ctx.phases and not ctx.dry_run and ctx.scenario:
        try:
            _read_mapping(ctx, cases)
        except (OSError, ValueError) as exc:
            problems.append(str(exc))
    return problems


def target_ref(case: TemplateCase, options: Mapping[str, Any]) -> str:
    return runner.default_target_ref(case, options) + "-" + options["image_suffix"]


def cube_build(case: TemplateCase, ctx: BuildContext) -> int:
    opts = ctx.options
    folder = ctx.build_dir / case.template
    if not ctx.dry_run:
        if not runner.arch_ok(case.remote, ctx.arch, ctx.runner):
            raise ValueError("source architecture mismatch")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "Dockerfile").write_text(DOCKERFILE, encoding="utf8")
        (folder / ".dockerignore").write_text("*\n!Dockerfile\n", encoding="utf8")
    cmd = [
        "docker",
        "build",
        "--platform",
        runner.platform_for(ctx.arch),
        "--build-arg",
        "APT_BASE_ONLY=" + str(int(opts.get("apt_base_only", False))),
        "--build-arg",
        "APT_MIRROR=" + (opts.get("apt_mirror") or ""),
        "--build-arg",
        "SOURCE_IMAGE=" + case.remote,
        "--build-arg",
        "ENVD_IMAGE=" + opts["envd_image"],
        "-t",
        ctx.target(case),
    ]
    net, env = docker_network(opts, ctx.dry_run)
    cmd.extend(net)
    for key in env:
        cmd.extend(["--build-arg", key])
    ctx.runner.run([*cmd, str(folder)], env=env, log_path=ctx.log_path(case), check=True)
    return 0


def cube_smoke(case: TemplateCase, ctx: BuildContext) -> int:
    target = ctx.target(case)

    def docker(*args, check=True):
        return ctx.runner.run(
            ["docker", *args],
            capture=True,
            check=check,
            timeout=ctx.options["smoke_timeout"],
            log_path=ctx.log_path(case),
        )

    if not ctx.dry_run and not runner.arch_ok(target, ctx.arch, ctx.runner):
        raise ValueError("target architecture mismatch")
    cid = docker("create", "--network", "none", target).stdout.strip() or "<cid>"
    try:
        docker("start", cid)
        deadline = time.monotonic() + ctx.options["smoke_timeout"]
        while True:
            result = docker(
                "exec",
                cid,
                "curl",
                "--noproxy",
                "*",
                "--max-time",
                "2",
                "-sS",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                "http://127.0.0.1:49983/health",
                check=False,
            )
            if ctx.dry_run or (not result.returncode and result.stdout.strip() == "204"):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("envd /health did not return 204")
            time.sleep(0.5)
        docker("exec", cid, "/bin/bash", "-lc", "set -e; id user >/dev/null; /usr/bin/envd -version")
    finally:
        docker("rm", "-f", cid, check=False)
    return 0


def _cube_payload(case, options, source_image_ref):
    payload = {
        "instance_type": "cubebox",
        "network_type": "tap",
        "exposed_ports": [49983],
        "source_image_ref": source_image_ref,
        "writable_layer_size": options["writable_layer_size"],
        "container_overrides": {
            "resources": {"cpu": str(options["cpu"] * 1000) + "m", "mem": str(options["memory"]) + "Mi"},
            "probe": {
                "probe_handler": {"http_get": {"path": "/health", "port": 49983, "host": ""}},
                "probe_timeout_ms": 300,
                "timeout_ms": 30000,
                "period_ms": 500,
                "failure_threshold": 60,
                "success_threshold": 1,
            },
        },
    }
    if options["cube_node"]:
        payload["distribution_scope"] = options["cube_node"]
    return payload


def _digest(case, ctx):
    target = ctx.target(case)
    inspected = ctx.runner.run(
        ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", target], capture=True, timeout=30
    )
    if inspected.returncode == 124:
        raise TimeoutError(f"docker image inspect timed out for {target}")
    repository = target.rsplit(":", 1)[0]
    insecure = ctx.options["registry_http"]
    prefix = ctx.options.get("cube_registry") or ctx.options.get("pull_registry")
    remote = prefix.rstrip("/") + "/" + target.rsplit("/", 1)[-1] if prefix else target
    sha = runner.published_digest(target, remote, ctx)
    if not sha:
        raise ValueError(f"no published image for {target}; run the push phase first{runner.registry_hint(ctx)}")
    if inspected.returncode == 0:
        refs = json.loads(inspected.stdout) or []
        if not runner.matches_local(refs, repository, remote.rsplit(":", 1)[0], sha, ctx):
            raise ValueError(f"published digest differs from local {target}; verify tag or push again")
    elif tuple(ctx.phases) != (BUILD_PHASE,) and not (ctx.build_dir / case.template / "job.json").is_file():
        raise ValueError(f"missing local {target}; build and push the image first")
    digest = remote.rsplit(":", 1)[0] + "@" + sha
    return ("http://" if insecure else "") + digest


def _url(ctx):
    return (ctx.options.get("cube_url") or os.environ["CUBE_MASTER_URL"]).rstrip("/")


def _load_job(path):
    message = f"invalid CubeSandbox job in {path}; restore it or check the server before resubmitting with --force"
    try:
        job = json.loads(path.read_text("utf8"))
    except (OSError, ValueError) as exc:
        raise ValueError(message) from exc
    if (
        not isinstance(job, dict)
        or not isinstance(job.get("request"), dict)
        or not all(isinstance(job.get(k), str) and job[k].strip() for k in ("cube_url", "job_id"))
        or any(k in job and not isinstance(job[k], str) for k in ("status", "template_id"))
    ):
        raise ValueError(message)
    return job


def _verify_submission(request_path, state):
    """A saved POST without its matching acknowledgement may already have created a job."""
    if not request_path.exists():
        return
    try:
        pending = json.loads(request_path.read_text("utf8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"unreadable {request_path}; check CubeMaster before using --force") from exc
    request_id = pending.get("requestID") if isinstance(pending, dict) else None
    if not request_id or state is None or state["request"].get("requestID") != request_id:
        raise ValueError(
            f"unconfirmed CubeMaster submission in {request_path} (requestID={request_id}); "
            "check the server, restore the matching job.json or explicitly resubmit with --force"
        )


def cube_template(case: TemplateCase, ctx: BuildContext) -> int | PhaseOutcome:
    url = _url(ctx)
    endpoint = "/cube/template/from-image"
    folder = ctx.build_dir / case.template
    path = folder / "job.json"
    if ctx.dry_run:
        logger.info("POST %s%s <- %s", url, endpoint, folder / "request.json")
        return 0

    def request(route, body=None):
        data = api_json(url + route, os.getenv("CUBE_API_KEY"), body, ctx.options["http_timeout"])
        if not isinstance(data, dict) or not isinstance(data.get("ret", {}), dict):
            raise ValueError("invalid CubeMaster response envelope")
        code = data.get("ret", {}).get("ret_code", 200)
        if code not in (0, 200):
            raise ValueError(f"CubeMaster returned code {code}")
        result = data.get("job", data.get("data", data))
        if not isinstance(result, dict) or any(
            not isinstance(result.get(key, ""), str) for key in ("job_id", "template_id", "status")
        ):
            raise ValueError("invalid CubeMaster response payload")
        return result

    if ctx.runner.cancelled.is_set():
        raise InterruptedError("build cancelled")
    request_path = folder / "request.json"
    resumed = path.exists() and not ctx.force
    state = _load_job(path) if resumed else None
    if not ctx.force:
        _verify_submission(request_path, state)
    if resumed:
        if state.get("target", ctx.target(case)) != ctx.target(case):
            raise ValueError("image target changed; submit with --force")
        if state["cube_url"] != url:
            raise ValueError("CubeMaster changed; check --cube-url or use --force")
        saved = dict(state.get("request", {}))
        saved.pop("requestID", None)
        if not saved.get("source_image_ref"):
            raise ValueError("missing saved image identity; submit with --force")
        expected = _cube_payload(case, ctx.options, _digest(case, ctx))
        if saved != expected:
            raise ValueError("image digest or template settings changed; submit with --force")
        try:
            result = request(endpoint + "?" + urlencode({"job_id": state["job_id"]}))
        except ApiError as exc:
            if exc.status not in (404, 410) or str(state.get("status")).upper() != "READY":
                raise
            # Expired job history is recoverable only after verifying the live template.
            result = state
    else:
        payload = _cube_payload(case, ctx.options, _digest(case, ctx))
        payload["requestID"] = str(uuid.uuid4())
        if ctx.runner.cancelled.is_set():
            raise InterruptedError("build cancelled")
        save_json(request_path, payload)
        try:
            result = request(endpoint, payload)
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"{exc}; check CubeMaster for requestID={payload['requestID']} before resubmitting"
            ) from exc
        if not result.get("job_id"):
            raise ValueError("invalid CubeMaster job ID")
        state = {"target": ctx.target(case), "cube_url": url, "request": payload, "job_id": result["job_id"]}
        save_json(path, state)
        if not result.get("status"):
            result = request(endpoint + "?" + urlencode({"job_id": state["job_id"]}))
    deadline = time.monotonic() + ctx.options["timeout"]
    while True:
        if not result.get("status") or result.get("job_id", state["job_id"]) != state["job_id"]:
            raise ValueError("invalid CubeMaster job response")
        if state.get("template_id") and result.get("template_id", state["template_id"]) != state["template_id"]:
            raise ValueError("CubeMaster template ID changed")
        for field in ("template_id", "phase", "status", "template_status"):
            if result.get(field):
                state[field] = result[field]
        if not state.get("job_id") or not state.get("status"):
            raise ValueError("invalid CubeMaster job response")
        save_json(path, state)
        status = state.get("status", "").upper()
        if status in ("FAILED", "CANCELLED", "CANCELED"):
            raise ValueError(f"job {status}; use --force to resubmit")
        if status == "READY":
            tid = state.get("template_id", "")
            if not re.fullmatch("tpl-[A-Za-z0-9_-]+", tid):
                raise ValueError("invalid template_id")
            template = request("/cube/template?" + urlencode({"template_id": tid}))
            if (
                template.get("template_id") != tid
                or template.get("status", "").upper() != "READY"
                or template.get("job_id", state["job_id"]) != state["job_id"]
            ):
                raise ValueError("template is not READY")
            return PhaseOutcome(2 if resumed else 0, data={"template_id": tid})
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"job retained in {path}")
        if ctx.runner.cancelled.wait(min(remaining, ctx.options["poll_interval"])):
            raise InterruptedError("job retained")
        result = request(endpoint + "?" + urlencode({"job_id": state["job_id"]}))


def _identity(ctx):
    return {"provider": "cubesandbox", "scenario": ctx.scenario, "arch": ctx.arch, "cube_url": _url(ctx)}


def _read_mapping(ctx, cases, source=None):
    path = ctx.mapping_out
    if path is None:
        raise ValueError("missing mapping output path")
    if not path.exists():
        return {}
    mapping = json.loads(path.read_text("utf8"))
    if mapping == {}:
        return {}
    meta = path.with_suffix(".meta.json")
    if not meta.is_file():
        raise ValueError("mapping lacks metadata; choose a new --mapping-out")
    old = json.loads(meta.read_text("utf8"))
    if not isinstance(old, dict) or any(old.get(k) != v for k, v in _identity(ctx).items()):
        raise ValueError("mapping belongs to another backend or scenario; choose --mapping-out")
    if not isinstance(mapping, dict) or not all(
        isinstance(v, str) and re.fullmatch("tpl-[A-Za-z0-9_-]+", v) for v in mapping.values()
    ):
        raise ValueError("invalid CubeSandbox mapping")
    if source is None:
        source = json.loads((ctx.traces_dir / "image-map.json").read_text("utf8"))
    bindings = old.get("bindings")
    if bindings is None:
        # Legacy metadata cannot prove which logical template owned an ID.
        covered = {k for case in cases for k in case.replays if source.get(k) == case.template}
        if (mapping.keys() & source.keys()) - covered:
            raise ValueError(
                "legacy mapping lacks template ownership; refresh all templates or use a new --mapping-out"
            )
        return None
    if not isinstance(bindings, dict):
        raise ValueError("invalid mapping bindings")
    return {k: v for k, v in mapping.items() if k in source and bindings.get(k) == {"template": source[k], "id": v}}


def _publish_mapping(path, mapping, identity):
    """Stage both files and roll back the map if metadata publication fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "mapping.json"
        meta = Path(tmp) / "metadata.json"
        backup = Path(tmp) / "previous.json"
        save_json(staged, mapping)
        save_json(meta, identity)
        if path.exists():
            shutil.copyfile(path, backup)
        staged.replace(path)
        try:
            meta.replace(path.with_suffix(".meta.json"))
        except BaseException:
            if backup.exists():
                backup.replace(path)
            else:
                path.unlink()
            raise


def post_run(cases: list[TemplateCase], ctx: BuildContext) -> int:
    if BUILD_PHASE not in ctx.phases or ctx.dry_run:
        return 0
    source = json.loads((ctx.traces_dir / "image-map.json").read_text("utf8"))
    mapping = _read_mapping(ctx, cases, source)
    path = ctx.mapping_out
    upgrading = mapping is None
    if upgrading:
        mapping = {}
    identity = dict(_identity(ctx), generated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    for case in cases:
        out = ctx.outcome(case.template, BUILD_PHASE)
        tid = out.data.get("template_id") if out and out.code in (0, 2) else None
        if isinstance(tid, str) and re.fullmatch("tpl-[A-Za-z0-9_-]+", tid):
            mapping.update({k: tid for k in case.replays if source.get(k) == case.template})
        elif upgrading:
            logger.warning(
                "Legacy mapping preserved: %s has no valid template ID; retry the full upgrade", case.template
            )
            return 1
    if not mapping:
        logger.warning("No templates mapped; no mapping written")
        return 1
    identity["bindings"] = {key: {"template": source[key], "id": value} for key, value in mapping.items()}
    _publish_mapping(path, mapping, identity)
    logger.info(
        "%d/%d replays mapped\nreplay:\n  template_manifest: %s",
        len(mapping),
        len(source),
        json.dumps(path.resolve().as_posix()),
    )
    if missing := sorted(source.keys() - mapping.keys()):
        logger.warning("unmapped replays: %s", missing)
    return 0


HANDLERS = {"build": cube_build, "smoke": cube_smoke, "cube": cube_template}
COMMANDS = ()
