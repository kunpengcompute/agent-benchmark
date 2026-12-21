"""E2B image preparation and isolated SDK builds."""

import argparse
import hashlib
import importlib.util
import json
import logging
import os
import re
import shlex
import shutil
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
import sys
import time
import urllib.request
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from template_builder import runner
from template_builder.providers.network import APT, docker_network, pull_ref, validate_network, PROXIES
from template_builder.contracts import PhaseOutcome, TerminalCommand
from template_builder.providers.common import ApiError, api_json, positive_int, save_json, valid_url, validate

logger = logging.getLogger(__name__)
PHASES = ("pull", "tag", "push", "flatten", "prebake", "e2b")
DEFAULT_PHASES = ("pull", "flatten", "e2b")
BUILD_PHASE = "e2b"
DEFAULTS = dict(
    registry=None,
    pull_registry=None,
    apt_mirror=None,
    apt_base_only=False,
    build_proxy=True,
    build_network="default",
    cpu=2,
    memory=4096,
    timeout=3600,
    prebake_timeout=3600,
    registry_http=False,
    image_source="flat",
    e2b_api_version="sdk",
    local_config=False,
    preconfigured_image=False,
    skip_cache=False,
    log_dir=None,
    refresh_config=False,
)
SOURCES = ("flat", "e2bready", "remote", "registry")
APPLY_METHOD = "workdir+user+profile.d/v1"
PREBAKE_SCRIPT = (
    APT
    + """bash curl ca-certificates sudo procps systemd systemd-sysv openssh-server chrony linuxptp socat
apt-get clean
rm -f /etc/ssh/ssh_host_*_key*
id user >/dev/null 2>&1 || useradd -m -s /bin/bash user
"""
)


def add_cli_options(parser):
    group = parser.add_argument_group("E2B", argument_default=argparse.SUPPRESS)
    group.add_argument("--image-source", choices=SOURCES)
    group.add_argument("--log-dir")
    group.add_argument("--prebake-timeout", type=positive_int, help="Local package installation timeout in seconds")
    group.add_argument("--e2b-api-version", choices=("sdk", "v2"))
    group.add_argument(
        "--preconfigured-image",
        action=argparse.BooleanOptionalAction,
        help="Use an already provisioned v2 image as-is, without adding environment, profile, user or workdir steps",
    )
    group.add_argument("--local-config", action=argparse.BooleanOptionalAction)
    for name in ("--skip-cache", "--refresh-config"):
        group.add_argument(name, action=argparse.BooleanOptionalAction)


def validate_options(options):
    return validate_phases(options, default_phases(options))


def default_phases(options):
    source = options.get("image_source")
    if source == "remote":
        return [BUILD_PHASE]
    if source == "registry":
        return ["pull", "tag", "push", BUILD_PHASE]
    if source == "e2bready":
        return ["pull", "flatten", "prebake", BUILD_PHASE]
    return list(DEFAULT_PHASES)


def needs_registry(options, phases):
    return (BUILD_PHASE in phases and options.get("image_source") != "remote") or bool(
        set(phases) - {"pull", BUILD_PHASE}
    )


def validate_phases(options, phases):
    nullable = ("log_dir", "apt_mirror")
    if not needs_registry(options, phases):
        nullable += ("registry",)
    errors = validate(options, DEFAULTS, nullable) + validate_network(options)
    if options.get("preconfigured_image") and (
        options.get("e2b_api_version") != "v2" or options.get("image_source") not in ("remote", "registry")
    ):
        errors.append("--preconfigured-image requires --e2b-api-version v2 and --image-source remote or registry")
    if options.get("image_source") not in SOURCES:
        errors.append("invalid image_source")
    if options.get("e2b_api_version", "sdk") not in ("sdk", "v2"):
        errors.append("invalid e2b_api_version")
    return errors


def _endpoint():
    return os.getenv("E2B_API_URL", "").rstrip("/")


def config_problems():
    errors = []
    if not valid_url(os.getenv("E2B_API_URL"), allow_path=True):
        errors.append("set E2B_API_URL to an HTTP(S) endpoint")
    if not os.getenv("E2B_API_KEY"):
        errors.append("set E2B_API_KEY")
    return errors


