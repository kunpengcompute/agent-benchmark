"""Seam tests for the real e2b :class:`SandboxManager`.

The provider/adapter tests (``test_e2b_provider.py``) mock the manager itself, so
the real manager's SDK wiring -- ``_create_single`` (FC_BIND env, Sandbox.create
kwargs), ``_list_existing`` (paginator flatten), ``_attach`` (Sandbox.connect),
``_exec_probe`` (commands.run -> tuple), ``_kill_one`` (sbx.kill) -- has no
coverage. These tests inject a controllable fake ``Sandbox`` class into the
manager module and drive the real base lifecycle (create_all / detect_existing /
detect_from_file / cleanup_all) through it, locking the seam contract.

The e2b SDK is an optional extra; the manager module imports ``Sandbox`` under a
try/except that falls back to an inline mock. These tests replace that binding
with a controllable fake, so no SDK install is needed.
"""
from __future__ import annotations

from threading import Event

import pytest

from bench_core.config import EngineConfig
from env_provider.e2b import manager as manager_mod
from env_provider.e2b.config import Config
from env_provider.e2b.manager import DNS_FAIL_FAST_NAMESERVER, DNS_FAIL_FAST_RESOLV_CONF, SandboxManager


# -------------------------------------------------------------------- e2b fakes
class _RunResult:
    def __init__(self, exit_code: int = 0, stdout: str = "", stderr: str = ""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class _FakeCommands:
    """e2b Sandbox.commands stand-in. Returns a listening port line for any
    probe when ``ready``; records every run call."""

    def __init__(self, *, ready: bool = True):
        self._ready = ready
        self.calls: list[str] = []

    def run(self, cmd, user="root", timeout=60):  # noqa: ARG002
        self.calls.append(cmd)
        if self._ready:
            return _RunResult(0, "0.0.0.0:18789 0.0.0.0:*\n", "")
        return _RunResult(1, "", "")


class _FakeSandbox:
    """A single e2b Sandbox handle (created or connected)."""

    def __init__(self, sid: str):
        self.sandbox_id = sid
        self.commands = _FakeCommands()
        self.killed = False

    def kill(self):
        self.killed = True


class _FakeListed:
    """A listed (running) sandbox from Sandbox.list()."""

    def __init__(self, sid: str, metadata: dict | None = None):
        self.sandbox_id = sid
        self.metadata = metadata or {}


class _FakePaginator:
    def __init__(self, items: list):
        self._items = items
        self._consumed = False

    @property
    def has_next(self) -> bool:
        return not self._consumed

    def next_items(self) -> list:
        if self._consumed:
            return []
        self._consumed = True
        return self._items


class _FakeSandboxCls:
    """Stand-in for the ``e2b.Sandbox`` class (static create/list/connect)."""

    def __init__(self):
        self.created: list = []  # (template, timeout, envs, sandbox)
        self.list_items: list[_FakeListed] = []
        self.connected: list[str] = []

    def create(self, template, timeout=86400, envs=None, metadata=None, allow_internet_access=True, **kwargs):
        sbx = _FakeSandbox(f"sbx-{len(self.created) + 1}")
        self.created.append((template, timeout, envs, sbx, allow_internet_access))
        return sbx

    def list(self):
        return _FakePaginator(self.list_items)

    def connect(self, sid):
        sbx = _FakeSandbox(sid)
        self.connected.append(sid)
        return sbx


# --------------------------------------------------------------------- helpers
def _kc(**kw) -> EngineConfig:
    kw.setdefault("workflow_type", "browser")
    return EngineConfig(total_count=kw.pop("total_count", 2), **kw)


def _patch(monkeypatch, fake: _FakeSandboxCls) -> _FakeSandboxCls:
    monkeypatch.setattr("env_provider.e2b.manager.Sandbox", fake)
    return fake


# --------------------------------------------------------------------- _create_single
class TestCreateSingle:
    def test_sets_handle_metrics_and_fc_bind_round_robin(self, monkeypatch):
        fake = _patch(monkeypatch, _FakeSandboxCls())
        cfg = Config(numa_bind=[2, 3])  # round-robin across nodes 2,3
        mgr = SandboxManager(_kc(total_count=1), cfg, Event())

        s1 = mgr._new_state(1)
        r1 = mgr._create_single(s1)
        assert r1["success"] is True
        assert s1.sandbox_obj is not None
        assert s1.creation_metrics.status.value == "created"
        assert s1.creation_metrics.create_elapsed >= 0.0
        template, timeout, envs, *_ = fake.created[0]
        assert template == cfg.template
        assert envs == {"FC_BIND": "2"}  # sandbox 1 -> node 2

        # sandbox 2 round-robins to node 3
        s2 = mgr._new_state(2)
        mgr._create_single(s2)
        assert fake.created[1][2] == {"FC_BIND": "3"}

    def test_no_numa_means_envs_none(self, monkeypatch):
        fake = _patch(monkeypatch, _FakeSandboxCls())
        mgr = SandboxManager(_kc(total_count=1), Config(numa_bind=None), Event())
        mgr._create_single(mgr._new_state(1))
        assert fake.created[0][2] is None  # envs=None when no numa binding

    def test_forwards_allow_internet_access_to_sdk(self, monkeypatch):
        fake = _patch(monkeypatch, _FakeSandboxCls())
        mgr = SandboxManager(_kc(total_count=1), Config(allow_internet_access=False), Event())
        mgr._create_single(mgr._new_state(1))
        assert fake.created[0][4] is False

    def test_create_exception_returns_failure(self, monkeypatch):
        fake = _FakeSandboxCls()
        fake.create = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("create failed"))
        _patch(monkeypatch, fake)
        mgr = SandboxManager(_kc(total_count=1), Config(), Event())
        result = mgr._create_single(mgr._new_state(1))
        assert result["success"] is False
        assert "create failed" in result["error"]


