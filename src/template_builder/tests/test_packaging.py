"""Offline packaging and SDK boundary tests."""

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def test_wheel_entrypoint_without_source_tree(tmp_path):
    pytest.importorskip("setuptools")
    pytest.importorskip("wheel")
    for name in ("pyproject.toml", "setup.py", "README.md"):
        shutil.copy2(ROOT / name, tmp_path)
    shutil.copytree(ROOT / "src", tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    env = dict(os.environ, AGENT_BENCHMARK_SKIP_GO_BUILD="1")
    subprocess.run(
        [sys.executable, "-B", "-c", "import setuptools.build_meta as backend; backend.build_wheel('dist')"],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=90,
    )
    with zipfile.ZipFile(next((tmp_path / "dist").glob("*.whl"))) as wheel:
        assert not any("template_builder/tests/" in path for path in wheel.namelist())
        wheel.extractall(tmp_path / "installed")
    base = next((tmp_path / "installed").rglob("template_builder/__init__.py")).parents[1]
    env.update(
        PYTHONPATH=os.pathsep.join([str(base), str(tmp_path / "installed")]),
        AGENT_BENCH_ARTIFACTS_ROOT=str(ROOT / "artifacts"),
    )
    command = """
from importlib.metadata import distributions
import sys,os,template_builder
from pathlib import Path
roots=os.environ["PYTHONPATH"].split(os.pathsep)
root=Path(roots[0])
assert Path(template_builder.__file__).resolve().is_relative_to(root)
entry,=[e for d in distributions(path=list(dict.fromkeys(roots))) for e in d.entry_points if e.name=="template-builder"]
sys.exit(entry.load()())
"""
    for args in [["--list"], ["--scenario", "osworld", "--dry-run"]]:
        subprocess.run([sys.executable, "-B", "-c", command, *args], cwd=tmp_path, env=env, check=True, timeout=30)


def test_sdk_accepts_pinned_image_in_worker(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import e2b.template_sync.main as sdk
    from e2b import Template

    from template_builder.providers import e2b

    monkeypatch.setenv("E2B_API_URL", "https://example.invalid")
    monkeypatch.setenv("E2B_API_KEY", "dummy")
    monkeypatch.setattr(
        Template, "_build", staticmethod(lambda *a, **kw: SimpleNamespace(template_id="tid", build_id="bid"))
    )
    monkeypatch.setattr(sdk, "wait_for_build_finish", lambda *a, **kw: None)
    payload = tmp_path / "payload.json"
    payload.write_text(
        json.dumps(
            dict(
                template="demo",
                image="host.invalid/repo@sha256:" + "a" * 64,
                cpu=2,
                memory=4096,
                skip_cache=True,
                spec=dict(envs=dict(X="foo"), workdir="/testbed", user="root"),
            )
        )
    )
    assert e2b._build_one(payload) == 0
    assert json.loads(payload.read_text()) == {"template_id": "tid", "build_id": "bid"}
