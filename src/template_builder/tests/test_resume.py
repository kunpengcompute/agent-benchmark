"""Offline regressions for cross-deployment and cross-architecture reuse."""

import json
import subprocess
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from template_builder import cli, runner
from template_builder.contracts import PhaseOutcome, TemplateCase
from template_builder.providers import cubesandbox as cube
from template_builder.providers import e2b
from template_builder.providers.common import ApiError

CASE = TemplateCase("demo", ("a.json",), "source/repo:v1", "arm64")
REF = "registry.internal/repo@sha256:" + "a" * 64


@pytest.fixture
def ctx(tmp_path):
    opts = dict(cube.DEFAULTS, cube_url="http://cube.invalid", registry="registry.internal")
    context = SimpleNamespace(
        arch="arm64",
        scenario="test",
        runner=runner.Runner(),
        options=opts,
        target=lambda case: cube.target_ref(case, opts),
        dry_run=False,
        force=False,
        mapping_out=tmp_path / "map.json",
        traces_dir=tmp_path,
        build_dir=tmp_path,
        images_dir=tmp_path,
        logs_dir=tmp_path,
        phases=("cube",),
    )
    (tmp_path / "image-map.json").write_text(json.dumps({"a.json": "demo", "b.json": "other"}))
    return context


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


def test_registry_platform(ctx, monkeypatch):
    def descriptor(cpu):
        return {"Descriptor": {"digest": "sha256:" + cpu, "platform": {"os": "linux", "architecture": cpu}}}

    def respond(data):
        monkeypatch.setattr(
            ctx.runner, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, json.dumps(data), "")
        )

    respond(descriptor("amd64"))
    with pytest.raises(ValueError, match="arm64"):
        e2b._convert(CASE, ctx, False)
    respond([descriptor("amd64"), descriptor("arm64")])
    assert runner.registry_digest("host/img:v1", ctx) == "sha256:arm64"
    assert e2b._convert(CASE, ctx, False) == 2


@pytest.mark.parametrize(("source", "phase"), [("registry", "push"), ("e2bready", "prebake"), ("flat", "flatten")])
def test_missing_image_stops_before_submission(ctx, monkeypatch, source, phase):
    ctx.options = dict(e2b.DEFAULTS, registry="host", image_source=source)
    ctx.provider_state = {
        "configs": {"arm64|source/repo:v1": dict(env=[], user="root", workdir="/", digest="abc")},
        "existing": {},
    }
    monkeypatch.setattr(runner, "registry_digest", lambda *a: None)
    monkeypatch.setattr(ctx.runner, "run", lambda *a, **kw: pytest.fail("unexpected submission"))
    with pytest.raises(ValueError, match=phase):
        e2b.build(CASE, ctx)
    assert not list(ctx.logs_dir.glob("*.payload.json"))


def test_v2_preconfigured_uses_no_additional_layers(monkeypatch):
    payloads = []

    def api(route, body=None):
        if route == "/v2/templates":
            return dict(templateID="tid", buildID="bid")
        if body:
            payloads.append(body)
        return {"status": "ready"}

    monkeypatch.setattr(e2b, "_api", api)
    data = dict(
        spec=dict(envs={"PATH": "/bin"}, user="root", workdir="/testbed"),
        template="demo",
        cpu=2,
        memory=4096,
        image=REF,
        skip_cache=True,
        preconfigured_image=True,
    )
    assert e2b._build_v2(data)["build_id"] == "bid"
    assert payloads == [dict(fromImage=REF, steps=[], force=True)]
    opts = dict(e2b.DEFAULTS, registry="host", preconfigured_image=True)
    assert e2b.validate_options(opts)
    assert not e2b.validate_options(dict(opts, e2b_api_version="v2", image_source="remote"))


def test_aliases_and_conflicts(tmp_path, caplog):
    base = [
        "--scenario",
        "osworld",
        "--provider",
        "cubesandbox",
        "--dry-run",
        "--json-out",
        str(tmp_path / "out.json"),
        "--template-timeout",
        "90",
    ]
    caplog.set_level("INFO")
    assert cli.main(base) == 0
    assert "timeout=90 (cli)" in caplog.text
    assert cli.main([*base, "--mapping-out", "other.json"]) == 2
    assert cli.main([*base, "--timeout", "91"]) == 2
    assert not list(tmp_path.iterdir())