def preflight(cases, ctx):
    errors = config_problems() if BUILD_PHASE in ctx.phases else []
    if (
        set(ctx.phases) - {"e2b"} or ctx.options.get("local_config") or ctx.options.get("image_source") != "remote"
    ) and not shutil.which("docker"):
        errors.append("docker not found")
    if "e2b" in ctx.phases and ctx.options.get("e2b_api_version") != "v2" and importlib.util.find_spec("e2b") is None:
        errors.append("install e2b==2.46.0")
    return errors


def list_e2b_templates():
    if errors := config_problems():
        raise ValueError(", ".join(errors))
    records = api_json(_endpoint() + "/templates", os.environ["E2B_API_KEY"])
    if isinstance(records, dict):
        records = records.get("templates")
    if not isinstance(records, list):
        raise ValueError("expected E2B template list")
    templates = {}
    for item in records:
        if not isinstance(item, dict):
            raise ValueError("invalid E2B template record")
        for field in ("aliases", "names"):
            names = item.get(field)
            if names is not None and (
                not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names)
            ):
                raise ValueError(f"invalid E2B template {field}")
        for name in item.get("aliases") or item.get("names") or []:
            templates[name.split(":")[0]] = item
    return templates


def check_config(cases, ctx):
    if BUILD_PHASE in ctx.phases and not config_problems():
        try:
            if ctx.options["e2b_api_version"] == "v2":
                _api("/sandboxes")
            else:
                list_e2b_templates()
        except ValueError as exc:
            return [str(exc)]
    return []


def _split_ref(ref):
    repo, tag = ref.rsplit(":", 1)
    host, sep, path = repo.partition("/")
    if not sep or ("." not in host and ":" not in host and host != "localhost"):
        path = repo if sep else "library/" + repo
        host = "registry-1.docker.io"
    return ("registry-1.docker.io" if host == "docker.io" else host), path, tag


def fetch_image_config(remote, arch, registry_http=False):
    host, repo, tag = _split_ref(remote)
    headers = {
        "Accept": ", ".join(
            [
                "application/vnd.docker.distribution.manifest.v2+json",
                "application/vnd.docker.distribution.manifest.list.v2+json",
                "application/vnd.oci.image.index.v1+json",
                "application/vnd.oci.image.manifest.v1+json",
            ]
        )
    }

    scheme = "https"

    def get(path):
        nonlocal scheme
        req = urllib.request.Request(f"{scheme}://{host}/v2/{repo}/{path}", headers={"Accept": headers["Accept"]})
        if "Authorization" in headers:
            req.add_unredirected_header("Authorization", headers["Authorization"])
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code != 401 or "Authorization" in headers or scheme != "https":
                raise
            challenge = exc.headers.get("WWW-Authenticate", "")
            params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
            realm = params.get("realm", "")
            if not realm.startswith("https://"):
                raise
            url = realm + "?" + urlencode({"service": params.get("service", host), "scope": f"repository:{repo}:pull"})
            token = api_json(url, None)
            headers["Authorization"] = "Bearer " + (token.get("token") or token["access_token"])
            return get(path)
        except URLError as exc:
            # Only retry the initial anonymous request to an explicitly named registry.
            if (
                scheme != "https"
                or path != "manifests/" + tag
                or "Authorization" in headers
                or host != remote.partition("/")[0]
                or not isinstance(exc.reason, ssl.SSLError)
                or getattr(exc.reason, "reason", None) != "WRONG_VERSION_NUMBER"
            ):
                raise
            if not registry_http:
                raise ValueError(f"{host} appears to use HTTP; pass --registry-http only if trusted") from exc
            scheme = "http"
            return get(path)

    manifest = get("manifests/" + tag)
    cpu = runner.platform_for(arch).split("/")[1]
    if "manifests" in manifest:
        digest = next(
            (
                x.get("digest")
                for x in manifest["manifests"]
                if (x.get("platform") or {}).get("architecture") == cpu and x["platform"].get("os") == "linux"
            ),
            None,
        )
        if not digest:
            raise ValueError(f"{remote} has no linux/{cpu} manifest")
        manifest = get("manifests/" + digest)
    digest = manifest["config"]["digest"]
    blob = get("blobs/" + digest)
    if blob.get("architecture") != cpu or blob.get("os") != "linux":
        raise ValueError("image architecture mismatch")
    cfg = blob.get("config") or {}
    return dict(
        env=cfg.get("Env") or [], workdir=cfg.get("WorkingDir") or "/", user=cfg.get("User") or "root", digest=digest
    )