# --------------------------------------------------------------------- dns_fail_fast
class _FakeCommandExitError(RuntimeError):
    """Mirrors real e2b SDK CommandExitException (carries exit_code/stdout/stderr)."""

    def __init__(self, exit_code: int, stdout: str = "", stderr: str = ""):
        super().__init__(stderr or f"exit status {exit_code}")
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class _ResolvConfCommands(_FakeCommands):
    """``commands`` answering the dns_fail_fast rewrite like a live sandbox.

    Supports scripted outcomes (ok, read-only exit, E2B SDK CommandExitException,
    stale nameserver output, transient transport errors with optional recovery).
    Any non-resolv.conf command falls through to the readiness probe.
    """

    def __init__(
        self,
        *,
        applied: bool = True,
        raises: bool = False,
        sdk_exit_exc: bool = False,
        stdout_override: str | None = None,
        fail_times: int = 0,
    ):
        super().__init__()
        self._applied = applied
        self._raises = raises
        self._sdk_exit_exc = sdk_exit_exc
        self._stdout_override = stdout_override
        self._fail_times = fail_times
        self.dns_calls: list[tuple[str, str, int]] = []
        self.log: list[str] = []

    def run(self, cmd, user="root", timeout=60):
        if "resolv.conf" not in cmd:
            self.log.append("probe")
            return super().run(cmd, user=user, timeout=timeout)
        self.log.append("dns")
        self.dns_calls.append((cmd, user, timeout))
        if self._fail_times > 0:
            self._fail_times -= 1
            raise RuntimeError("502 envd not ready yet")
        if self._raises:
            raise RuntimeError("envd connection closed")
        if self._sdk_exit_exc:
            raise _FakeCommandExitError(1, "", "can't create /etc/resolv.conf: read-only file system")
        if self._stdout_override is not None:
            return _RunResult(0, self._stdout_override, "")
        if self._applied:
            return _RunResult(0, DNS_FAIL_FAST_RESOLV_CONF, "")
        return _RunResult(1, "", "can't create /etc/resolv.conf: read-only file system")


class _ResolvConfSandboxCls(_FakeSandboxCls):
    """``_FakeSandboxCls`` whose created sandboxes answer the resolv.conf rewrite."""

    def __init__(self, **kw):
        super().__init__()
        self._commands_kw = kw

    def create(self, *a, **kw):
        sbx = super().create(*a, **kw)
        sbx.commands = _ResolvConfCommands(**self._commands_kw)
        return sbx


