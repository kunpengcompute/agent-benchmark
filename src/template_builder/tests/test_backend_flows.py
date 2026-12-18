"""Regression tests for provider protocols, retries, and offline planning."""

import json
import subprocess
import sys
import urllib.request
from types import SimpleNamespace

import pytest

from template_builder import cli
from template_builder.contracts import TemplateCase
from template_builder.providers import cubesandbox as cube
from template_builder.providers import e2b
from template_builder.runner import Runner

CASE = TemplateCase("demo", ("sample.json",), "registry/source:v1", "arm64")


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
    assert posts[0]["container_overrides"]["probe"]["probe_handler"]["http_get"]["path"] == "/health"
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
