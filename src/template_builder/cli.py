from __future__ import annotations

import argparse
import collections
import json
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from bench_core import scenario as scen
from template_builder import scenario_manifest as sm
from template_builder.contracts import BuildContext, TerminalCommand
from template_builder.pipeline import run_pipeline, validate_provider_contract
from template_builder.providers import REGISTRY, ProviderSpec
from template_builder.providers.common import positive_int as _positive_int
from template_builder.runner import Runner, redact

logger = logging.getLogger(__name__)

_RUNTIME_PROVIDER = {"aenv": "aenv-go", "aenv-go": "aenv-go", "e2b": "e2b", "cubesandbox": "cubesandbox"}


def _add_provider_groups(parser, registry: Mapping[str, ProviderSpec], owners, commands):
    unique: dict[str, tuple[ProviderSpec, Any]] = {}
    for spec in registry.values():
        unique.setdefault(spec.config_block, (spec, spec.load()))
    for config_block, (spec, module) in unique.items():
        allowed = {name for name, s in registry.items() if s.config_block == config_block}
        before = {id(action) for action in parser._actions}
        if hasattr(module, "add_cli_options"):
            module.add_cli_options(parser)
        for action in parser._actions:
            if id(action) not in before:
                owners[action.dest] = allowed
        for command in getattr(module, "COMMANDS", ()) or ():
            dest = f"cmd__{command.name}"
            flag = f"--{command.name}"
            if not any(flag in action.option_strings for action in parser._actions):
                parser.add_argument(flag, action="store_true", dest=dest, default=argparse.SUPPRESS, help=command.help)
            owners[dest] = allowed
            commands[command.name] = CommandInfo(command, allowed)
    return unique


class CommandInfo:
    def __init__(self, command: TerminalCommand, allowed: set[str]):
        self.command = command
        self.allowed = allowed