class TestDnsFailFast:
    def test_rewrites_resolv_conf_as_root_with_single_line_command(self, monkeypatch):
        fake = _patch(monkeypatch, _ResolvConfSandboxCls())
        cfg = Config(allow_internet_access=False, dns_fail_fast=True)
        mgr = SandboxManager(_kc(total_count=1), cfg, Event())

        assert mgr._create_single(mgr._new_state(1))["success"] is True
        [(cmd, user, _timeout)] = fake.created[0][3].commands.dns_calls
        assert "\n" not in cmd  # single-line command; printf handles newline escape
        assert DNS_FAIL_FAST_NAMESERVER in cmd
        assert "/etc/resolv.conf" in cmd
        assert user == "root"

    def test_tolerates_login_shell_banner_around_nameserver_line(self, monkeypatch):
        banner_out = f"Welcome to Ubuntu 24.04\n{DNS_FAIL_FAST_RESOLV_CONF}"
        _patch(monkeypatch, _ResolvConfSandboxCls(stdout_override=banner_out))
        cfg = Config(allow_internet_access=False, dns_fail_fast=True)
        mgr = SandboxManager(_kc(total_count=1), cfg, Event())

        assert mgr._create_single(mgr._new_state(1))["success"] is True

    def test_off_by_default_runs_no_command(self, monkeypatch):
        fake = _patch(monkeypatch, _ResolvConfSandboxCls())
        mgr = SandboxManager(_kc(total_count=1), Config(), Event())

        mgr._create_single(mgr._new_state(1))
        assert fake.created[0][3].commands.log == []

    def test_create_all_rewrites_before_the_ready_probe(self, monkeypatch):
        fake = _patch(monkeypatch, _ResolvConfSandboxCls())
        cfg = Config(allow_internet_access=False, dns_fail_fast=True)
        mgr = SandboxManager(_kc(total_count=1), cfg, Event())

        states = mgr.create_all()
        assert states[1].creation_metrics.status.value == "port_ready"
        assert fake.created[0][3].commands.log[0] == "dns"  # rewrite first, probe after

    @pytest.mark.parametrize(
        ("commands_kw", "expected_attempts"),
        [
            ({"applied": False}, 1),
            ({"sdk_exit_exc": True}, 1),
            ({"stdout_override": f"nameserver 8.8.8.8\n{DNS_FAIL_FAST_RESOLV_CONF}"}, 1),
            ({"raises": True}, manager_mod._DNS_FAIL_FAST_MAX_ATTEMPTS),
        ],
        ids=["read-only", "sdk-exit-exc", "stale-nameserver", "exec-error"],
    )
    def test_unrewritable_resolv_conf_fails_create_and_tears_down(self, monkeypatch, commands_kw, expected_attempts):
        monkeypatch.setattr(manager_mod, "_DNS_FAIL_FAST_RETRY_INTERVAL", 0.0)
        fake = _patch(monkeypatch, _ResolvConfSandboxCls(**commands_kw))
        cfg = Config(allow_internet_access=False, dns_fail_fast=True)
        mgr = SandboxManager(_kc(total_count=1), cfg, Event())

        state = mgr._new_state(1)
        result = mgr._create_single(state)
        assert result["success"] is False
        assert result["error"].startswith("dns fail-fast preparation failed")
        assert state.creation_metrics.create_elapsed >= 0.0  # API create time is still reported
        assert len(fake.created[0][3].commands.dns_calls) == expected_attempts
        assert fake.created[0][3].killed is True
        assert state.is_alive is False
        assert state.torn_down is True

    @pytest.mark.parametrize(
        "commands_kw",
        [{"applied": False}, {"sdk_exit_exc": True}],
        ids=["exit-result", "sdk-exit-exc"],
    )
    def test_read_only_resolv_conf_error_names_the_cause(self, monkeypatch, commands_kw):
        _patch(monkeypatch, _ResolvConfSandboxCls(**commands_kw))
        cfg = Config(allow_internet_access=False, dns_fail_fast=True)
        mgr = SandboxManager(_kc(total_count=1), cfg, Event())

        result = mgr._create_single(mgr._new_state(1))
        assert "read-only file system" in result["error"]

    def test_transient_exec_error_recovers_on_retry(self, monkeypatch):
        monkeypatch.setattr(manager_mod, "_DNS_FAIL_FAST_RETRY_INTERVAL", 0.0)
        fake = _patch(monkeypatch, _ResolvConfSandboxCls(fail_times=2))
        cfg = Config(allow_internet_access=False, dns_fail_fast=True)
        mgr = SandboxManager(_kc(total_count=1), cfg, Event())

        state = mgr._new_state(1)
        result = mgr._create_single(state)
        assert result["success"] is True
        assert len(fake.created[0][3].commands.dns_calls) == 3
        assert fake.created[0][3].killed is False

    def test_warns_when_enabled_with_internet_access_allowed(self, monkeypatch, caplog):
        import logging

        _patch(monkeypatch, _ResolvConfSandboxCls())
        caplog.set_level(logging.WARNING, logger="env_provider.e2b.manager")
        SandboxManager(_kc(total_count=1), Config(allow_internet_access=True, dns_fail_fast=True), Event())
        assert any("dns_fail_fast=true with allow_internet_access=true" in r.message for r in caplog.records)

        caplog.clear()
        SandboxManager(_kc(total_count=1), Config(allow_internet_access=False, dns_fail_fast=True), Event())
        assert not any("dns_fail_fast=true with allow_internet_access=true" in r.message for r in caplog.records)

    def test_create_header_extras_surfaces_offline_knobs(self, monkeypatch):
        _patch(monkeypatch, _ResolvConfSandboxCls())
        assert SandboxManager(_kc(total_count=1), Config(), Event())._create_header_extras() == []
        extras = SandboxManager(
            _kc(total_count=1), Config(allow_internet_access=False, dns_fail_fast=True), Event()
        )._create_header_extras()
        assert any("allow_internet_access=false" in line for line in extras)
        assert any("DNS fail-fast" in line for line in extras)


