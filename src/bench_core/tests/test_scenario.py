from __future__ import annotations

import pytest

from bench_core import scenario


def test_normalize_arch_aliases():
    assert scenario.normalize_arch("aarch64") == "arm64"
    assert scenario.normalize_arch("ARM64") == "arm64"
    assert scenario.normalize_arch("x86_64") == "x86"
    assert scenario.normalize_arch("amd64") == "x86"
    assert scenario.normalize_arch("x86") == "x86"
    with pytest.raises(ValueError, match="Unsupported architecture"):
        scenario.normalize_arch("riscv64")


def test_artifacts_root_priority(tmp_path, monkeypatch):
    env_dir = tmp_path / "env-artifacts"
    explicit = tmp_path / "explicit"
    monkeypatch.setenv(scenario.ARTIFACTS_ROOT_ENV, str(env_dir))
    assert scenario.artifacts_root() == env_dir
    assert scenario.artifacts_root(explicit) == explicit


def test_artifacts_root_finds_cwd_artifacts(tmp_path, monkeypatch):
    (tmp_path / "artifacts" / "demo" / "traces").mkdir(parents=True)
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    monkeypatch.delenv(scenario.ARTIFACTS_ROOT_ENV, raising=False)
    monkeypatch.chdir(nested)
    assert scenario.artifacts_root() == tmp_path / "artifacts"


def test_trajectory_dir_explicit_arch_and_default(tmp_path, monkeypatch):
    traces = tmp_path / "osworld" / "traces"
    (traces / "replays-arm").mkdir(parents=True)
    (traces / "replays-x86").mkdir(parents=True)
    (traces / "dataset.yaml").write_text(
        "trajectory_dirs:\n  arm64: replays-arm\n  x86: replays-x86\n", encoding="utf-8"
    )
    assert scenario.dataset_trajectory_dir(traces, "arm64") == traces / "replays-arm"
    assert scenario.dataset_trajectory_dir(traces, "x86") == traces / "replays-x86"
    monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    monkeypatch.delenv("PROCESSOR_ARCHITECTURE", raising=False)
    monkeypatch.setattr("platform.machine", lambda: "aarch64")
    assert scenario.dataset_trajectory_dir(traces) == traces / "replays-arm"
    with pytest.raises(ValueError, match="architecture.*riscv64"):
        scenario.dataset_trajectory_dir(traces, "riscv64")


def test_discover_scenarios_only_with_traces(tmp_path):
    (tmp_path / "a" / "traces").mkdir(parents=True)
    (tmp_path / "b" / "images").mkdir(parents=True)
    assert scenario.discover_scenarios(tmp_path) == ["a"]


def test_pool_error_names_scenario_and_uses_shared_host_arch(tmp_path, monkeypatch):
    traces = tmp_path / "demo" / "traces"
    traces.mkdir(parents=True)
    (traces / "dataset.yaml").write_text("trajectory_dirs:\n  x86: replays-x86\n", encoding="utf-8")
    monkeypatch.setattr(scenario, "host_arch", lambda: "arm64")
    monkeypatch.setattr("platform.machine", lambda: pytest.fail("bypassed host_arch"))
    with pytest.raises(ValueError, match="scenario 'demo'.*architecture 'arm64'"):
        scenario.dataset_trajectory_dir(traces)


def test_shared_dataset_paths_ignore_runtime_options(tmp_path):
    traces = tmp_path / "demo" / "traces"
    (traces / "replays").mkdir(parents=True)
    (traces / "dataset.yaml").write_text("replay:\n  custom: 123\n")
    assert scenario.trajectory_dir("demo", "x86", tmp_path) == traces / "replays"
    assert scenario.dataset_glob(traces) == "*.replay.json"


def test_scenario_preserves_explicit_runtime_config(tmp_path, monkeypatch):
    from bench_core.bench_cli import _apply_scenario_override

    monkeypatch.setenv(scenario.ARTIFACTS_ROOT_ENV, str(tmp_path))
    traces = tmp_path / "demo" / "traces"
    (traces / "replays").mkdir(parents=True)
    (traces / "image-map.json").write_text("{}")
    (traces / "dataset.yaml").write_text("replay:\n  workdir: /src\n  workdir_real_dir: false\n")
    raw = {"replay": {"workdir": "/override", "template_manifest": "/cube.json"}}
    _apply_scenario_override(raw, "demo", explicit=True)
    assert raw["replay"]["template_manifest"] == "/cube.json"
    assert raw["replay"]["workdir"] == "/override"
    assert "testbed_real_dir" not in raw["replay"]
    assert raw["replay"]["trajectory_dir"] == (traces / "replays").as_posix()


def test_skip_empty_ci_artifacts(tmp_path, monkeypatch):
    monkeypatch.delenv(scenario.ARTIFACTS_ROOT_ENV, raising=False)
    (tmp_path / "artifacts" / "example" / "traces").mkdir(parents=True)
    (tmp_path / "ci" / "artifacts").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "ci")
    assert scenario.artifacts_root() == tmp_path / "artifacts"


def test_unrelated_scenario_does_not_hide_bundled_pool(tmp_path, monkeypatch):
    monkeypatch.delenv(scenario.ARTIFACTS_ROOT_ENV, raising=False)
    unrelated = tmp_path / "ci" / "artifacts"
    (unrelated / "other" / "traces").mkdir(parents=True)
    monkeypatch.chdir(unrelated.parent)
    assert scenario.scenario_dir("swe-bench") == scenario.SCENARIOS_ROOT / "swe-bench"
    assert scenario.scenario_dir("other") == unrelated / "other"
    assert scenario.scenario_dir("swe-bench", unrelated) == unrelated / "swe-bench"
    monkeypatch.setenv(scenario.ARTIFACTS_ROOT_ENV, str(unrelated))
    assert scenario.scenario_dir("swe-bench") == unrelated / "swe-bench"


def test_explicit_pool_preserves_custom_paths_and_workdir(tmp_path, monkeypatch):
    from bench_core.bench_cli import _apply_scenario_override

    monkeypatch.setenv(scenario.ARTIFACTS_ROOT_ENV, str(tmp_path))
    traces = tmp_path / "demo" / "traces"
    traces.mkdir(parents=True)
    (traces / "dataset.yaml").write_text("replay:\n  workdir: /from-dataset\n")
    raw = {"replay": {"trajectory_dir": str(traces), "workdir": "/"}}
    _apply_scenario_override(raw, "demo", explicit=True)
    assert raw["replay"]["workdir"] == "/"
    assert raw["replay"]["trajectory_dir"] == str(traces)
    assert "template_manifest" not in raw["replay"]
