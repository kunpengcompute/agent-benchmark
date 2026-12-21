"""Runtime scenario contract shared by bench_core and template_builder.

Anchors the ``artifacts/<scenario>/traces/`` layout, ``dataset.yaml`` metadata,
architecture normalization and ``image-map.json`` paths. Build-only artifacts
(``images/manifest.csv``, ``images/build.yaml``) live in
``template_builder.scenario_manifest``.
"""

from __future__ import annotations

import os
import platform
import re
from pathlib import Path
from typing import Any

ARTIFACTS_ROOT_ENV = "AGENT_BENCH_ARTIFACTS_ROOT"
SCENARIO_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_SCENARIO_REPLAY_KEYS = frozenset({"workdir", "workdir_bootstrap_steps", "workdir_real_dir"})


def _default_artifacts_root(scenario: str | None = None) -> Path:
    cwd = Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        base = candidate / "artifacts"
        if scenario is not None:
            if SCENARIO_NAME.fullmatch(scenario) and (base / scenario / "traces").is_dir():
                return base
        elif any(SCENARIO_NAME.fullmatch(p.parent.name) and p.is_dir() for p in base.glob("*/traces")):
            return base
    return SCENARIOS_ROOT


SCENARIOS_ROOT = Path(__file__).resolve().parents[2] / "artifacts"


def artifacts_root(root: Path | str | None = None, *, scenario: str | None = None) -> Path:
    """Resolve the artifacts directory: explicit > env > matching checkout > module default."""
    if root is not None:
        return Path(root)
    env_root = os.environ.get(ARTIFACTS_ROOT_ENV)
    if env_root:
        return Path(env_root)
    return _default_artifacts_root(scenario)


def normalize_arch(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Unsupported architecture {value!r} (supported: arm64, x86)")
    key = value.lower()
    mapping = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x86", "amd64": "x86", "x86": "x86"}
    if key not in mapping:
        raise ValueError(f"Unsupported architecture {value!r} (supported: arm64, x86)")
    return mapping[key]


def host_arch() -> str:
    # Python 3.11 platform.machine() launches cmd.exe on Windows.
    if os.name == "nt":
        machine = os.getenv("PROCESSOR_ARCHITEW6432") or os.getenv("PROCESSOR_ARCHITECTURE")
        if machine:
            return normalize_arch(machine)
    return normalize_arch(platform.machine())


def scenario_dir(scenario: str, root: Path | str | None = None) -> Path:
    if not SCENARIO_NAME.fullmatch(scenario):
        raise ValueError(f"Invalid scenario {scenario!r}")
    return artifacts_root(root, scenario=scenario).resolve() / scenario


def scenario_traces_dir(scenario: str, root: Path | str | None = None) -> Path:
    return scenario_dir(scenario, root) / "traces"


def image_map_path(scenario: str, root: Path | str | None = None) -> Path:
    return scenario_traces_dir(scenario, root) / "image-map.json"


def discover_scenarios(root: Path | str | None = None) -> list[str]:
    base = artifacts_root(root)
    if not base.is_dir():
        return []
    return sorted(
        entry.name for entry in base.iterdir() if SCENARIO_NAME.fullmatch(entry.name) and (entry / "traces").is_dir()
    )


def dataset_metadata(traces_dir: Path) -> dict[str, Any]:
    import yaml

    try:
        meta_doc = yaml.safe_load((traces_dir / "dataset.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return meta_doc if isinstance(meta_doc, dict) else {}


def dataset_glob(traces_dir: Path) -> str:
    default = "*.replay.json"
    value = dataset_metadata(traces_dir).get("glob")
    return value if isinstance(value, str) and value else default


def dataset_trajectory_dir(traces_dir: Path, arch: str | None = None) -> Path:
    """Select the arch-specific pool, or ``replays/``.

    ``arch=None`` uses the host machine (runtime behavior); explicit ``arch`` is
    normalized and used for the build-side target architecture.
    """
    directories = dataset_metadata(traces_dir).get("trajectory_dirs")
    if directories is None:
        return traces_dir / "replays"
    if not isinstance(directories, dict):
        raise ValueError(f"{traces_dir}/dataset.yaml: trajectory_dirs must map architectures to directory names")
    if arch is None:
        machine = platform.machine().lower()
        architecture = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x86", "amd64": "x86"}.get(machine, machine)
        arch_label = machine
    else:
        architecture = normalize_arch(arch)
        arch_label = arch
    if architecture not in directories:
        raise ValueError(
            f"replay scenario {traces_dir.parent.name!r} has no trajectory directory for architecture {arch_label!r}"
        )
    directory = directories[architecture]
    if not isinstance(directory, str) or not SCENARIO_NAME.fullmatch(directory):
        raise ValueError(f"{traces_dir}/dataset.yaml: trajectory_dirs values must be a single relative directory name")
    return traces_dir / directory


def trajectory_dir(scenario: str, arch: str | None = None, root: Path | str | None = None) -> Path:
    return dataset_trajectory_dir(scenario_traces_dir(scenario, root), arch)


def dataset_replay_defaults(traces_dir: Path) -> dict[str, Any]:
    defaults = dataset_metadata(traces_dir).get("replay")
    if defaults is None:
        return {}
    if not isinstance(defaults, dict):
        raise ValueError(f"{traces_dir}/dataset.yaml: replay must be a mapping")
    unknown = set(defaults) - _SCENARIO_REPLAY_KEYS
    if unknown:
        raise ValueError(
            f"{traces_dir}/dataset.yaml: replay supports only "
            f"{', '.join(sorted(_SCENARIO_REPLAY_KEYS))}, got {', '.join(sorted(unknown))}"
        )
    return defaults


def scenario_dataset_problem(scenario: str, root: Path | str | None = None) -> str | None:
    """Why ``scenario`` cannot serve as a runtime dataset, or None."""
    base = artifacts_root(root, scenario=scenario)
    traces_dir = scenario_traces_dir(scenario, base)
    if not traces_dir.is_dir():
        available = discover_scenarios(base)
        return (
            f"replay scenario {scenario!r} has no dataset directory under "
            f"{base.as_posix()}/<scenario>/traces/; "
            f"available: {available}. Omit --scenario (default swe-bench) or set "
            "replay.trajectory_dir in the config to override."
        )
    trajectory = dataset_trajectory_dir(traces_dir)
    missing = []
    if not trajectory.is_dir():
        missing.append(trajectory.name + "/")
    if not (traces_dir / "image-map.json").is_file():
        missing.append("image-map.json")
    if missing:
        return (
            f"replay scenario {scenario!r} is missing {', '.join(missing)} under {traces_dir.as_posix()}/; "
            "a dataset dir needs a trajectory pool directory and image-map.json (trajectory -> template), "
            "or set replay.trajectory_dir explicitly for a custom pool."
        )
    return None
