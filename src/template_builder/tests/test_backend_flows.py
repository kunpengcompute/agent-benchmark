"""Regression tests for provider protocols, retries, and offline planning."""

import http.client
import io
import json
import subprocess
import sys
import urllib.request
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from template_builder import cli
from template_builder.contracts import TemplateCase
from template_builder.providers import cubesandbox as cube
from template_builder.providers import e2b
from template_builder.providers.common import ApiError, api_json
from template_builder.runner import Runner

CASE = TemplateCase("demo", ("sample.json",), "registry/source:v1", "arm64")


@pytest.mark.parametrize("error", [http.client.IncompleteRead(b""), http.client.BadStatusLine("malformed")])
def test_api_wraps_broken_http_responses(monkeypatch, error):
    request = Mock(side_effect=error)
    monkeypatch.setattr(urllib.request, "urlopen", request)
    with pytest.raises(ApiError, match=type(error).__name__):
        api_json("https://api.invalid", None, {"requestID": "r1"})
    request.assert_called_once()


def test_api_closes_http_error_before_retry(monkeypatch):
    stream = io.BytesIO(b"failed")
    error = HTTPError("https://api.invalid", 503, "unavailable", {}, stream)
    monkeypatch.setattr(urllib.request, "urlopen", Mock(side_effect=[error, io.BytesIO(b'{"ok":true}')]))

    def check_closed(delay):
        assert stream.closed

    monkeypatch.setattr("time.sleep", check_closed)
    assert api_json(error.url, None) == {"ok": True}


def test_cube_build_injects_build_args_and_proxy(ctx, monkeypatch):
    proxy = "http://user:password@127.0.0.1:9000"
    ctx.options.update(http_proxy=proxy, apt_mirror="http://mirror.invalid", apt_base_only=True)
    ctx.log_path = lambda case: ctx.logs_dir / "build.log"
    monkeypatch.setattr(cube.runner, "arch_ok", lambda *args: True)
    run = Mock()
    monkeypatch.setattr(ctx.runner, "run", run)
    assert cube.cube_build(CASE, ctx) == 0
    folder = ctx.build_dir / CASE.template
    dockerfile = (folder / "Dockerfile").read_text()
    assert "COPY --from=base /usr/bin/envd /usr/bin/envd" in dockerfile
    assert (folder / ".dockerignore").read_text() == "*\n!Dockerfile\n"
    cmd = run.call_args.args[0]
    assert cmd[:4] == ["docker", "build", "--platform", "linux/arm64"]
    assert cmd[-1] == str(folder) and cmd[cmd.index("--network") + 1] == "host"
    args = [cmd[i + 1] for i, value in enumerate(cmd) if value == "--build-arg"]
    assert {"APT_MIRROR=http://mirror.invalid", "APT_BASE_ONLY=1", "SOURCE_IMAGE=" + CASE.remote} <= set(args)
    assert "HTTP_PROXY" in args and "http_proxy" in args
    assert run.call_args.kwargs["env"]["HTTP_PROXY"] == proxy
    assert "password" not in dockerfile + " ".join(cmd)


@pytest.mark.parametrize("handler", [cube.cube_build, cube.cube_smoke])
def test_cube_rejects_wrong_arch_before_docker_actions(ctx, monkeypatch, handler):
    monkeypatch.setattr(cube.runner, "arch_ok", lambda *args: False)
    monkeypatch.setattr(ctx.runner, "run", lambda *a, **kw: pytest.fail("unexpected docker action"))
    with pytest.raises(ValueError, match="architecture mismatch"):
        handler(CASE, ctx)
    assert not (ctx.build_dir / CASE.template).exists()


