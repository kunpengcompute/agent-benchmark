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


def test_interrupt_cancels_active_child_and_waits_for_workers(tmp_path):
    import sys
    import time

    ctx = _ctx(runner=Runner())
    ready = tmp_path / "child-running"

    def build(case, ctx):
        if case.template == "t1":
            ctx.runner.run(
                [
                    sys.executable,
                    "-c",
                    "import sys,time,pathlib; pathlib.Path(sys.argv[1]).touch(); time.sleep(30)",
                    str(ready),
                ],
                timeout=12,
            )
            return 0
        deadline = time.monotonic() + 5
        while not ready.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        raise KeyboardInterrupt

    provider = _provider({"build": build})
    with pytest.raises(KeyboardInterrupt):
        run_pipeline(CASES, ctx, provider, ("build",), jobs=2)
    assert ctx.runner.cancelled.is_set()
    assert not ctx.runner._procs
    with pytest.raises(InterruptedError):
        ctx.runner.run([sys.executable, "-V"])


def test_cli_interrupt_exit(monkeypatch):
    from template_builder import cli

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "run_pipeline", interrupt)
    assert cli.main(["--scenario", "osworld", "--dry-run"]) == 130


def test_parallel_progress_and_case_logs(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("E2B_API_KEY", "hidden-key")
    caplog.set_level("INFO")

    def build(case, ctx):
        return PhaseOutcome(1, "failed hidden-key") if case.template == "t1" else 2

    provider = _provider({"build": build})
    ctx = _ctx(logs_dir=tmp_path)
    summary = run_pipeline(CASES, ctx, provider, ("build",), jobs=2)
    assert summary.failures["t1"].error == "failed [redacted]"
    assert "failed [redacted]" not in caplog.text and "hidden-key" not in caplog.text
    for case, label in zip(CASES, ["FAIL", "SKIP"], strict=True):
        status = f"{label} {case.template} [build]"
        assert caplog.text.count(status) == 1
        text = ctx.log_path(case).read_text()
        assert status in text and "hidden-key" not in text
    assert "failed [redacted]" in ctx.log_path(CASES[0]).read_text()
