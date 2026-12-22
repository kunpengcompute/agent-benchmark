from __future__ import annotations

import csv
import difflib
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

from bench_core import scenario as scen
from template_builder.contracts import TemplateCase

TEMPLATE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
IMAGE_BASENAME = re.compile(r"[a-z0-9][a-z0-9._-]*:[A-Za-z0-9_][A-Za-z0-9_.-]*")
CANONICAL_COLUMNS = {"template", "image_arm64", "image_x86"}
LEGACY_COLUMNS = {"instance_id", "replay_file", "image_arm64", "image_x86"}


def images_dir(scenario: str, root: Path | str | None = None) -> Path:
    return scen.scenario_dir(scenario, root) / "images"


def discover_build_scenarios(root: Path | str | None = None) -> list[str]:
    return [name for name in scen.discover_scenarios(root) if (images_dir(name, root) / "manifest.csv").is_file()]


def load_image_map(scenario: str, root: Path | str | None = None) -> dict[str, str]:
    path = scen.image_map_path(scenario, root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: cannot read image-map.json: {exc}") from exc
    if not isinstance(data, dict) or not data:
        raise ValueError(f"{path}: image-map.json must be a non-empty object")
    for replay, template in data.items():
        if (
            not isinstance(replay, str)
            or not replay
            or ".." in replay
            or "/" in replay
            or "\\" in replay
            or Path(replay).name != replay
        ):
            raise ValueError(f"{path}: invalid replay key {replay!r}")
        if not isinstance(template, str) or not TEMPLATE_NAME.fullmatch(template):
            raise ValueError(f"{path}: invalid template name for {replay!r}: {template!r}")
    return data


def _validate_image_ref(ref: str, label: str) -> str:
    if not isinstance(ref, str) or not ref or ref.startswith("-") or any(c.isspace() for c in ref):
        raise ValueError(f"Invalid image reference for {label}: {ref!r}")
    basename = ref.rsplit("/", 1)[-1]
    prefix = ref.rpartition("/")[0]
    if "/" in ref and not re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?(?:/[a-z0-9][a-z0-9_.-]*)*", prefix):
        raise ValueError(f"Invalid image prefix for {label}")
    if not IMAGE_BASENAME.fullmatch(basename):
        raise ValueError(f"Invalid tagged image for {label}: {ref!r}")
    return ref


def _read_manifest(path: Path) -> tuple[set[str], list[dict[str, str]]]:
    if not path.is_file():
        raise ValueError(f"Scenario images manifest not found: {path.as_posix()}")
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = set(reader.fieldnames or [])
        if len(fields) != len(reader.fieldnames or []):
            raise ValueError(f"{path}: duplicate manifest column")
        rows = list(reader)
        if any(None in row for row in rows):
            raise ValueError(f"{path}: unexpected extra field")
    if not rows:
        raise ValueError(f"{path}: manifest is empty")
    if not {"image_arm64", "image_x86"}.issubset(fields):
        raise ValueError(f"{path}: manifest requires image_arm64 and image_x86 columns")
    return fields, rows


def load_cases(
    scenario: str,
    arch: str,
    *,
    root: Path | str | None = None,
    templates: list[str] | None = None,
    image: str | None = None,
) -> list[TemplateCase]:
    arch = scen.normalize_arch(arch)
    image_map = load_image_map(scenario, root)
    manifest_path = images_dir(scenario, root) / "manifest.csv"
    fields, rows = _read_manifest(manifest_path)
    image_col = f"image_{arch}"
    by_template: dict[str, str] = {}

    if CANONICAL_COLUMNS.issubset(fields):
        for row in rows:
            template = (row.get("template") or "").strip()
            if not TEMPLATE_NAME.fullmatch(template):
                raise ValueError(f"Invalid or empty template name: {template!r}")
            if template in by_template:
                raise ValueError(f"Duplicate template name: {template}")
            remote = _validate_image_ref((row.get(image_col) or "").strip(), template)
            by_template[template] = remote
        expected = set(image_map.values())
        if set(by_template) != expected:
            raise ValueError(
                f"manifest templates {sorted(by_template)} do not match image-map.json templates {sorted(expected)}"
            )
    elif LEGACY_COLUMNS.issubset(fields):
        instances: set[str] = set()
        replays: set[str] = set()
        for row in rows:
            instance = (row.get("instance_id") or "").strip()
            replay = (row.get("replay_file") or "").strip()
            if not instance or instance in instances:
                raise ValueError(f"Empty or duplicate instance_id: {instance!r}")
            if not replay or Path(replay).name != replay or replay in replays:
                raise ValueError(f"Invalid or duplicate replay_file: {replay!r}")
            instances.add(instance)
            replays.add(replay)
            template = image_map.get(replay)
            if not isinstance(template, str) or not TEMPLATE_NAME.fullmatch(template):
                raise ValueError(f"Missing or invalid template name for {replay}")
            if template in by_template:
                raise ValueError(f"Duplicate template mapping: {template}")
            by_template[template] = _validate_image_ref((row.get(image_col) or "").strip(), replay)
        if replays != set(image_map):
            raise ValueError(
                "manifest replay set and image-map.json keys differ: "
                f"missing={sorted(set(image_map) - replays)} extra={sorted(replays - set(image_map))}"
            )
    else:
        raise ValueError(
            f"{manifest_path}: requires template,image_arm64,image_x86 "
            "or legacy instance_id,replay_file,image_arm64,image_x86"
        )

    seen_basenames: dict[str, str] = {}
    for template, remote in by_template.items():
        basename = remote.rsplit("/", 1)[-1]
        if basename in seen_basenames:
            raise ValueError(f"Duplicate image basename {basename}: {seen_basenames[basename]} and {template}")
        seen_basenames[basename] = template

    grouped = defaultdict(list)
    for replay, template in image_map.items():
        grouped[template].append(replay)
    replays_by_template = {name: tuple(sorted(items)) for name, items in grouped.items()}
    pool = scen.trajectory_dir(scenario, arch, root)
    if not pool.is_dir():
        raise ValueError(f"Trajectory pool not found for {scenario} ({arch}): {pool.as_posix()}")
    missing = [
        f"{template}:{replay}"
        for template, replays in replays_by_template.items()
        for replay in replays
        if not (pool / replay).is_file()
    ]
    if missing:
        shown = ", ".join(missing[:5]) + (f" (+{len(missing) - 5} more)" if len(missing) > 5 else "")
        raise ValueError(f"Missing trajectories in {pool.as_posix()}: {shown}")

    cases = [
        TemplateCase(template=template, replays=replays_by_template[template], remote=remote, arch=arch)
        for template, remote in sorted(by_template.items())
    ]
    return select_cases(cases, templates, image)


def select_cases(cases: list[TemplateCase], templates: list[str] | None, image: str | None) -> list[TemplateCase]:
    all_cases = cases
    if templates:
        requested = list(dict.fromkeys(t.strip() for t in templates if t.strip()))
        known = {case.template for case in cases}
        unknown = [name for name in requested if name not in known]
        if unknown:
            suggestions = {name: difflib.get_close_matches(name, sorted(known), n=2) for name in unknown}
            raise ValueError(f"Unknown template names: {unknown}; suggestions: {suggestions}")
        selected = set(requested)
        cases = [case for case in cases if case.template in selected]
    if image is not None:
        if len(cases) != 1:
            raise ValueError(f"--image requires selecting exactly one template (got {len(cases)})")
        _validate_image_ref(image, "--image")
        case = cases[0]
        owner = next((c.template for c in all_cases if c.remote.rsplit("/", 1)[-1] == image.rsplit("/", 1)[-1]), None)
        if owner and owner != case.template:
            raise ValueError(f"--image target conflicts with {owner}")
        cases = [TemplateCase(template=case.template, replays=case.replays, remote=image, arch=case.arch)]
    return cases


def load_build_config(scenario: str, root: Path | str | None = None) -> dict[str, Any]:
    path = images_dir(scenario, root) / "build.yaml"
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: invalid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: build.yaml must be a mapping")
    return data