def _local_config(remote, arch):
    try:
        raw = subprocess.check_output(["docker", "image", "inspect", remote], timeout=30, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as exc:
        detail = runner.redact((exc.stderr or b"").decode(errors="replace")).strip()[-400:]
        raise ValueError(
            f"docker image inspect failed for {remote}: {detail}; check local image or use --phase pull,e2b"
        ) from exc
    record = json.loads(raw)[0]
    if record["Os"] + "/" + record["Architecture"] != runner.platform_for(arch):
        raise ValueError("wrong platform")
    cfg = record.get("Config") or {}
    return dict(
        env=cfg.get("Env") or [],
        workdir=cfg.get("WorkingDir") or "/",
        user=cfg.get("User") or "root",
        digest=record["Id"],
    )


def safe_image_env(entries):
    """Never persist proxy settings or credentials from source image metadata."""
    for item in entries:
        key, sep, value = item.partition("=")
        if (
            not sep
            or key.lower() in PROXIES
            or re.search("TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL|ACCESS_?KEY", key, re.I)
            or (
                "AUTH" in key.upper()
                and key.upper() not in {"GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE", "AUTH_MODE"}
            )
        ):
            continue
        if re.search(r"://[^/\s]*@", value):
            continue
        yield item


def _load_image_configs(cases, arch, cache, refresh, local=False, *, jobs=1, registry_http=False):
    configs = json.loads(cache.read_text("utf8")) if not local and cache.exists() else {}
    if not isinstance(configs, dict):
        raise ValueError("invalid E2B image config cache")
    dirty = False
    for cfg in configs.values():
        if not isinstance(cfg, dict) or not isinstance(cfg.get("env"), list):
            raise ValueError("invalid cached image metadata")
        clean = list(safe_image_env(cfg["env"]))
        if clean != cfg["env"]:
            cfg["env"] = clean
            dirty = True
    pending = {f"{arch}|{case.remote}": case for case in cases if refresh or f"{arch}|{case.remote}" not in configs}
    if pending:
        dirty = True
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            fetch = _local_config if local else fetch_image_config
            kwargs = {"registry_http": True} if registry_http and not local else {}
            tasks = {key: pool.submit(fetch, case.remote, arch, **kwargs) for key, case in pending.items()}
            for key, task in tasks.items():
                configs.pop(key, None)
                try:
                    cfg = task.result()
                    configs[key] = dict(cfg, env=list(safe_image_env(cfg["env"])))
                except Exception as exc:
                    logger.warning(
                        "%s: image config unavailable (%s)",
                        pending[key].template,
                        runner.redact(f"{type(exc).__name__}: {exc}")[-400:],
                    )
    if dirty and not local:
        save_json(cache, configs)
    return configs


def _configs(cases, ctx):
    insecure = ctx.options.get("registry_http", False)
    filename = "image-configs-http.json" if insecure else "image-configs.json"
    return _load_image_configs(
        cases,
        ctx.arch,
        ctx.images_dir / "cache" / "e2b" / ctx.arch / filename,
        ctx.options["refresh_config"] or ctx.options["local_config"],
        ctx.options["local_config"],
        jobs=ctx.jobs,
        registry_http=insecure,
    )


def _api(route, body=None):
    if problems := config_problems():
        raise ValueError(", ".join(problems))
    return api_json(_endpoint() + route, os.environ["E2B_API_KEY"], body, timeout=120)


def _identity_checksum(name, tid, bid):
    # Some v2 servers simply echo the template ID from the URL. Detect
    # accidentally edited or swapped markers independently of that response.
    return hashlib.sha256(json.dumps([name, tid, bid]).encode()).hexdigest()


def _build_status(tid, bid):
    response = _api(f"/templates/{tid}/builds/{bid}/status")
    if not isinstance(response, dict) or not isinstance(response.get("status"), str) or not response["status"]:
        raise ValueError("invalid E2B build status")
    if response.get("templateID", tid) != tid or response.get("buildID", bid) != bid:
        raise ValueError("E2B template or build ID mismatch")
    return response["status"].lower()


def _existing(cases, ctx):
    if ctx.options["e2b_api_version"] != "v2":
        return list_e2b_templates()
    existing = {}
    for case in cases:
        path = _marker(case, ctx)
        if not path.exists():
            continue
        try:
            marker = json.loads(path.read_text("utf8"))
        except (OSError, ValueError):
            continue
        if not isinstance(marker, dict) or not all(marker.get(k) for k in ("template_id", "build_id", "cpu", "memory")):
            continue
        endpoint = marker.get("endpoint")
        if not isinstance(endpoint, str) or not endpoint or endpoint.rstrip("/") != _endpoint():
            continue
        tid = marker["template_id"]
        bid = marker["build_id"]
        try:
            if "identity_checksum" in marker and marker["identity_checksum"] != _identity_checksum(
                case.template, tid, bid
            ):
                raise ValueError("E2B marker identity mismatch, restore the marker or rebuild with --force")
            status = _build_status(tid, bid)
        except ValueError as error:
            if isinstance(error, ApiError) and error.status in (401, 403):
                raise
            if isinstance(error, ApiError) and error.status in (404, 410):
                logger.warning("%s: saved E2B build expired (%s)", case.template, error.status)
                continue
            detail = runner.redact(error)
            logger.error("%s: %s", case.template, detail)
            existing[case.template] = dict(buildStatus="query-error", query_error=detail)
            continue
        existing[case.template] = dict(
            templateID=tid, buildID=bid, buildStatus=status, cpuCount=marker["cpu"], memoryMB=marker["memory"]
        )
    return existing


def prepare(cases, ctx):
    if "e2b" in ctx.phases:
        ctx.provider_state = {
            "existing": {} if ctx.force else _existing(cases, ctx),
            "configs": {} if ctx.options.get("local_config") else _configs(cases, ctx),
        }
    return []


def runtime_spec(cfg):
    envs = {}
    for entry in safe_image_env(cfg["env"]):
        key, sep, value = entry.partition("=")
        if (
            sep
            and re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", key)
            and key not in ("HOSTNAME", "PWD", "HOME", "USER", "SHLVL", "_")
        ):
            envs[key] = value
    user = (cfg.get("user") or "").partition(":")[0]
    return dict(
        envs=envs,
        workdir=cfg["workdir"],
        user="root" if user in ("", "0") else user,
    )


def profile_env_cmd(envs):
    script = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in envs.items())
    return "mkdir -p /etc/profile.d && printf %s " + shlex.quote(script) + " > /etc/profile.d/template-env.sh"


