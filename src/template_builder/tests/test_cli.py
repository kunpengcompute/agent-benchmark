from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from template_builder import cli
from template_builder.providers import ProviderSpec


@pytest.fixture(autouse=True)
def capture_info(caplog):
    caplog.set_level("INFO")


def _fake_module():
    mod = SimpleNamespace()
    mod.PHASES = ("pull", "build")
    mod.DEFAULT_PHASES = ("pull", "build")
    mod.BUILD_PHASE = "build"
    mod.DEFAULTS = {"registry": "r:5000/ns", "cpu": 2, "timeout": 10, "flag": False}
    mod.HANDLERS = {"pull": lambda case, ctx: 0, "build": lambda case, ctx: 0}

    def add_cli_options(parser):
        parser.add_argument("--flag", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)

    mod.add_cli_options = add_cli_options
    mod.validate_options = lambda options: [] if options.get("registry") else ["registry required"]
    mod.preflight = lambda cases, ctx: []
    mod.prepare = lambda cases, ctx: []
    mod.post_run = lambda cases, ctx: 0
    mod.COMMANDS = ()
    return mod


def _registry():
    return {"fake": ProviderSpec("fake", "", "fake", module=_fake_module())}


def _scenario(tmp_path):
    traces = tmp_path / "demo" / "traces"
    (traces / "replays").mkdir(parents=True)
    (traces / "image-map.json").write_text(json.dumps({"a.replay.json": "tpl"}), encoding="utf-8")
    (traces / "replays" / "a.replay.json").write_text("{}", encoding="utf-8")
    images = tmp_path / "demo" / "images"
    images.mkdir(parents=True)
    (images / "manifest.csv").write_text("template,image_arm64,image_x86\ntpl,swr/a:v1,swr/a:v1\n", encoding="utf-8")
    return tmp_path


def test_list_without_scenario_lists_scenarios(tmp_path, caplog):
    _scenario(tmp_path)
    rc = cli.main(["--list", "--artifacts-root", str(tmp_path), "--provider", "fake"], registry=_registry())
    assert rc == 0
    assert "demo" in caplog.text


def test_check_config_reports_force_conflict(caplog):
    assert cli.main(["--check-config", "--force"]) == 2
    assert "--force" in caplog.text and "--check-config" in caplog.text


@pytest.mark.parametrize("provider,phase", [("cubesandbox", "build"), ("e2b", "prebake")])
def test_build_proxy_precedence_and_failure_redaction(tmp_path, monkeypatch, caplog, provider, phase):
    from template_builder.providers import network

    root = _scenario(tmp_path)
    images = root / "demo" / "images"
    proxy = "http://alice:password@127.0.0.1:8010"
    secure = "http://bob:passcode@127.0.0.1:8011"
    bypass = "mirror.invalid"
    for name in network.PROXIES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7001")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7002")
    monkeypatch.setenv("NO_PROXY", bypass)
    (images / "build.yaml").write_text(
        f"{provider}:\n  http_proxy: http://127.0.0.1:8000\n  https_proxy: {secure}\n", encoding="utf8"
    )
    seen = []

    def fail(case, ctx):
        net, env = network.docker_network(ctx.options)
        seen.append((net, env))
        raise ValueError(f"excluded {env['NO_PROXY']} from {env['HTTP_PROXY']} and {env['https_proxy']}")

    module = cli.REGISTRY[provider].load()
    monkeypatch.setattr(module, "preflight", lambda *_: [])
    monkeypatch.setitem(module.HANDLERS, phase, fail)
    args = [
        "--scenario",
        "demo",
        "--artifacts-root",
        str(root),
        "--provider",
        provider,
        "--phase",
        phase,
        "--registry",
        "reg.example",
        "--http-proxy",
        proxy,
    ]
    assert cli.main(args) == 1
    [(network_args, env)] = seen
    assert network_args == ["--network", "host"]
    assert env["HTTP_PROXY"] == env["http_proxy"] == proxy
    assert env["HTTPS_PROXY"] == env["https_proxy"] == secure
    assert env["NO_PROXY"] == env["no_proxy"] == bypass
    assert "http_proxy=[redacted] (cli)" in caplog.text and "https_proxy=[redacted] (build.yaml)" in caplog.text
    assert "Retry:" in caplog.text and "--http-proxy" not in caplog.text
    files = list((images / "logs").rglob("*.*"))
    assert {f.name for f in files} == {"tpl.log", "failures.json"}
    for text in [caplog.text, *(f.read_text(encoding="utf8") for f in files)]:
        assert all(value not in text for value in ("password", "passcode", "8010", "8011", bypass))