# --------------------------------------------------------------------- _list_existing
class TestListExisting:
    def test_flattens_paginator_single_page(self, monkeypatch):
        fake = _patch(monkeypatch, _FakeSandboxCls())
        fake.list_items = [_FakeListed("a"), _FakeListed("b"), _FakeListed("c")]
        mgr = SandboxManager(_kc(), Config(), Event())
        assert len(mgr._list_existing()) == 3

    def test_drains_paginator_until_no_next(self, monkeypatch):
        # The real e2b paginator yields items per page via has_next/next_items;
        # _list_existing must drain it via the while-has_next loop.
        fake = _patch(monkeypatch, _FakeSandboxCls())
        fake.list_items = [_FakeListed("a"), _FakeListed("b"), _FakeListed("c")]
        mgr = SandboxManager(_kc(), Config(), Event())
        assert len(mgr._list_existing()) == 3
        # Sandbox.list() returns a fresh paginator each call (real e2b behavior),
        # so a second _list_existing is NOT a no-op -- it lists again.
        assert len(mgr._list_existing()) == 3


# --------------------------------------------------------------------- _exec_probe
class TestExecProbe:
    def test_translates_run_result_to_tuple(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        mgr = SandboxManager(_kc(), Config(), Event())
        sbx = _FakeSandbox("x")
        exit_code, stdout, stderr = mgr._exec_probe(sbx, "uname -a", 10)
        assert exit_code == 0
        assert "0.0.0.0" in stdout
        assert stderr == ""


# --------------------------------------------------------------------- create_all
class TestCreateAll:
    def test_browser_create_marks_port_ready(self, monkeypatch):
        fake = _patch(monkeypatch, _FakeSandboxCls())
        mgr = SandboxManager(_kc(total_count=3, workflow_type="browser"), Config(), Event())
        states = mgr.create_all()
        assert sorted(states) == [1, 2, 3]
        for s in states.values():
            assert s.creation_metrics.status.value == "port_ready"
            assert s.sandbox_obj is not None
            assert s.creation_metrics.port_wait_elapsed >= 0.0
        assert len(fake.created) == 3


# --------------------------------------------------------------------- detect
class TestDetectExisting:
    def test_attaches_via_connect_and_marks_ready(self, monkeypatch):
        fake = _patch(monkeypatch, _FakeSandboxCls())
        fake.list_items = [_FakeListed("sbx-a"), _FakeListed("sbx-b")]
        mgr = SandboxManager(_kc(workflow_type="browser"), Config(), Event())
        states = mgr.detect_existing()
        assert sorted(states) == [1, 2]
        assert fake.connected == ["sbx-a", "sbx-b"]
        for s in states.values():
            assert s.creation_metrics.status.value == "port_ready"

    def test_empty_list_returns_empty(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        mgr = SandboxManager(_kc(), Config(), Event())
        assert mgr.detect_existing() == {}


class TestDetectFromFile:
    def test_matches_ids_and_attaches_only_matched(self, monkeypatch, tmp_path):
        fake = _patch(monkeypatch, _FakeSandboxCls())
        fake.list_items = [_FakeListed("sbx-a"), _FakeListed("sbx-b"), _FakeListed("sbx-c")]
        ids = tmp_path / "ids.txt"
        ids.write_text("sbx-a\nsbx-c\n")
        mgr = SandboxManager(_kc(), Config(), Event())
        states = mgr.detect_from_file(str(ids))
        assert sorted(states) == [1, 2]
        assert fake.connected == ["sbx-a", "sbx-c"]  # sbx-b skipped

    def test_missing_file_raises(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        mgr = SandboxManager(_kc(), Config(), Event())
        with pytest.raises(FileNotFoundError):
            mgr.detect_from_file("/no/such/ids.txt")

    def test_recovers_template_binding_from_id_file(self, monkeypatch, tmp_path):
        # Multi-template replay persists "<id>\t<template>" in the IDs file;
        # detect_from_file must stamp the recovered template onto
        # _slot_templates so _to_instance re-binds it (affinity routing
        # otherwise sees template=None and orphan-skips every trajectory).
        fake = _patch(monkeypatch, _FakeSandboxCls())
        fake.list_items = [_FakeListed("sbx-a"), _FakeListed("sbx-b")]
        ids = tmp_path / "ids.txt"
        ids.write_text("sbx-a\tswb-a\nsbx-b\tswb-b\n")
        mgr = SandboxManager(_kc(), Config(), Event())
        states = mgr.detect_from_file(str(ids))
        assert sorted(states) == [1, 2]
        assert mgr._slot_templates[1] == "swb-a"
        assert mgr._slot_templates[2] == "swb-b"

    def test_bare_id_line_leaves_template_none(self, monkeypatch, tmp_path):
        # Legacy IDs file (no template column) -> template stays None, so the
        # legacy single-template path is unchanged.
        fake = _patch(monkeypatch, _FakeSandboxCls())
        fake.list_items = [_FakeListed("sbx-a")]
        ids = tmp_path / "ids.txt"
        ids.write_text("sbx-a\n")
        mgr = SandboxManager(_kc(), Config(), Event())
        mgr.detect_from_file(str(ids))
        assert mgr._slot_templates[1] is None


# --------------------------------------------------------------------- cleanup_existing
class TestCleanupExisting:
    def test_lists_connects_kills_each_without_ready_check(self, monkeypatch):
        # --cleanup lists fresh, connects each, kills each -- WITHOUT the
        # readiness probe. Asserts connect was called per listed id and each
        # handle was killed.
        fake = _patch(monkeypatch, _FakeSandboxCls())
        fake.list_items = [_FakeListed("sbx-a"), _FakeListed("sbx-b")]
        mgr = SandboxManager(_kc(), Config(), Event())

        killed = mgr.cleanup_existing()

        assert killed == 2
        assert fake.connected == ["sbx-a", "sbx-b"]  # connected, not just listed
        # Each connected handle was killed (FakeSandbox.kill sets .killed).
        # connect() returns a fresh _FakeSandbox; we can't reach them directly,
        # so assert via the list/connect counts instead -- already covered above.
        # Ready checker is never built (no readiness probe on teardown).
        assert mgr._ready is None

    def test_empty_list_kills_none(self, monkeypatch):
        fake = _patch(monkeypatch, _FakeSandboxCls())
        fake.list_items = []
        mgr = SandboxManager(_kc(), Config(), Event())
        assert mgr.cleanup_existing() == 0
        assert fake.connected == []


# --------------------------------------------------------------------- cleanup_all
class TestCleanupAll:
    def test_kills_each_handle_and_marks_not_alive(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        mgr = SandboxManager(_kc(total_count=3), Config(), Event())
        mgr.create_all()
        mgr.cleanup_all()
        for s in mgr._states.values():
            assert s.sandbox_obj.killed is True
            assert s.is_alive is False
            # e2b keeps the original creation status (no KILLED overwrite)
            assert s.creation_metrics.status.value == "port_ready"


# --------------------------------------------------------------------- check_alive
class TestCheckAlive:
    def test_ready_handle_is_alive(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        mgr = SandboxManager(_kc(total_count=1), Config(), Event())
        state = mgr._new_state(1)
        mgr._create_single(state)
        assert mgr.check_alive(state) is True

    def test_dead_handle_returns_false(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        mgr = SandboxManager(_kc(total_count=1), Config(), Event())
        state = mgr._new_state(1)
        mgr._create_single(state)
        # Force commands.run to raise -> check_alive swallows -> False
        state.sandbox_obj.commands.run = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
        assert mgr.check_alive(state) is False


# --------------------------------------------------------------- fc cpu pin (cold-start)
class _FakeSubprocessRun:
    """Scripted subprocess.run: pgrep -> taskset -pc -> taskset -ap."""

    def __init__(self, *, pgrep: str = "1234", ap_out: str = ""):
        self.pgrep = pgrep
        self.ap_out = ap_out
        self.calls: list[list[str]] = []

    def __call__(self, args, **kw):
        self.calls.append(list(args))
        if args[-1] == "firecracker":  # pgrep ... firecracker (may follow ssh prefix)
            return _RunResult(0, self.pgrep, "")
        if "-ap" in args:
            return _RunResult(0, self.ap_out, "")
        return _RunResult(0, "", "")


def _two_thread_masks(mask: str) -> str:
    return f"pid 1's current affinity mask: {mask}\npid 2's current affinity mask: {mask}\n"


class TestParsers:
    def test_parse_cpulist(self):
        assert SandboxManager._parse_cpulist("2,3") == {2, 3}
        assert SandboxManager._parse_cpulist("2-4") == {2, 3, 4}
        assert SandboxManager._parse_cpulist("0,2-3") == {0, 2, 3}

    def test_mask_to_cpus(self):
        assert SandboxManager._mask_to_cpus("0c") == {2, 3}
        assert SandboxManager._mask_to_cpus("fff") == {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11}
        # 32-bit words, little-endian (first word = cpus 0-31)
        assert SandboxManager._mask_to_cpus("00000000,0000000c") == {34, 35}
        assert SandboxManager._mask_to_cpus("0000000c,00000000") == {2, 3}


class TestPinAndVerifyFc:
    def test_no_pin_cpus_returns_none(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        mgr = SandboxManager(_kc(total_count=1), Config(), Event())
        assert mgr._pin_and_verify_fc() is None

    def test_pins_and_verifies_ok(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        fake_run = _FakeSubprocessRun(ap_out=_two_thread_masks("0c"))
        monkeypatch.setattr("env_provider.e2b.manager.subprocess.run", fake_run)
        mgr = SandboxManager(_kc(total_count=1), Config(pin_cpus="2,3"), Event())
        assert mgr._pin_and_verify_fc() is None
        assert fake_run.calls == [
            ["pgrep", "-fn", "firecracker"],
            ["taskset", "-a", "-pc", "2,3", "1234"],
            ["taskset", "-ap", "1234"],
        ]

    def test_remote_prefix_prepends_ssh(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        fake_run = _FakeSubprocessRun(ap_out=_two_thread_masks("0c"))
        monkeypatch.setattr("env_provider.e2b.manager.subprocess.run", fake_run)
        mgr = SandboxManager(_kc(total_count=1), Config(pin_cpus="2,3", pin_cmd_prefix="ssh user@host"), Event())
        assert mgr._pin_and_verify_fc() is None
        assert fake_run.calls[0] == ["ssh", "user@host", "pgrep", "-fn", "firecracker"]

    def test_pgrep_no_pid_returns_error(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        fake_run = _FakeSubprocessRun(pgrep="")
        monkeypatch.setattr("env_provider.e2b.manager.subprocess.run", fake_run)
        mgr = SandboxManager(_kc(total_count=1), Config(pin_cpus="2,3"), Event())
        assert "no PID" in mgr._pin_and_verify_fc()

    def test_wrong_mask_returns_error(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        # wanted {2,3} but threads are on {1,2} (0x6)
        fake_run = _FakeSubprocessRun(ap_out=_two_thread_masks("6"))
        monkeypatch.setattr("env_provider.e2b.manager.subprocess.run", fake_run)
        mgr = SandboxManager(_kc(total_count=1), Config(pin_cpus="2,3"), Event())
        err = mgr._pin_and_verify_fc()
        assert err is not None
        assert "verify failed" in err


class TestCreateSinglePin:
    def test_pin_failure_fails_creation(self, monkeypatch):
        fake = _patch(monkeypatch, _FakeSandboxCls())
        fake_run = _FakeSubprocessRun(pgrep="")
        monkeypatch.setattr("env_provider.e2b.manager.subprocess.run", fake_run)
        mgr = SandboxManager(_kc(total_count=1), Config(pin_cpus="2,3"), Event())
        result = mgr._create_single(mgr._new_state(1))
        assert result["success"] is False
        assert "cpu pin not verified" in result["error"]

    def test_pin_ok_still_created(self, monkeypatch):
        _patch(monkeypatch, _FakeSandboxCls())
        fake_run = _FakeSubprocessRun(ap_out=_two_thread_masks("0c"))
        monkeypatch.setattr("env_provider.e2b.manager.subprocess.run", fake_run)
        mgr = SandboxManager(_kc(total_count=1), Config(pin_cpus="2,3"), Event())
        result = mgr._create_single(mgr._new_state(1))
        assert result["success"] is True


# --------------------------------------------------- create-timeout reconciliation
class _TimeoutCreateSandboxCls:
    """Fake Sandbox whose create request always times out.

    The server's create keeps running, so ``list`` eventually exposes the
    sandbox tagged with the unique ``bench_attempt`` metadata. ``appear_after``
    controls how many list calls return empty first (simulating the launch
    still in flight).
    """

    def __init__(self, *, appear_after: int):
        self.appear_after = appear_after
        self.attempt: str | None = None
        self.request_timeout: float | None = None
        self.list_calls = 0
        self.connected: list[_FakeSandbox] = []

    def create(self, template, timeout=86400, envs=None, metadata=None, allow_internet_access=True,
               request_timeout=None, **kwargs):
        self.attempt = (metadata or {}).get("bench_attempt")
        self.request_timeout = request_timeout
        raise TimeoutError("create request timed out")

    def list(self):
        self.list_calls += 1
        if self.list_calls <= self.appear_after:
            return _FakePaginator([])
        return _FakePaginator([_FakeListed("sbx-orphan", {"bench_attempt": self.attempt})])

    def connect(self, sid):
        sbx = _FakeSandbox(sid)
        self.connected.append(sbx)
        return sbx


def test_create_timeout_reconciles_and_kills_the_orphan(monkeypatch):
    """A timed-out create may still produce a running sandbox server-side. The
    manager finds it by its unique attempt token and kills it, so the slot can
    continue without exceeding the slot count."""
    fake = _TimeoutCreateSandboxCls(appear_after=1)  # empty first list, found on the second
    monkeypatch.setattr("env_provider.e2b.manager.Sandbox", fake)
    monkeypatch.setattr("env_provider.e2b.manager.time.sleep", lambda _s: None)
    cfg = Config(create_request_timeout=10.0)
    mgr = SandboxManager(_kc(total_count=1), cfg, Event())

    result = mgr._create_single(mgr._new_state(1), metadata={"trajectory_id": "t"})

    assert result["success"] is False
    assert result["unconfirmed"] is False, "the orphan was found and killed"
    assert fake.attempt, "create carries a unique attempt token"
    assert fake.request_timeout == 10.0, "the configured client budget reaches the SDK"
    assert len(fake.connected) == 1 and fake.connected[0].killed


def test_create_timeout_unknown_outcome_is_flagged(monkeypatch):
    """If the sandbox never shows up within the reconcile budget the outcome is
    unknown; the caller must retire the slot rather than create another."""
    fake = _TimeoutCreateSandboxCls(appear_after=10**9)
    monkeypatch.setattr("env_provider.e2b.manager.Sandbox", fake)
    monkeypatch.setattr("env_provider.e2b.manager.time.sleep", lambda _s: None)
    monkeypatch.setattr("env_provider.e2b.manager._RECONCILE_MIN_SEC", 0.01)
    cfg = Config(create_request_timeout=0.01)  # tiny budget; sleep is a no-op
    mgr = SandboxManager(_kc(total_count=1), cfg, Event())

    result = mgr._create_single(mgr._new_state(1))

    assert result["success"] is False
    assert result["unconfirmed"] is True
    assert fake.connected == []
    assert len(mgr._pending_create_tokens) == 1

    # The server finishes the launch after the reconcile deadline; cleanup_all
    # sweeps the pending bench_attempt token and reaps the late sandbox.
    fake.appear_after = 0
    mgr.cleanup_all()
    assert len(fake.connected) == 1 and fake.connected[0].killed
    assert mgr._pending_create_tokens == set()


def test_create_request_timeout_is_configurable_and_validated():
    assert (
        Config.from_raw({"aenv": {"create_request_timeout": 42}}, block="aenv").create_request_timeout == 42.0
    )
    with pytest.raises(ValueError, match="create_request_timeout"):
        Config.from_raw({"aenv": {"create_request_timeout": 0}}, block="aenv")
