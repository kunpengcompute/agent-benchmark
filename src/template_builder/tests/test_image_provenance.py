"""Offline end-to-end exercises for E2B conversion and reuse."""

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from template_builder import runner
from template_builder.contracts import BuildContext, TemplateCase
from template_builder.providers import e2b, e2b_config, e2b_images

CASE = TemplateCase("demo", ("a.json",), "one.local/repo:v1", "arm64")
BASE = "registry.internal/ns/repo"
FLAT = BASE + ":v1-flat"
READY = BASE + ":v1-e2bready"
ORIGIN = "sha256:" + "1" * 64
DIGEST = "sha256:" + "2" * 64
BAKED = "sha256:" + "3" * 64


@pytest.fixture
def image_ctx(tmp_path, monkeypatch):
    opts = dict(e2b.DEFAULTS, registry="registry.internal/ns", build_proxy=False, local_config=True)
    ctx = BuildContext(
        "demo",
        tmp_path,
        tmp_path,
        tmp_path,
        tmp_path,
        "arm64",
        "e2b",
        "e2b",
        e2b.DEFAULT_PHASES,
        opts,
        False,
        False,
        1,
        runner.Runner(),
        logs_dir=tmp_path,
        provider_module=e2b,
    )
    ctx.provider_state = {"existing": {}}
    store = {}
    calls = []

    def run(args, **kw):
        calls.append(args)
        out = ""
        if args[1:3] == ["image", "inspect"]:
            if len(args) == 4:
                out = json.dumps([dict(Os="linux", Architecture="arm64", Config={}, Id=ORIGIN)])
            elif "RepoDigests" in args[4]:
                out = json.dumps([BASE + "@" + store[args[-1]]])
            elif ".Id" in args[4]:
                out = "linux/arm64 " + ORIGIN
            else:
                out = "arm64 linux"
        elif args[1] == "create":
            out = "cid"
        elif args[1] == "inspect":
            out = "0"
        elif args[1] == "push":
            store[args[-1]] = BAKED if args[-1] == READY else DIGEST
        elif "--build-one" in args:
            payload = Path(args[-1])
            assert json.loads(payload.read_text())["image"] == BASE + "@" + DIGEST
            payload.write_text(json.dumps(dict(template_id="tpl", build_id="bid")))
        else:
            assert args[1] in ("start", "rm")
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setenv("E2B_API_URL", "https://example.invalid")
    monkeypatch.setattr(ctx.runner, "run", run)
    monkeypatch.setattr(ctx.runner, "pipe", lambda src, dst, log: calls.append(dst))
    monkeypatch.setattr(runner, "registry_digest", lambda ref, ctx: store.get(ref))
    return ctx, store, calls


def test_flatten_uses_local_id_and_records_verified_output(image_ctx):
    ctx, store, calls = image_ctx
    assert e2b_images.convert(CASE, ctx, False) == 0
    assert store[FLAT] == DIGEST
    assert any(cmd[1] == "create" and ORIGIN in cmd for cmd in calls)
    assert e2b_images.convert(CASE, ctx, False) == 2
    assert sum(cmd[1] == "push" for cmd in calls) == 1


@pytest.mark.parametrize("mutation", ["source", "local", "output", "missing", "invalid"])
def test_unproven_output_never_reused(image_ctx, mutation, monkeypatch):
    ctx, store, calls = image_ctx
    e2b_images.convert(CASE, ctx, False)
    path = e2b_images._path(CASE, ctx, "flat")
    case = CASE
    if mutation == "source":
        case = replace(CASE, remote="two.local/repo:v1")
    elif mutation == "local":
        monkeypatch.setattr(e2b_images, "_source_id", lambda *_: "new-config")
    elif mutation == "output":
        store[FLAT] = "new-output"
    elif mutation == "missing":
        path.unlink()
    else:
        path.write_text("{")
    calls.clear()
    with pytest.raises(ValueError, match="provenance.*--force"):
        e2b_images.convert(case, ctx, False)
    assert not any(cmd[1] in ("create", "push") for cmd in calls)
    ctx.force = True
    assert e2b_images.convert(case, ctx, False) == 0


def test_prebake_pins_parent_and_tracks_recipe(image_ctx):
    ctx, store, calls = image_ctx
    e2b_images.convert(CASE, ctx, False)
    assert e2b_images.convert(CASE, ctx, True) == 0
    assert any(cmd[1] == "create" and BASE + "@" + DIGEST in cmd for cmd in calls)
    assert e2b_images.convert(CASE, ctx, True) == 2
    ctx.options["apt_mirror"] = "http://mirror.internal/ubuntu"
    with pytest.raises(ValueError, match="e2bready provenance"):
        e2b_images.convert(CASE, ctx, True)
    ctx.force = True
    store[FLAT] = "replacement"
    with pytest.raises(ValueError, match="flat provenance"):
        e2b_images.convert(CASE, ctx, True)


