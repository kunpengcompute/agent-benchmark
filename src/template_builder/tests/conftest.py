import json
from types import SimpleNamespace

import pytest

from template_builder import runner
from template_builder.providers import cubesandbox as cube


@pytest.fixture
def ctx(tmp_path):
    opts = dict(cube.DEFAULTS, cube_url="http://cube.invalid", registry="registry.internal")
    context = SimpleNamespace(
        arch="arm64",
        scenario="test",
        runner=runner.Runner(),
        options=opts,
        target=lambda case: cube.target_ref(case, opts),
        dry_run=False,
        force=False,
        mapping_out=tmp_path / "map.json",
        traces_dir=tmp_path,
        build_dir=tmp_path,
        images_dir=tmp_path,
        logs_dir=tmp_path,
        phases=("cube",),
    )
    (tmp_path / "image-map.json").write_text(json.dumps({"a.json": "demo", "b.json": "other"}))
    return context
