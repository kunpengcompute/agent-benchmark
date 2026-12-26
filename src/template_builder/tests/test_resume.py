"""Offline regressions for resume."""

import json
import subprocess
from urllib.error import HTTPError

import pytest

from template_builder import cli, runner
from template_builder.contracts import PhaseOutcome, TemplateCase
from template_builder.providers import cubesandbox as cube
from template_builder.providers.common import ApiError

CASE = TemplateCase("demo", ("a.json",), "source/repo:v1", "arm64")
REF = "registry.internal/repo@sha256:" + "a" * 64


@pytest.fixture
def saved(ctx, monkeypatch):
    path = ctx.build_dir / CASE.template / "job.json"
    path.parent.mkdir()
    request = dict(cube._cube_payload(CASE, ctx.options, REF), requestID="first-request")
    state = dict(
        job_id="job",
        template_id="tpl-live",
        status="READY",
        cube_url=ctx.options["cube_url"],
        target=ctx.target(CASE),
        request=request,
    )
    path.write_text(json.dumps(state))
    monkeypatch.setattr(cube, "_digest", lambda *_: REF)
    return state


@pytest.mark.parametrize(
    ("field", "value"),
    [("cpu", 8), ("memory", 8192), ("cube_node", ["other"]), ("writable_layer_size", "20Gi"), ("digest", REF + "1")],
)
def test_resume_refuses_changed_request(ctx, saved, field, value, monkeypatch):
    if field == "digest":
        monkeypatch.setattr(cube, "_digest", lambda *_: value)
    else:
        ctx.options[field] = value
    monkeypatch.setattr(cube, "api_json", lambda *a: pytest.fail("stale job queried"))
    with pytest.raises(ValueError, match="--force"):
        cube.cube_template(CASE, ctx)


@pytest.mark.parametrize("status", [404, 410, 403, 500])
def test_resume_lost_job_requires_live_template(ctx, saved, status, monkeypatch):
    def api(url, *args):
        if "job_id=" in url:
            raise ApiError(HTTPError(url, status, "error", {}, None))
        assert "template_id=tpl-live" in url
        return dict(template_id="tpl-live", status="READY", job_id="job")

    monkeypatch.setattr(cube, "api_json", api)
    if status in (403, 500):
        with pytest.raises(ApiError):
            cube.cube_template(CASE, ctx)
        return
    result = cube.cube_template(CASE, ctx)
    assert result.code == 2
    ctx.outcome = lambda *_: result
    assert cube.post_run([CASE], ctx) == 0
    assert json.loads(ctx.mapping_out.read_text()) == {"a.json": "tpl-live"}
    meta = json.loads(ctx.mapping_out.with_suffix(".meta.json").read_text())
    assert meta["provider"] == "cubesandbox" and meta["generated_at"].endswith("Z")


def test_resume_does_not_use_wrong_template(ctx, saved, monkeypatch):
    monkeypatch.setattr(
        cube, "api_json", lambda url, *a: saved if "job_id=" in url else dict(status="READY", template_id="tpl-other")
    )
    with pytest.raises(ValueError, match="not READY"):
        cube.cube_template(CASE, ctx)


@pytest.mark.parametrize("bad", ["no-meta", "cube_url", "arch", "provider", "scenario", "id"])
def test_preflight_rejects_untrusted_mapping(ctx, bad):
    mapping = {"b.json": "invalid" if bad == "id" else "tpl-other"}
    ctx.mapping_out.write_text(json.dumps(mapping))
    if bad != "no-meta":
        meta = cube._identity(ctx)
        if bad != "id":
            meta[bad] = "wrong"
        ctx.mapping_out.with_suffix(".meta.json").write_text(json.dumps(meta))
    assert any("mapping" in error for error in cube.preflight([CASE], ctx))
    assert json.loads(ctx.mapping_out.read_text()) == mapping