def test_digest_queries_backend_alias_and_matches_pushed_digest(ctx, monkeypatch):
    ctx.options.update(pull_registry="pull.internal/swe", registry_http=True)
    digest = "sha256:" + "c" * 64
    seen = []

    def command(argv, **kwargs):
        seen.append(argv)
        if argv[1] == "image":
            output = json.dumps(["registry.internal/repo@" + digest])
        elif "--verbose" in argv:
            output = json.dumps(
                {"Descriptor": {"digest": digest, "platform": {"os": "linux", "architecture": "arm64"}}}
            )
        else:
            output = "{}"
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(ctx.runner, "run", command)
    assert cube._digest(CASE, ctx) == "http://pull.internal/swe/repo@" + digest
    assert seen[1][-1] == "pull.internal/swe/repo:v1-cube-envd"
    assert seen[2][-1] == ctx.target(CASE)
    assert len(seen) == 3
    monkeypatch.setattr(runner, "registry_digest", lambda *_: "sha256:" + "d" * 64)
    with pytest.raises(ValueError, match="differs"):
        cube._digest(CASE, ctx)


def test_e2b_digest_or_mode_change_invalidates_marker(ctx):
    options = dict(e2b.DEFAULTS, registry="host")
    info = dict(buildStatus="ready", buildID="build", cpuCount=2, memoryMB=4096)
    spec = dict(workdir="/repo")
    marker = ctx.images_dir / "marker.json"
    marker.write_text(
        json.dumps(
            dict(
                method=e2b.APPLY_METHOD,
                build_id="build",
                spec=spec,
                image="repo:v1",
                image_digest="config",
                manifest_digest="old",
            )
        )
    )

    def state(opts, digest):
        return e2b._e2b_state(CASE, info, spec, marker, "repo:v1", opts, "config", digest)

    assert state(options, "old") == "ready"
    assert state(options, "new") == "stale-config"
    assert state(dict(options, preconfigured_image=True), "old") == "stale-config"


def test_e2b_remote_cache_must_match_published_config(ctx, monkeypatch):
    ctx.options = dict(e2b.DEFAULTS, image_source="remote")
    ctx.provider_state = {"configs": {"arm64|source/repo:v1": {"digest": "old"}}}
    monkeypatch.setattr(e2b, "fetch_image_config", lambda *_: dict(digest="changed"))
    with pytest.raises(ValueError, match="--refresh-config"):
        e2b._verified_image(CASE, ctx)


def test_registry_missing_is_distinct_from_unauthorized(ctx, monkeypatch):
    def response(message):
        monkeypatch.setattr(ctx.runner, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", message))

    response("no such manifest: registry.internal/repo:v1")
    assert runner.registry_digest("repo:v1", ctx) is None
    response("unauthorized")
    with pytest.raises(ValueError, match="unauthorized"):
        runner.registry_digest("repo:v1", ctx)


def test_dry_run_reports_missing_phase_without_live_check(monkeypatch, caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(runner, "registry_digest", lambda *_: pytest.fail("unexpected registry call"))
    assert (
        cli.main(
            ["--scenario", "osworld", "--provider", "e2b", "--image-source", "e2bready", "--phase", "e2b", "--dry-run"]
        )
        == 0
    )
    assert "run prebake first" in caplog.text


@pytest.mark.parametrize("status", [404, 410, 401, 403, 503])
def test_v2_missing_build_is_local_to_marker(ctx, monkeypatch, status):
    ctx.options = dict(e2b.DEFAULTS, e2b_api_version="v2")
    other = TemplateCase("other", ("b.json",), "source/other:v1", "arm64")
    monkeypatch.setenv("E2B_API_URL", "https://example.invalid/api")
    for case in (CASE, other):
        path = e2b._marker(case, ctx)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                dict(
                    template_id=case.template, build_id="b", endpoint="https://example.invalid/api", cpu=2, memory=4096
                )
            )
        )

    def api(route):
        if "/demo/" in route:
            raise ApiError(HTTPError(route, status, "error", {}, None))
        return {"status": "READY"}

    monkeypatch.setattr(e2b, "_api", api)
    if status in (404, 410):
        assert set(e2b._existing([CASE, other], ctx)) == {"other"}
    elif status == 503:
        existing = e2b._existing([CASE, other], ctx)
        assert existing["other"]["buildStatus"] == "ready"
        ctx.provider_state = {"existing": existing}
        assert e2b.build(CASE, ctx).code == 1
    else:
        with pytest.raises(ApiError):
            e2b._existing([CASE, other], ctx)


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