def test_run_build_summary_and_exit_code(tmp_path, caplog):
    root = _scenario(tmp_path)
    rc = cli.main(
        ["--scenario", "demo", "--provider", "fake", "--artifacts-root", str(root), "--arch", "x86"],
        registry=_registry(),
    )
    assert rc == 0
    assert "Built: 1; Reused: 0; Updated: 0; Failed: 0" in caplog.text


def test_dry_run_does_not_touch_runner(tmp_path, caplog):
    root = _scenario(tmp_path)
    rc = cli.main(
        ["--scenario", "demo", "--provider", "fake", "--artifacts-root", str(root), "--arch", "x86", "--dry-run"],
        registry=_registry(),
    )
    assert rc == 0
    assert "Planned: 1" in caplog.text
    assert not (root / "demo" / "images" / "logs").exists()


def _other_module():
    mod = _fake_module()
    mod.add_cli_options = lambda parser: None
    return mod


def test_provider_option_ownership_error(tmp_path):
    root = _scenario(tmp_path)
    reg = {
        "a": ProviderSpec("a", "", "a", module=_fake_module()),
        "b": ProviderSpec("b", "", "b", module=_other_module()),
    }
    assert (
        cli.main(
            ["--scenario", "demo", "--provider", "b", "--artifacts-root", str(root), "--flag"],
            registry=reg,
        )
        == 2
    )


def test_unknown_yaml_block_rejected(tmp_path):
    root = _scenario(tmp_path)
    (root / "demo" / "images" / "build.yaml").write_text("bogus:\n  x: 1\n", encoding="utf-8")
    assert (
        cli.main(
            ["--scenario", "demo", "--provider", "fake", "--artifacts-root", str(root), "--list"], registry=_registry()
        )
        == 1
    )


def test_bool_override_and_build_yaml_precedence(tmp_path, caplog):
    root = _scenario(tmp_path)
    (root / "demo" / "images" / "build.yaml").write_text("fake:\n  flag: true\n", encoding="utf-8")
    rc = cli.main(
        [
            "--scenario",
            "demo",
            "--provider",
            "fake",
            "--artifacts-root",
            str(root),
            "--arch",
            "x86",
            "--no-flag",
            "--cpu",
            "4",
        ],
        registry=_registry(),
    )
    assert rc == 0
    assert "flag=False (cli)" in caplog.text
    assert "cpu=4 (cli)" in caplog.text


def test_mapping_out_cannot_overwrite_source(tmp_path):
    root = _scenario(tmp_path)
    mapping = root / "demo" / "traces" / "image-map.json"
    assert (
        cli.main(
            [
                "--scenario",
                "demo",
                "--provider",
                "cubesandbox",
                "--artifacts-root",
                str(root),
                "--mapping-out",
                str(mapping),
            ]
        )
        == 2
    )
    assert json.loads(mapping.read_text()) == {"a.replay.json": "tpl"}


@pytest.mark.parametrize("provider", ["cubesandbox", "e2b"])
def test_retry_round_trip_preserves_explicit_options(tmp_path, provider, monkeypatch, caplog):
    import shlex

    from template_builder.pipeline import Failure, RunSummary
    from template_builder.providers import cubesandbox, e2b

    module = cubesandbox if provider == "cubesandbox" else e2b
    monkeypatch.setattr(module, "preflight", lambda *_: [])
    monkeypatch.setattr(module, "prepare", lambda *_: [], raising=False)
    monkeypatch.setattr(module, "post_run", lambda *_: 0, raising=False)
    monkeypatch.setenv("CUBE_API_KEY", "secret-test-key")

    def fail(cases, ctx, mod, phases, jobs):
        assert jobs == 2
        ctx.runner._echo("hidden command")
        return RunSummary({"tpl": "Failed"}, {"tpl": Failure(phases[1], "error")})

    monkeypatch.setattr(cli, "run_pipeline", fail)
    root = _scenario(tmp_path / "space dir")
    flags = [
        "--scenario",
        "demo",
        "--provider",
        provider,
        "--artifacts-root",
        str(root),
        "--registry",
        "reg.invalid/ns",
        "--pull-registry",
        "pull.invalid/ns",
        "--registry-http",
        "--no-build-proxy",
        "--jobs",
        "2",
        "--force",
        "--image",
        "other/img:v1",
    ]
    if provider == "cubesandbox":
        flags += [
            "--cube-url",
            "http://cube.invalid",
            "--cube-node",
            "n1",
            "--cube-node",
            "n2",
            "--template-timeout",
            "70",
            "--mapping-out",
            str(root / "new map.json"),
        ]
    else:
        flags += ["--image-source", "registry", "--local-config", "--preconfigured-image", "--e2b-api-version", "v2"]
    assert cli.main(flags) == 1
    assert "hidden command" not in caplog.text
    command = next(r.message for r in caplog.records if r.message.startswith("Retry: "))
    assert "secret-test-key" not in command
    args = shlex.split(command)[2:]
    parsed = cli.build_parser()[0].parse_args(args)
    assert parsed.template == ["tpl"] and not parsed.force and parsed.jobs == 2
    assert parsed.registry == "reg.invalid/ns" and parsed.pull_registry == "pull.invalid/ns"
    assert not parsed.build_proxy and parsed.registry_http and parsed.image == "other/img:v1"
    assert Path(parsed.artifacts_root).resolve() == root.resolve()
    if provider == "cubesandbox":
        assert parsed.phase == "build,smoke,push,cube" and parsed.timeout == 70 and parsed.cube_node == ["n1", "n2"]
        assert (
            parsed.cube_url == "http://cube.invalid" and Path(parsed.mapping_out) == (root / "new map.json").resolve()
        )
    else:
        assert parsed.phase == "tag,push,e2b" and parsed.local_config and parsed.preconfigured_image
        assert parsed.e2b_api_version == "v2" and parsed.image_source == "registry"
    assert cli.main(args + ["--list"]) == 0