def _method(options):
    return "preconfigured/v1" if options.get("preconfigured_image") else APPLY_METHOD


def _e2b_state(case, info, spec, marker_path, image_ref, options, digest=None, manifest_digest=None):
    if not info:
        return "missing"
    status = info.get("buildStatus", "unknown")
    if status != "ready":
        return status
    if info.get("cpuCount") != options["cpu"] or info.get("memoryMB") != options["memory"]:
        return "spec-mismatch"
    try:
        marker = json.loads(marker_path.read_text("utf8"))
    except (OSError, ValueError):
        return "stale-config"
    expected = dict(method=_method(options), build_id=info.get("buildID"), spec=spec, image=image_ref)
    if (
        not info.get("buildID")
        or not isinstance(marker, dict)
        or any(marker.get(k) != v for k, v in expected.items())
        or (manifest_digest and marker.get("manifest_digest") != manifest_digest)
        or (digest and marker.get("image_digest") != digest)
    ):
        return "stale-config"
    return "ready"


def build_image_ref(case, ctx):
    if ctx.options["image_source"] == "remote":
        return case.remote
    target = pull_ref(ctx.target(case), ctx.options)
    return {"flat": target + "-flat", "e2bready": target + "-e2bready", "registry": target}[ctx.options["image_source"]]


def _convert(case, ctx, bake):
    target = ctx.target(case)
    source = target + "-flat" if bake else case.remote
    dest = target + ("-e2bready" if bake else "-flat")
    plat = runner.platform_for(ctx.arch)
    if not ctx.dry_run:
        if not ctx.force and runner.registry_digest(dest, ctx):
            return 2
        if bake and not runner.arch_ok(source, ctx.arch) and runner.registry_digest(source, ctx):
            ctx.runner.run(["docker", "pull", "--platform", plat, source], check=True, log_path=ctx.log_path(case))
        if not runner.arch_ok(source, ctx.arch):
            raise ValueError("missing or wrong architecture: " + source)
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
                ["docker", "inspect", "-f", "{{.State.ExitCode}}", cid], check=True, capture=True
            ).stdout.strip()
            if not ctx.dry_run and code != "0":
                raise ValueError("prebake failed: " + code)
        ctx.runner.pipe(["docker", "export", cid], ["docker", "import", "--platform", plat, "-", dest], log)
    finally:
        ctx.runner.run(["docker", "rm", "-f", cid], capture=True)
    ctx.runner.run(["docker", "push", dest], check=True, log_path=log)
    return 0


