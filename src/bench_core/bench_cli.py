"""CLI entry for the host-agnostic benchmark engine.

Split out of :mod:`bench_core.bench` so the spine (``run_benchmark``) stays
importable without argparse. Installed as the ``bench-core`` console script.
"""
from __future__ import annotations

import argparse
import importlib
import logging
import platform
import re
import time
from pathlib import Path
from typing import Any

from bench_core.bench import _PROVIDERS, run_benchmark
from bench_core.config import EngineConfig
from bench_core.task_runner.replay import ReplayConfig
from bench_core.utils import setup_logging
from env_provider import EnvironmentProvider

logger = logging.getLogger(__name__)


def load_config(
    path: str | Path,
    *,
    workflow_type_override: str | None = None,
    scenario: str | None = None,
) -> tuple[EngineConfig, dict[str, Any]]:
    """Load an :class:`EngineConfig` from a YAML file (unified schema).

    Reads the shared stress sections via :meth:`EngineConfig.from_raw`, so the
    engine picks up ``create_batch`` / ``test`` / ``browser`` / ``sandbox``
    instead of running on defaults. Returns the config plus the raw YAML dict;
    backend blocks (``e2b:`` / ``docker:``) are passed through for the provider
    to read -- the engine never reads them.

    ``workflow_type_override`` is applied to ``raw`` *before* ``from_raw`` (not
    post-hoc on the built config) so ``from_raw`` selects the right
    ``config_cls`` view; setting it on the built config later would leave the
    typed view bound to the YAML's workflow (RFC 0002 P2-1).

    ``scenario`` selects the replay dataset under ``artifacts/<scenario>/traces/``; the
    trajectory pool + template map are derived from it when the YAML omits them
    (see :func:`_apply_scenario_override`). Precedence: the CLI ``--scenario``
    flag, else the ``replay.scenario`` YAML key, else ``swe-bench``.
    """
    import yaml

    with open(path, encoding="utf-8") as handle:
        raw: dict[str, Any] = yaml.safe_load(handle) or {}

    if workflow_type_override is not None:
        raw["workflow_type"] = workflow_type_override
    if scenario is not None and raw.get("workflow_type") != "replay":
        logger.warning(
            f"--scenario {scenario!r} ignored: only the replay workflow has a trajectory pool "
            f"(workflow_type={raw.get('workflow_type')!r})"
        )
    if raw.get("workflow_type") == "replay":
        resolved, explicit = _resolve_scenario(raw, scenario)
        _apply_scenario_override(raw, resolved, explicit=explicit)
    return EngineConfig.from_raw(raw), raw


def _resolve_scenario(raw: dict[str, Any], cli_scenario: str | None) -> tuple[str, bool]:
    """Collapse the scenario sources to one value: CLI ``--scenario`` >
    the ``replay.scenario`` YAML key > the ``swe-bench`` default.

    Also reports whether someone asked for the scenario explicitly (CLI flag or
    YAML key). An implicit default may degrade to a warning when the dataset is
    absent -- a run that never selected a dataset must not fail on it.
    """
    if cli_scenario is not None:
        return cli_scenario, True
    replay = raw.get("replay")
    if isinstance(replay, dict):
        yaml_scenario = replay.get("scenario")
        if isinstance(yaml_scenario, str) and yaml_scenario:
            return yaml_scenario, True
    return "swe-bench", False


# artifacts/ ships with the checkout, one directory per scenario
# (``artifacts/<scenario>/{traces,images,README.md}``). Anchor it to the repo
# root (this file lives in src/bench_core/) so the dataset resolves identically
# from any working directory; a pip-installed package carries no traces, and
# there the explicit replay.trajectory_dir is the supported path.
SCENARIOS_ROOT = Path(__file__).resolve().parents[2] / "artifacts"

# A scenario names a dataset directory, nothing else: no separators, no ``..``,
# no absolute paths (build_template.py applies the same rule to image tags).
_SCENARIO_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def _scenario_traces_dir(scenario: str) -> Path:
    """The replay dataset directory of one scenario: ``artifacts/<scenario>/traces/``."""
    return SCENARIOS_ROOT / scenario / "traces"


