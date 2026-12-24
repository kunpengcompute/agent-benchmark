"""End-to-end tests for the host-agnostic benchmark spine.

Drives :func:`run_benchmark` with a :class:`FakeProvider` (no e2b/docker needed)
across the four exit shapes: round-robin benchmark, fixed benchmark, create-only,
and warmup-only. Plus the no-ready-sandboxes early exit.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from bench_core import scenario as scenario_module
from bench_core.bench import run_benchmark
from bench_core.config import EngineConfig
from bench_core.scenario import SCENARIOS_ROOT
from bench_core.task_runner.browser import BrowserConfig
from bench_core.task_runner.replay import ReplayConfig
from env_provider import CreationMetrics, SandboxStatus
from env_provider.fake import FakeProvider

REPLAY_FIXTURES = Path(__file__).parent / "fixtures" / "replay"
# The scenario resolves to absolute paths (anchored at the repo root, not the
# CWD), so the expected values are derived from the same anchor.
SWE_BENCH_REPLAYS = (SCENARIOS_ROOT / "swe-bench" / "traces" / "replays").as_posix()
SWE_BENCH_MAP = (SCENARIOS_ROOT / "swe-bench" / "traces" / "image-map.json").as_posix()


class _NoReadyProvider(FakeProvider):
    """A FakeProvider whose instances never reach ready state."""

    def create_all(self, *, templates=None):
        instances = super().create_all(templates=templates)
        for inst in instances.values():
            inst.ready = False
            inst.is_alive = False
            inst.creation_metrics = CreationMetrics(status=SandboxStatus.FAILED)
        return instances


class TestRunBenchmarkRoundRobin:
    def test_round_robin_completes_and_writes_report(self, tmp_path):
        config = EngineConfig(
            workflow_type="browser",
            total_count=3,
            benchmark_mode="round_robin",
            round_count=1,
            round_size=2,
            round_interval=0,
            test_duration=60,
            workflow_config=BrowserConfig(browser_urls=["http://x"]),
            output_dir=str(tmp_path),
            filename_prefix="rr",
        )
        provider = FakeProvider(count=3)

        result = run_benchmark(config, provider)

        assert result["filepath"]
        assert os.path.isfile(result["filepath"])
        assert "Performance Report" in result["report"]
        assert "Browser Task Statistics" in result["report"]
        # Sandboxes were created (not detected) -> cleaned up at the end.
        assert provider.cleanup_called is True
        assert provider.prepare_env_calls == 1


class TestRunBenchmarkFixed:
    def test_fixed_mode_completes(self, tmp_path):
        config = EngineConfig(
            workflow_type="browser",
            total_count=2,
            benchmark_mode="fixed",
            test_duration=1,
            workflow_config=BrowserConfig(browser_urls=["http://x"]),
            output_dir=str(tmp_path),
            filename_prefix="fixed",
        )
        provider = FakeProvider(count=2)

        result = run_benchmark(config, provider)

        assert os.path.isfile(result["filepath"])
        assert "Performance Report" in result["report"]
        assert provider.cleanup_called is True


class TestRunBenchmarkCreateOnly:
    def test_create_only_emits_timing_report_and_leaves_running(self, tmp_path):
        config = EngineConfig(
            workflow_type="browser",
            total_count=2,
            create_only=True,
            output_dir=str(tmp_path),
        )
        provider = FakeProvider(count=2)

        result = run_benchmark(config, provider)

        assert result["filepath"] is None
        assert "Creation Timing Report" in result["report"]
        # IDs persisted (provider hook fired once); sandboxes left running.
        assert provider.save_ids_calls == 1
        assert provider.cleanup_called is False


class TestRunBenchmarkWarmupOnly:
    def test_warmup_only_returns_early_and_persists_ids(self, tmp_path):
        config = EngineConfig(
            workflow_type="browser",
            total_count=2,
            warmup_only=True,
            workflow_config=BrowserConfig(warmup_urls=["http://x"], warmup_delay=0, warmup_loops=1),
            output_dir=str(tmp_path),
        )
        provider = FakeProvider(count=2)

        result = run_benchmark(config, provider)

        assert result["filepath"] is None
        assert "Warmup-only" in result["report"]
        assert provider.save_ids_calls == 1
        assert provider.cleanup_called is False


class TestRunBenchmarkCleanup:
    def test_cleanup_only_lists_kills_and_exits(self, tmp_path):
        # Simulate sandboxes left running by a prior --create-only / --detect run.
        config = EngineConfig(
            workflow_type="browser",
            total_count=2,
            cleanup_only=True,
            output_dir=str(tmp_path),
        )
        provider = FakeProvider(count=2)
        provider.create_all()  # populate the instances a prior run left running

        result = run_benchmark(config, provider)

        assert result["filepath"] is None
        assert "tore down 2" in result["report"]
        assert provider.prepare_env_calls == 1
        # The default cleanup_existing detect+kill path fired cleanup_all.
        assert provider.cleanup_called is True
        assert all(not inst.is_alive for inst in provider._instances.values())


class TestRunBenchmarkNoReady:
    def test_no_ready_sandboxes_returns_empty(self, tmp_path):
        config = EngineConfig(
            workflow_type="browser",
            total_count=2,
            output_dir=str(tmp_path),
        )
        provider = _NoReadyProvider(count=2)

        result = run_benchmark(config, provider)

        assert result == {}
        # Never reached the cleanup phase.
        assert provider.cleanup_called is False


def test_build_arg_parser_includes_replay_choice():
    from bench_core.bench import build_arg_parser

    args = build_arg_parser().parse_args(["--workflow-type", "replay"])
    assert args.workflow_type == "replay"


def test_load_config_replay_yaml():
    from bench_core.bench import load_config

    config, raw = load_config("config/common/replay.yaml")
    assert config.workflow_type == "replay"
    # No explicit trajectory keys in replay.yaml anymore: they resolve from the
    # default swe-bench scenario under artifacts/<scenario>/traces/.
    assert config.workflow_config.replay_trajectory_dir == SWE_BENCH_REPLAYS
    assert config.workflow_config.replay_template_manifest == SWE_BENCH_MAP
    assert config.workflow_config.replay_trajectory_glob == "*.replay.json"
    # replay.yaml ships as the explicit lifecycle 1:1 baseline (aenv default,
    # set explicitly so the same config is unambiguous on any provider);
    # sandboxsched vetoes it at startup until pause/resume is validated.
    assert config.workflow_config.replay_mode == "lifecycle"


def test_load_config_scenario_resolves_trajectory_keys(tmp_path):
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  mode: lifecycle\n", encoding="utf-8")
    config, raw = load_config(yml, scenario="swe-bench")
    assert config.workflow_config.replay_trajectory_dir == SWE_BENCH_REPLAYS
    assert config.workflow_config.replay_template_manifest == SWE_BENCH_MAP
    assert config.workflow_config.replay_trajectory_glob == "*.replay.json"


def test_load_config_applies_scenario_replay_defaults(tmp_path):
    """swe-bench-specific knobs live in its dataset.yaml, not the shared config."""
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  mode: exec_only\n", encoding="utf-8")
    config, _ = load_config(yml, scenario="swe-bench")
    rc = config.workflow_config
    assert rc.replay_workdir == "/testbed"
    assert rc.replay_workdir_bootstrap_steps == 1
    assert rc.replay_workdir_real_dir is True


def test_load_config_scenario_replay_defaults_do_not_leak(tmp_path):
    """A scenario whose dataset.yaml has no replay: block keeps engine defaults."""
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  mode: exec_only\n", encoding="utf-8")
    config, _ = load_config(yml, scenario="webarena")
    rc = config.workflow_config
    assert rc.replay_workdir == "/"
    assert rc.replay_workdir_bootstrap_steps == 0
    assert rc.replay_workdir_real_dir is False


def test_load_config_explicit_replay_knobs_win_over_scenario_defaults(tmp_path):
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text(
        "workflow_type: replay\n"
        "replay:\n"
        "  mode: exec_only\n"
        "  workdir: /workspace\n"
        "  workdir_bootstrap_steps: 0\n"
        "  workdir_real_dir: false\n",
        encoding="utf-8",
    )
    config, _ = load_config(yml, scenario="swe-bench")
    rc = config.workflow_config
    assert rc.replay_workdir == "/workspace"
    assert rc.replay_workdir_bootstrap_steps == 0
    assert rc.replay_workdir_real_dir is False


def test_scenario_replay_defaults_reject_non_recording_knobs(tmp_path, monkeypatch):
    """dataset.yaml is a data axis: it may not tune mode/profile settings."""
    from bench_core import bench_cli

    dataset = tmp_path / "custom" / "traces"
    (dataset / "replays").mkdir(parents=True)
    (dataset / "image-map.json").write_text("{}", encoding="utf-8")
    (dataset / "dataset.yaml").write_text("replay:\n  mode: lifecycle\n", encoding="utf-8")
    monkeypatch.setenv(scenario_module.ARTIFACTS_ROOT_ENV, str(tmp_path))
    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  mode: exec_only\n", encoding="utf-8")
    with pytest.raises(ValueError, match="replay supports only"):
        bench_cli.load_config(yml, scenario="custom")


def _mock_machine(monkeypatch, machine):
    # Let host_arch reach platform.machine() on Windows too.
    monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    monkeypatch.delenv("PROCESSOR_ARCHITECTURE", raising=False)
    monkeypatch.setattr("platform.machine", lambda: machine)


@pytest.mark.parametrize(
    ("machine", "directory"),
    [("aarch64", "replays-arm"), ("arm64", "replays-arm"), ("x86_64", "replays-x86"), ("AMD64", "replays-x86")],
)
def test_load_config_osworld_scenario_selects_native_pool(tmp_path, monkeypatch, machine, directory):
    from bench_core.bench import load_config
    from bench_core.payload.replay_payload import load_pool

    _mock_machine(monkeypatch, machine)
    monkeypatch.chdir(tmp_path)
    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  scenario: swe-bench\n  mode: exec_ephemeral\n", encoding="utf-8")
    config, raw = load_config(yml, scenario="osworld")
    dataset = SCENARIOS_ROOT / "osworld" / "traces"
    assert config.workflow_config.replay_trajectory_dir == (dataset / directory).as_posix()
    assert config.workflow_config.replay_template_manifest == (dataset / "image-map.json").as_posix()
    assert raw["replay"]["scenario"] == "osworld"
    pool = load_pool(config)
    assert len(pool) == 18
    assert sum(len(trajectory.steps) for trajectory in pool) == 342
    assert all(trajectory.template == "osworld" for trajectory in pool)


def test_load_config_osworld_scenario_from_yaml(tmp_path, monkeypatch):
    from bench_core.bench import load_config

    _mock_machine(monkeypatch, "aarch64")
    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  scenario: osworld\n", encoding="utf-8")
    config, _ = load_config(yml)
    assert (
        config.workflow_config.replay_trajectory_dir
        == (SCENARIOS_ROOT / "osworld" / "traces" / "replays-arm").as_posix()
    )
    assert config.workflow_config.replay_scenario == "osworld"


def test_load_config_osworld_scenario_rejects_unsupported_architecture(tmp_path, monkeypatch):
    from bench_core.bench import load_config

    _mock_machine(monkeypatch, "riscv64")
    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  mode: exec_only\n", encoding="utf-8")
    with pytest.raises(ValueError, match="architecture.*riscv64"):
        load_config(yml, scenario="osworld")


def test_osworld_explicit_pool_bypasses_architecture_selection(tmp_path, monkeypatch):
    from bench_core.bench import load_config

    _mock_machine(monkeypatch, "riscv64")
    pool = tmp_path / "custom"
    pool.mkdir()
    yml = tmp_path / "replay.yaml"
    yml.write_text(f"workflow_type: replay\nreplay:\n  trajectory_dir: {pool.as_posix()}\n", encoding="utf-8")
    config, _ = load_config(yml, scenario="osworld")
    assert config.workflow_config.replay_trajectory_dir == pool.as_posix()
    assert config.workflow_config.replay_template_manifest is None


def test_scenario_checks_selected_architecture_pool_exists(tmp_path, monkeypatch):
    from bench_core import bench_cli

    dataset = tmp_path / "native" / "traces"
    (dataset / "replays-x86").mkdir(parents=True)
    (dataset / "image-map.json").write_text("{}", encoding="utf-8")
    (dataset / "dataset.yaml").write_text(
        "trajectory_dirs:\n  arm64: replays-arm\n  x86: replays-x86\n", encoding="utf-8"
    )
    monkeypatch.setenv(scenario_module.ARTIFACTS_ROOT_ENV, str(tmp_path))
    _mock_machine(monkeypatch, "aarch64")
    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\n", encoding="utf-8")
    with pytest.raises(ValueError, match="replays-arm"):
        bench_cli.load_config(yml, scenario="native")


@pytest.mark.parametrize("directory", ["../outside", "/absolute", "nested/replays", None, 42])
def test_scenario_rejects_invalid_architecture_pool_directory(tmp_path, monkeypatch, directory):
    import yaml

    from bench_core import bench_cli

    dataset = tmp_path / "custom" / "traces"
    dataset.mkdir(parents=True)
    (dataset / "dataset.yaml").write_text(yaml.safe_dump({"trajectory_dirs": {"arm64": directory}}), encoding="utf-8")
    (dataset / "image-map.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv(scenario_module.ARTIFACTS_ROOT_ENV, str(tmp_path))
    _mock_machine(monkeypatch, "aarch64")
    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\n", encoding="utf-8")
    with pytest.raises(ValueError, match="relative directory name"):
        bench_cli.load_config(yml, scenario="custom")


@pytest.mark.parametrize("mapping", ["replays", []])
def test_scenario_rejects_invalid_architecture_mapping(tmp_path, monkeypatch, mapping):
    import yaml

    from bench_core import bench_cli

    dataset = tmp_path / "custom" / "traces"
    dataset.mkdir(parents=True)
    (dataset / "dataset.yaml").write_text(yaml.safe_dump({"trajectory_dirs": mapping}), encoding="utf-8")
    monkeypatch.setenv(scenario_module.ARTIFACTS_ROOT_ENV, str(tmp_path))
    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\n", encoding="utf-8")
    with pytest.raises(ValueError, match="trajectory_dirs must map architectures"):
        bench_cli.load_config(yml, scenario="custom")


def test_load_config_explicit_trajectory_dir_wins_over_scenario(tmp_path):
    from bench_core.bench import load_config

    pool = tmp_path / "custom-pool"
    pool.mkdir()
    yml = tmp_path / "replay.yaml"
    yml.write_text(
        f"workflow_type: replay\nreplay:\n  trajectory_dir: {pool.as_posix()}\n  mode: lifecycle\n",
        encoding="utf-8",
    )
    # The scenario dir need not exist: the explicit pool is the escape hatch and
    # no recording conditions can be applied from a missing dataset.
    config, raw = load_config(yml, scenario="no-such-scenario")
    assert config.workflow_config.replay_trajectory_dir == pool.as_posix()
    assert config.workflow_config.replay_template_manifest is None
    assert config.workflow_config.replay_workdir == "/"
    assert "scenario" not in raw["replay"]  # nothing was applied


def test_load_config_explicit_trajectory_dir_warns_when_scenario_given(tmp_path, caplog):
    from bench_core.bench import load_config

    pool = tmp_path / "custom-pool"
    pool.mkdir()
    yml = tmp_path / "replay.yaml"
    yml.write_text(
        f"workflow_type: replay\nreplay:\n  trajectory_dir: {pool.as_posix()}\n  mode: lifecycle\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        load_config(yml, scenario="swe-bench")
    assert "trajectory_dir" in caplog.text and "recording conditions" in caplog.text
    assert "workdir='/testbed'" in caplog.text


def test_load_config_explicit_pool_applies_scenario_recording_conditions(tmp_path):
    """An explicit pool overrides only the pointers; swe-bench's /testbed workdir
    and bootstrap still apply, otherwise later steps run at the provider's root."""
    from bench_core.bench import load_config

    pool = tmp_path / "custom-pool"
    pool.mkdir()
    yml = tmp_path / "replay.yaml"
    yml.write_text(
        f"workflow_type: replay\nreplay:\n  trajectory_dir: {pool.as_posix()}\n  mode: lifecycle\n",
        encoding="utf-8",
    )
    config, raw = load_config(yml, scenario="swe-bench")
    rc = config.workflow_config
    assert rc.replay_trajectory_dir == pool.as_posix()  # explicit pool wins
    assert rc.replay_template_manifest is None
    assert rc.replay_workdir == "/testbed"
    assert rc.replay_workdir_bootstrap_steps == 1
    assert rc.replay_workdir_real_dir is True
    assert raw["replay"]["scenario"] == "swe-bench"


