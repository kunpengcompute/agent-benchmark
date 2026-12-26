from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from template_builder import runner as rtools
from template_builder.contracts import BuildContext, PhaseOutcome, TemplateCase

CASE = TemplateCase(template="t1", replays=("a.replay.json",), remote="reg.example/x/repo:v1", arch="x86")


def test_default_target_ref():
    target = rtools.default_target_ref(CASE, {"registry": "127.0.0.1:5000/ns"})
    assert target == "127.0.0.1:5000/ns/repo:v1"


def test_target_ref_matches_original_basename():
    case = TemplateCase("t", ("a",), "swr.example/org/img:tag", "arm64")
    assert rtools.default_target_ref(case, {"registry": "r:5000"}) == "r:5000/img:tag"


def test_runner_dry_run_prints_and_does_not_execute(capsys):
    runner = rtools.Runner(dry_run=True)
    result = runner.run(["docker", "pull", "img:v1"])
    assert result.returncode == 0
    assert "docker pull img:v1" in capsys.readouterr().out


def test_runner_success_and_failure():
    ok = rtools.Runner().run([sys.executable, "-c", "print('hi')"], capture=True)
    assert ok.returncode == 0 and ok.stdout.strip() == "hi"
    bad = rtools.Runner().run([sys.executable, "-c", "raise SystemExit(3)"], capture=True)
    assert bad.returncode == 3


def test_arch_ok_uses_inspect_output(monkeypatch):
    monkeypatch.setattr(
        rtools.Runner,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "amd64 linux\n", ""),
    )
    assert rtools.arch_ok("img", "x86", rtools.Runner()) is True
    assert rtools.arch_ok("img", "arm64", rtools.Runner()) is False


def test_build_context_target_delegates_to_provider_module():
    class Mod:
        @staticmethod
        def target_ref(case, options):
            return "custom-target"

    ctx = BuildContext(
        scenario="s",
        scenario_dir=None,
        traces_dir=None,
        images_dir=None,
        artifacts_root=Path("."),
        arch="x86",
        provider="fake",
        config_block="fake",
        phases=("pull",),
        options={"registry": "r:5000"},
        dry_run=False,
        force=False,
        jobs=1,
        runner=rtools.Runner(dry_run=True),
        provider_module=Mod,
    )
    assert ctx.target(CASE) == "custom-target"
    ctx.record_outcome("t1", "pull", PhaseOutcome(0))
    assert ctx.outcome("t1", "pull").code == 0


def test_blocked_inspect_is_tracked_and_cancelled(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    executor = rtools.Runner()
    started = threading.Event()
    popen = subprocess.Popen

    def block(args, **kwargs):
        assert args[:3] == ["docker", "image", "inspect"]
        child = popen([sys.executable, "-c", "import time;time.sleep(30)"], **kwargs)
        started.set()
        return child

    monkeypatch.setattr(subprocess, "Popen", block)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(rtools.arch_ok, "example:v1", "arm64", executor)
        assert started.wait(5)
        executor.cancel_all()
        assert not task.result(timeout=5)
    assert not executor._procs


def test_inspect_timeout_does_not_trigger_pull(monkeypatch):
    from types import SimpleNamespace

    import pytest

    executor = rtools.Runner()

    def timeout(args, **kwargs):
        assert args[1:3] == ["image", "inspect"] and kwargs["timeout"] == 30
        return subprocess.CompletedProcess(args, 124, "", "timeout")

    monkeypatch.setattr(executor, "run", timeout)
    with pytest.raises(TimeoutError):
        rtools.pull_handler(CASE, SimpleNamespace(dry_run=False, force=False, runner=executor, arch=CASE.arch))


def test_inspect_timeout_does_not_retag(monkeypatch):
    from types import SimpleNamespace

    import pytest

    executor = rtools.Runner()

    def inspect(args, **kwargs):
        assert args[1:3] == ["image", "inspect"] and kwargs["timeout"] == 30
        if args[-1] == CASE.remote:
            return subprocess.CompletedProcess(args, 0, "amd64 linux", "")
        return subprocess.CompletedProcess(args, 124, "", "timeout")

    monkeypatch.setattr(executor, "run", inspect)
    with pytest.raises(TimeoutError):
        rtools.tag_handler(
            CASE,
            SimpleNamespace(dry_run=False, force=False, runner=executor, arch=CASE.arch, target=lambda _: "target"),
        )