def _marker(case, ctx):
    return ctx.images_dir / "state" / "e2b" / ctx.arch / (case.template + ".json")


def _build_v2(data):
    """Older self-hosted E2B servers use API-key build status and lack /v3/templates."""
    spec = data["spec"]
    job = _api("/v2/templates", dict(alias=data["template"], cpuCount=data["cpu"], memoryMB=data["memory"]))
    tid, bid = job["templateID"], job["buildID"]
    route = f"/templates/{tid}/builds/{bid}"
    print(f"template={tid} build={bid}", flush=True)
    steps = [dict(type="ENV", args=[key, value]) for key, value in spec["envs"].items()]
    if spec["envs"]:
        steps.append(dict(type="RUN", args=[profile_env_cmd(spec["envs"]), "root"]))
    steps.extend([dict(type="WORKDIR", args=[spec["workdir"]]), dict(type="USER", args=[spec["user"]])])
    if data.get("preconfigured_image"):
        steps = []
    _api("/v2" + route, dict(fromImage=data["image"], steps=steps, force=data["skip_cache"]))
    while True:
        status = _build_status(tid, bid)
        if status == "ready":
            return dict(template_id=tid, build_id=bid)
        if status in ("error", "failed", "cancelled", "canceled"):
            raise RuntimeError(f"E2B build {status}")
        time.sleep(2)


def _build_one(path):
    data = json.loads(Path(path).read_text("utf8"))
    if data.get("version") == "v2":
        save_json(Path(path), _build_v2(data))
        return 0
    from e2b import Template

    spec = data["spec"]
    definition = Template().from_image(data["image"])
    if spec["envs"]:
        definition = definition.set_envs(spec["envs"]).run_cmd(profile_env_cmd(spec["envs"]), user="root")
    definition = definition.set_workdir(spec["workdir"]).set_user(spec["user"])
    result = Template.build(
        definition,
        alias=data["template"],
        cpu_count=data["cpu"],
        memory_mb=data["memory"],
        skip_cache=data["skip_cache"],
        on_build_logs=print,
    )
    save_json(
        Path(path), {"template_id": getattr(result, "template_id", ""), "build_id": getattr(result, "build_id", "")}
    )
    return 0


def _verified_image(case, ctx):
    """Check the exact registry reference the backend will consume."""
    source = ctx.options["image_source"]
    if source == "remote" and not ctx.options.get("local_config"):
        current = fetch_image_config(case.remote, ctx.arch, ctx.options.get("registry_http", False))["digest"]
        cached = ctx.provider_state["configs"][f"{ctx.arch}|{case.remote}"]["digest"]
        if cached != current:
            raise ValueError("source tag changed; rerun with --refresh-config --force")
        return current
    phase = {"remote": "pull", "registry": "push", "flat": "flatten", "e2bready": "prebake"}[source]
    ref = build_image_ref(case, ctx)
    if source == "remote":
        digest = runner.registry_digest(ref, ctx)
    else:
        publisher = ctx.target(case) + {"flat": "-flat", "e2bready": "-e2bready", "registry": ""}[source]
        digest = runner.published_digest(publisher, ref, ctx)
    if not digest:
        raise ValueError(f"missing {ref}; publish the source or run the {phase} phase first{runner.registry_hint(ctx)}")
    return digest