def test_load_config_explicit_pool_keeps_explicit_recording_keys(tmp_path):
    from bench_core.bench import load_config

    pool = tmp_path / "custom-pool"
    pool.mkdir()
    yml = tmp_path / "replay.yaml"
    yml.write_text(
        "workflow_type: replay\nreplay:\n"
        f"  trajectory_dir: {pool.as_posix()}\n"
        "  workdir: /workspace\n"
        "  workdir_bootstrap_steps: 0\n",
        encoding="utf-8",
    )
    rc = load_config(yml, scenario="swe-bench")[0].workflow_config
    assert rc.replay_workdir == "/workspace"
    assert rc.replay_workdir_bootstrap_steps == 0
    assert rc.replay_workdir_real_dir is False  # dataset real_dir dropped: bootstrap explicitly 0


def test_load_config_root_workdir_opts_out_of_scenario_recording_block(tmp_path):
    """A single root workdir key drops the dataset's coupled bootstrap/materialization
    defaults instead of tripping a validation error on a key the user never wrote."""
    from bench_core.bench import load_config

    pool = tmp_path / "custom-pool"
    pool.mkdir()
    yml = tmp_path / "replay.yaml"
    yml.write_text(
        f'workflow_type: replay\nreplay:\n  trajectory_dir: {pool.as_posix()}\n  workdir: "/"\n  mode: exec_only\n',
        encoding="utf-8",
    )
    rc = load_config(yml, scenario="swe-bench")[0].workflow_config
    assert rc.replay_workdir == "/"
    assert rc.replay_workdir_bootstrap_steps == 0
    assert rc.replay_workdir_real_dir is False


