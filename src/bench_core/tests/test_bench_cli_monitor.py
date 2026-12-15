from __future__ import annotations

from bench_core.bench import build_arg_parser
from bench_core.config import KernelConfig
from bench_core.observability import monitor as monitor_mod
from bench_core.observability.monitor import MonitorConfig, MonitorController
from env_provider.fake import FakeProvider


def _parse(args):
    return build_arg_parser().parse_args(args)


def test_vm_monitor_default_auto():
    assert _parse(["--config", "x"]).vm_monitor == "auto"


def test_no_vm_monitor_short_circuits():
    args = _parse(["--config", "x", "--no-vm-monitor"])
    assert args.no_vm_monitor is True


def test_cli_override_applied_to_config():
    from bench_core.bench import _apply_monitor_override

    cfg = KernelConfig.from_raw({"sandbox": {"total_count": 1}, "monitor": {"enabled": "true"}})
    _apply_monitor_override(cfg, _parse(["--config", "x", "--no-vm-monitor"]))
    assert cfg.monitor.enabled == "false"

    cfg2 = KernelConfig.from_raw({"sandbox": {"total_count": 1}})
    _apply_monitor_override(cfg2, _parse(["--config", "x", "--vm-monitor", "false"]))
    assert cfg2.monitor.enabled == "false"

    cfg3 = KernelConfig.from_raw({"sandbox": {"total_count": 1}})
    _apply_monitor_override(cfg3, _parse(["--config", "x", "--vm-monitor", "true"]))
    assert cfg3.monitor.enabled == "true"


def test_no_internet_stamps_aenv_and_aenv_go_blocks():
    """CLI --no-internet must stamp both blocks so aenv_go:true cannot win the merge."""
    from bench_core.bench import _apply_no_internet_override
    from env_provider.e2b.config import Config

    raw = {
        "aenv": {"template": "base-tpl", "allow_internet_access": True},
        "aenv_go": {"allow_internet_access": True, "go_client_bin": "/stub/go"},
    }
    _apply_no_internet_override(raw, "aenv-go")
    assert raw["aenv"]["allow_internet_access"] is False
    assert raw["aenv_go"]["allow_internet_access"] is False

    # Same merge aenv_go.build_provider uses: aenv_go overrides aenv key-by-key.
    base = dict(raw.get("aenv") or {})
    go_block = dict(raw.get("aenv_go") or {})
    base.pop("env", None)
    go_block.pop("env", None)
    merged = {**base, **go_block}
    assert Config.from_raw({"aenv": merged}, block="aenv").allow_internet_access is False


def test_no_internet_ignored_for_unsupported_provider():
    from bench_core.bench import _apply_no_internet_override

    raw: dict = {}
    _apply_no_internet_override(raw, "docker")
    assert "aenv" not in raw
    assert "e2b" not in raw


def test_dns_fail_fast_cli_flag_and_override():
    """CLI --dns-fail-fast parses and stamps both aenv/aenv_go blocks (and ignores unsupported providers)."""
    from bench_core.bench import _apply_dns_fail_fast_override
    from env_provider.e2b.config import Config

    assert _parse(["--config", "x"]).dns_fail_fast is False
    assert _parse(["--config", "x", "--dns-fail-fast"]).dns_fail_fast is True

    raw = {
        "aenv": {"template": "base-tpl", "dns_fail_fast": False},
        "aenv_go": {"dns_fail_fast": False, "go_client_bin": "/stub/go"},
    }
    _apply_dns_fail_fast_override(raw, "aenv-go")
    assert raw["aenv"]["dns_fail_fast"] is True
    assert raw["aenv_go"]["dns_fail_fast"] is True

    base = dict(raw.get("aenv") or {})
    go_block = dict(raw.get("aenv_go") or {})
    base.pop("env", None)
    go_block.pop("env", None)
    assert Config.from_raw({"aenv": {**base, **go_block}}, block="aenv").dns_fail_fast is True

    raw_e2b: dict = {}
    _apply_dns_fail_fast_override(raw_e2b, "e2b")
    assert raw_e2b["e2b"]["dns_fail_fast"] is True

    raw_docker: dict = {}
    _apply_dns_fail_fast_override(raw_docker, "docker")
    assert "aenv" not in raw_docker
    assert "e2b" not in raw_docker


def test_provider_vmm_type_matches_the_shipped_providers():
    """Resolved from the class attribute alone -- no SDK, no provider instance."""
    from bench_core.bench import provider_vmm_type

    assert provider_vmm_type("e2b") == "firecracker"
    assert provider_vmm_type("aenv") == "firecracker"  # subclasses E2BProvider
    assert provider_vmm_type("cubesandbox") == "cubesandbox"
    assert provider_vmm_type("docker") is None
    assert provider_vmm_type("fake") is None


# ---- monitor.skip forwarding (vm-monitor --no-X flags) ----


def test_monitor_config_skip_from_raw_list():
    mc = MonitorConfig.from_raw({"skip": ["swap", "devkit-mem"]})
    assert mc.skip == ["swap", "devkit-mem"]


def test_monitor_config_skip_from_comma_string_is_stripped():
    # A YAML scalar string is tolerated: split on comma + strip whitespace.
    mc = MonitorConfig.from_raw({"skip": "swap, devkit-mem , bogus"})
    assert mc.skip == ["swap", "devkit-mem", "bogus"]


def _controller_with_skip(skip, monkeypatch, tmp_path):
    """Build a MonitorController whose _cmd reflects the skip list (vm-monitor
    binary faked so _build_cmd does not short-circuit on a missing binary)."""
    monkeypatch.setattr(monitor_mod.shutil, "which", lambda _name: "/fake/vm-monitor")
    cfg = KernelConfig.from_raw(
        {
            "sandbox": {"total_count": 1},
            "monitor": {"enabled": "true", "vmm": "qemu", "skip": skip},
        }
    )
    # output_dir must be a real path the controller can reference (no mkdir in __init__).
    cfg.output_dir = str(tmp_path)
    return MonitorController(cfg, FakeProvider(count=1))


def test_build_cmd_forwards_skip_as_no_flags(monkeypatch, tmp_path):
    c = _controller_with_skip(["swap", "devkit-mem"], monkeypatch, tmp_path)
    assert "--no-swap" in c._cmd
    assert "--no-devkit-mem" in c._cmd


def test_build_cmd_warns_and_drops_unknown_skip(monkeypatch, tmp_path, caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="bench_core.observability.monitor")
    c = _controller_with_skip(["swap", "bogus"], monkeypatch, tmp_path)
    assert "--no-swap" in c._cmd
    assert "--no-bogus" not in c._cmd
    assert any("Unknown collector name: bogus" in r.message for r in caplog.records)


def test_build_cmd_forwards_psi_skip(monkeypatch, tmp_path):
    c = _controller_with_skip(["psi"], monkeypatch, tmp_path)
    assert "--no-psi" in c._cmd
