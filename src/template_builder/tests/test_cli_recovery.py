"""Offline regressions for cli recovery."""

import json
from types import SimpleNamespace

import pytest

from template_builder import cli, reporting, runner
from template_builder.contracts import TemplateCase
from template_builder.providers import e2b

CASE = TemplateCase("demo", ("a.json",), "source/repo:v1", "arm64")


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


def test_failure_history_tracks_selected_phases(tmp_path):
    path = tmp_path / "failures.json"
    previous = dict(demo=dict(phase="push"), other=dict(phase="tag"))
    path.write_text(json.dumps(previous))
    reporting._update_failures(path, [CASE], ["pull"], {})
    assert json.loads(path.read_text()) == previous
    reporting._update_failures(path, [CASE], ["push"], {})
    assert json.loads(path.read_text()) == {"other": previous["other"]}
    reporting._update_failures(path, [SimpleNamespace(template="other")], ["tag"], {})
    assert not path.exists()


@pytest.mark.parametrize("content", [b"", b"{", b"\xff", b"[]", b'{"demo":null}'])
def test_bad_failure_history_does_not_break_success(tmp_path, content):
    path = tmp_path / "failures.json"
    path.write_bytes(content)
    reporting._update_failures(path, [CASE], ["push"], {})
    assert not path.exists()
    path.write_bytes(content)
    reporting._update_failures(path, [CASE], ["push"], {"demo": SimpleNamespace(phase="push", error="retry")})
    assert json.loads(path.read_text()) == {"demo": {"phase": "push", "error": "retry"}}


def test_check_remote_defaults_to_direct_build(monkeypatch):
    monkeypatch.setenv("E2B_API_URL", "https://example.invalid/api/")
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setattr(e2b.shutil, "which", lambda *_: None)
    monkeypatch.setattr(e2b, "_api", lambda *_: [])
    flags = ["--provider", "e2b", "--image-source", "remote", "--check-config", "--e2b-api-version", "v2"]
    assert cli.main(flags) == 0
    assert cli.main(flags + ["--phase", "flatten"]) == 1


@pytest.mark.parametrize(("provider", "flag"), [("cubesandbox", "--template-timeout"), ("e2b", "--prebake-timeout")])
def test_nonpositive_provider_timeout(provider, flag):
    for value in ("0", "-1"):
        assert cli.main(["--provider", provider, flag, value]) == 2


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
    options = ["--http-proxy", "http://me:password@proxy.example", "--no-proxy=private.example"]
    assert legacy.main(script, options) == 0
    assert calls[-1][2:5] == options
    warning = capsys.readouterr().err
    assert "[redacted]" in warning and "password" not in warning and "private.example" not in warning
