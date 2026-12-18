from __future__ import annotations

import subprocess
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
