"""Argument compatibility for the old scenario-local scripts."""

import os
import shlex
import sys
from pathlib import Path

from template_builder import cli
from template_builder.providers.network import PROXY_OPTIONS


def _migration_args(args: list[str]) -> list[str]:
    flags = {"--" + key.replace("_", "-") for key in PROXY_OPTIONS}
    safe = []
    remaining = iter(args)
    for arg in remaining:
        flag, sep, _ = arg.partition("=")
        if flag in flags:
            if not sep:
                next(remaining, None)
            safe.extend([flag, "[redacted]"])
        else:
            safe.append(arg)
    return safe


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
    if not os.getenv("AGENT_BENCH_ARTIFACTS_ROOT") and not any(arg.split("=")[0] == "--artifacts-root" for arg in argv):
        args.extend(["--artifacts-root", str(script.parents[2])])
    print(
        f"[deprecated] {script.name} will be removed after one release. "
        f"Use {shlex.join(['template-builder', *_migration_args(args)])}",
        file=sys.stderr,
    )
    if scenario == "webarena":
        print("WebArena now requires a registry reachable by AENV (default 127.0.0.1:5000/webarena).", file=sys.stderr)
    if translate_name:
        print("--name now filters manifest entries and cannot rename templates.", file=sys.stderr)
    return cli.main(args)
