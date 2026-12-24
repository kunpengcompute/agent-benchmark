"""Failure history and reproducible retry commands for template-builder."""

from __future__ import annotations

import collections
import json
import logging
import shlex
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from template_builder.contracts import BuildContext, TemplateCase
from template_builder.pipeline import RunSummary
from template_builder.providers.network import PROXY_OPTIONS
from template_builder.runner import redact

logger = logging.getLogger(__name__)
REGISTRY_HELP = (
    "Set --registry to a writable prefix reachable by the backend. Check permissions, TLS and NO_PROXY. "
    "For isolated local testing: docker run -d -p 5000:5000 --name registry registry:2"
)


def _update_failures(path, cases, phases, failures):
    from template_builder.providers.common import save_json

    try:
        previous = json.loads(path.read_text("utf8"))
        if not isinstance(previous, dict):
            raise ValueError("invalid failure history")
        previous = {name: item for name, item in previous.items() if isinstance(item, dict)}
    except FileNotFoundError:
        previous = {}
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring unreadable failure history %s (%s)", path, type(exc).__name__)
        previous = {}
    for case in cases:
        if previous.get(case.template, {}).get("phase") in phases:
            previous.pop(case.template)
    previous.update({name: vars(failure) for name, failure in failures.items()})
    if previous:
        save_json(path, previous)
    else:
        path.unlink(missing_ok=True)


def retry_command(ctx: BuildContext, raw: Mapping[str, Any], names: Collection[str], phases: Sequence[str]) -> str:
    # Preserve explicitly supplied options, including negative booleans and repeated values.
    # Let build.yaml and environment defaults resolve normally. Never copy the environment.
    args = [
        "template-builder",
        "--scenario",
        ctx.scenario,
        "--provider",
        ctx.provider,
        "--arch",
        ctx.arch,
        "--template",
        ",".join(sorted(names)),
        "--phase",
        ",".join(phases),
        "--artifacts-root",
        str(ctx.artifacts_root.resolve()),
    ]
    for key, value in raw.items():
        if key in PROXY_OPTIONS:
            continue
        if key not in ctx.options and key not in ("jobs", "mapping_out", "image"):
            continue
        flag = key.replace("_", "-")
        if isinstance(value, bool):
            args.append("--" + ("" if value else "no-") + flag)
        elif key in ("build_dir", "log_dir", "mapping_out"):
            args.extend(["--" + flag, str(Path(value).resolve())])
        else:
            for item in value if isinstance(value, list) else [value]:
                args.extend(["--" + flag, str(item)])
    return redact(shlex.join(args))


def report_summary(ctx: BuildContext, cases: list[TemplateCase], summary: RunSummary, raw: Mapping[str, Any]) -> None:
    counts = collections.Counter(summary.statuses.values())
    if ctx.logs_dir is not None:
        _update_failures(ctx.logs_dir / "failures.json", cases, ctx.phases, summary.failures)
    logger.info(
        "Built: %d; Reused: %d; Updated: %d; Failed: %d",
        counts.get("Built", 0),
        counts.get("Reused", 0),
        counts.get("Updated", 0),
        counts.get("Failed", 0),
    )
    for tpl, failure in sorted(summary.failures.items()):
        logger.error("FAILED %s [%s]: %s (log: %s)", tpl, failure.phase, failure.error, failure.log_path)
        if failure.phase == "push":
            logger.error(REGISTRY_HELP)
    if summary.failures:
        if any(key in raw for key in PROXY_OPTIONS):
            logger.warning(
                "Retry omits explicit proxy values. Restore them via the environment or CLI before retrying."
            )
        if ctx.force:
            logger.warning("Retry omits --force. Check existing jobs and images before forcing a rebuild.")
        for index, phase in enumerate(ctx.phases):
            failed = [name for name, failure in summary.failures.items() if failure.phase == phase]
            if failed:
                logger.info("Retry: %s", retry_command(ctx, raw, failed, ctx.phases[index:]))