def test_partial_mapping_preserves_only_same_source(ctx):
    ctx.mapping_out.write_text(json.dumps({"a.json": "tpl-old", "b.json": "tpl-other", "stale.json": "tpl-gone"}))
    bindings = {"a.json": {"template": "demo", "id": "tpl-old"}, "b.json": {"template": "other", "id": "tpl-other"}}
    ctx.mapping_out.with_suffix(".meta.json").write_text(json.dumps(dict(cube._identity(ctx), bindings=bindings)))
    ctx.outcome = lambda *_: PhaseOutcome(1)
    cube.post_run([CASE], ctx)
    assert json.loads(ctx.mapping_out.read_text()) == {"a.json": "tpl-old", "b.json": "tpl-other"}


def test_cube_job_saved_before_first_poll(ctx, monkeypatch):
    monkeypatch.setattr(cube, "_digest", lambda *_: REF)
    path = ctx.build_dir / CASE.template / "job.json"

    def api(url, key, body, timeout):
        if body:
            return dict(job_id="job")
        assert json.loads(path.read_text())["job_id"] == "job"
        raise TimeoutError

    monkeypatch.setattr(cube, "api_json", api)
    with pytest.raises(TimeoutError):
        cube.cube_template(CASE, ctx)
    monkeypatch.setattr(
        cube,
        "api_json",
        lambda url, key, body, timeout: (
            dict(job_id="job", template_id="tpl-live", status="ready") if not body else pytest.fail("resubmitted")
        ),
    )
    assert cube.cube_template(CASE, ctx).code == 2


def test_cube_recover_lowercase_ready(ctx, saved, monkeypatch):
    path = ctx.build_dir / CASE.template / "job.json"
    path.write_text(json.dumps(dict(saved, status="ready")))

    def api(url, *args):
        if "job_id=" in url:
            raise ApiError(HTTPError(url, 410, "expired", {}, None))
        return dict(template_id="tpl-live", status="READY")

    monkeypatch.setattr(cube, "api_json", api)
    assert cube.cube_template(CASE, ctx).code == 2


