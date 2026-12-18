from __future__ import annotations

import argparse
import json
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
