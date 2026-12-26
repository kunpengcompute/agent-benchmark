"""Offline regressions for e2b resume."""

import http.client
import json
from urllib.error import HTTPError

import pytest

from template_builder import cli, runner
from template_builder.contracts import TemplateCase
from template_builder.providers import e2b, e2b_config
from template_builder.providers.common import ApiError

CASE = TemplateCase("demo", ("a.json",), "source/repo:v1", "arm64")
REF = "registry.internal/repo@sha256:" + "a" * 64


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
    monkeypatch.setattr(e2b, "fetch_image_config", lambda *_, **kw: dict(digest="changed"))
    with pytest.raises(ValueError, match="--refresh-config"):
        e2b._verified_image(CASE, ctx, ctx.provider_state["configs"]["arm64|source/repo:v1"])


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


@pytest.mark.parametrize("missing", ["E2B_API_URL", "E2B_API_KEY"])
def test_v2_status_requires_config_before_marker_and_image_lookup(monkeypatch, caplog, missing):
    monkeypatch.setenv("E2B_API_URL", "https://example.invalid")
    monkeypatch.setenv("E2B_API_KEY", "example-key")
    monkeypatch.delenv(missing)
    monkeypatch.setattr(e2b, "_existing", lambda *_: pytest.fail("unexpected marker lookup"))
    monkeypatch.setattr(e2b, "_configs", lambda *_: pytest.fail("unexpected image lookup"))
    args = ["--scenario", "osworld", "--provider", "e2b", "--image-source", "remote", "--e2b-api-version", "v2"]
    assert cli.main([*args, "--status"]) == 1
    assert missing in caplog.text


@pytest.mark.parametrize("error", [http.client.IncompleteRead(b"partial", 5), http.client.BadStatusLine("bad reply")])
def test_status_continues_after_broken_manifest_response(ctx, monkeypatch, caplog, error):
    caplog.set_level("INFO")
    ctx.options = dict(e2b.DEFAULTS, image_source="remote")
    other = TemplateCase("other", ("b.json",), "source/other:v1", "arm64")
    cases = [CASE, other]
    cfg = dict(env=[], workdir="/", user="root", digest="config")
    configs = {f"arm64|{case.remote}": cfg for case in cases}
    info = dict(buildStatus="ready", buildID="build", cpuCount=2, memoryMB=4096)
    monkeypatch.setattr(e2b, "_existing", lambda *_: {case.template: info for case in cases})
    monkeypatch.setattr(e2b, "_configs", lambda *_: configs)
    e2b.save_json(
        e2b._marker(other, ctx),
        dict(
            method=e2b.APPLY_METHOD,
            build_id="build",
            spec=e2b.runtime_spec(cfg),
            image=other.remote,
            image_digest="config",
            manifest_digest="manifest",
        ),
    )

    def fetch(remote, arch, registry_http, *, manifest_only):
        assert manifest_only
        if remote == CASE.remote:
            raise error
        return dict(digest="config", manifest_digest="manifest")

    monkeypatch.setattr(e2b, "fetch_image_config", fetch)
    assert e2b._report(cases, ctx, status=True) == 1
    assert "unverified demo" in caplog.text
    assert "ready other" in caplog.text
    assert "bad reply" not in caplog.text


@pytest.mark.parametrize("ssl_reason", ["WRONG_VERSION_NUMBER", "HTTP_REQUEST"])
def test_e2b_http_only_for_explicit_anonymous_source(monkeypatch, ssl_reason):
    import io
    import ssl
    from urllib.error import URLError

    class PlainHTTP(ssl.SSLError):
        reason = ssl_reason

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

    monkeypatch.setattr(e2b_config.urllib.request, "urlopen", open_url)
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

    monkeypatch.setattr(e2b_config.urllib.request, "urlopen", fail)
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

    monkeypatch.setattr(e2b_config.urllib.request, "urlopen", challenge)
    monkeypatch.setattr(e2b_config, "api_json", lambda *_: pytest.fail("unexpected token request"))
    with pytest.raises(HTTPError):
        e2b.fetch_image_config("registry.invalid/repo:v1", "arm64", True)


def test_http_cache_isolated_and_reverified(ctx, monkeypatch):
    ctx.options = dict(e2b.DEFAULTS, image_source="remote", registry_http=True)
    ctx.jobs = 2
    calls = []

    def fetch(ref, arch, registry_http=False, *, manifest_only=False):
        calls.append(registry_http)
        return {"digest": "ok", "manifest_digest": "manifest", "env": []}

    monkeypatch.setattr(e2b, "fetch_image_config", fetch)
    ctx.provider_state = {"configs": e2b._configs([CASE], ctx)}
    assert e2b._verified_image(CASE, ctx, ctx.provider_state["configs"]["arm64|source/repo:v1"]) == "manifest"
    ctx.options["registry_http"] = False
    e2b._configs([CASE], ctx)
    assert calls == [True, True, False]


def test_image_config_interrupt_cancels_inspections(ctx, monkeypatch):
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(e2b, "_local_config", interrupt)
    with pytest.raises(KeyboardInterrupt):
        e2b._load_image_configs([CASE], ctx.arch, ctx.images_dir / "cache.json", True, local=True, executor=ctx.runner)
    assert ctx.runner.cancelled.is_set()