def test_cube_force_after_local_cleanup(ctx, monkeypatch):
    ctx.force = True
    monkeypatch.setattr(ctx.runner, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", "missing"))
    monkeypatch.setattr(runner, "registry_digest", lambda *_: "sha256:" + "a" * 64)
    assert cube._digest(CASE, ctx) == REF


def test_rebound_replay_never_inherits_previous_id(ctx, caplog):
    other = TemplateCase("other", ("b.json",), "source/other:v1", "arm64")
    ctx.outcome = lambda tpl, _: PhaseOutcome(0, data={"template_id": "tpl-" + tpl})
    cube.post_run([CASE, other], ctx)
    (ctx.traces_dir / "image-map.json").write_text(json.dumps({"a.json": "other", "b.json": "other", "c.json": "demo"}))
    cube.post_run([TemplateCase("demo", ("c.json",), CASE.remote, "arm64")], ctx)
    assert json.loads(ctx.mapping_out.read_text()) == {"b.json": "tpl-other", "c.json": "tpl-demo"}
    assert "unmapped replays: ['a.json']" in caplog.text


def test_legacy_mapping_partial_refresh_requires_proof(ctx):
    ctx.mapping_out.write_text(json.dumps({"b.json": "tpl-other"}))
    ctx.mapping_out.with_suffix(".meta.json").write_text(json.dumps(cube._identity(ctx)))
    with pytest.raises(ValueError, match="ownership"):
        cube.post_run([CASE], ctx)


def test_first_failure_does_not_bind_endpoint(ctx):
    ctx.outcome = lambda *_: PhaseOutcome(1)
    cube.post_run([CASE], ctx)
    meta = ctx.mapping_out.with_suffix(".meta.json")
    assert not ctx.mapping_out.exists() and not meta.exists()
    ctx.mapping_out.write_text("{}")
    meta.write_text(json.dumps(cube._identity(ctx)))
    ctx.options["cube_url"] = "https://correct.invalid"
    ctx.outcome = lambda *_: PhaseOutcome(0, data={"template_id": "tpl-live"})
    cube.post_run([CASE], ctx)
    assert json.loads(meta.read_text())["cube_url"] == ctx.options["cube_url"]


@pytest.mark.parametrize("broken", ["{", "[]", "{}", '{"request":[],"cube_url":"u","job_id":"j"}'])
def test_invalid_job_reports_recovery_without_submission(ctx, monkeypatch, broken):
    path = ctx.build_dir / CASE.template / "job.json"
    path.parent.mkdir()
    path.write_text(broken)
    monkeypatch.setattr(cube, "api_json", lambda *_: pytest.fail("unexpected request"))
    with pytest.raises(ValueError, match="job.json.*--force"):
        cube.cube_template(CASE, ctx)
    assert path.read_text() == broken


@pytest.mark.parametrize(("arch", "same"), [("arm64", True), ("arm64", False), ("amd64", True)])
def test_cube_verifies_membership_in_local_index(ctx, monkeypatch, arch, same):
    parent = "sha256:" + "a" * 64
    child = "sha256:" + "b" * 64
    pinned = "registry.internal/repo@" + parent

    def inspect(args, **kw):
        if args[1] == "image":
            data = [pinned]
        elif "--verbose" in args:
            data = [dict(Descriptor=dict(digest=child, platform=dict(os="linux", architecture="arm64")))]
        else:
            assert args[-1] == pinned
            data = dict(
                manifests=[
                    dict(digest="attestation", platform=dict(os="unknown", architecture="unknown")),
                    dict(digest=child if same else "different", platform=dict(os="linux", architecture=arch)),
                ]
            )
        return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

    monkeypatch.setattr(ctx.runner, "run", inspect)
    if same and arch == "arm64":
        assert cube._digest(CASE, ctx) == "registry.internal/repo@" + child
    else:
        with pytest.raises(ValueError, match="differs"):
            cube._digest(CASE, ctx)


@pytest.mark.parametrize(
    "second", [None, PhaseOutcome(1), PhaseOutcome(0), PhaseOutcome(2, data={"template_id": "bad"})]
)
def test_legacy_upgrade_requires_every_result(ctx, second):
    path = ctx.mapping_out
    meta = path.with_suffix(".meta.json")
    path.write_text(json.dumps({"a.json": "tpl-old", "b.json": "tpl-other"}))
    meta.write_text(json.dumps(cube._identity(ctx)))
    before = path.read_bytes(), meta.read_bytes()
    other = TemplateCase("other", ("b.json",), "source/b:v1", "arm64")
    ctx.outcome = lambda name, _: PhaseOutcome(2, data={"template_id": "tpl-new"}) if name == "demo" else second
    assert cube.post_run([CASE, other], ctx) == 1
    assert (path.read_bytes(), meta.read_bytes()) == before
    ctx.outcome = lambda *_: PhaseOutcome(1)
    assert cube.post_run([CASE, other], ctx) == 1
    assert (path.read_bytes(), meta.read_bytes()) == before
    ctx.outcome = lambda name, _: PhaseOutcome(2, data={"template_id": "tpl-" + name})
    assert cube.post_run([CASE, other], ctx) == 0
    assert json.loads(path.read_bytes()) == {"a.json": "tpl-demo", "b.json": "tpl-other"}
    assert len(json.loads(meta.read_bytes())["bindings"]) == 2


@pytest.mark.parametrize("existing", [True, False])
def test_mapping_rollback_on_metadata_failure(ctx, monkeypatch, existing):
    path = ctx.mapping_out
    meta = path.with_suffix(".meta.json")
    if existing:
        path.write_bytes(b'{"a.json":"tpl-old"}')
        meta.write_bytes(b"{}")
    replace = type(path).replace

    def fail(src, dst):
        if dst == meta:
            raise OSError("metadata unavailable")
        return replace(src, dst)

    monkeypatch.setattr(type(path), "replace", fail)
    with pytest.raises(OSError, match="metadata unavailable"):
        cube._publish_mapping(path, {"a.json": "tpl-new"}, {"bindings": {}})
    if existing:
        assert path.read_bytes() == b'{"a.json":"tpl-old"}' and meta.read_bytes() == b"{}"
    else:
        assert not path.exists() and not meta.exists()


@pytest.mark.parametrize("phase", ["pull", "build", "smoke", "push", "pull,build,smoke,push"])
def test_cube_uses_only_selected_dependencies(phase, monkeypatch):
    monkeypatch.delenv("CUBE_MASTER_URL", raising=False)
    monkeypatch.setattr(cube.shutil, "which", lambda _: "docker")
    args = ["--scenario", "osworld", "--provider", "cubesandbox", "--check-config", "--phase", phase]
    assert cli.main(args) == int(phase != "pull")
    assert cli.main(args + ["--registry", "example.invalid/out"]) == 0
    args[-1] = "cube"
    assert cli.main(args + ["--registry", "example.invalid/out"]) == 1


@pytest.mark.parametrize("nodes", [["worker-a"], ["worker-a", "worker-b"]])
def test_explicit_cube_distribution(ctx, nodes, monkeypatch):
    sent = []
    ctx.options["cube_node"] = nodes
    ctx.log_path = lambda _: ctx.logs_dir / "test.log"
    monkeypatch.setattr(cube, "_digest", lambda *_: REF)

    def api(url, key, body, timeout):
        if body:
            sent.append(body)
        return {"job_id": "id", "template_id": "tpl-live", "status": "READY"}

    monkeypatch.setattr(cube, "api_json", api)
    assert cube.cube_template(CASE, ctx).code == 0
    assert sent[0]["distribution_scope"] == nodes and "nodes" not in sent[0]
    path = ctx.build_dir / CASE.template / "job.json"
    state = json.loads(path.read_bytes())
    state["request"]["nodes"] = state["request"].pop("distribution_scope")
    path.write_text(json.dumps(state))
    with pytest.raises(ValueError, match="settings changed"):
        cube.cube_template(CASE, ctx)
    assert len(sent) == 1


@pytest.mark.parametrize(
    "value", [[], None, {"ret": None}, {"data": []}, {"job": None}, {"job": {"job_id": 4}}, {"status": []}]
)
def test_cube_bad_response(ctx, monkeypatch, value):
    monkeypatch.setattr(cube, "_digest", lambda *_: REF)
    monkeypatch.setattr(cube, "api_json", lambda *_: value)
    with pytest.raises(ValueError, match="invalid CubeMaster"):
        cube.cube_template(CASE, ctx)
    assert not (ctx.build_dir / CASE.template / "job.json").exists()


@pytest.mark.parametrize("old_job", [False, True])
def test_cube_lost_ack_requires_reconciliation(ctx, monkeypatch, old_job):
    folder = ctx.build_dir / CASE.template
    monkeypatch.setattr(cube, "_digest", lambda *_: REF)
    if old_job:
        folder.mkdir()
        (folder / "job.json").write_text(
            json.dumps(dict(cube_url="http://cube.invalid", job_id="old", request={"requestID": "old"}))
        )
        ctx.force = True
    posts = []

    def submit(url, key, body, timeout):
        if body:
            posts.append(body["requestID"])
            if len(posts) == 1:
                raise TimeoutError("ack lost")
        return dict(job_id="new", status="READY", template_id="tpl-live")

    monkeypatch.setattr(cube, "api_json", submit)
    with pytest.raises(ValueError, match="ack lost.*requestID"):
        cube.cube_template(CASE, ctx)
    ctx.force = False
    with pytest.raises(ValueError, match="unconfirmed.*--force"):
        cube.cube_template(CASE, ctx)
    assert posts == [json.loads((folder / "request.json").read_bytes())["requestID"]]
    ctx.force = True
    assert cube.cube_template(CASE, ctx).code == 0
    ctx.force = False
    assert cube.cube_template(CASE, ctx).code == 2
    assert len(set(posts)) == 2


def test_corrupt_request_blocks_resubmission(ctx, monkeypatch):
    path = ctx.build_dir / CASE.template / "request.json"
    path.parent.mkdir()
    path.write_text("{")
    monkeypatch.setattr(cube, "api_json", lambda *_: pytest.fail("duplicate submission"))
    with pytest.raises(ValueError, match="unreadable.*request.json"):
        cube.cube_template(CASE, ctx)