def build(case, ctx):
    image = build_image_ref(case, ctx)
    if ctx.dry_run:
        required = {"registry": "push", "flat": "flatten", "e2bready": "prebake"}.get(ctx.options["image_source"])
        if required and required not in ctx.phases:
            logger.warning("requires existing %s (%s); run %s first if absent", image, ctx.arch, required)
        logger.info("would build %s from %s; image config resolution skipped (dry-run)", case.template, image)
        return 0
    info = ctx.provider_state["existing"].get(case.template)
    if info and info.get("query_error"):
        return PhaseOutcome(1, info["query_error"])
    # The pull phase can replace a mutable tag. Read local metadata only
    # after that phase and never share its snapshot with remote lookups.
    if ctx.options.get("local_config"):
        cfg = _local_config(case.remote, ctx.arch)
    else:
        cfg = ctx.provider_state["configs"].get(f"{ctx.arch}|{case.remote}")
    if not cfg:
        return PhaseOutcome(1, "no image config")
    spec = runtime_spec(cfg)
    marker = _marker(case, ctx)
    manifest_digest = _verified_image(case, ctx)
    if (
        not ctx.force
        and _e2b_state(case, info, spec, marker, image, ctx.options, cfg["digest"], manifest_digest) == "ready"
    ):
        return 2
    payload = ctx.logs_dir / (case.template + ".payload.json")
    save_json(
        payload,
        dict(
            version=ctx.options["e2b_api_version"],
            preconfigured_image=ctx.options.get("preconfigured_image", False),
            template=case.template,
            image=(
                image.rsplit(":", 1)[0] + "@" + manifest_digest
                if ctx.options.get("pull_registry") and ctx.options["image_source"] != "remote"
                else image
            ),
            spec=spec,
            cpu=ctx.options["cpu"],
            memory=ctx.options["memory"],
            skip_cache=ctx.force or ctx.options["skip_cache"],
        ),
    )
    try:
        ctx.runner.run(
            [sys.executable, "-m", "template_builder.providers.e2b", "--build-one", str(payload)],
            env={
                "PYTHONPATH": os.pathsep.join(
                    filter(None, [str(Path(__file__).resolve().parents[2]), os.getenv("PYTHONPATH")])
                )
            },
            log_path=ctx.log_path(case),
            check=True,
            timeout=ctx.options["timeout"],
        )
        result = json.loads(payload.read_text("utf8"))
        build_id = result.get("build_id", "")
    finally:
        payload.unlink(missing_ok=True)
    if not build_id:
        try:
            build_id = list_e2b_templates().get(case.template, {}).get("buildID", "")
        except ValueError:
            logger.warning("build ID unavailable for %s", case.template)
    save_json(
        marker,
        dict(
            template_id=result.get("template_id", ""),
            identity_checksum=_identity_checksum(case.template, result.get("template_id", ""), build_id),
            endpoint=_endpoint(),
            cpu=ctx.options["cpu"],
            memory=ctx.options["memory"],
            method=_method(ctx.options),
            build_id=build_id,
            image=image,
            spec=spec,
            image_digest=cfg["digest"],
            manifest_digest=manifest_digest,
        ),
    )
    return PhaseOutcome(0, data={"build_id": build_id})


def _report(cases, ctx, status):
    existing = _existing(cases, ctx) if status else {}
    configs = _configs(cases, ctx)
    rc = 0
    for case in cases:
        cfg = configs.get(f"{ctx.arch}|{case.remote}")
        if not cfg:
            logger.error("%s: no image config", case.template)
            rc = 1
            continue
        spec = runtime_spec(cfg)
        if status:
            info = existing.get(case.template, {})
            state = _e2b_state(
                case, info, spec, _marker(case, ctx), build_image_ref(case, ctx), ctx.options, cfg["digest"]
            )
            logger.info("%s %s %s", state, case.template, info.get("templateID", ""))
            if state != "ready":
                rc = 1
        else:
            logger.info(
                "%s workdir=%s user=%s env=%s", case.template, spec["workdir"], spec["user"], sorted(spec["envs"])
            )
    return rc


COMMANDS = (
    TerminalCommand(
        "status",
        "Check template readiness",
        lambda cases, ctx: _report(cases, ctx, True),
        validation_phases=(BUILD_PHASE,),
    ),
    TerminalCommand("inspect", "Inspect image configuration", lambda cases, ctx: _report(cases, ctx, False)),
)
HANDLERS = {
    "flatten": lambda case, ctx: _convert(case, ctx, False),
    "prebake": lambda case, ctx: _convert(case, ctx, True),
    "e2b": build,
}

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--build-one":
        sys.exit(_build_one(sys.argv[2]))
    sys.exit("usage: python -m template_builder.providers.e2b --build-one <payload.json>")