@pytest.mark.parametrize("mode", ["ready", "timeout", "start-error"])
def test_cube_smoke_polls_health_and_always_removes_container(ctx, monkeypatch, mode):
    ctx.log_path = lambda case: ctx.logs_dir / "smoke.log"
    ctx.options["smoke_timeout"] = 1
    monkeypatch.setattr(cube.runner, "arch_ok", lambda *args: True)
    monkeypatch.setattr(cube, "time", SimpleNamespace(monotonic=iter([0, 0.5, 1]).__next__, sleep=lambda _: None))
    calls = []
    health = iter(["503", "204" if mode == "ready" else "503"])

    def run(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["timeout"] == 1
        if cmd[1] == "start" and mode == "start-error":
            raise OSError("start failed")
        out = "cid" if cmd[1] == "create" else ""
        if cmd[-1].endswith("/health"):
            out = next(health)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(ctx.runner, "run", run)
    if mode == "ready":
        assert cube.cube_smoke(CASE, ctx) == 0
        assert "envd -version" in calls[-2][-1]
    elif mode == "timeout":
        with pytest.raises(TimeoutError, match="204"):
            cube.cube_smoke(CASE, ctx)
    else:
        with pytest.raises(OSError, match="start failed"):
            cube.cube_smoke(CASE, ctx)
    assert calls[0] == ["docker", "create", "--network", "none", ctx.target(CASE)]
    assert calls[1] == ["docker", "start", "cid"]
    assert sum(cmd[-1].endswith("/health") for cmd in calls) == (0 if mode == "start-error" else 2)
    assert calls[-1] == ["docker", "rm", "-f", "cid"]


@pytest.mark.parametrize(
    "provider,args",
    [
        ("aenv", []),
        ("aenv-go", []),
        ("cubesandbox", ["--cube-url", "http://localhost:8089"]),
        ("e2b", ["--phase", ",".join(e2b.PHASES)]),
    ],
)
def test_offline_plan(provider, args, monkeypatch, tmp_path):
    root = tmp_path / "artifacts"
    images = root / "demo" / "images"
    traces = root / "demo" / "traces"
    images.mkdir(parents=True)
    (traces / "replays").mkdir(parents=True)
    (traces / "replays" / "sample.json").write_text("{}")
    (traces / "image-map.json").write_text('{"sample.json":"demo"}')
    (images / "manifest.csv").write_text("template,image_arm64,image_x86\ndemo,a:v1,x:v1\n")

    def forbidden(*args, **kwargs):
        pytest.fail("external operation during dry run")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    assert (
        cli.main(
            [
                "--scenario",
                "demo",
                "--artifacts-root",
                str(root),
                "--provider",
                provider,
                "--registry",
                "reg:5000/ns",
                "--dry-run",
                *args,
            ]
        )
        == 0
    )
    assert list(images.iterdir()) == [images / "manifest.csv"]


@pytest.mark.parametrize(
    "args",
    [
        ["--provider", "e2b", "--status"],
        ["--list", "--no-build-proxy"],
        ["--scenario", "demo", "--phase", "invalid"],
        ["--list", "--dry-run"],
        ["--name", "foo"],
    ],
)
def test_invalid_usage(args):
    assert cli.main(args) == 2


def test_cube_submit_resume_and_force(monkeypatch, tmp_path):
    options = {**cube.DEFAULTS, "cube_url": "http://localhost:8089", "registry": "test:5000", "poll_interval": 0.001}
    ctx = SimpleNamespace(
        build_dir=tmp_path,
        options=options,
        dry_run=False,
        force=False,
        runner=Runner(),
        target=lambda case: cube.target_ref(case, options),
    )
    posts = []

    def request(url, key, body, timeout):
        if body:
            posts.append(body)
            return {"ret": {"ret_code": 200}, "job": {"job_id": "j1", "status": "RUNNING"}}
        if "job_id=" in url:
            return {"job": {"job_id": "j1", "status": "READY", "template_id": "tpl-x"}}
        assert url.endswith("template_id=tpl-x")
        return {"status": "READY", "template_id": "tpl-x"}

    monkeypatch.setattr(cube, "api_json", request)
    monkeypatch.setattr(cube, "_digest", lambda c, ctx: "test:5000/repo@sha256:abcdef")
    for force in (False, False, True):
        ctx.force = force
        assert cube.cube_template(CASE, ctx).data["template_id"] == "tpl-x"
    assert len(posts) == 2
    assert posts[0]["requestID"] != posts[1]["requestID"]
    assert posts[0]["exposed_ports"] == [49983]
    assert "nodes" not in posts[0] and "distribution_scope" not in posts[0]
    assert posts[0]["container_overrides"]["probe"] == {
        "probe_handler": {"http_get": {"path": "/health", "port": 49983, "host": ""}},
        "probe_timeout_ms": 300,
        "timeout_ms": 30000,
        "period_ms": 500,
        "failure_threshold": 60,
        "success_threshold": 1,
    }
    assert json.loads((tmp_path / "demo" / "job.json").read_text())["status"] == "READY"


def test_e2b_v2_uses_api_key_build_status(monkeypatch):
    calls = []

    def api(route, body=None):
        calls.append((route, body))
        if route == "/v2/templates":
            return {"templateID": "tid", "buildID": "bid"}
        return {"status": "ready"}

    monkeypatch.setattr(e2b, "_api", api)
    spec = e2b.runtime_spec({"env": ["X=one two", "PWD=/tmp"], "workdir": "/repo", "user": "0"})
    result = e2b._build_v2(dict(template="demo", image="img:v1", spec=spec, cpu=2, memory=4096, skip_cache=False))
    assert result == {"template_id": "tid", "build_id": "bid"}
    assert calls[-1][0] == "/templates/tid/builds/bid/status"
    assert [s["type"] for s in calls[1][1]["steps"]] == ["ENV", "RUN", "WORKDIR", "USER"]
    assert spec["user"] == "root"


def test_pipe_streams_binary_and_checks_both_exit_codes(tmp_path):
    src = [sys.executable, "-c", "import sys;sys.stdout.buffer.write(bytes(range(256)))"]
    dest = [sys.executable, "-c", "import sys;assert sys.stdin.buffer.read()==bytes(range(256))"]
    runner = Runner()
    runner.pipe(src, dest, tmp_path / "pipe.log")
    with pytest.raises(subprocess.CalledProcessError):
        runner.pipe(
            [sys.executable, "-c", "raise SystemExit(3)"], [sys.executable, "-c", "pass"], tmp_path / "pipe.log"
        )


def test_e2b_remote_no_registry(monkeypatch, tmp_path):
    monkeypatch.setattr(cli.sm, "load_cases", lambda *a, **kw: [CASE])
    monkeypatch.setenv("AGENT_BENCH_ARTIFACTS_ROOT", str(tmp_path))
    monkeypatch.setattr(e2b, "preflight", lambda *_: [])
    monkeypatch.setattr(e2b, "prepare", lambda *_: [])
    monkeypatch.setitem(
        e2b.HANDLERS, "e2b", lambda case, ctx: 0 if e2b.build_image_ref(case, ctx) == case.remote else 1
    )
    opts = dict(e2b.DEFAULTS, image_source="remote")
    assert not e2b.validate_phases(opts, ("pull", "e2b"))
    for stage in ("tag", "push", "flatten", "prebake"):
        assert e2b.validate_phases(opts, (stage,))
    assert cli.main(["--provider", "e2b", "--scenario", "osworld", "--image-source", "remote", "--phase", "e2b"]) == 0


def test_check_cube_without_scenario(monkeypatch):
    monkeypatch.setattr(cube.shutil, "which", lambda command: command)
    assert (
        cli.main(
            [
                "--provider",
                "cubesandbox",
                "--registry",
                "example.internal",
                "--cube-url",
                "http://cube.internal",
                "--check-config",
            ]
        )
        == 0
    )


def test_e2b_api_prefix(monkeypatch):
    monkeypatch.setenv("E2B_API_URL", "https://example.invalid/gateway/")
    monkeypatch.setenv("E2B_API_KEY", "value")
    monkeypatch.setattr(e2b, "api_json", lambda url, *args, **kw: url)
    assert e2b._api("/sandboxes") == "https://example.invalid/gateway/sandboxes"


def test_missing_arch_and_null_config(monkeypatch):
    import io

    data = iter(
        [
            {"manifests": [{"platform": None}]},
            {"config": {"digest": "digest"}},
            {"config": None, "os": "linux", "architecture": "arm64"},
        ]
    )
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: io.StringIO(json.dumps(next(data))))
    with pytest.raises(ValueError, match="linux/arm64"):
        e2b.fetch_image_config(CASE.remote, "arm64")
    assert e2b.fetch_image_config(CASE.remote, "arm64")["env"] == []