def build_parser(registry: Mapping[str, ProviderSpec] | None = None):
    registry = registry or REGISTRY
    parser = argparse.ArgumentParser(
        prog="template-builder",
        allow_abbrev=False,
        description="Build sandbox templates for replay scenarios. This does not run benchmarks.",
        epilog=(
            "Examples:\n"
            "  pip install -e .\n  template-builder --list\n"
            "  template-builder --scenario osworld --provider aenv --dry-run\n"
            "  template-builder --scenario swe-bench --provider cubesandbox --jobs 4"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--scenario", help="Replay scenario under artifacts/<scenario>/", default=argparse.SUPPRESS)
    parser.add_argument("--provider", default="aenv", choices=sorted(registry), help="Target backend (default: aenv)")
    parser.add_argument(
        "--arch",
        choices=("arm64", "x86", "amd64", "x86_64", "aarch64"),
        default=argparse.SUPPRESS,
        help="Target sandbox backend architecture (not the control host)",
    )
    parser.add_argument("--artifacts-root", default=argparse.SUPPRESS, help="Override artifacts/ root")
    parser.add_argument(
        "--template",
        action="append",
        default=argparse.SUPPRESS,
        help="Logical template name(s); repeatable or comma-separated",
    )
    parser.add_argument("--image", default=argparse.SUPPRESS, help="Override source image (single template only)")
    mapping = parser.add_mutually_exclusive_group()
    mapping.add_argument("--json-out", dest="mapping_out", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    mapping.add_argument("--mapping-out", default=argparse.SUPPRESS, help="Mapping output path (provider-assigned IDs)")
    parser.add_argument("--jobs", type=_positive_int, default=1, help="Concurrent cases per phase (default: 1)")
    parser.add_argument("--force", action="store_true", help="Bypass local/template skip checks")
    parser.add_argument("--phase", default=argparse.SUPPRESS, help="Comma-separated phase subset")
    parser.add_argument("--list", action="store_true", help="Validate and print mappings; no remote access")
    parser.add_argument("--dry-run", action="store_true", help="Print planned actions; no external calls or writes")
    parser.add_argument("--check-config", action="store_true", help="Print effective options and run static preflight")
    common = parser.add_argument_group("common provider options")
    common.add_argument("--registry", default=argparse.SUPPRESS)
    common.add_argument("--pull-registry", default=argparse.SUPPRESS, help="Prefix seen by the backend")
    for name in ("apt-mirror", "build-network"):
        common.add_argument("--" + name, default=argparse.SUPPRESS)
    common.add_argument("--apt-base-only", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
    common.add_argument(
        "--registry-http",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="Allow insecure manifest checks and anonymous E2B source config reads from trusted HTTP registries",
    )
    common.add_argument("--build-proxy", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
    common.add_argument("--cpu", help="CPU cores", type=_positive_int, default=argparse.SUPPRESS)
    common.add_argument("--memory", help="Memory in MiB", type=_positive_int, default=argparse.SUPPRESS)
    common.add_argument("--timeout", help="Build timeout in seconds", type=_positive_int, default=argparse.SUPPRESS)
    owners: dict[str, set[str]] = {dest: set(registry) for dest in ("registry", "cpu", "memory", "timeout")}
    for key in ("registry_http", "apt_base_only", "build_proxy", "build_network", "apt_mirror", "pull_registry"):
        owners[key] = {n for n, s in registry.items() if key in getattr(s.load(), "DEFAULTS", {})}
    commands: dict[str, CommandInfo] = {}
    _add_provider_groups(parser, registry, owners, commands)
    return parser, owners, commands


def _split_templates(raw: Sequence[str] | None) -> list[str]:
    if not raw:
        return []
    result: list[str] = []
    for item in raw:
        result.extend(part.strip() for part in item.split(",") if part.strip())
    return result


def _check_ownership(raw: dict[str, Any], owners: Mapping[str, set[str]], provider: str) -> str | None:
    for dest, allowed in owners.items():
        if dest in raw and provider not in allowed:
            return f"--{dest.replace('_', '-')} is only meaningful with --provider {sorted(allowed)}"
    return None


def _merge_options(module, build_cfg, spec: ProviderSpec, scenario: str | None, cli_values: Mapping[str, Any]):
    merged: dict[str, Any] = dict(getattr(module, "DEFAULTS", {}))
    sources = dict.fromkeys(merged, "default")
    scenario_defaults = getattr(module, "scenario_defaults", None)
    if callable(scenario_defaults) and scenario:
        for key, value in scenario_defaults(scenario).items():
            merged[key] = value
            sources[key] = "default"
    block = build_cfg.get(spec.config_block, {})
    if block is None:
        block = {}
    if not isinstance(block, Mapping):
        raise ValueError(f"build.yaml[{spec.config_block!r}] must be a mapping")
    for key, value in block.items():
        merged[key] = value
        sources[key] = "build.yaml"
    for key, value in cli_values.items():
        merged[key] = value
        sources[key] = "cli"
    for key, variable in getattr(module, "ENV_DEFAULTS", {}).items():
        if not merged.get(key) and os.getenv(variable):
            merged[key] = os.environ[variable]
            sources[key] = "env"
    return merged, sources


def _validate_build_blocks(build_cfg: Mapping[str, Any], registry: Mapping[str, ProviderSpec]) -> list[str]:
    allowed = {spec.config_block for spec in registry.values()}
    problems = []
    for block in build_cfg:
        if block in allowed:
            continue
        if block in ("aenv-go", "aenv_go"):
            problems.append(f"build.yaml block {block!r}: use 'aenv:' instead")
        else:
            problems.append(f"build.yaml unknown provider block {block!r}; allowed: {sorted(allowed)}")
    return problems


def _print_effective(options: Mapping[str, Any], sources: Mapping[str, str]) -> None:
    logger.info(
        "effective options: %s",
        ", ".join(f"{k}={redact(repr(options[k]))} ({sources.get(k, 'default')})" for k in sorted(options)),
    )


def _resolve_phases(raw: str | None, module) -> list[str]:
    available = list(module.PHASES)
    if raw is None:
        selected = list(module.DEFAULT_PHASES)
    else:
        parts = [part.strip() for part in raw.split(",") if part.strip()]
        unknown = [part for part in parts if part not in available]
        if unknown or not parts:
            raise ValueError(
                f"unknown phases {unknown}; available: {available}; default: {list(module.DEFAULT_PHASES)}"
            )
        selected = [phase for phase in available if phase in set(parts)]
    return selected


def main(argv: Sequence[str] | None = None, registry: Mapping[str, ProviderSpec] | None = None) -> int:
    try:
        return _main(argv, registry)
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, KeyError, TypeError) as exc:
        logger.error("ERROR: %s", redact(exc))
        return 1


def _update_failures(path, cases, phases, failures):
    from template_builder.providers.common import save_json

    try:
        previous = json.loads(path.read_text("utf8"))
        if not isinstance(previous, dict):
            raise ValueError("invalid failure history")
        previous = {name: item for name, item in previous.items() if isinstance(item, dict)}
    except FileNotFoundError:
        previous = {}
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring unreadable failure history %s (%s)", path, type(exc).__name__)
        previous = {}
    for case in cases:
        if previous.get(case.template, {}).get("phase") in phases:
            previous.pop(case.template)
    previous.update({name: vars(failure) for name, failure in failures.items()})
    if previous:
        save_json(path, previous)
    else:
        path.unlink(missing_ok=True)


def _main(argv, registry):
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    registry = registry or REGISTRY
    parser, owners, commands = build_parser(registry)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)
    raw = vars(args)
    provider = args.provider
    try:
        spec = registry[provider]
        module = spec.load()
        validate_provider_contract(module)
    except (KeyError, ValueError, ImportError) as exc:
        logger.error("ERROR: %s", redact(exc))
        return 1
    ownership_error = _check_ownership(raw, owners, provider)
    if ownership_error:
        logger.error("ERROR: %s", ownership_error)
        return 2
    if "template_timeout" in raw:
        if "timeout" in raw:
            logger.error("choose one of --template-timeout and --timeout")
            return 2
        raw["timeout"] = raw.pop("template_timeout")
    if args.list and args.dry_run:
        logger.error("ERROR: --list and --dry-run are mutually exclusive")
        return 2
    terminal_flags = [name for name in commands if raw.get(f"cmd__{name}")]
    if len(terminal_flags) > 1:
        logger.error("ERROR: terminal commands are mutually exclusive: %s", terminal_flags)
        return 2
    terminal_name = terminal_flags[0] if terminal_flags else None
    command: TerminalCommand | None = None
    if terminal_name:
        command = commands[terminal_name].command
        if provider not in commands[terminal_name].allowed:
            logger.error(
                "ERROR: --%s is only meaningful with --provider %s",
                terminal_name,
                sorted(commands[terminal_name].allowed),
            )
            return 2
        if args.list or args.dry_run or args.force:
            logger.error("ERROR: --%s cannot be combined with --list/--dry-run/--force", terminal_name)
            return 2
    if args.check_config and (args.list or args.dry_run or args.force or command is not None):
        logger.error("ERROR: --check-config cannot be combined with --list/--dry-run/terminal commands")
        return 2

    scenario = raw.get("scenario")
    if not scenario and (
        (command and command.needs_cases)
        or not (command or args.check_config or args.list)
        or "template" in raw
        or "image" in raw
    ):
        logger.error("--scenario is required; available: %s", sm.discover_build_scenarios(raw.get("artifacts_root")))
        return 2
    if "template" in raw and not _split_templates(raw["template"]):
        logger.error("--template requires a name")
        return 2
    try:
        phases = _resolve_phases(raw.get("phase"), module)
    except ValueError as exc:
        logger.error("%s", redact(exc))
        return 2
    artifacts_root = scen.artifacts_root(raw.get("artifacts_root"), scenario=scenario)
    arch = scen.normalize_arch(raw.get("arch", "x86")) if "arch" in raw else scen.host_arch()
    cli_values = {dest: raw[dest] for dest in owners if not dest.startswith("cmd__") and dest in raw}
    mapping_out: Path | None = None
    if "mapping_out" in raw:
        if not spec.produces_mapping:
            logger.error("ERROR: --mapping-out is only meaningful with providers that produce a template-ID mapping")
            return 2
        mapping_out = Path(raw["mapping_out"])
        if scenario and mapping_out.resolve() == scen.image_map_path(scenario, artifacts_root).resolve():
            logger.error("--mapping-out cannot overwrite the scenario image-map.json")
            return 2

    if args.list and not scenario:
        logger.info("scenarios: %s", sm.discover_build_scenarios(artifacts_root))
        for config_block in sorted({s.config_block for s in registry.values()}):
            mod = next(s for s in registry.values() if s.config_block == config_block).load()
            logger.info("provider %s: phases=%s default=%s", config_block, list(mod.PHASES), list(mod.DEFAULT_PHASES))
        return 0

    try:
        build_cfg = sm.load_build_config(scenario, artifacts_root) if scenario else {}
        block_problems = _validate_build_blocks(build_cfg, registry)
        if block_problems:
            for problem in block_problems:
                logger.error("ERROR: %s", redact(problem))
            return 1
        merged, sources = _merge_options(module, build_cfg, spec, scenario, cli_values)
    except ValueError as exc:
        logger.error("ERROR: %s", redact(exc))
        return 1
    if "phase" not in raw and hasattr(module, "default_phases"):
        phases = module.default_phases(merged)
    if args.dry_run or args.list:
        for key, value in (("registry", "registry.invalid/preview"), ("cube_url", "http://cube.invalid")):
            if key == "registry" and hasattr(module, "needs_registry") and not module.needs_registry(merged, phases):
                continue
            if key in merged and merged[key] is None and sources.get(key) == "default":
                merged[key], sources[key] = value, "preview only"
    if args.dry_run:
        logger.info("network/credential preflight skipped")
    option_problems = []
    if hasattr(module, "validate_phases"):
        option_problems = module.validate_phases(merged, command.validation_phases if command else phases)
    elif hasattr(module, "validate_options"):
        option_problems = module.validate_options(merged)
    if option_problems:
        for problem in option_problems:
            logger.error("ERROR: %s", redact(problem))
        return 1
    _print_effective(merged, sources)

    cases = []
    if scenario:
        try:
            cases = sm.load_cases(
                scenario,
                arch,
                root=artifacts_root,
                templates=_split_templates(raw.get("template")),
                image=raw.get("image"),
            )
        except ValueError as exc:
            logger.error("ERROR: %s", redact(exc))
            logger.error(
                "ERROR: buildable scenarios: %s (fake/docker need no template)",
                sm.discover_build_scenarios(artifacts_root),
            )
            return 1
    scenario_dir = scen.scenario_dir(scenario, artifacts_root) if scenario else None
    images_dir = scenario_dir / "images" if scenario else None
    logs_dir = build_dir = None
    if scenario:
        logs_dir = Path(merged["log_dir"]) if merged.get("log_dir") else images_dir / "logs" / spec.config_block / arch
        build_dir = (
            Path(merged["build_dir"]) if merged.get("build_dir") else images_dir / "build" / spec.config_block / arch
        )
        if mapping_out is None and spec.produces_mapping:
            mapping_out = images_dir / "template-manifests" / f"{spec.config_block}-{arch}.json"
    ctx = BuildContext(
        scenario=scenario,
        scenario_dir=scenario_dir,
        traces_dir=scenario_dir / "traces" if scenario else None,
        images_dir=images_dir,
        artifacts_root=artifacts_root,
        arch=arch,
        provider=provider,
        config_block=spec.config_block,
        phases=tuple(phases),
        options=merged,
        dry_run=args.dry_run,
        force=args.force,
        jobs=args.jobs,
        runner=Runner(dry_run=args.dry_run),
        logs_dir=logs_dir,
        build_dir=build_dir,
        mapping_out=mapping_out,
        provider_module=module,
    )

    if args.list:
        logger.info("scenario=%s provider=%s arch=%s phases=%s", scenario, provider, arch, phases)
        for case in cases:
            logger.info(
                "%s replays=%d remote=%s target=%s",
                case.template,
                len(case.replays),
                case.remote,
                case.remote
                if phases == ["pull"]
                else (module.build_image_ref(case, ctx) if hasattr(module, "build_image_ref") else ctx.target(case)),
            )
            for replay in case.replays:
                logger.info("  %s", replay)
        return 0
    if command is not None:
        return command.handler(cases, ctx)

    static_problems = list(module.preflight(cases, ctx)) if hasattr(module, "preflight") else []
    if args.check_config:
        if hasattr(module, "check_config") and not args.dry_run:
            static_problems += list(module.check_config(cases, ctx))
        for problem in static_problems:
            logger.error("MISSING: %s", redact(problem))
        logger.info("configuration %s", "OK" if not static_problems else "NOT ready")
        return 0 if not static_problems else 1
    if static_problems:
        if args.dry_run:
            for problem in static_problems:
                logger.warning("WARN: %s", redact(problem))
        else:
            for problem in static_problems:
                logger.error("ERROR: %s", redact(problem))
            return 1
    if not args.dry_run and hasattr(module, "prepare"):
        prepare_problems = list(module.prepare(cases, ctx))
        if prepare_problems:
            for problem in prepare_problems:
                logger.error("ERROR: %s", redact(problem))
            return 1
    try:
        summary = run_pipeline(cases, ctx, module, tuple(phases), jobs=args.jobs)
    except KeyboardInterrupt:
        ctx.runner.cancel_all()
        logger.error("Interrupted; check backend build status before retrying.")
        return 130
    post_rc = 0
    if not args.dry_run and hasattr(module, "post_run"):
        try:
            post_rc = int(module.post_run(cases, ctx) or 0)
        except (ValueError, OSError) as exc:
            logger.error("post_run: %s", redact(exc))
            post_rc = 1
    if args.dry_run:
        logger.info("Planned: %d", len(cases))
        return int(bool(summary.failures))
    counts = collections.Counter(summary.statuses.values())
    if ctx.logs_dir is not None:
        _update_failures(ctx.logs_dir / "failures.json", cases, phases, summary.failures)
    logger.info(
        "Built: %d; Reused: %d; Updated: %d; Failed: %d",
        counts.get("Built", 0),
        counts.get("Reused", 0),
        counts.get("Updated", 0),
        counts.get("Failed", 0),
    )
    for tpl, failure in sorted(summary.failures.items()):
        logger.error("FAILED %s [%s]: %s", tpl, failure.phase, failure.error)
        if failure.phase == "push":
            logger.error(
                "Check registry permissions, TLS, NO_PROXY and backend pull access. For isolated local testing: docker run -d -p 5000:5000 --name registry registry:2"
            )
    if summary.failures:
        for i, phase in enumerate(phases):
            failed = ",".join(sorted(t for t, f in summary.failures.items() if f.phase == phase))
            if failed:
                logger.info(
                    "Retry: template-builder --scenario %s --provider %s --arch %s --template %s --phase %s",
                    scenario,
                    provider,
                    arch,
                    failed,
                    ",".join(phases[i:]),
                )
    if post_rc:
        logger.error("ERROR: post_run failed (exit %s)", post_rc)
    if not summary.failures and not post_rc:
        if module.BUILD_PHASE not in phases:
            return 0
        runtime_provider = _RUNTIME_PROVIDER.get(provider, provider)
        logger.info(
            "Next: bench-core --provider %s --config <config> --scenario %s -n 8 --test-duration 600",
            runtime_provider,
            scenario,
        )
        logger.info("Runbook: artifacts/%s/README.md", scenario)
        if spec.produces_mapping and module.BUILD_PHASE in phases and mapping_out is not None:
            logger.info("Configure replay.template_manifest: %s", mapping_out.resolve())
        if scenario == "webarena":
            logger.info("Note: set REPLAY_TARGET_HOST=<site-ip> when running bench-core")
        return 0
    return 1