@pytest.mark.parametrize("offline", ["backend", "publisher"])
def test_registry_alias_unreachable(ctx, monkeypatch, offline):
    def lookup(ref, ctx):
        if ref == offline:
            raise runner.RegistryUnreachable(ref)
        return "digest"

    monkeypatch.setattr(runner, "registry_digest", lookup)
    assert runner.published_digest("publisher", "backend", ctx) == "digest"


@pytest.mark.parametrize("other", [None, "mismatch"])
def test_registry_alias_mismatch(ctx, monkeypatch, other):
    monkeypatch.setattr(runner, "registry_digest", lambda ref, ctx: "digest" if ref == "publisher" else other)
    with pytest.raises(ValueError, match="digest mismatch"):
        runner.published_digest("publisher", "backend", ctx)


def test_failure_history_tracks_selected_phases(tmp_path):
    path = tmp_path / "failures.json"
    previous = dict(demo=dict(phase="push"), other=dict(phase="tag"))
    path.write_text(json.dumps(previous))
    cli._update_failures(path, [CASE], ["pull"], {})
    assert json.loads(path.read_text()) == previous
    cli._update_failures(path, [CASE], ["push"], {})
    assert json.loads(path.read_text()) == {"other": previous["other"]}
    cli._update_failures(path, [SimpleNamespace(template="other")], ["tag"], {})
    assert not path.exists()


@pytest.mark.parametrize("saved_suffix,live_suffix", [("/", ""), ("", "/"), ("//", "/")])
def test_e2b_legacy_endpoint_slashes(ctx, monkeypatch, saved_suffix, live_suffix):
    ctx.options = dict(e2b.DEFAULTS, e2b_api_version="v2")
    prefix = "https://example.invalid/api"
    monkeypatch.setenv("E2B_API_URL", prefix + live_suffix)
    assert e2b._endpoint() == prefix
    e2b.save_json(
        e2b._marker(CASE, ctx), dict(template_id="id", build_id="b", cpu=2, memory=4096, endpoint=prefix + saved_suffix)
    )
    monkeypatch.setattr(e2b, "_api", lambda *_: dict(status="ready"))
    assert e2b._existing([CASE], ctx)[CASE.template]["buildStatus"] == "ready"
    monkeypatch.setenv("E2B_API_URL", prefix + "/different")
    assert not e2b._existing([CASE], ctx)


@pytest.mark.parametrize("content", [b"", b"{", b"\xff", b"[]", b'{"demo":null}'])
def test_bad_failure_history_does_not_break_success(tmp_path, content):
    path = tmp_path / "failures.json"
    path.write_bytes(content)
    cli._update_failures(path, [CASE], ["push"], {})
    assert not path.exists()
    path.write_bytes(content)
    cli._update_failures(path, [CASE], ["push"], {"demo": SimpleNamespace(phase="push", error="retry")})
    assert json.loads(path.read_text()) == {"demo": {"phase": "push", "error": "retry"}}


def test_check_remote_defaults_to_direct_build(monkeypatch):
    monkeypatch.setenv("E2B_API_URL", "https://example.invalid/api/")
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setattr(e2b.shutil, "which", lambda *_: None)
    monkeypatch.setattr(e2b, "_api", lambda *_: [])
    flags = ["--provider", "e2b", "--image-source", "remote", "--check-config", "--e2b-api-version", "v2"]
    assert cli.main(flags) == 0
    assert cli.main(flags + ["--phase", "flatten"]) == 1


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


@pytest.mark.parametrize("initial", [None, "/old"])
def test_local_metadata_follows_pull(ctx, monkeypatch, initial):
    state = {"workdir": initial}
    ctx.options = dict(e2b.DEFAULTS, local_config=True, registry="registry.internal", refresh_config=True)
    ctx.force = True
    ctx.phases = e2b.DEFAULT_PHASES
    ctx.log_path = lambda _: ctx.logs_dir / "build.log"

    def inspect(*args):
        if not state["workdir"]:
            raise ValueError("not yet pulled")
        return dict(user="app:100", env=["MODE=new"], workdir=state["workdir"], digest="new")

    monkeypatch.setattr(e2b, "_local_config", inspect)
    monkeypatch.setattr(e2b, "_verified_image", lambda *_: "verified")

    def submit(args, **kwargs):
        from pathlib import Path

        payload = Path(args[-1])
        assert json.loads(payload.read_text())["spec"] == dict(workdir="/new", user="app", envs={"MODE": "new"})
        assert kwargs["env"]["PYTHONPATH"].startswith(str(Path(e2b.__file__).resolve().parents[2]))
        payload.write_text(json.dumps(dict(template_id="tid", build_id="bid")))

    monkeypatch.setattr(ctx.runner, "run", submit)
    e2b.prepare([CASE], ctx)
    state["workdir"] = "/new"
    assert e2b.build(CASE, ctx).code == 0
    assert json.loads(e2b._marker(CASE, ctx).read_text())["image_digest"] == "new"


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