def test_aenv_selected_duplicates_and_skip(monkeypatch):
    from template_builder.providers import aenv

    states = aenv._parse_template_states(
        json.dumps([dict(names=["demo", "other"], buildStatus="ready"), dict(names=["other"], buildStatus="ready")])
    )
    monkeypatch.setattr(aenv, "list_templates", lambda ctx: states)
    ctx = SimpleNamespace(force=False, phases=aenv.DEFAULT_PHASES)
    assert not aenv.prepare([CASE], ctx)
    for handler in aenv.HANDLERS.values():
        assert handler(CASE, ctx).code == 2
    assert aenv.prepare([SimpleNamespace(template="other")], ctx)
    handler = aenv._unless_ready(lambda *_: "called")
    ctx.force = True
    assert handler(CASE, ctx) == "called"
    ctx.force = False
    ctx.phases = ("push",)
    assert handler(CASE, ctx) == "called"


@pytest.mark.parametrize(("code", "body", "attempts"), [(503, None, 3), (429, None, 3), (401, None, 1), (503, {}, 1)])
def test_bounded_read_retry(monkeypatch, code, body, attempts):
    import time
    from urllib.error import HTTPError

    from template_builder.providers.common import ApiError, api_json

    calls = []

    def request(req, **kwargs):
        calls.append(req.get_method())
        raise HTTPError(req.full_url, code, "failed", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", request)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    with pytest.raises(ApiError):
        api_json("https://example.invalid", None, body)
    assert len(calls) == attempts


@pytest.mark.parametrize(
    "response", [None, {}, {"status": "ready", "templateID": "other"}, {"status": "ready", "buildID": "other"}]
)
def test_e2b_rejects_wrong_identity(monkeypatch, response):
    monkeypatch.setattr(e2b, "_api", lambda *_: response)
    with pytest.raises(ValueError, match="E2B"):
        e2b._build_status("id", "build")


def test_e2b_echoed_marker_mismatch(monkeypatch, tmp_path):
    ctx = SimpleNamespace(images_dir=tmp_path, arch="arm64", options=dict(e2b.DEFAULTS, e2b_api_version="v2"))
    marker = e2b._marker(CASE, ctx)
    endpoint = "http://example.internal"
    monkeypatch.setenv("E2B_API_URL", endpoint)
    monkeypatch.setattr(e2b, "_api", lambda *_: pytest.fail("corrupt marker must be rejected before HTTP"))
    e2b.save_json(
        marker,
        dict(
            endpoint=endpoint,
            template_id="wrong",
            build_id="b",
            cpu=2,
            memory=4096,
            identity_checksum=e2b._identity_checksum(CASE.template, "id", "b"),
        ),
    )
    assert e2b._existing([CASE], ctx)[CASE.template]["buildStatus"] == "query-error"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("remote", ["e2b"]),
        ("registry", ["pull", "tag", "push", "e2b"]),
        ("flat", ["pull", "flatten", "e2b"]),
        ("e2bready", ["pull", "flatten", "prebake", "e2b"]),
    ],
)
def test_e2b_phase_plan_consistent(source, expected, tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO")
    flags = ["--scenario", "demo", "--provider", "e2b", "--artifacts-root", str(tmp_path), "--image-source", source]
    if source != "remote":
        flags += ["--registry", "test.internal"]
    seen = []
    monkeypatch.setattr(cli.sm, "load_cases", lambda *a, **kw: [CASE])
    monkeypatch.setattr(e2b, "preflight", lambda cases, ctx: seen.append(list(ctx.phases)) or [])
    monkeypatch.setattr(e2b, "check_config", lambda *_: [])
    monkeypatch.setattr(e2b, "prepare", lambda *_: [])
    monkeypatch.setattr(e2b, "HANDLERS", {k: lambda *_: 0 for k in e2b.PHASES})
    for extra in (["--check-config"], ["--dry-run"], [], ["--list"]):
        assert cli.main(flags + extra) == 0
    assert seen == [expected] * 3
    assert f"phases={expected}" in caplog.text and CASE.replays[0] in caplog.text
    assert "registry.invalid" not in caplog.text


def test_group_only_user_is_not_empty():
    assert e2b.runtime_spec(dict(user=":1000", env=[], workdir="/"))["user"] == "root"


@pytest.mark.parametrize("producer", [True, False])
def test_pipe_failure_tail(tmp_path, monkeypatch, producer):
    import subprocess
    import sys

    from template_builder.runner import Runner

    monkeypatch.setenv("E2B_API_KEY", "secret-value")
    fail = [sys.executable, "-c", "import sys;print('x'*2048+' detail secret-value',file=sys.stderr);sys.exit(7)"]
    ok = [sys.executable, "-c", "pass"]
    log = tmp_path / "pipe.log"
    with pytest.raises(subprocess.CalledProcessError) as error:
        Runner().pipe(fail if producer else ok, ok if producer else fail, log)
    assert error.value.returncode == 7
    assert len(error.value.stderr) <= 1024 and error.value.stderr.endswith("detail [redacted]")
    assert "secret-value" not in log.read_text()
