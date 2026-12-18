from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from template_builder.contracts import BuildContext, PhaseOutcome, TemplateCase
from template_builder.pipeline import run_pipeline, validate_provider_contract
from template_builder.runner import Runner

CASES = [
    TemplateCase("t1", ("a.replay.json",), "swr/a:v1", "x86"),
    TemplateCase("t2", ("b.replay.json",), "swr/b:v1", "x86"),
]


def _ctx(**overrides):
    base = dict(
        scenario="demo",
        scenario_dir=Path("."),
        traces_dir=Path("."),
        images_dir=Path("."),
        artifacts_root=Path("."),
        arch="x86",
        provider="demo",
        config_block="demo",
        phases=("pull", "build"),
        options={},
        dry_run=False,
        force=False,
        jobs=1,
        runner=Runner(dry_run=True),
    )
    base.update(overrides)
    return BuildContext(**base)


def _provider(handlers):
    return SimpleNamespace(
        PHASES=("pull", "build"), DEFAULT_PHASES=("pull", "build"), BUILD_PHASE="build", HANDLERS=handlers
    )


def test_pipeline_statuses_and_failure_elimination():
    def build2(case, ctx):
        if case.template == "t1":
            return PhaseOutcome(1, error="boom")
        return 0

    provider = _provider({"pull": lambda c, ctx: 0, "build": build2})
    ctx = _ctx()
    summary = run_pipeline(CASES, ctx, provider, ("pull", "build"), jobs=1)
    assert summary.statuses == {"t1": "Failed", "t2": "Built"}
    assert summary.failures["t1"].phase == "build"
    assert summary.failures["t1"].error == "boom"


def test_pipeline_reused_and_updated_statuses():
    provider = _provider({"pull": lambda c, ctx: 0, "build": lambda c, ctx: PhaseOutcome(2)})
    summary = run_pipeline(CASES, _ctx(), provider, ("pull", "build"), jobs=1)
    assert summary.statuses == {"t1": "Reused", "t2": "Reused"}

    provider2 = _provider({"pull": lambda c, ctx: 0, "build": lambda c, ctx: 0})
    summary2 = run_pipeline(CASES, _ctx(phases=("pull",)), provider2, ("pull",), jobs=1)
    assert summary2.statuses == {"t1": "Updated", "t2": "Updated"}


def test_pipeline_fail_soft_and_exceptions():
    def build(case, ctx):
        if case.template == "t1":
            raise RuntimeError("kaboom")
        return PhaseOutcome(0)

    provider = _provider({"pull": lambda c, ctx: 0, "build": build})
    summary = run_pipeline(CASES, _ctx(), provider, ("pull", "build"), jobs=2)
    assert summary.statuses["t1"] == "Failed"
    assert "kaboom" in summary.failures["t1"].error
    assert summary.statuses["t2"] == "Built"


def test_validate_provider_contract():
    with pytest.raises(ValueError):
        validate_provider_contract(
            SimpleNamespace(PHASES=("pull",), DEFAULT_PHASES=("x",), BUILD_PHASE="pull", HANDLERS={})
        )
    with pytest.raises(ValueError):
        validate_provider_contract(
            SimpleNamespace(PHASES=("pull", "b"), DEFAULT_PHASES=("pull",), BUILD_PHASE="b", HANDLERS={})
        )
    validate_provider_contract(_provider({"build": lambda c, ctx: 0}))