@pytest.mark.parametrize("phases", ["pull", "pull,flatten", "pull,flatten,prebake"])
def test_e2b_image_only_check(tmp_path, monkeypatch, phases):
    monkeypatch.setattr(e2b.shutil, "which", lambda _: "docker")
    monkeypatch.setattr(e2b, "config_problems", lambda: pytest.fail("unexpected credential check"))
    monkeypatch.setattr(e2b, "_api", lambda *_: pytest.fail("unexpected API probe"))
    flags = ["--provider", "e2b", "--phase", phases, "--check-config", "--e2b-api-version", "v2"]
    if phases != "pull":
        assert cli.main(flags) == 1
        flags += ["--registry", "test.internal"]
    assert cli.main(flags) == 0


def test_inspect_without_registry_and_local_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.sm, "load_cases", lambda *a, **kw: [CASE])
    monkeypatch.setattr(e2b.shutil, "which", lambda _: "docker")
    monkeypatch.setenv("E2B_API_URL", "http://example.invalid")
    monkeypatch.setenv("E2B_API_KEY", "test-secret")
    flags = [
        "--scenario",
        "demo",
        "--provider",
        "e2b",
        "--arch",
        "arm64",
        "--artifacts-root",
        str(tmp_path),
        "--local-config",
        "--e2b-api-version",
        "v2",
    ]
    monkeypatch.setattr(
        subprocess, "check_output", lambda *a, **kw: b'[{"Os":"linux","Architecture":"arm64","Config":null,"Id":"abc"}]'
    )
    assert cli.main(flags + ["--list", "--phase", "pull"]) == 0
    assert cli.main(flags + ["--inspect"]) == 0
    assert cli.main(flags + ["--status"]) == 1

    def missing(args, **kw):
        assert kw["stderr"] == subprocess.PIPE
        raise subprocess.CalledProcessError(1, args, output=b"private config", stderr=b"missing image test-secret")

    monkeypatch.setattr(subprocess, "check_output", missing)
    assert cli.main(flags + ["--image-source", "remote", "--log-dir", str(tmp_path)]) == 1
    failures = (tmp_path / "failures.json").read_text()
    log = next(tmp_path.glob("*.log")).read_text()
    for text in (log, failures):
        assert "missing image [redacted]" in text and "pull,e2b" in text
        assert "test-secret" not in text and "private config" not in text


@pytest.mark.parametrize(("provider", "flag"), [("cubesandbox", "--template-timeout"), ("e2b", "--prebake-timeout")])
def test_nonpositive_provider_timeout(provider, flag):
    for value in ("0", "-1"):
        assert cli.main(["--provider", provider, flag, value]) == 2


@pytest.mark.parametrize("code", [200, 401, 302, 403, 503])
def test_ambiguous_manifest_requires_https_registry(ctx, monkeypatch, code):
    from unittest.mock import MagicMock

    probe = MagicMock()
    probe.open.return_value.__enter__.return_value.status = code
    if code != 200:
        probe.open.side_effect = HTTPError("https://registry.internal/v2/", code, "response", {}, None)
    monkeypatch.setattr(runner.request, "build_opener", lambda *a: probe)
    monkeypatch.setattr(
        ctx.runner, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", "no such manifest: x")
    )
    if code in (200, 401):
        assert runner.registry_digest("registry.internal/ns/repo:v1", ctx) is None
    else:
        with pytest.raises(ValueError, match=f"HTTP {code}"):
            runner.registry_digest("registry.internal/ns/repo:v1", ctx)
    probe.open.assert_called_once_with("https://registry.internal/v2/", timeout=5)
    ctx.options["registry_http"] = True
    assert runner.registry_digest("registry.internal/ns/repo:v1", ctx) is None
    assert probe.open.call_count == 1