def test_prebake_passes_explicit_proxy_only_to_disposable_container(image_ctx, monkeypatch):
    ctx, _, calls = image_ctx
    proxy = "http://user:password@127.0.0.1:8100"
    ctx.options.update(build_proxy=True, https_proxy=proxy, no_proxy="mirror.internal")
    environments = []
    original = ctx.runner.run

    def run(cmd, **kw):
        if kw.get("env"):
            environments.append((cmd, kw["env"]))
        return original(cmd, **kw)

    monkeypatch.setattr(ctx.runner, "run", run)
    assert e2b_images.convert(CASE, ctx, False) == 0
    assert e2b_images.convert(CASE, ctx, True) == 0
    [(cmd, env)] = environments
    assert cmd[:2] == ["docker", "create"] and cmd[cmd.index("--network") + 1] == "host"
    assert cmd[cmd.index("HTTPS_PROXY") - 1] == "-e"
    assert env["https_proxy"] == env["HTTPS_PROXY"] == proxy
    assert env["NO_PROXY"] == "mirror.internal"
    assert "password" not in str(calls)
    assert "password" not in e2b_images._path(CASE, ctx, "e2bready").read_text()


def test_default_build_and_status_use_same_checked_manifest(image_ctx, monkeypatch):
    ctx, store, calls = image_ctx
    e2b_images.convert(CASE, ctx, False)
    assert e2b.build(CASE, ctx).code == 0
    info = dict(templateID="tpl", buildID="bid", cpuCount=2, memoryMB=4096, buildStatus="ready")
    ctx.provider_state["existing"]["demo"] = info
    monkeypatch.setattr(e2b, "_existing", lambda *_: ctx.provider_state["existing"])
    assert e2b._report([CASE], ctx, True) == 0
    assert e2b.build(CASE, ctx) == 2
    store[FLAT] = "replaced"
    assert e2b._report([CASE], ctx, True) == 1
    with pytest.raises(ValueError, match="provenance"):
        e2b.build(CASE, ctx)
    assert sum("--build-one" in cmd for cmd in calls) == 1


def test_single_e2b_phase_rejects_new_config_on_old_layers(image_ctx, monkeypatch):
    ctx, _, calls = image_ctx
    e2b_images.convert(CASE, ctx, False)
    ctx.phases = ("e2b",)
    monkeypatch.setattr(e2b, "_local_config", lambda *_: dict(digest="changed", user="root", workdir="/new", env=[]))
    with pytest.raises(ValueError, match="provenance"):
        e2b.build(CASE, ctx)
    assert not e2b._marker(CASE, ctx).exists()
    assert not any("--build-one" in cmd for cmd in calls)


def test_unverified_push_never_creates_record(image_ctx, monkeypatch):
    ctx, _, _ = image_ctx
    monkeypatch.setattr(runner, "matches_local", lambda *_: False)
    with pytest.raises(ValueError, match="differs"):
        e2b_images.convert(CASE, ctx, False)
    assert not e2b_images._path(CASE, ctx, "flat").exists()


def test_ready_build_is_stale_after_verified_republish(image_ctx, monkeypatch, caplog):
    ctx, store, _ = image_ctx
    e2b_images.convert(CASE, ctx, False)
    e2b.build(CASE, ctx)
    store[FLAT] = BAKED
    record = e2b_images._path(CASE, ctx, "flat")
    record.write_text(json.dumps(dict(json.loads(record.read_text()), manifest_digest=BAKED)))
    info = dict(templateID="tpl", buildID="bid", cpuCount=2, memoryMB=4096, buildStatus="ready")
    monkeypatch.setattr(e2b, "_existing", lambda *_: {"demo": info})
    caplog.set_level("INFO")
    assert e2b._report([CASE], ctx, True) == 1
    assert "stale-config demo" in caplog.text


def test_remote_recheck_pins_raw_child_manifest_without_reading_blob(monkeypatch):
    import hashlib
    import io

    child = json.dumps({"config": {"digest": ORIGIN}}, indent=4).encode()
    digest = "sha256:" + hashlib.sha256(child).hexdigest()
    index = dict(manifests=[dict(platform=dict(os="linux", architecture="arm64"), digest=digest)])

    def get(req, timeout):
        if req.full_url.endswith("/manifests/v1"):
            return io.BytesIO(json.dumps(index).encode())
        assert req.full_url.endswith("/manifests/" + digest)
        return io.BytesIO(child)

    monkeypatch.setattr(e2b_config.urllib.request, "urlopen", get)
    assert e2b.fetch_image_config(CASE.remote, CASE.arch, manifest_only=True) == dict(
        digest=ORIGIN, manifest_digest=digest
    )
