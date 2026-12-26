"""Exercise the checked-in manifests, both architectures, and provider outputs."""

import json
import subprocess
import urllib.request
from pathlib import Path

import pytest

from template_builder import cli, scenario_manifest

ROOT = Path(__file__).resolve().parents[3] / "artifacts"


@pytest.mark.parametrize("arch", ["arm64", "x86"])
@pytest.mark.parametrize("scenario,count,templates", [("osworld", 18, 1), ("webarena", 28, 1), ("swe-bench", 55, 55)])
def test_real_artifacts(arch, scenario, count, templates):
    cases = scenario_manifest.load_cases(scenario, arch, root=ROOT)
    assert len(cases) == templates
    assert len({r for case in cases for r in case.replays}) == count
    assert all(case.arch == arch for case in cases)
    if scenario == "webarena":
        pool = ROOT / scenario / "traces" / "replays"
        assert sum(len(json.loads((pool / r).read_bytes())["trajectory"]) for r in cases[0].replays) == 410


@pytest.mark.parametrize("mode", ["--list", "--dry-run"])
@pytest.mark.parametrize("provider", ["aenv", "aenv-go", "e2b", "cubesandbox"])
@pytest.mark.parametrize("arch", ["arm64", "x86"])
@pytest.mark.parametrize("scenario", ["swe-bench", "osworld", "webarena"])
def test_offline_matrix(scenario, arch, provider, mode, monkeypatch):
    def forbidden(*a, **kw):
        pytest.fail("external call during offline validation")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.delenv("CUBE_MASTER_URL", raising=False)
    assert (
        cli.main(["--scenario", scenario, "--provider", provider, "--arch", arch, "--artifacts-root", str(ROOT), mode])
        == 0
    )


@pytest.mark.parametrize("phase", ["flatten", "push", "pull,tag,push,flatten,prebake,e2b"])
@pytest.mark.parametrize("suffix", ["flat", "e2bready"])
@pytest.mark.parametrize("selection", [[], ["--template", "one"], ["--template", "one", "--image", "other/x:a"]])
def test_derived_collision_before_execution(tmp_path, phase, suffix, selection, monkeypatch, caplog):
    images = tmp_path / "demo" / "images"
    images.mkdir(parents=True)
    pool = images.parent / "traces" / "replays"
    pool.mkdir(parents=True)
    (pool.parent / "image-map.json").write_text('{"a":"one","b":"two"}')
    for name in ("a", "b"):
        (pool / name).touch()
    tag = "c" if "--image" in selection else "a"
    (images / "manifest.csv").write_text(
        f"template,image_arm64,image_x86\none,r/x:{tag},r/x:{tag}\ntwo,r/x:a-{suffix},r/x:a-{suffix}\n"
    )
    monkeypatch.setattr(cli, "run_pipeline", lambda *a, **kw: pytest.fail("pipeline started"))
    assert (
        cli.main(
            [
                "--artifacts-root",
                str(tmp_path),
                "--scenario",
                "demo",
                "--provider",
                "e2b",
                "--dry-run",
                "--phase",
                phase,
                *selection,
            ]
        )
        == 1
    )
    assert "conflict" in caplog.text
    assert list(images.iterdir()) == [images / "manifest.csv"]