@pytest.mark.parametrize("phase", ["flatten", "prebake", "e2b", "cube"])
def test_plain_http_registry_does_not_trigger_rebuild(ctx, monkeypatch, phase):
    from http.server import HTTPServer, BaseHTTPRequestHandler
    import threading

    class QuietHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), QuietHandler) as server:
        host = f"127.0.0.1:{server.server_port}"
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        ctx.options.update(image_source="flat", registry=host)
        ctx.target = lambda case: host + "/repo:v1"

        def inspect(args, **kw):
            assert "--insecure" not in args
            assert args[1:3] in (["manifest", "inspect"], ["image", "inspect"])
            return subprocess.CompletedProcess(args, 1, "", "no such manifest: " + args[-1])

        monkeypatch.setattr(ctx.runner, "run", inspect)
        worker = threading.Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            with pytest.raises(ValueError, match="--registry-http"):
                if phase == "cube":
                    cube._digest(CASE, ctx)
                elif phase == "e2b":
                    e2b._verified_image(CASE, ctx)
                else:
                    e2b._convert(CASE, ctx, phase == "prebake")
        finally:
            server.shutdown()
            worker.join()


def test_docker_apt_error_survives_legacy_echo(tmp_path, monkeypatch):
    log = tmp_path / "docker.log"
    tail = [""]
    monkeypatch.setenv("E2B_API_KEY", "hidden-secret")
    with runner._stream_log(log, tail, docker_build=True) as pipe:
        pipe.write(b"E: Failed to fetch http://user:password@mirror/path hidden-secret\n")
        pipe.write(b"E: Some index files failed\nThe command '" + b"x" * 2000 + b"' returned a non-zero code: 100\n")
    assert tail[0] == "E: Failed to fetch http://[redacted]@mirror/path [redacted]"
    text = log.read_text()
    assert "non-zero code: 100" in text and "password" not in text and "hidden-secret" not in text


def test_registry_certificate_error_is_not_missing_or_plain_http(ctx, monkeypatch):
    import ssl
    from urllib.error import URLError

    def bad_cert(*args, **kwargs):
        raise URLError(ssl.SSLCertVerificationError("certificate verify failed"))

    monkeypatch.setattr(runner.request, "build_opener", lambda *a: SimpleNamespace(open=bad_cert))
    monkeypatch.setattr(
        ctx.runner, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", "no such manifest: x")
    )
    with pytest.raises(ValueError, match="certificate verify failed") as err:
        runner.registry_digest("registry.internal/repo:v1", ctx)
    assert "--registry-http" not in str(err.value)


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


@pytest.mark.parametrize("wrapped", [False, True])
def test_e2b_lists(monkeypatch, wrapped):
    items = [{"aliases": ["demo:latest"]}, {"names": ["two"]}]
    monkeypatch.setattr(e2b, "config_problems", lambda: [])
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setattr(e2b, "api_json", lambda *_: {"templates": items} if wrapped else items)
    assert e2b.list_e2b_templates() == {"demo": items[0], "two": items[1]}


@pytest.mark.parametrize("data", [{}, {"templates": None}, [None], [{"aliases": "demo"}], [{"names": [None]}]])
def test_e2b_bad_list(monkeypatch, data):
    monkeypatch.setattr(e2b, "config_problems", lambda: [])
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setattr(e2b, "api_json", lambda *_: data)
    with pytest.raises(ValueError, match="E2B template"):
        e2b.list_e2b_templates()


def test_author_metadata():
    kept = ["GIT_AUTHOR_NAME=Alice", "GIT_AUTHOR_EMAIL=a@example.invalid", "AUTH_MODE=ldap", "PATH=/bin"]
    sensitive = [
        "AUTH=secret",
        "AUTH_TOKEN=x",
        "GITHUB_TOKEN=x",
        "AWS_SECRET_ACCESS_KEY=x",
        "APIKEY=x",
        "AUTHORIZATION=x",
        "OAUTH2=x",
        "GIT_AUTHOR_NAME=http://u:p@internal",
    ]
    assert list(e2b.safe_image_env(kept + sensitive)) == kept


def test_parallel_metadata_cache(tmp_path, monkeypatch):
    import threading

    cache = tmp_path / "config.json"
    barrier = threading.Barrier(2, timeout=5)
    calls = []
    second = TemplateCase("other", ("b.json",), "host/second:v1", "arm64")

    def fetch(remote, arch, registry_http):
        assert registry_http
        calls.append(remote)
        barrier.wait()
        if remote == second.remote:
            raise ValueError("missing")
        return dict(env=["API_KEY=x", "GIT_AUTHOR_NAME=A"])

    monkeypatch.setattr(e2b, "fetch_image_config", fetch)
    cache.write_text(json.dumps({"arm64|" + second.remote: dict(env=[])}))
    result = e2b._load_image_configs([CASE, second, CASE], "arm64", cache, True, jobs=2, registry_http=True)
    assert len(calls) == 2
    assert result == json.loads(cache.read_bytes()) == {"arm64|" + CASE.remote: dict(env=["GIT_AUTHOR_NAME=A"])}
    assert e2b._load_image_configs([CASE], "arm64", cache, False) == result and len(calls) == 2