def _dataset_metadata(scenario_dir: Path) -> dict[str, Any]:
    """Read optional dataset metadata; malformed or absent metadata uses defaults."""
    import yaml

    try:
        meta_doc = yaml.safe_load((scenario_dir / "dataset.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return meta_doc if isinstance(meta_doc, dict) else {}


def _dataset_glob(scenario_dir: Path) -> str:
    """``glob`` from ``artifacts/<scenario>/traces/dataset.yaml``; fallback default."""
    default = "*.replay.json"
    dataset_glob = _dataset_metadata(scenario_dir).get("glob")
    return dataset_glob if isinstance(dataset_glob, str) and dataset_glob else default


def _dataset_trajectory_dir(scenario_dir: Path) -> Path:
    """Select an optional native-architecture pool, otherwise use ``replays/``."""
    directories = _dataset_metadata(scenario_dir).get("trajectory_dirs")
    if directories is None:
        return scenario_dir / "replays"
    if not isinstance(directories, dict):
        raise ValueError(f"{scenario_dir}/dataset.yaml: trajectory_dirs must map architectures to directory names")
    machine = platform.machine().lower()
    architecture = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x86", "amd64": "x86"}.get(machine, machine)
    if architecture not in directories:
        raise ValueError(f"replay scenario {scenario_dir.name!r} has no trajectory directory for architecture {machine!r}")
    directory = directories[architecture]
    if not isinstance(directory, str) or not _SCENARIO_NAME.fullmatch(directory):
        raise ValueError(f"{scenario_dir}/dataset.yaml: trajectory_dirs values must be a single relative directory name")
    return scenario_dir / directory


def _scenario_dataset_problem(scenario: str) -> str | None:
    """Why ``scenario`` cannot serve as a dataset, or None when it can.

    Checked once here, at resolution time: the selected trajectory pool and the
    manifest (``image-map.json``) are what the loader needs, and failing now
    (with the available scenarios) beats a later ``not readable at ...`` from
    ``load_pool`` or -- worse -- a silently empty pool that replays 0 steps.
    """
    scenario_dir = _scenario_traces_dir(scenario)
    if not scenario_dir.is_dir():
        available = (
            sorted(p.name for p in SCENARIOS_ROOT.iterdir() if _scenario_traces_dir(p.name).is_dir())
            if SCENARIOS_ROOT.is_dir()
            else []
        )
        return (
            f"replay scenario {scenario!r} has no dataset directory under "
            f"{SCENARIOS_ROOT.as_posix()}/<scenario>/traces/; "
            f"available: {available}. Omit --scenario (default swe-bench) or set "
            "replay.trajectory_dir in the config to override."
        )
    trajectory_dir = _dataset_trajectory_dir(scenario_dir)
    missing = []
    if not trajectory_dir.is_dir():
        missing.append(trajectory_dir.name + "/")
    if not (scenario_dir / "image-map.json").is_file():
        missing.append("image-map.json")
    if missing:
        return (
            f"replay scenario {scenario!r} is missing {', '.join(missing)} under {scenario_dir.as_posix()}/; "
            "a dataset dir needs a trajectory pool directory and image-map.json (trajectory -> template), "
            "or set replay.trajectory_dir explicitly for a custom pool."
        )
    return None


# dataset.yaml may tune only recording-condition knobs: the scenario is a data
# axis; mode/profile settings stay in the shared config.
_SCENARIO_REPLAY_KEYS = frozenset({"workdir", "workdir_bootstrap_steps", "workdir_real_dir"})


def _dataset_replay_defaults(scenario_dir: Path) -> dict[str, Any]:
    """Scenario-specific ``replay:`` knobs from ``dataset.yaml`` (e.g. swe-bench's
    ``workdir: /testbed`` + hardlink bootstrap). Applied with ``setdefault``:
    an explicit config value always wins."""
    defaults = _dataset_metadata(scenario_dir).get("replay")
    if defaults is None:
        return {}
    if not isinstance(defaults, dict):
        raise ValueError(f"{scenario_dir}/dataset.yaml: replay must be a mapping")
    unknown = set(defaults) - _SCENARIO_REPLAY_KEYS
    if unknown:
        raise ValueError(
            f"{scenario_dir}/dataset.yaml: replay supports only "
            f"{', '.join(sorted(_SCENARIO_REPLAY_KEYS))}, got {', '.join(sorted(unknown))}"
        )
    return defaults


def _apply_scenario_override(raw: dict[str, Any], scenario: str, *, explicit: bool) -> None:
    """Point the replay trajectory pool + template map at a dataset scenario.

    ``artifacts/<scenario>/traces/`` owns the trajectory pool (``replays/`` by default), the
    authoritative trajectory->template map (``image-map.json``) and the dataset
    metadata (``dataset.yaml``, ``glob:``, optional ``trajectory_dirs:`` by architecture
    and an optional ``replay:`` block of scenario-specific replay knobs applied
    beneath the config).
    An explicit ``replay.trajectory_dir`` overrides only the pool pointers
    (custom-pool escape hatch); the scenario's recording-condition defaults
    still apply beneath the config when its dataset metadata is readable,
    except that a config naming a root ``workdir`` (or ``workdir_bootstrap_steps:
    0``) opts out of the coupled bootstrap/materialization defaults.
    Otherwise every replay pointer key derives from the scenario, as absolute
    paths so a config authored here stays valid from any working directory. The
    resolved scenario is written back to ``replay.scenario`` so the trial YAML,
    ``run_summary.json`` and the sweep report record which dataset was measured
    (results from different datasets must never look like one series). Scenario
    is a *data* axis, not a config axis: mode profiles (lifecycle / exec_only /
    exec_ephemeral) stay shared across scenarios; only the dataset pointers and
    the scenario's own recording-condition knobs vary.
    """
    replay = raw.get("replay")
    if not isinstance(replay, dict):  # absent or null `replay:` block -> empty pool override
        replay = {}
        raw["replay"] = replay
    explicit_pool = "trajectory_dir" in replay
    if explicit_pool:
        # The pool pointer is the config's, but the recording conditions are the
        # dataset's. A renamed/mistyped dir silently replays 0 steps -- surface
        # it without overriding the choice.
        pool = Path(str(replay["trajectory_dir"]))
        if not pool.is_dir():
            logger.warning(
                f"replay.trajectory_dir {str(pool)!r} is not a directory; the pool will be empty "
                "(0 steps replayed). Point it at an existing pool, or drop the key to use a scenario. "
                "If it predates the per-scenario layout, use --scenario <name> "
                "(the pool now lives under artifacts/<name>/traces/)."
            )
    if not _SCENARIO_NAME.match(scenario):
        if explicit_pool:
            logger.warning(
                f"replay scenario {scenario!r} must match {_SCENARIO_NAME.pattern}; "
                "the explicit replay.trajectory_dir is used and scenario recording defaults are skipped"
            )
            return
        raise ValueError(
            f"replay scenario {scenario!r} must match {_SCENARIO_NAME.pattern} "
            "(it names a directory under artifacts/, so no path separators)"
        )
    scenario_dir = _scenario_traces_dir(scenario)
    if scenario_dir.is_dir():
        # Recording conditions (workdir / bootstrap / materialization) describe
        # how the traces were recorded, so they follow the scenario even when
        # the pool pointer is explicit. The config still wins key-by-key, but
        # the coupled workdir block is opted out as a unit when the config
        # names a root workdir or disables the bootstrap step (one key drops
        # the scenario's /testbed assumptions for a custom pool).
        defaults = _dataset_replay_defaults(scenario_dir)
        if "testbed_real_dir" in replay and "workdir_real_dir" not in replay:
            # The legacy alias owns the knob; ReplayConfig.from_raw maps it and
            # warns, so the dataset must not shadow it with its new-key default.
            defaults.pop("workdir_real_dir", None)
        if replay.get("workdir") in {"", "/"}:
            defaults.pop("workdir_bootstrap_steps", None)
            defaults.pop("workdir_real_dir", None)
        elif replay.get("workdir_bootstrap_steps") == 0:
            defaults.pop("workdir_real_dir", None)
        applied = {}
        for key, value in defaults.items():
            if key not in replay:
                replay[key] = value
                applied[key] = value
        if explicit_pool:
            conditions = (
                ", ".join(f"{key}={value!r}" for key, value in applied.items())
                if applied
                else "none (config overrides the dataset defaults, or the dataset declares none)"
            )
            logger.warning(
                f"replay scenario {scenario!r}: the config sets replay.trajectory_dir explicitly, "
                f"so the pool comes from the config; the scenario's recording conditions applied: "
                f"{conditions}. Set replay.workdir (e.g. '/' for traces without a bootstrapped "
                "workdir) to override."
            )
    elif explicit_pool:
        logger.warning(
            f"replay scenario {scenario!r} has no dataset metadata under {scenario_dir.as_posix()}; "
            "replay.workdir / workdir_bootstrap_steps are not applied (the explicit "
            "replay.trajectory_dir wins and the provider default cwd applies)."
        )
    if explicit_pool:
        if scenario_dir.is_dir():
            replay["scenario"] = scenario
        return
    problem = _scenario_dataset_problem(scenario)
    if problem is not None:
        if explicit:
            raise ValueError(problem)
        # Implicit default with no bundled dataset (a pip install, or a CWD
        # outside the checkout before the anchor above): keep the pre-scenario
        # behavior -- no pool, zero steps -- instead of failing a run that never
        # asked for a dataset.
        logger.warning(f"{problem} -- continuing without a scenario dataset (every sandbox replays 0 steps)")
        return
    replay.setdefault("trajectory_dir", _dataset_trajectory_dir(scenario_dir).as_posix())
    replay.setdefault("template_manifest", (scenario_dir / "image-map.json").as_posix())
    replay.setdefault("trajectory_glob", _dataset_glob(scenario_dir))
    replay["scenario"] = scenario


def _apply_monitor_override(config: EngineConfig, args) -> None:
    """Apply --vm-monitor / --no-vm-monitor CLI overrides to config.monitor.enabled."""
    if getattr(args, "no_vm_monitor", False):
        config.monitor.enabled = "false"
    elif getattr(args, "vm_monitor", "auto") != "auto":
        config.monitor.enabled = args.vm_monitor


def _stamp_e2b_family_flag(raw: dict[str, Any], provider: str, *, key: str, value: Any, flag: str) -> None:
    """Stamp a boolean knob into e2b/aenv/aenv_go provider YAML blocks.

    ``aenv-go`` merges ``aenv_go:`` over ``aenv:`` key-by-key, so an explicit
    value in ``aenv_go:`` would win if only ``aenv:`` were patched. Stamp both
    blocks for aenv-go; e2b/aenv only need their own.
    """
    if provider not in ("aenv", "aenv-go", "e2b"):
        logger.warning(
            "%s applies only to aenv/aenv-go/e2b providers (got %s); ignoring",
            flag,
            provider,
        )
        return
    if provider == "e2b":
        raw.setdefault("e2b", {})[key] = value
        return
    raw.setdefault("aenv", {})[key] = value
    if provider == "aenv-go":
        raw.setdefault("aenv_go", {})[key] = value


def _apply_no_internet_override(raw: dict[str, Any], provider: str) -> None:
    """Stamp ``allow_internet_access: false`` into provider YAML blocks for ``--no-internet``."""
    _stamp_e2b_family_flag(raw, provider, key="allow_internet_access", value=False, flag="--no-internet")


def _apply_dns_fail_fast_override(raw: dict[str, Any], provider: str) -> None:
    """Stamp ``dns_fail_fast: true`` into provider YAML blocks for ``--dns-fail-fast``."""
    _stamp_e2b_family_flag(raw, provider, key="dns_fail_fast", value=True, flag="--dns-fail-fast")


def build_arg_parser() -> argparse.ArgumentParser:
    """Host-agnostic CLI. Provider packages add their own flags on top."""
    parser = argparse.ArgumentParser(description="Host-agnostic benchmark engine")
    parser.add_argument("--config", help="YAML config path")
    parser.add_argument("--provider", default="fake", choices=list(_PROVIDERS))
    parser.add_argument(
        "--log-level",
        default="info",
        choices=["debug", "info", "warning"],
        help="root log level (default info; debug also surfaces per-step " "stderr for non-zero exits)",
    )
    parser.add_argument("-n", "--total-count", type=int)
    parser.add_argument("--workflow-type", choices=["browser", "coding", "document", "replay"])
    parser.add_argument(
        "--scenario",
        help="replay dataset scenario under artifacts/<scenario>/traces/ (default swe-bench; "
        "alternatively set replay.scenario: in the config -- the CLI alone wins). "
        "Resolves replay.trajectory_dir / template_manifest / trajectory_glob when "
        "the YAML omits them (an explicit replay.trajectory_dir overrides the pointers; "
        "the scenario's recording conditions still apply).",
    )
    parser.add_argument("-bm", "--benchmark-mode", choices=["fixed", "round_robin"])
    parser.add_argument("--round-count", type=int)
    parser.add_argument("--round-size", type=int)
    parser.add_argument("--test-duration", type=int)
    parser.add_argument("--benchmark-percent", type=float)
    parser.add_argument("--create-only", action="store_true")
    parser.add_argument("--detect", action="store_true")
    parser.add_argument("--warmup-only", action="store_true")
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="list + kill all existing sandboxes (teardown of a prior "
        "--create-only/--detect run that left them running), then exit",
    )
    parser.add_argument("-o", "--output-dir")
    parser.add_argument(
        "--report-format",
        choices=["txt", "xlsx", "both"],
        default=None,
        help="report output format (default: txt; xlsx/both add an openpyxl workbook)",
    )
    parser.add_argument(
        "--vm-monitor",
        choices=["auto", "true", "false"],
        default="auto",
        help="Override vm_monitor auto-enable: auto (default, by provider vmm_type), true, false.",
    )
    parser.add_argument(
        "--no-vm-monitor",
        action="store_true",
        help="Short-circuit vm_monitor off (overrides --vm-monitor and YAML).",
    )
    parser.add_argument(
        "--no-internet",
        action="store_true",
        help="Create sandboxes with allow_internet_access=false (AENV/aenv-go offline "
        "network stress; control-plane exec unchanged).",
    )
    parser.add_argument(
        "--dns-fail-fast",
        action="store_true",
        help="Rewrite /etc/resolv.conf to 127.0.0.1 in each new sandbox so offline DNS "
        "lookups fail immediately (pair with --no-internet; aenv/aenv-go/e2b only).",
    )
    return parser


def _build_provider(name: str, config: EngineConfig, raw_config: dict[str, Any]) -> EnvironmentProvider:
    """Construct a provider by name.

    All providers live as submodules of ``env_provider`` (``e2b``, ``docker``,
    ``fake``, ``aenv``) and are lazy-imported here -- the engine never imports a
    backend statically, so the layering rule (bench_core must not import
    e2b_bench / docker_bench) holds. ``env_provider``'s contract stays
    SDK-free; loading a provider submodule is what pulls in that backend's SDK.

    The name set is shared with ``_PROVIDERS`` (argparse choices + capability
    hint); keep the two in sync -- see CLAUDE.md "Adding a new provider".
    """
    if name == "fake":
        from env_provider.fake import FakeProvider

        return FakeProvider(count=config.total_count)
    if name == "e2b":
        from env_provider.e2b import build_provider
    elif name == "docker":
        from env_provider.docker import build_provider
    elif name == "aenv":
        from env_provider.aenv import build_provider
    elif name == "aenv-go":
        from env_provider.aenv_go import build_provider
    elif name == "cubesandbox":
        from env_provider.cubesandbox import build_provider
    elif name == "sandboxsched":
        from env_provider.sandboxsched import build_provider
    elif name == "agentsandbox":
        from env_provider.agentsandbox import build_provider
    else:
        raise ValueError(f"Unknown provider: {name}")
    return build_provider(config, raw_config)


def main() -> None:
    """CLI entry point (host-agnostic smoke via ``--provider fake``)."""
    args = build_arg_parser().parse_args()
    setup_logging(level=getattr(logging, args.log_level.upper()))

    if args.config:
        config, raw = load_config(
            args.config, workflow_type_override=args.workflow_type or None, scenario=args.scenario
        )
    else:
        config, raw = EngineConfig(), {}
        if args.workflow_type:
            # No --config path skips from_raw, so the typed view is not built; apply
            # the override directly (degenerate -- a real run uses --config).
            config.workflow_type = args.workflow_type

    # CLI overrides (only when explicitly set).
    if args.total_count is not None:
        config.total_count = args.total_count
    if args.benchmark_mode:
        config.benchmark_mode = args.benchmark_mode
    if args.round_count is not None:
        config.round_count = args.round_count
    if args.round_size is not None:
        config.round_size = args.round_size
    if args.test_duration is not None:
        config.test_duration = args.test_duration
    if args.benchmark_percent is not None:
        config.benchmark_percent = args.benchmark_percent
    if args.create_only:
        config.create_only = True
    if args.detect:
        config.detect_existing = True
    if args.warmup_only:
        config.warmup_only = True
    if args.cleanup:
        config.cleanup_only = True
    if args.output_dir:
        config.output_dir = args.output_dir
    if args.report_format:
        config.report_format = args.report_format
    if getattr(args, "no_internet", False):
        _apply_no_internet_override(raw, args.provider)
    if getattr(args, "dns_fail_fast", False):
        _apply_dns_fail_fast_override(raw, args.provider)
    _apply_monitor_override(config, args)

    # Stamp each run into its own subdir so the log, lifecycle series, report,
    # and vm_monitor outputs never overwrite a previous run (mirrors the
    # runs/<name>-<timestamp>/ layout). Applies to every workflow; the report
    # filename's own timestamp becomes redundant but harmless.
    run_stamp = time.strftime("%Y%m%d-%H%M%S")
    config.output_dir = str(Path(config.output_dir) / f"{config.filename_prefix}_{run_stamp}")

    # Attach a file handler once config (and CLI overrides) are resolved.
    # Stdout stays plaintext for live tailing; JSON lines go to the file only
    # for the lifecycle replay mode.
    log_dir = Path(config.output_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = str(log_dir / f"{config.filename_prefix}.log")
    setup_logging(
        level=getattr(logging, args.log_level.upper()),
        log_path=log_path,
        json_lines=isinstance(config.workflow_config, ReplayConfig)
        and config.workflow_config.replay_mode == "lifecycle",
    )

    provider = _build_provider(args.provider, config, raw)
    run_benchmark(config, provider)


if __name__ == "__main__":
    main()
