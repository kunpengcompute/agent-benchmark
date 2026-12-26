from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from template_builder import cli
from template_builder.contracts import BuildContext, PhaseOutcome, TemplateCase
from template_builder.providers import REGISTRY
from template_builder.providers import aenv as aenv_prov
from template_builder.runner import Runner

CASE = TemplateCase("swb-x", ("a.replay.json",), "swr/x:v1", "x86")


class FakeRunner:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def run(self, args, **kwargs):
        self.calls.append(list(args))
        return self.responses.pop(0)

    def default_target_ref(self, case, options):
        return f"{options['registry']}/{case.remote.rsplit('/', 1)[-1]}"


def _ctx(**overrides):
    base = dict(
        scenario="swe-bench",
        scenario_dir=None,
        traces_dir=None,
        images_dir=None,
        artifacts_root=Path("."),
        arch="x86",
        provider="aenv",
        config_block="aenv",
        phases=("pull", "tag", "push", "aenv"),
        options={"registry": "127.0.0.1:5000/ns", "cpu": None, "memory": None, "timeout": 1800},
        dry_run=False,
        force=False,
        jobs=1,
        runner=Runner(dry_run=True),
        provider_module=aenv_prov,
    )
    base.update(overrides)
    return BuildContext(**base)


def test_registry_aliases_aenv_go():
    assert REGISTRY["aenv"].config_block == "aenv"
    assert REGISTRY["aenv-go"].config_block == "aenv"
    assert REGISTRY["aenv-go"].module_name == REGISTRY["aenv"].module_name
    assert REGISTRY["cubesandbox"].produces_mapping is True


@pytest.mark.parametrize("provider", ["aenv", "aenv-go"])
def test_config_check_without_scenario_and_pull_only(monkeypatch, provider):
    monkeypatch.setattr(aenv_prov.shutil, "which", lambda exe: exe)
    args = ["--provider", provider, "--check-config"]
    assert cli.main(args) == 0
    assert cli.main([*args, "--phase", "pull"]) == 0
    for phase in ("tag", "push", "aenv"):
        assert cli.main([*args, "--phase", phase]) == 1
        assert cli.main([*args, "--phase", phase, "--registry", "reg.example/ns"]) == 0


def test_aenv_template_list_timeout():
    ctx = _ctx(runner=Mock())
    ctx.runner.run.return_value = Mock(returncode=124, stderr="timeout after 60s")
    assert "timeout after 60s" in aenv_prov.prepare([CASE], ctx)[0]
    ctx.runner.run.assert_called_once_with(["aenv", "template", "list", "--output", "json"], capture=True, timeout=60)


def test_validate_options_requires_registry_and_valid_numbers():
    assert aenv_prov.validate_options({"registry": "127.0.0.1:5000", "cpu": 2, "memory": 4096, "timeout": 10}) == []
    problems = aenv_prov.validate_options({"registry": None, "cpu": 0, "memory": -1, "timeout": 0})
    assert len(problems) >= 4
    assert aenv_prov.validate_options({"registry": "127.0.0.1:5000", "bogus": 1})


def test_aenv_build_reuses_ready_template():
    ctx = _ctx(provider_state={"states": {"swb-x": "ready"}})
    out = aenv_prov.aenv_build(CASE, ctx)
    assert out.code == 2


def test_aenv_build_omits_cpu_memory_when_null():
    class CaptureRunner(Runner):
        def __init__(self):
            super().__init__(dry_run=True)
            self.calls = []

        def run(self, args, **kwargs):
            self.calls.append(list(args))
            return super().run(args, **kwargs)

    runner = CaptureRunner()
    ctx = _ctx(runner=runner, provider_state={"states": {}})
    out = aenv_prov.aenv_build(CASE, ctx)
    assert out.code == 0
    assert runner.calls == [["aenv", "pull", "127.0.0.1:5000/ns/x:v1", "--name", "swb-x", "--timeout", "1800"]]


def test_aenv_prepare_rejects_non_ready_templates():
    records = json.dumps([{"names": ["swb-x"], "buildStatus": "failed"}])

    class P:
        def __init__(self):
            self.calls = []

        def run(self, args, **kwargs):
            self.calls.append(list(args))

            class R:
                returncode = 0
                stdout = records
                stderr = ""

            return R()

    ctx = _ctx(runner=P(), provider_state=None)
    problems = aenv_prov.prepare([CASE], ctx)
    assert problems and "swb-x (failed)" in problems[0]
    assert ctx.provider_state["states"] == {"swb-x": "failed"}


def test_cube_target_suffix_and_payload():
    from template_builder.providers import cubesandbox as cube

    case = TemplateCase("tpl", ("a.replay.json",), "swr/x/repo:v1", "x86")
    options = {
        "registry": "192.168.1.10:5000/ns",
        "image_suffix": "cube-envd",
        "cube_url": "http://cube:8080",
        "cpu": 2,
        "memory": 4096,
        "writable_layer_size": "10G",
        "registry_http": False,
        "cube_node": [],
    }
    assert cube.target_ref(case, options) == "192.168.1.10:5000/ns/repo:v1-cube-envd"
    payload = cube._cube_payload(case, options, "192.168.1.10:5000/ns/repo@sha256:abc")
    assert payload["source_image_ref"] == "192.168.1.10:5000/ns/repo@sha256:abc"
    assert payload["container_overrides"]["resources"] == {"cpu": "2000m", "mem": "4096Mi"}