@pytest.mark.parametrize("legacy_value", [False, True])
def test_load_config_legacy_testbed_real_dir_survives_scenario_defaults(tmp_path, caplog, legacy_value):
    """The dataset must not shadow the legacy key with its new-key default:
    from_raw still maps testbed_real_dir and warns."""
    from bench_core.bench import load_config

    pool = tmp_path / "custom-pool"
    pool.mkdir()
    yml = tmp_path / "replay.yaml"
    yml.write_text(
        "workflow_type: replay\nreplay:\n"
        f"  scenario: swe-bench\n"
        f"  trajectory_dir: {pool.as_posix()}\n"
        f"  testbed_real_dir: {str(legacy_value).lower()}\n"
        "  mode: exec_only\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        rc = load_config(yml)[0].workflow_config
    assert rc.replay_workdir == "/testbed"
    assert rc.replay_workdir_bootstrap_steps == 1
    assert rc.replay_workdir_real_dir is legacy_value
    assert "testbed_real_dir" in caplog.text


def test_load_config_scenario_missing_dataset_raises(tmp_path):
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  mode: lifecycle\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no dataset directory"):
        load_config(yml, scenario="no-such-scenario")


def test_load_config_records_applied_scenario(tmp_path):
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  mode: lifecycle\n", encoding="utf-8")
    config, raw = load_config(yml)
    # The applied scenario is written back into the replay block so it reaches
    # run_summary / trial.yaml (the data axis must be recorded, not inferred).
    assert config.workflow_config.replay_scenario == "swe-bench"
    assert raw["replay"]["scenario"] == "swe-bench"


def test_load_config_scenario_missing_dataset_files_raises(tmp_path, monkeypatch):
    from bench_core.bench import load_config

    scenario = tmp_path / "broken" / "traces"
    (scenario / "replays").mkdir(parents=True)  # manifest missing
    monkeypatch.setenv(scenario_module.ARTIFACTS_ROOT_ENV, str(tmp_path))
    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  mode: lifecycle\n", encoding="utf-8")
    with pytest.raises(ValueError, match="image-map.json"):
        load_config(yml, scenario="broken")


def test_load_config_scenario_rejects_path_traversal(tmp_path):
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  mode: lifecycle\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must match"):
        load_config(yml, scenario="../etc")


def test_load_config_implicit_default_scenario_absent_warns(tmp_path, monkeypatch, caplog):
    """A run that never selected a dataset must not hard-fail on its absence
    (pre-scenario behavior: no pool, zero steps). An explicit request still does."""
    from bench_core.bench import load_config

    monkeypatch.setenv(scenario_module.ARTIFACTS_ROOT_ENV, str(tmp_path / "no-artifacts"))
    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  mode: lifecycle\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        config, _ = load_config(yml)  # implicit swe-bench, dataset absent
    assert "continuing without a scenario dataset" in caplog.text
    assert config.workflow_config.replay_scenario is None
    assert config.workflow_config.replay_trajectory_dir == "trajectories"


def test_load_config_warns_when_explicit_pool_dir_is_missing(tmp_path, caplog):
    """A stale/typo'd explicit pool must not silently replay 0 steps."""
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text(
        "workflow_type: replay\nreplay:\n  trajectory_dir: /nope/missing\n  mode: exec_only\n", encoding="utf-8"
    )
    with caplog.at_level(logging.WARNING):
        config, _ = load_config(yml)
    assert "is not a directory" in caplog.text
    assert "artifacts/<name>/traces/" in caplog.text
    assert config.workflow_config.replay_trajectory_dir == "/nope/missing"


def test_load_config_scenario_tolerates_null_replay_block(tmp_path):
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n", encoding="utf-8")  # null / empty block
    config, _ = load_config(yml, scenario="swe-bench")
    assert config.workflow_config.replay_trajectory_dir == SWE_BENCH_REPLAYS


def test_dataset_glob_falls_back_when_dataset_yaml_root_is_not_a_mapping(tmp_path):
    from bench_core.scenario import dataset_glob as _dataset_glob

    dataset_yaml = tmp_path / "dataset.yaml"
    dataset_yaml.write_text("glob: '*.json'\n", encoding="utf-8")
    assert _dataset_glob(tmp_path) == "*.json"
    for bad_root in ("- not\n- a mapping\n", "", "42\n"):
        dataset_yaml.write_text(bad_root, encoding="utf-8")
        assert _dataset_glob(tmp_path) == "*.replay.json"


def test_load_config_scenario_from_yaml_key(tmp_path):
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text("workflow_type: replay\nreplay:\n  scenario: swe-bench\n  mode: lifecycle\n", encoding="utf-8")
    config, _ = load_config(yml)
    assert config.workflow_config.replay_trajectory_dir == SWE_BENCH_REPLAYS
    assert config.workflow_config.replay_template_manifest == SWE_BENCH_MAP


def test_load_config_cli_scenario_wins_over_yaml_key(tmp_path):
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    # YAML names webarena but the CLI override is swe-bench: the CLI alone wins.
    yml.write_text("workflow_type: replay\nreplay:\n  scenario: webarena\n  mode: lifecycle\n", encoding="utf-8")
    config, _ = load_config(yml, scenario="swe-bench")
    assert config.workflow_config.replay_trajectory_dir == SWE_BENCH_REPLAYS


def test_load_config_diy_custom_pool_and_map_untouched(tmp_path):
    """The legacy DIY escape hatch stays: explicit trajectory_dir + template_manifest
    keep the pool pointers; workdir "/" opts out of the default scenario's
    recording block."""
    from bench_core.bench import load_config

    yml = tmp_path / "replay.yaml"
    yml.write_text(
        "workflow_type: replay\n"
        "replay:\n"
        "  trajectory_dir: /mnt/my-traces\n"
        "  template_manifest: /mnt/my-traces/image-map.json\n"
        '  workdir: "/"\n'
        "  mode: exec_only\n",
        encoding="utf-8",
    )
    config, _ = load_config(yml)
    assert config.workflow_config.replay_trajectory_dir == "/mnt/my-traces"
    assert config.workflow_config.replay_template_manifest == "/mnt/my-traces/image-map.json"
    assert config.workflow_config.replay_trajectory_glob == "*.replay.json"
    assert config.workflow_config.replay_workdir == "/"
    assert config.workflow_config.replay_workdir_real_dir is False


class TestRunBenchmarkReplayRoundRobin:
    def test_replay_round_robin_completes_and_writes_report(self, tmp_path):
        config = EngineConfig(
            workflow_type="replay",
            total_count=2,
            benchmark_mode="round_robin",
            round_count=1,
            round_size=2,
            round_interval=0,
            test_duration=60,
            workflow_config=ReplayConfig(
                replay_trajectory_dir=str(REPLAY_FIXTURES),
                replay_mode="exec_only",
                replay_delay_scale=0.0,
            ),
            output_dir=str(tmp_path),
            filename_prefix="rr_replay",
        )
        provider = FakeProvider(count=2)

        result = run_benchmark(config, provider)

        assert result["filepath"]
        assert os.path.isfile(result["filepath"])
        assert "Performance Report" in result["report"]
        assert "Replay Task Statistics" in result["report"]
        assert provider.cleanup_called is True
        assert provider.prepare_env_calls == 1


class TestRunBenchmarkReplayFixed:
    def test_replay_fixed_mode_completes(self, tmp_path):
        config = EngineConfig(
            workflow_type="replay",
            total_count=2,
            benchmark_mode="fixed",
            test_duration=1,
            workflow_config=ReplayConfig(
                replay_trajectory_dir=str(REPLAY_FIXTURES),
                replay_mode="exec_only",
                replay_delay_scale=0.0,
            ),
            output_dir=str(tmp_path),
            filename_prefix="fixed_replay",
        )
        provider = FakeProvider(count=2)

        result = run_benchmark(config, provider)

        assert os.path.isfile(result["filepath"])
        assert "Performance Report" in result["report"]
        assert "Replay Task Statistics" in result["report"]
        assert provider.cleanup_called is True


class _LifecycleCapableFake(FakeProvider):
    """FakeProvider that satisfies LifecycleCapable (pause/resume no-ops)."""

    def pause(self, inst):
        return None

    def resume(self, inst):
        return None


class TestRunBenchmarkReplayLifecycleStartup:
    def test_lifecycle_on_non_capable_provider_raises(self, tmp_path):
        config = EngineConfig(
            workflow_type="replay",
            total_count=1,
            benchmark_mode="fixed",
            test_duration=1,
            workflow_config=ReplayConfig(
                replay_trajectory_dir=str(REPLAY_FIXTURES),
                replay_mode="lifecycle",
                replay_delay_scale=0.0,
            ),
            output_dir=str(tmp_path),
            filename_prefix="lc_fail",
        )
        provider = FakeProvider(count=1)  # NOT LifecycleCapable
        with pytest.raises(ValueError, match="LifecycleCapable"):
            run_benchmark(config, provider)

    def test_lifecycle_on_capable_fake_resolves_and_runs(self, tmp_path):
        config = EngineConfig(
            workflow_type="replay",
            total_count=1,
            benchmark_mode="fixed",
            test_duration=1,
            workflow_config=ReplayConfig(
                replay_trajectory_dir=str(REPLAY_FIXTURES),
                replay_mode=None,  # sentinel -> resolve to provider default
                replay_delay_scale=0.0,
            ),
            output_dir=str(tmp_path),
            filename_prefix="lc_resolve",
        )
        provider = _LifecycleCapableFake(count=1)
        # default_replay_mode is exec_only (inherited) -> resolves to exec_only,
        # so lifecycle validation passes and the run completes.
        result = run_benchmark(config, provider)
        assert "Replay Task Statistics" in result["report"]
        assert config.workflow_config.replay_mode == "exec_only"  # resolved from provider default


def test_build_arg_parser_includes_aenv_provider():
    from bench_core.bench import build_arg_parser

    args = build_arg_parser().parse_args(["--provider", "aenv"])
    assert args.provider == "aenv"


def test_provider_choices_match_roster():
    """argparse --provider choices derive from _PROVIDERS (no drift): every rostered
    name is accepted, and any other name is rejected."""
    from bench_core.bench import _PROVIDERS, build_arg_parser

    parser = build_arg_parser()
    for name in _PROVIDERS:
        assert parser.parse_args(["--provider", name]).provider == name
    with pytest.raises(SystemExit):
        parser.parse_args(["--provider", "nonexistent"])


def test_capability_hint_lists_capable_providers():
    """_capability_hint names providers implementing the Protocol, not a hardcoded name."""
    from bench_core.bench import _capability_hint
    from env_provider import EphemeralCapable, LifecycleCapable

    lifecycle = _capability_hint(LifecycleCapable)
    assert "aenv" in lifecycle
    for exec_only in ("fake", "e2b", "docker"):
        assert exec_only not in lifecycle

    ephemeral = _capability_hint(EphemeralCapable)
    assert "aenv" in ephemeral
    assert "fake" in ephemeral  # FakeProvider implements create_one/kill_one
    assert "e2b" not in ephemeral
    assert "docker" not in ephemeral


def test_load_config_replay_yaml_has_aenv_block():
    from bench_core.bench import load_config

    config, raw = load_config("config/common/replay.yaml")
    assert "aenv" in raw
    assert raw["aenv"]["env"]["E2B_API_URL"] == "http://127.0.0.1:8000"
    # replay.yaml sets mode explicitly (lifecycle 1:1 baseline).
    assert raw["replay"]["mode"] == "lifecycle"
