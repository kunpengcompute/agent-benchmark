from __future__ import annotations

import os
import subprocess

import pytest
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _run_python_shim(script, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / script), *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=120,
    )


def test_osworld_build_shim_lists_and_warns(tmp_path):
    result = _run_python_shim("artifacts/osworld/images/build-template.py", "--list")
    assert result.returncode == 0
    assert "deprecated" in result.stderr.lower()
    assert "template-builder --scenario osworld" in result.stderr
    assert "osworld" in result.stdout


def test_swe_bench_build_shim_template_flag_maps(tmp_path):
    result = _run_python_shim(
        "artifacts/swe-bench/images/build_template.py",
        "--list",
        "--template",
        "swb-aftership-clickhouse-sql-parser-128",
    )
    assert result.returncode == 0
    assert "swb-aftership-clickhouse-sql-parser-128" in result.stdout


def test_webarena_download_shim_requires_python_module(monkeypatch):
    script = (ROOT / "artifacts/webarena/images/download-images.sh").read_text(encoding="utf-8")
    assert "template-builder" in script or "template_builder" in script
    assert "pull-sites.sh" in script


def test_legacy_name_is_a_filter_and_image_is_forwarded():
    result = _run_python_shim(
        "artifacts/webarena/images/build-template.py",
        "--name=browser-webarena",
        "--image",
        "other/browser:v2",
        "--list",
    )
    assert result.returncode == 0
    assert "--template=browser-webarena" in result.stderr
    assert "127.0.0.1:5000/webarena/browser:v2" in result.stdout


@pytest.mark.parametrize("scenario", ["osworld", "swe-bench", "webarena"])
def test_all_build_shims_forward_usage_errors(scenario):
    script = "build_template.py" if scenario == "swe-bench" else "build-template.py"
    result = _run_python_shim(f"artifacts/{scenario}/images/{script}", "--unrecognized-option")
    assert result.returncode == 2
    assert f"template-builder --scenario {scenario} --unrecognized-option" in result.stderr


@pytest.mark.skipif(os.name != "posix", reason="shell entry points run under Linux")
@pytest.mark.parametrize("scenario", ["osworld", "swe-bench", "webarena"])
def test_download_commands_and_exit_codes(tmp_path, scenario):
    trace = tmp_path / "calls"
    for name, body in {
        "python3": 'if [ "$1" = "-c" ]; then exit 0; fi\nexit "$SHIM_RC"',
        "docker": "exit 0",
    }.items():
        exe = tmp_path / name
        exe.write_text('#!/bin/sh\necho "$@" >> "$TRACE"\n' + body + "\n")
        exe.chmod(0o755)

    def run(code, *args):
        return subprocess.run(
            ["bash", str(ROOT / f"artifacts/{scenario}/images/download-images.sh"), *args],
            cwd=tmp_path,
            env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", TRACE=str(trace), SHIM_RC=str(code)),
            capture_output=True,
            text=True,
            timeout=10,
        )

    if scenario == "osworld":
        assert run(0, "bad").returncode == 2
        assert not trace.exists()
    args = [] if scenario == "osworld" else ["ignored"]
    assert run(17, *args).returncode == 17
    assert not any(line.startswith("pull ") for line in trace.read_text().splitlines())
    trace.unlink()
    result = run(0, *args)
    assert result.returncode == 0
    expected = f"template_builder --scenario {scenario} --provider aenv --phase pull --force"
    assert "-m " + expected in trace.read_text()
    assert expected.replace("template_builder", "template-builder") in result.stderr
    assert sum(line.startswith("pull ") for line in trace.read_text().splitlines()) == (
        2 if scenario == "webarena" else 0
    )


def test_python_shim_uses_own_checkout_unless_overridden(tmp_path):
    (tmp_path / "artifacts/osworld/traces").mkdir(parents=True)
    env = dict(os.environ)
    env.pop("AGENT_BENCH_ARTIFACTS_ROOT", None)
    env.pop("PYTHONPATH", None)
    cmd = [sys.executable, str(ROOT / "artifacts/osworld/images/build-template.py"), "--list"]
    assert subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True).returncode == 0
    env["AGENT_BENCH_ARTIFACTS_ROOT"] = str(tmp_path / "artifacts")
    assert subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True).returncode == 1
    assert (
        subprocess.run(
            cmd + ["--artifacts-root", str(ROOT / "artifacts")], cwd=tmp_path, env=env, capture_output=True
        ).returncode
        == 0
    )