def test_legacy_reports_actual_invocation(tmp_path, monkeypatch, capsys):
    import shlex
    from template_builder import legacy

    monkeypatch.delenv("AGENT_BENCH_ARTIFACTS_ROOT", raising=False)
    calls = []
    monkeypatch.setattr(cli, "main", lambda args: calls.append(args) or 0)
    script = tmp_path / "my repo" / "artifacts" / "osworld" / "images" / "build-template.py"
    assert legacy.main(script, ["--list"]) == 0
    assert calls[0][-2:] == ["--artifacts-root", str(script.parents[2])]
    assert shlex.split(capsys.readouterr().err.splitlines()[0].split("Use ", 1)[1]) == ["template-builder", *calls[0]]


def test_e2b_http_only_for_explicit_anonymous_source(monkeypatch):
    import io
    import ssl
    from urllib.error import URLError

    class PlainHTTP(ssl.SSLError):
        reason = "WRONG_VERSION_NUMBER"

    calls = []

    def open_url(req, timeout):
        calls.append(req.full_url)
        assert not req.has_header("Authorization")
        if req.full_url.startswith("https:"):
            raise URLError(PlainHTTP())
        return io.StringIO(
            json.dumps(
                {"config": {"digest": "abc"}}
                if "/manifests/" in req.full_url
                else {"architecture": "arm64", "os": "linux"}
            )
        )

    monkeypatch.setattr(e2b.urllib.request, "urlopen", open_url)
    ref = "registry.internal:5000/repo:v1"
    with pytest.raises(ValueError, match="registry-http"):
        e2b.fetch_image_config(ref, "arm64")
    assert len(calls) == 1
    calls.clear()
    assert e2b.fetch_image_config(ref, "arm64", True)["digest"] == "abc"
    assert calls == [
        "https://registry.internal:5000/v2/repo/manifests/v1",
        "http://registry.internal:5000/v2/repo/manifests/v1",
        "http://registry.internal:5000/v2/repo/blobs/abc",
    ]
    with pytest.raises(URLError):
        e2b.fetch_image_config("ubuntu:latest", "arm64", True)


def test_e2b_no_downgrade_for_certificate_error(monkeypatch):
    import ssl
    from urllib.error import URLError

    def fail(req, timeout):
        assert req.full_url.startswith("https://")
        raise URLError(ssl.SSLCertVerificationError())

    monkeypatch.setattr(e2b.urllib.request, "urlopen", fail)
    with pytest.raises(URLError):
        e2b.fetch_image_config("host.invalid/img:v1", "arm64", True)


def test_e2b_never_requests_token_over_http(monkeypatch):
    import ssl
    from urllib.error import URLError

    class PlainHTTP(ssl.SSLError):
        reason = "WRONG_VERSION_NUMBER"

    def challenge(req, timeout):
        if req.full_url.startswith("https://"):
            raise URLError(PlainHTTP())
        raise HTTPError(
            req.full_url, 401, "auth", {"WWW-Authenticate": 'Bearer realm="https://registry.invalid/token"'}, None
        )

    monkeypatch.setattr(e2b.urllib.request, "urlopen", challenge)
    monkeypatch.setattr(e2b, "api_json", lambda *_: pytest.fail("unexpected token request"))
    with pytest.raises(HTTPError):
        e2b.fetch_image_config("registry.invalid/repo:v1", "arm64", True)


def test_http_cache_isolated_and_reverified(ctx, monkeypatch):
    ctx.options = dict(e2b.DEFAULTS, image_source="remote", registry_http=True)
    ctx.jobs = 2
    calls = []

    def fetch(ref, arch, registry_http=False):
        calls.append(registry_http)
        return {"digest": "ok", "env": []}

    monkeypatch.setattr(e2b, "fetch_image_config", fetch)
    ctx.provider_state = {"configs": e2b._configs([CASE], ctx)}
    assert e2b._verified_image(CASE, ctx) == "ok"
    ctx.options["registry_http"] = False
    e2b._configs([CASE], ctx)
    assert calls == [True, True, False]
