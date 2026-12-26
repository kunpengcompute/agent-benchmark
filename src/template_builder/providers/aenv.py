"""AENV template provisioning phases (shared by aenv and aenv-go)."""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Mapping, Sequence
from typing import Any

from template_builder.contracts import BuildContext, PhaseOutcome, TemplateCase
from template_builder.providers.network import pull_ref
from template_builder.runner import generic_handlers

logger = logging.getLogger(__name__)

PHASES = ("pull", "tag", "push", "aenv")
DEFAULT_PHASES = PHASES
# Without a scenario there is no target prefix yet. Still probe both executables.
CONFIG_ONLY_VALIDATION_PHASES: tuple[str, ...] = ()
BUILD_PHASE = "aenv"
DEFAULTS: dict[str, Any] = {"registry": None, "pull_registry": None, "cpu": 2, "memory": 4096, "timeout": 1800}


def scenario_defaults(scenario: str) -> dict[str, Any]:
    return {"registry": f"127.0.0.1:5000/{scenario}"}


def add_cli_options(parser) -> None:
    return None


def validate_options(options: Mapping[str, Any]) -> list[str]:
    return validate_phases(options, DEFAULT_PHASES)


def needs_registry(options: Mapping[str, Any], phases: Sequence[str]) -> bool:
    return bool({"tag", "push", BUILD_PHASE}.intersection(phases))


def validate_phases(options: Mapping[str, Any], phases: Sequence[str]) -> list[str]:
    from template_builder.providers.common import validate

    nullable = ("cpu", "memory") if needs_registry(options, phases) else ("cpu", "memory", "registry")
    return validate(options, DEFAULTS, nullable)


def preflight(cases: list[TemplateCase], ctx: BuildContext) -> list[str]:
    problems = []
    for executable in ("docker", "aenv"):
        if executable == "aenv" and BUILD_PHASE not in ctx.phases:
            continue
        if executable == "docker" and not set(ctx.phases) - {BUILD_PHASE}:
            continue
        if shutil.which(executable) is None:
            problems.append(f"required command not found: {executable}")
    return problems


def _parse_template_states(record_stdout: str) -> dict[str, str]:
    records = json.loads(record_stdout)
    if not isinstance(records, list):
        raise ValueError("Unexpected AENV template list format (expected JSON array)")
    states: dict[str, str] = {}
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Unexpected AENV template record")
        names = record.get("names")
        status = record.get("buildStatus")
        if (
            not isinstance(names, list)
            or not all(isinstance(name, str) for name in names)
            or not isinstance(status, str)
        ):
            raise ValueError("AENV template records require names and buildStatus")
        for name in names:
            states[name] = "ambiguous" if name in states else status
    return states


def list_templates(ctx: BuildContext) -> dict[str, str]:
    result = ctx.runner.run(["aenv", "template", "list", "--output", "json"], capture=True, timeout=60)
    if result.returncode != 0:
        raise ValueError(f"aenv template list failed: {result.stderr[-400:]}")
    return _parse_template_states(result.stdout)


def prepare(cases: list[TemplateCase], ctx: BuildContext) -> list[str]:
    if BUILD_PHASE not in ctx.phases:
        return []
    problems: list[str] = []
    try:
        states = list_templates(ctx)
    except ValueError as exc:
        return [f"cannot query AENV templates: {exc}"]
    ctx.provider_state = {"states": states}
    conflicts = [
        f"{case.template} ({states[case.template]})"
        for case in cases
        if case.template in states and states[case.template] != "ready"
    ]
    if conflicts:
        problems.append(
            "AENV templates exist with non-ready status; resolve them in AENV before retrying: " + ", ".join(conflicts)
        )
    return problems


def aenv_build(case: TemplateCase, ctx: BuildContext) -> PhaseOutcome:
    states = (ctx.provider_state or {}).get("states", {})
    status = states.get(case.template)
    if status == "ready":
        if ctx.force:
            logger.warning(
                "existing ready template %s reused, not rebuilt; remove it in AENV to rebuild",
                case.template,
            )
        return PhaseOutcome(2)
    if status is not None:
        return PhaseOutcome(1, error=f"template exists with status {status!r}; resolve it in AENV")
    options = ctx.options
    command = [
        "aenv",
        "pull",
        pull_ref(ctx.target(case), options),
        "--name",
        case.template,
        "--timeout",
        str(options["timeout"]),
    ]
    if options.get("cpu") is not None:
        command += ["--cpu", str(options["cpu"])]
    if options.get("memory") is not None:
        command += ["--memory", str(options["memory"])]
    result = ctx.runner.run(command, log_path=None if ctx.dry_run else ctx.log_path(case))
    if result.returncode != 0:
        return PhaseOutcome(1, error=result.stderr[-400:] or f"aenv pull exited {result.returncode}")
    return PhaseOutcome(0)


def _unless_ready(handler):
    def run(case, ctx):
        states = (ctx.provider_state or {}).get("states", {})
        if BUILD_PHASE in ctx.phases and not ctx.force and states.get(case.template) == "ready":
            return PhaseOutcome(2)
        return handler(case, ctx)

    return run


HANDLERS = {name: _unless_ready(handler) for name, handler in generic_handlers().items()}
HANDLERS["aenv"] = aenv_build
COMMANDS = ()
