#!/usr/bin/env python3
"""Compatibility for the old SWE-bench CLI and its sibling profile scripts."""

import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[3]
sys.path.insert(0, str(ROOT / "src"))

try:
    from bench_core.scenario import host_arch as detect_arch
    from template_builder import legacy, scenario_manifest
    from template_builder.cli import _positive_int as positive_int
    from template_builder.runner import default_target_ref
except ImportError as exc:
    if __name__ == "__main__":
        sys.exit(f"{exc}. Run pip install -e . (requires PyYAML)")
    raise

__all__ = ["detect_arch", "positive_int", "load_cases"]


def load_cases(arch, registry):
    return [
        {
            "replay": case.replays[0],
            "name": case.template,
            "remote": case.remote,
            "target": default_target_ref(case, {"registry": registry}),
        }
        for case in scenario_manifest.load_cases("swe-bench", arch, root=ROOT / "artifacts")
    ]


if __name__ == "__main__":
    sys.exit(legacy.main(SCRIPT, sys.argv[1:]))
