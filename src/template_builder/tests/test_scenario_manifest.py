from __future__ import annotations

import json

import pytest

from template_builder import scenario_manifest as sm


def _make_scenario(tmp_path, image_map, manifest_text, replays=(), arch="x86"):
    root = tmp_path
    traces = root / "demo" / "traces"
    (traces / "replays").mkdir(parents=True)
    (traces / "image-map.json").write_text(json.dumps(image_map), encoding="utf-8")
    for name in replays:
        (traces / "replays" / name).write_text("{}", encoding="utf-8")
    images = root / "demo" / "images"
    images.mkdir(parents=True)
    (images / "manifest.csv").write_text(manifest_text, encoding="utf-8")
    return root


def test_canonical_manifest_aggregates_replays_per_template(tmp_path):
    root = _make_scenario(
        tmp_path,
        {"a.replay.json": "tpl", "b.replay.json": "tpl"},
        "template,image_arm64,image_x86\ntpl,swr/a-arm:v1,swr/a-x86:v1\n",
        replays=("a.replay.json", "b.replay.json"),
    )
    cases = sm.load_cases("demo", "x86", root=root)
    assert len(cases) == 1
    assert cases[0].template == "tpl"
    assert cases[0].replays == ("a.replay.json", "b.replay.json")
    assert cases[0].remote == "swr/a-x86:v1"


def test_legacy_manifest_swe_bench_like(tmp_path):
    root = _make_scenario(
        tmp_path,
        {"a.replay.json": "tpl-a", "b.replay.json": "tpl-b"},
        "instance_id,replay_file,image_arm64,image_x86\n"
        "i1,a.replay.json,swr/a-arm:v1,swr/a-x86:v1\n"
        "i2,b.replay.json,swr/b-arm:v1,swr/b-x86:v1\n",
        replays=("a.replay.json", "b.replay.json"),
    )
    cases = sm.load_cases("demo", "x86", root=root)
    assert [c.template for c in cases] == ["tpl-a", "tpl-b"]


def test_legacy_replay_set_must_equal_image_map_keys(tmp_path):
    root = _make_scenario(
        tmp_path,
        {"a.replay.json": "tpl-a", "extra.replay.json": "tpl-a"},
        "instance_id,replay_file,image_arm64,image_x86\ni1,a.replay.json,swr/a-arm:v1,swr/a-x86:v1\n",
        replays=("a.replay.json",),
    )
    with pytest.raises(ValueError, match="replay set"):
        sm.load_cases("demo", "x86", root=root)


def test_template_names_must_match_image_map(tmp_path):
    root = _make_scenario(
        tmp_path,
        {"a.replay.json": "tpl-a"},
        "template,image_arm64,image_x86\nother,swr/a-arm:v1,swr/a-x86:v1\n",
        replays=("a.replay.json",),
    )
    with pytest.raises(ValueError, match="do not match"):
        sm.load_cases("demo", "x86", root=root)


def test_missing_trajectory_for_target_arch(tmp_path):
    root = _make_scenario(
        tmp_path,
        {"a.replay.json": "tpl"},
        "template,image_arm64,image_x86\ntpl,swr/a-arm:v1,swr/a-x86:v1\n",
        replays=("a.replay.json",),
    )
    (root / "demo" / "traces" / "replays" / "a.replay.json").unlink()
    with pytest.raises(ValueError, match="Missing trajectories"):
        sm.load_cases("demo", "x86", root=root)


def test_template_filter_and_typo_suggestion(tmp_path):
    root = _make_scenario(
        tmp_path,
        {"a.replay.json": "tpl-a"},
        "template,image_arm64,image_x86\ntpl-a,swr/a-arm:v1,swr/a-x86:v1\n",
        replays=("a.replay.json",),
    )
    assert [c.template for c in sm.load_cases("demo", "x86", root=root, templates=["tpl-a"])] == ["tpl-a"]
    with pytest.raises(ValueError, match="Unknown template"):
        sm.load_cases("demo", "x86", root=root, templates=["tpla"])


def test_image_override_requires_single_template(tmp_path):
    root = _make_scenario(
        tmp_path,
        {"a.replay.json": "tpl-a", "b.replay.json": "tpl-b"},
        "template,image_arm64,image_x86\ntpl-a,swr/a-arm:v1,swr/a-x86:v1\ntpl-b,swr/b-arm:v1,swr/b-x86:v1\n",
        replays=("a.replay.json", "b.replay.json"),
    )
    with pytest.raises(ValueError, match="exactly one template"):
        sm.load_cases("demo", "x86", root=root, image="swr/x:v2")
    cases = sm.load_cases("demo", "x86", root=root, templates=["tpl-a"], image="swr/x:v2")
    assert cases[0].remote == "swr/x:v2"
    with pytest.raises(ValueError, match="conflicts"):
        sm.load_cases("demo", "x86", root=root, templates=["tpl-a"], image="other/b-x86:v1")


def test_build_config_loads_mapping(tmp_path):
    root = _make_scenario(
        tmp_path,
        {"a.replay.json": "tpl"},
        "template,image_arm64,image_x86\ntpl,swr/a-arm:v1,swr/a-x86:v1\n",
        replays=("a.replay.json",),
    )
    images = root / "demo" / "images"
    (images / "build.yaml").write_text("aenv:\n  registry: 127.0.0.1:5000\n", encoding="utf-8")
    assert sm.load_build_config("demo", root=root)["aenv"]["registry"] == "127.0.0.1:5000"
