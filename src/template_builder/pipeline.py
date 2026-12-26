from __future__ import annotations

import logging
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace

from template_builder.contracts import BuildContext, PhaseOutcome, TemplateCase
from template_builder.providers.network import proxy_secrets
from template_builder.runner import generic_handlers, redact

logger = logging.getLogger(__name__)


@dataclass
class Failure:
    phase: str
    error: str
    log_path: str | None = None


@dataclass
class RunSummary:
    statuses: dict[str, str]
    failures: dict[str, Failure] = field(default_factory=dict)
    planned: bool = False


def validate_provider_contract(module) -> None:
    phases = getattr(module, "PHASES", None)
    if not isinstance(phases, tuple) or not phases:
        raise ValueError("provider module requires a non-empty PHASES tuple")
    defaults = getattr(module, "DEFAULT_PHASES", None)
    if not isinstance(defaults, tuple) or not set(defaults) <= set(phases):
        raise ValueError(f"provider DEFAULT_PHASES must be a subset of PHASES {phases}")
    build_phase = getattr(module, "BUILD_PHASE", None)
    if build_phase not in phases:
        raise ValueError(f"provider BUILD_PHASE {build_phase!r} must be in PHASES {phases}")
    handlers = dict(getattr(module, "HANDLERS", {}) or {})
    generic = generic_handlers()
    merged = {**generic, **handlers}
    missing = [phase for phase in phases if not callable(merged.get(phase))]
    if missing:
        raise ValueError(f"provider phases without a handler: {missing}")


def _normalize(value) -> PhaseOutcome:
    if isinstance(value, PhaseOutcome) and type(value.code) is int and value.code in (0, 1, 2):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1, 2):
        return PhaseOutcome(value)
    return PhaseOutcome(1, error=f"invalid handler result: {value!r}")


def _invoke(handler, case: TemplateCase, ctx: BuildContext) -> tuple[PhaseOutcome, float]:
    start = time.monotonic()
    try:
        outcome = _normalize(handler(case, ctx))
    except subprocess.CalledProcessError as exc:
        detail = redact(exc.stderr or "", proxy_secrets(ctx.options))[-400:] or f"see {ctx.log_path(case)}"
        outcome = PhaseOutcome(1, error=f"{exc.cmd[0]} exited {exc.returncode}: {detail}")
    except Exception as exc:  # noqa: BLE001 - per-case fail-soft
        outcome = PhaseOutcome(1, error=f"{type(exc).__name__}: {exc}")
    return outcome, time.monotonic() - start


def _apply_outcome(case, phase, result, ctx, failures, survived):
    outcome, elapsed = result
    if outcome.error:
        outcome = replace(outcome, error=redact(outcome.error, proxy_secrets(ctx.options)))
    ctx.record_outcome(case.template, phase, outcome)
    label = {0: "OK", 1: "FAIL", 2: "SKIP"}[outcome.code]
    message = f"{label} {case.template} [{phase}] {elapsed:.2f}s"
    logger.info("%s", message)
    if ctx.logs_dir and not ctx.dry_run and not outcome.log_path:
        try:
            path = ctx.log_path(case)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf8") as log:
                log.write(message + (f": {outcome.error}" if outcome.error else "") + "\n")
        except OSError as exc:
            logger.warning("Could not append phase log: %s", redact(str(exc)))
    if outcome.code != 1:
        survived.append(case)
    else:
        if ctx.dry_run:
            logger.error("%s: %s", case.template, outcome.error)
        failures.setdefault(
            case.template,
            Failure(phase, outcome.error, outcome.log_path or (str(ctx.log_path(case)) if ctx.logs_dir else None)),
        )


def run_pipeline(
    cases: list[TemplateCase],
    ctx: BuildContext,
    provider,
    phases: tuple[str, ...],
    *,
    jobs: int = 1,
) -> RunSummary:
    validate_provider_contract(provider)
    unknown = [phase for phase in phases if phase not in provider.PHASES]
    if unknown:
        raise ValueError(f"unknown phases {unknown}; available: {list(provider.PHASES)}")
    handlers = {**generic_handlers(), **dict(provider.HANDLERS)}
    failures: dict[str, Failure] = {}
    live = list(cases)

    for phase in phases:
        handler = handlers[phase]
        survived: list[TemplateCase] = []
        logger.info("=== %s (%d) ===", phase, len(live))
        if jobs <= 1:
            for case in live:
                result = _invoke(handler, case, ctx)
                _apply_outcome(case, phase, result, ctx, failures, survived)
        else:
            executor = ThreadPoolExecutor(max_workers=jobs)
            try:
                futures = {executor.submit(_invoke, handler, case, ctx): case for case in live}
                for future in as_completed(futures):
                    case = futures[future]
                    result = future.result()
                    _apply_outcome(case, phase, result, ctx, failures, survived)
            except KeyboardInterrupt:
                ctx.runner.cancel_all()
                executor.shutdown(wait=False, cancel_futures=True)
                raise
            finally:
                executor.shutdown(wait=True)
        logger.info("%s: %d survived, %d failed", phase, len(survived), len(live) - len(survived))
        live = survived
        if not live:
            logger.info("no surviving cases; stopping later phases")
            break

    statuses: dict[str, str] = {}
    for case in cases:
        if case.template in failures:
            statuses[case.template] = "Failed"
        elif provider.BUILD_PHASE in phases:
            outcome = ctx.outcome(case.template, provider.BUILD_PHASE)
            code = outcome.code if outcome is not None else 1
            if code == 0:
                statuses[case.template] = "Built"
            elif code == 2:
                statuses[case.template] = "Reused"
            else:
                statuses[case.template] = "Failed"
                failures.setdefault(case.template, Failure(provider.BUILD_PHASE, "no build outcome"))
        else:
            statuses[case.template] = "Updated"
    return RunSummary(statuses=statuses, failures=failures, planned=ctx.dry_run)
