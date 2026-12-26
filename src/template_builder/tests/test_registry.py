"""Offline regressions for registry."""

import json
import subprocess
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from template_builder import cli, runner
from template_builder.contracts import TemplateCase
from template_builder.providers import cubesandbox as cube
from template_builder.providers import e2b

CASE = TemplateCase("demo", ("a.json",), "source/repo:v1", "arm64")


def test_manifest_timeout_uses_reachable_publisher(ctx, monkeypatch):
    publisher = "push.example/repo:v1"
    backend = "pull.example/repo:v1"
    digest = "sha256:" + "a" * 64
    calls = []

    def inspect(args, **kw):
        calls.append(args[-1])
        assert kw["timeout"] == 120
        if args[-1] == backend:
            return subprocess.CompletedProcess(args, 124, "", "timeout after 120s")
        descriptor = dict(digest=digest, platform=dict(os="linux", architecture="arm64"))
        return subprocess.CompletedProcess(args, 0, json.dumps({"Descriptor": descriptor}), "")

    monkeypatch.setattr(ctx.runner, "run", inspect)
    assert runner.published_digest(publisher, backend, ctx) == digest
    assert calls == [backend, publisher]
    with pytest.raises(runner.RegistryUnreachable, match="timed out"):
        runner.published_digest(backend, backend, ctx)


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
    # A matching platform alone cannot establish the origin of an existing tag.
    monkeypatch.setattr(e2b.images, "_source_id", lambda *_: "config-id")
    with pytest.raises(ValueError, match="provenance"):
        e2b._convert(CASE, ctx, False)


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


def test_registry_missing_is_distinct_from_unauthorized(ctx, monkeypatch):
    def response(message):
        monkeypatch.setattr(ctx.runner, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", message))

    response("no such manifest: registry.internal/repo:v1")
    assert runner.registry_digest("repo:v1", ctx) is None
    response("unauthorized")
    with pytest.raises(ValueError, match="unauthorized"):
        runner.registry_digest("repo:v1", ctx)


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
        runner.Runner,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            [], 0, '[{"Os":"linux","Architecture":"arm64","Config":null,"Id":"abc"}]', ""
        ),
    )
    assert cli.main(flags + ["--list", "--phase", "pull"]) == 0
    assert cli.main(flags + ["--inspect"]) == 0
    assert cli.main(flags + ["--status"]) == 1

    def missing(self, args, **kw):
        assert kw["capture"] and kw["timeout"] == 30
        return subprocess.CompletedProcess(args, 1, "private config", "missing image test-secret")

    monkeypatch.setattr(runner.Runner, "run", missing)
    assert cli.main(flags + ["--image-source", "remote", "--log-dir", str(tmp_path)]) == 1
    failures = (tmp_path / "failures.json").read_text()
    log = next(tmp_path.glob("*.log")).read_text()
    for text in (log, failures):
        assert "missing image [redacted]" in text and "pull,e2b" in text
        assert "test-secret" not in text and "private config" not in text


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
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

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
                    e2b._verified_image(CASE, ctx, {"digest": "cfg"})
                else:
                    e2b._convert(CASE, ctx, phase == "prebake")
        finally:
            server.shutdown()
            worker.join()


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


@pytest.mark.parametrize("format_key", ["SchemaV2Manifest", "OCIManifest", None])
def test_registry_checks_config_of_pinned_platform(ctx, monkeypatch, format_key):
    digest = "sha256:" + "b" * 64
    ref = "host:5000/repo:v1"
    data = {"config": {"digest": "source-id"}}

    def inspect(image, ctx, *, verbose):
        if not verbose:
            assert image == "host:5000/repo@" + digest
            return data
        row = {"Descriptor": {"digest": digest, "platform": {"architecture": "arm64", "os": "linux"}}}
        if format_key:
            row[format_key] = data
        return row

    monkeypatch.setattr(runner, "_registry_manifest", inspect)
    assert runner.published_digest(ref, ref, ctx, "source-id") == digest
    with pytest.raises(ValueError, match="published config differs"):
        runner.published_digest(ref, ref, ctx, "wrong-id")
