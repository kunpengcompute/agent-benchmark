"""E2B image conversion and provenance. A tag alone cannot prove a cache hit."""

from __future__ import annotations

import hashlib
import json

from template_builder import runner
from template_builder.contracts import BuildContext, TemplateCase
from template_builder.providers.common import save_json
from template_builder.providers.network import APT, docker_network, pull_ref

PREBAKE_SCRIPT = (
    APT
    + """bash curl ca-certificates sudo procps systemd systemd-sysv openssh-server chrony linuxptp socat
apt-get clean
rm -f /etc/ssh/ssh_host_*_key*
id user >/dev/null 2>&1 || useradd -m -s /bin/bash user
"""
)


SUFFIX = {"registry": "", "flat": "-flat", "e2bready": "-e2bready"}


def validate_targets(cases: list[TemplateCase], ctx: BuildContext) -> None:
    if not ctx.options.get("registry") or not set(ctx.phases).intersection(
        {"tag", "push", "flatten", "prebake", "e2b"}
    ):
        return
    # Stages can run independently. Reserve every published name across invocations.
    owners = {c.remote: c.template for c in cases}
    for case in cases:
        for suffix in SUFFIX.values():
            dest = ctx.target(case) + suffix
            owner = owners.setdefault(dest, case.template)
            if owner != case.template:
                raise ValueError(f"image target conflict: {dest} belongs to both {owner} and {case.template}")


def build_image_ref(case: TemplateCase, ctx: BuildContext) -> str:
    if ctx.options["image_source"] == "remote":
        return case.remote
    target = pull_ref(ctx.target(case), ctx.options)
    return target + SUFFIX[ctx.options["image_source"]]


def _path(case, ctx, kind):
    return ctx.images_dir / "state" / "e2b" / ctx.arch / "images" / kind / (case.template + ".json")


def _recipe(ctx, kind):
    if kind == "flat":
        return {"method": "docker-export-import/v1"}
    return {
        "method": "prebake/v1",
        "script_sha256": hashlib.sha256(PREBAKE_SCRIPT.encode()).hexdigest(),
        "apt_mirror": ctx.options.get("apt_mirror"),
        "apt_base_only": ctx.options.get("apt_base_only", False),
    }


def _record(case, ctx, kind, origin, output, parent):
    return dict(
        source=case.remote,
        arch=ctx.arch,
        source_config=origin,
        recipe=_recipe(ctx, kind),
        target=ctx.target(case) + SUFFIX[kind],
        manifest_digest=output,
        parent_digest=parent,
    )


def require_provenance(
    case: TemplateCase,
    ctx: BuildContext,
    kind: str,
    digest: str,
    *,
    origin: str | None = None,
    parent: str | None = None,
) -> str:
    path = _path(case, ctx, kind)
    phases = "pull,flatten" if kind == "flat" else "pull,flatten,prebake"
    problem = (
        f"missing or stale {kind} provenance for {case.template} at {path}; "
        f"verify the source and rebuild with --phase {phases} --refresh-config --force"
    )
    try:
        record = json.loads(path.read_text("utf8"))
    except (OSError, ValueError) as exc:
        raise ValueError(problem) from exc
    if not isinstance(record, dict):
        raise ValueError(problem)
    if origin is None:
        origin = record.get("source_config")
    if kind == "e2bready" and parent is None:
        parent = record.get("parent_digest")
    if not origin or (kind == "e2bready" and not parent) or record != _record(case, ctx, kind, origin, digest, parent):
        raise ValueError(problem)
    return origin


def _source_id(case, ctx):
    result = ctx.runner.run(
        ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}} {{.Id}}", case.remote],
        capture=True,
        check=True,
        timeout=30,
    )
    platform, _, image_id = result.stdout.strip().partition(" ")
    if platform != runner.platform_for(case.arch) or not image_id:
        raise ValueError("missing or wrong architecture: " + case.remote)
    return image_id


def _published(dest, ctx):
    digest = runner.registry_digest(dest, ctx)
    if not digest:
        raise ValueError(f"cannot verify pushed image {dest}")
    result = ctx.runner.run(
        ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", dest], capture=True, check=True, timeout=30
    )
    repo = dest.rsplit(":", 1)[0]
    if not runner.matches_local(json.loads(result.stdout) or [], repo, repo, digest, ctx):
        raise ValueError(f"published digest differs from local {dest}; verify the push")
    return digest


def convert(case: TemplateCase, ctx: BuildContext, bake: bool) -> int:
    target = ctx.target(case)
    kind = "e2bready" if bake else "flat"
    dest = target + SUFFIX[kind]
    plat = runner.platform_for(ctx.arch)
    source = target + SUFFIX["flat"] if bake else case.remote
    parent = None
    if not ctx.dry_run:
        existing = None if ctx.force else runner.registry_digest(dest, ctx)
        if bake:
            parent = runner.registry_digest(source, ctx)
            if not parent:
                raise ValueError(f"missing {source}; run flatten first")
            origin = require_provenance(case, ctx, "flat", parent)
            # A same-architecture local tag may point at an earlier flatten.
            source = source.rsplit(":", 1)[0] + "@" + parent
        else:
            origin = _source_id(case, ctx)
            source = origin
        if existing:
            require_provenance(case, ctx, kind, existing, origin=origin, parent=parent)
            return 2
        if bake and not runner.arch_ok(source, ctx.arch, ctx.runner):
            ctx.runner.run(["docker", "pull", "--platform", plat, source], check=True, log_path=ctx.log_path(case))
    log = ctx.log_path(case)
    command = ["docker", "create", "--platform", plat]
    env = {}
    if bake:
        net, env = docker_network(ctx.options, ctx.dry_run)
        command.extend(net)
        env["APT_BASE_ONLY"] = str(int(ctx.options.get("apt_base_only", False)))
        env["APT_MIRROR"] = ctx.options.get("apt_mirror") or ""
        env["DEBIAN_FRONTEND"] = "noninteractive"
        for name in env:
            command.extend(["-e", name])
        command.extend(["--entrypoint", "", "--user", "root", source, "/bin/sh", "-ec", PREBAKE_SCRIPT])
    else:
        command.extend([source, "true"])
    cid = ctx.runner.run(command, env=env, capture=True, check=True).stdout.strip() or "<cid>"
    try:
        if bake:
            ctx.runner.run(
                ["docker", "start", "-a", cid], check=True, log_path=log, timeout=ctx.options["prebake_timeout"]
            )
            code = ctx.runner.run(
                ["docker", "inspect", "-f", "{{.State.ExitCode}}", cid], check=True, capture=True, timeout=30
            ).stdout.strip()
            if not ctx.dry_run and code != "0":
                raise ValueError("prebake failed: " + code)
        ctx.runner.pipe(["docker", "export", cid], ["docker", "import", "--platform", plat, "-", dest], log)
    finally:
        ctx.runner.run(["docker", "rm", "-f", cid], capture=True, timeout=30)
    ctx.runner.run(["docker", "push", dest], check=True, log_path=log)
    if not ctx.dry_run:
        digest = _published(dest, ctx)
        save_json(_path(case, ctx, kind), _record(case, ctx, kind, origin, digest, parent))
    return 0