def test_cube_validate_options_requires_registry_and_url():
    from template_builder.providers import cubesandbox as cube

    problems = cube.validate_options(
        {
            **cube.DEFAULTS,
            "registry": None,
            "cube_url": "http://cube:8080",
            "cpu": 2,
            "memory": 4096,
            "timeout": 10,
        }
    )
    assert any("registry" in p for p in problems)
    problems = cube.validate_options({**cube.DEFAULTS, "registry": "192.168.1.10:5000/ns", "cube_url": None})
    assert any("cube_url" in p for p in problems)
    assert (
        cube.validate_options(
            {
                **cube.DEFAULTS,
                "registry": "192.168.1.10:5000/ns",
                "cube_url": "http://cube:8080",
            }
        )
        == []
    )


def test_cube_post_run_merges_mapping(tmp_path):
    import json

    from template_builder.contracts import BuildContext
    from template_builder.providers import cubesandbox as cube

    images = tmp_path / "demo" / "images"
    images.mkdir(parents=True)
    traces = tmp_path / "demo" / "traces"
    (traces / "replays").mkdir(parents=True)
    (traces / "image-map.json").write_text(
        json.dumps({"a.replay.json": "tpl", "b.replay.json": "tpl", "c.replay.json": "other"}),
        encoding="utf-8",
    )
    mapping_out = images / "template-manifests" / "cubesandbox-x86.json"
    mapping_out.parent.mkdir(parents=True)
    mapping_out.write_text(json.dumps({"b.replay.json": "tpl-old", "stale.replay.json": "tpl-stale"}), encoding="utf-8")
    cases = [TemplateCase("tpl", ("a.replay.json", "b.replay.json"), "swr/x:v1", "x86")]
    ctx = BuildContext(
        scenario="demo",
        scenario_dir=tmp_path / "demo",
        traces_dir=traces,
        images_dir=images,
        artifacts_root=tmp_path,
        arch="x86",
        provider="cubesandbox",
        config_block="cubesandbox",
        phases=("cube",),
        options={"cube_url": "http://cube:8080"},
        dry_run=False,
        force=False,
        jobs=1,
        runner=Runner(dry_run=True),
        mapping_out=mapping_out,
    )
    mapping_out.with_suffix(".meta.json").write_text(json.dumps(cube._identity(ctx)))
    ctx.record_outcome("tpl", "cube", PhaseOutcome(0, data={"template_id": "tpl-new"}))
    assert cube.post_run(cases, ctx) == 0
    written = json.loads(mapping_out.read_text(encoding="utf-8"))
    assert written == {"a.replay.json": "tpl-new", "b.replay.json": "tpl-new"}
    meta = json.loads(
        mapping_out.with_name(mapping_out.name.replace(".json", ".meta.json")).read_text(encoding="utf-8")
    )
    assert meta["cube_url"] == "http://cube:8080"
    assert meta["arch"] == "x86"


def test_e2b_validate_options_and_phases():
    from template_builder.providers import e2b

    assert e2b.PHASES == ("pull", "tag", "push", "flatten", "prebake", "e2b")
    assert e2b.DEFAULT_PHASES == ("pull", "flatten", "e2b")
    assert e2b.BUILD_PHASE == "e2b"
    assert any("registry" in p for p in e2b.validate_options({"registry": None}))


def test_e2b_state_detects_ready_and_stale(tmp_path):
    from template_builder.providers import e2b

    marker = tmp_path / "marker.json"
    spec = {"envs": {"A": "1"}, "workdir": "/", "user": "root"}
    info = {"buildStatus": "ready", "buildID": "b1", "cpuCount": 2, "memoryMB": 4096}
    opts = {"cpu": 2, "memory": 4096}
    assert e2b._e2b_state("t", info, spec, marker, "img:v1", opts) == "stale-config"
    marker.write_text(
        __import__("json").dumps(
            {
                "method": e2b.APPLY_METHOD,
                "build_id": "b1",
                "spec": spec,
                "image": "img:v1",
                "image_digest": "d1",
            }
        ),
        encoding="utf-8",
    )
    assert e2b._e2b_state("t", info, spec, marker, "img:v1", opts) == "ready"
    assert e2b._e2b_state("t", info, spec, marker, "img:v2", opts) == "stale-config"
    assert e2b._e2b_state("t", None, spec, marker, "img:v1", opts) == "missing"


def test_e2b_image_config_cache_keyed_by_arch(tmp_path, monkeypatch):
    from template_builder.providers import e2b

    calls = []

    def fake_fetch(ref, arch):
        calls.append((ref, arch))
        return {"env": [], "workdir": "/", "user": "root", "digest": arch}

    monkeypatch.setattr(e2b, "fetch_image_config", fake_fetch)
    cache = tmp_path / "image-configs.json"
    cfg = e2b._load_image_configs([TemplateCase("t", ("a",), "img:v1", "arm64")], "arm64", cache, refresh=False)
    assert cfg["arm64|img:v1"]["digest"] == "arm64"
    assert "arm64|img:v1" in __import__("json").loads(cache.read_text(encoding="utf-8"))