def test_missing_registry_reports_actionable_setup(tmp_path, caplog):
    root = _scenario(tmp_path)
    assert cli.main(["--scenario", "demo", "--provider", "e2b", "--artifacts-root", str(root), "--check-config"]) == 1
    assert "--registry" in caplog.text and "registry:2" in caplog.text


@pytest.mark.parametrize(
    "provider,phases,prefix,expected",
    [
        ("aenv", "pull", "--pull-registry", "swr/a:v1"),
        ("aenv", "push,tag", "--pull-registry", "push.invalid/ns/a:v1"),
        ("aenv", "aenv", "--pull-registry", "pull.invalid/team/a:v1"),
        ("aenv-go", "aenv,push", "--pull-registry", "pull.invalid/team/a:v1"),
        ("aenv", "aenv", None, "push.invalid/ns/a:v1"),
        ("cubesandbox", "pull", "--pull-registry", "swr/a:v1"),
        ("cubesandbox", "build,smoke,push", "--pull-registry", "push.invalid/ns/a:v1-cube-envd"),
        ("cubesandbox", "cube", "--pull-registry", "pull.invalid/team/a:v1-cube-envd"),
        ("cubesandbox", "cube,push", "--cube-registry", "pull.invalid/team/a:v1-cube-envd"),
        ("cubesandbox", "cube", None, "push.invalid/ns/a:v1-cube-envd"),
    ],
)
def test_list_uses_backend_prefix_only_for_registration(tmp_path, caplog, provider, phases, prefix, expected):
    args = ["--artifacts-root", str(_scenario(tmp_path)), "--scenario", "demo", "--provider", provider, "--list"]
    if phases != "pull":
        args.extend(["--registry", "push.invalid/ns"])
    if prefix:
        args.extend([prefix, "pull.invalid/team/"])
    assert cli.main([*args, "--phase", phases]) == 0
    assert any(r.message.endswith(f" target={expected}") for r in caplog.records)


@pytest.mark.parametrize(
    "phases,source,expected",
    [
        ("pull", "flat", "swr/a:v1"),
        ("tag", "flat", "push.invalid/ns/a:v1"),
        ("push", "e2bready", "push.invalid/ns/a:v1"),
        ("tag,push", "flat", "push.invalid/ns/a:v1"),
        ("flatten,pull", "remote", "push.invalid/ns/a:v1-flat"),
        ("prebake", "flat", "push.invalid/ns/a:v1-e2bready"),
        ("flatten,prebake", "registry", "push.invalid/ns/a:v1-e2bready"),
        ("e2b", "remote", "swr/a:v1"),
        ("tag,push,e2b", "registry", "pull.invalid/ns/a:v1"),
        ("flatten,e2b", "flat", "pull.invalid/ns/a:v1-flat"),
        ("prebake,e2b", "e2bready", "pull.invalid/ns/a:v1-e2bready"),
    ],
)
def test_e2b_list_matches_last_planned_phase(tmp_path, caplog, capsys, phases, source, expected):
    args = [
        "--artifacts-root",
        str(_scenario(tmp_path)),
        "--scenario",
        "demo",
        "--provider",
        "e2b",
        "--registry",
        "push.invalid/ns",
        "--pull-registry",
        "pull.invalid/ns",
        "--image-source",
        source,
        "--phase",
        phases,
    ]
    assert cli.main([*args, "--list"]) == 0
    assert any(r.message.endswith(f" target={expected}") for r in caplog.records)
    caplog.clear()
    assert cli.main([*args, "--dry-run"]) == 0
    if "e2b" in phases.split(","):
        assert f"would build tpl from {expected};" in caplog.text
    else:
        commands = capsys.readouterr().out.splitlines()
        assert commands[-1].endswith(" " + expected)
