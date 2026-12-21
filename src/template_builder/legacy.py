"""Argument compatibility for the old scenario-local scripts."""

import os
import shlex
import sys
from pathlib import Path

from template_builder import cli


def main(script: Path, argv: list[str]) -> int:
    scenario = script.parents[1].name
    translate_name = scenario in {"osworld", "webarena"} and any(
        arg == "--name" or arg.startswith("--name=") for arg in argv
    )
    if translate_name:
        argv = [
            arg.replace("--name", "--template", 1) if arg == "--name" or arg.startswith("--name=") else arg
            for arg in argv
        ]
    args = ["--scenario", scenario, *argv]
    print(
        f"[deprecated] {script.name} will be removed after one release. Use {shlex.join(['template-builder', *args])}",
        file=sys.stderr,
    )
    if scenario == "webarena":
        print("WebArena now requires a registry reachable by AENV (default 127.0.0.1:5000/webarena).", file=sys.stderr)
    if translate_name:
        print("--name now filters manifest entries and cannot rename templates.", file=sys.stderr)
    if not os.getenv("AGENT_BENCH_ARTIFACTS_ROOT") and not any(arg.split("=")[0] == "--artifacts-root" for arg in argv):
        args.extend(["--artifacts-root", str(script.parents[2])])
    return cli.main(args)
