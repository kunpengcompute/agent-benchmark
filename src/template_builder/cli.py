from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from bench_core import scenario as scen
from template_builder import scenario_manifest as sm
from template_builder.contracts import BuildContext, TemplateCase, TerminalCommand
from template_builder.pipeline import run_pipeline, validate_provider_contract
from template_builder.providers import REGISTRY, ProviderSpec
from template_builder.providers.common import positive_int as _positive_int
from template_builder.providers.network import PROXY_OPTIONS, proxy_secrets, pull_ref, warn_missing_network
from template_builder.reporting import REGISTRY_HELP, report_summary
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
            "  template-builder --scenario swe-bench --provider cubesandbox --registry registry.internal/swe --jobs 4"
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
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Print effective options and check prerequisites, including backend probes where supported",
    )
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
    for key in PROXY_OPTIONS:
        common.add_argument(
            "--" + key.replace("_", "-"),
            default=argparse.SUPPRESS,
            metavar="LIST" if key == "no_proxy" else "URL",
            help="Proxy setting for CubeSandbox build and E2B local prebake only (overrides YAML and environment)",
        )
    common.add_argument("--cpu", help="CPU cores", type=_positive_int, default=argparse.SUPPRESS)
    common.add_argument("--memory", help="Memory in MiB", type=_positive_int, default=argparse.SUPPRESS)
    common.add_argument("--timeout", help="Build timeout in seconds", type=_positive_int, default=argparse.SUPPRESS)
    owners: dict[str, set[str]] = {dest: set(registry) for dest in ("registry", "cpu", "memory", "timeout")}
    for key in (
        "registry_http",
        "apt_base_only",
        "build_proxy",
        "build_network",
        "apt_mirror",
        "pull_registry",
        *PROXY_OPTIONS,
    ):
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
    def display(key: str) -> str:
        if key in PROXY_OPTIONS and options[key] is not None:
            return "[redacted]"
        return redact(repr(options[key]))

    logger.info(
        "effective options: %s",
        ", ".join(f"{k}={display(k)} ({sources.get(k, 'default')})" for k in sorted(options)),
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


def _validate_args(
    args: argparse.Namespace,
    owners: Mapping[str, set[str]],
    commands: Mapping[str, CommandInfo],
) -> TerminalCommand | None:
    raw = vars(args)
    provider = args.provider
    if error := _check_ownership(raw, owners, provider):
        raise ValueError(error)
    if "template_timeout" in raw:
        if "timeout" in raw:
            raise ValueError("choose one of --template-timeout and --timeout")
        raw["timeout"] = raw.pop("template_timeout")
    if args.list and args.dry_run:
        raise ValueError("--list and --dry-run are mutually exclusive")
    terminal_flags = [name for name in commands if raw.get(f"cmd__{name}")]
    if len(terminal_flags) > 1:
        raise ValueError(f"terminal commands are mutually exclusive: {terminal_flags}")
    command = None
    if terminal_flags:
        name = terminal_flags[0]
        info = commands[name]
        if provider not in info.allowed:
            raise ValueError(f"--{name} is only meaningful with --provider {sorted(info.allowed)}")
        if args.list or args.dry_run or args.force:
            raise ValueError(f"--{name} cannot be combined with --list/--dry-run/--force")
        command = info.command
    if args.check_config and (args.list or args.dry_run or args.force or command is not None):
        raise ValueError("--check-config cannot be combined with --list/--dry-run/--force/terminal commands")
    if not raw.get("scenario") and (
        (command and command.needs_cases)
        or not (command or args.check_config or args.list)
        or "template" in raw
        or "image" in raw
    ):
        available = sm.discover_build_scenarios(raw.get("artifacts_root"))
        raise ValueError(f"--scenario is required; available: {available}")
    if "template" in raw and not _split_templates(raw["template"]):
        raise ValueError("--template requires a name")
    return command


def _build_context(
    args: argparse.Namespace,
    spec: ProviderSpec,
    module: Any,
    artifacts_root: Path,
    arch: str,
    phases: Sequence[str],
    merged: Mapping[str, Any],
    mapping_out: Path | None,
) -> BuildContext:
    scenario = getattr(args, "scenario", None)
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
    return BuildContext(
        scenario=scenario,
        scenario_dir=scenario_dir,
        traces_dir=scenario_dir / "traces" if scenario else None,
        images_dir=images_dir,
        artifacts_root=artifacts_root,
        arch=arch,
        provider=args.provider,
        config_block=spec.config_block,
        phases=tuple(phases),
        options=merged,
        dry_run=args.dry_run,
        force=args.force,
        jobs=args.jobs,
        runner=Runner(
            dry_run=args.dry_run,
            echo=logger.debug if args.jobs > 1 and not args.dry_run else None,
            sensitive_values=proxy_secrets(merged),
        ),
        logs_dir=logs_dir,
        build_dir=build_dir,
        mapping_out=mapping_out,
        provider_module=module,
    )


def _next_steps(ctx: BuildContext) -> None:
    if ctx.provider_module.BUILD_PHASE not in ctx.phases:
        return
    runtime_provider = _RUNTIME_PROVIDER.get(ctx.provider, ctx.provider)
    if ctx.provider == "e2b":
        logger.info("Use replay.mode=exec_only with the stock E2B runtime (config/common/replay-exec-only.yaml).")
    logger.info(
        "Next: bench-core --provider %s --config <config> --scenario %s -n 8 --test-duration 600",
        runtime_provider,
        ctx.scenario,
    )
    logger.info("Runbook: artifacts/%s/README.md", ctx.scenario)
    if ctx.mapping_out is not None:
        logger.info("Configure replay.template_manifest: %s", ctx.mapping_out.resolve())
    if ctx.scenario == "webarena":
        logger.info("Note: set REPLAY_TARGET_HOST=<site-ip> when running bench-core")


def _execute(cases: list[TemplateCase], ctx: BuildContext, args: argparse.Namespace) -> int:
    module = ctx.provider_module
    phases = ctx.phases
    warn_missing_network(ctx.options, phases)
    static_problems = list(module.preflight(cases, ctx)) if hasattr(module, "preflight") else []
    if args.check_config and hasattr(module, "check_config"):
        static_problems += list(module.check_config(cases, ctx))
    if static_problems and "push" in phases and not args.dry_run:
        logger.error(REGISTRY_HELP)
    if args.check_config:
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
        summary = run_pipeline(cases, ctx, module, phases, jobs=ctx.jobs)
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
    report_summary(ctx, cases, summary, vars(args))
    if post_rc:
        logger.error("ERROR: post_run failed (exit %s)", post_rc)
    if summary.failures or post_rc:
        return 1
    _next_steps(ctx)
    return 0


def _main(argv: Sequence[str] | None, registry: Mapping[str, ProviderSpec] | None) -> int:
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
    try:
        command = _validate_args(args, owners, commands)
        phases = _resolve_phases(raw.get("phase"), module)
    except ValueError as exc:
        logger.error("ERROR: %s", redact(exc))
        return 2
    scenario = raw.get("scenario")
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
        validation_phases = command.validation_phases if command else phases
        if args.check_config and not scenario and "phase" not in raw:
            validation_phases = getattr(module, "CONFIG_ONLY_VALIDATION_PHASES", phases)
        option_problems = module.validate_phases(merged, validation_phases)
    elif hasattr(module, "validate_options"):
        option_problems = module.validate_options(merged)
    if option_problems:
        for problem in option_problems:
            logger.error("ERROR: %s", redact(problem))
        if any("registry" in problem for problem in option_problems):
            logger.error(REGISTRY_HELP)
        return 1
    _print_effective(merged, sources)

    cases = []
    if scenario:
        try:
            all_cases = sm.load_cases(scenario, arch, root=artifacts_root)
            cases = sm.select_cases(all_cases, _split_templates(raw.get("template")), raw.get("image"))
        except ValueError as exc:
            logger.error("ERROR: %s", redact(exc))
            logger.error(
                "ERROR: buildable scenarios: %s (fake/docker need no template)",
                sm.discover_build_scenarios(artifacts_root),
            )
            return 1
    ctx = _build_context(args, spec, module, artifacts_root, arch, phases, merged, mapping_out)
    if scenario and hasattr(module, "validate_targets"):
        # Include unselected owners: a filtered run must not overwrite their tags.
        module.validate_targets(all_cases, ctx)
        if "image" in raw:
            override = cases[0]
            module.validate_targets([override if c.template == override.template else c for c in all_cases], ctx)

    if args.list:
        logger.info("scenario=%s provider=%s arch=%s phases=%s", scenario, provider, arch, phases)
        for case in cases:
            if hasattr(module, "list_target"):
                target = module.list_target(case, ctx)
            elif phases == ["pull"]:
                target = case.remote
            else:
                target = ctx.target(case)
                if module.BUILD_PHASE in phases:
                    target = pull_ref(target, ctx.options)
            logger.info(
                "%s replays=%d remote=%s target=%s",
                case.template,
                len(case.replays),
                case.remote,
                target,
            )
            for replay in case.replays:
                logger.info("  %s", replay)
        return 0
    if command is not None:
        return command.handler(cases, ctx)

    return _execute(cases, ctx, args)
