import os
import shutil
import socket
import subprocess
import sys

import pytest

from template_builder.cli import main
from template_builder.providers import network
from template_builder.providers.e2b import safe_image_env
from template_builder.runner import Runner


@pytest.fixture(autouse=True)
def clear_proxies(monkeypatch):
    for key in network.PROXIES:
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.upper(), raising=False)


def test_offline_preview(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:8080")
    monkeypatch.delenv("CUBE_MASTER_URL", raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: pytest.fail("unexpected DNS"))
    assert main(["--scenario", "webarena", "--provider", "cubesandbox", "--dry-run"]) == 0
    assert main(["--scenario", "webarena", "--provider", "cubesandbox"]) != 0


def test_proxy_network(monkeypatch):
    proxy = "http://user:password@proxy.internal:8080"
    monkeypatch.setenv("HTTP_PROXY", proxy)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(None, None, None, None, ("10.1.2.3", 0))])
    argv, env = network.docker_network({})
    assert env["HTTP_PROXY"] == env["http_proxy"] == proxy
    assert argv == ["--network", "default", "--add-host", "proxy.internal:10.1.2.3"]
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:3128")
    assert network.docker_network({})[0][:2] == ["--network", "host"]
    assert network.docker_network({"build_network": "none"}) == (["--network", "none"], {})
    assert network.docker_network({"build_proxy": False}) == (["--network", "default"], {})


@pytest.mark.parametrize("key", network.PROXY_OPTIONS)
def test_explicit_proxy_conflicts_and_ownership(key, caplog):
    flag = "--" + key.replace("_", "-")
    value = "internal.invalid" if key == "no_proxy" else "http://example:password@proxy.invalid:80"
    assert main(["--provider", "aenv", "--list", flag, value]) == 2
    for provider in ("e2b", "cubesandbox"):
        args = ["--scenario", "osworld", "--provider", provider, "--dry-run", "--no-build-proxy"]
        assert main([*args, flag, value]) == 1
    assert "conflicts with --no-build-proxy" in caplog.text
    assert value not in caplog.text and "password" not in caplog.text


@pytest.mark.parametrize("value", ["not-a-url", "http://", "http://[::", "http://proxy:99999", "http://a\nb"])
def test_invalid_proxy_is_rejected_without_repeating_value(value):
    errors = network.validate_network({"http_proxy": value})
    assert errors and value not in str(errors)


@pytest.mark.parametrize("capture", [True, False])
def test_explicit_proxy_is_redacted_in_build_logs_and_errors(tmp_path, capture):
    path = tmp_path / "build.log"
    proxy = "http://user:top%40secret@proxy.invalid"
    runner = Runner(sensitive_values=network.proxy_secrets({"https_proxy": proxy}))
    # A separate docker start may print credentials even though only docker create received them.
    script = "import os,sys;print(os.environ['TEST_URL'], 'top' + chr(64) + 'secret', file=sys.stderr);sys.exit(1)"
    with pytest.raises(subprocess.CalledProcessError) as failure:
        runner.run([sys.executable, "-c", script], env={"TEST_URL": proxy}, log_path=path, capture=capture, check=True)
    for output in (path.read_text(), failure.value.stderr):
        assert "[redacted]" in output
        assert "proxy.invalid" not in output and "top@secret" not in output and "top%40secret" not in output


def _apt_probe(tmp_path, distro, **env):
    """Run only the disposable source filter. No host sources, package installation or network."""
    shell = shutil.which("sh")
    if not shell or not shutil.which("awk"):
        pytest.skip("requires POSIX sh and awk")
    probe = network.APT.split("set -- -o")[0].replace(". /etc/os-release", distro).replace("/etc/apt/", "./")
    return subprocess.run(
        [
            shell,
            "-ec",
            probe + 'cat "$tmp/base.list"; for f in "$tmp/parts"/*; do if [ -f "$f" ]; then cat "$f";fi;done',
        ],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "TMPDIR": ".", **env},
        text=True,
        capture_output=True,
        timeout=10,
    )


def test_deb822_keeps_only_binary_indexes(tmp_path):
    parts = tmp_path / "sources.list.d"
    parts.mkdir()
    path = parts / "debian.sources"
    path.write_bytes(
        b"Types: deb-src\nURIs: https://deb.debian.org/debian\nSuites: source-only\n\n"
        b"Types: deb deb-src\nURIs: https://deb.debian.org/debian\nSuites: mixed\n\n"
        b"URIs: https://deb.debian.org/debian\nTypes: deb-src\n deb\nSuites: folded\n\n"
        b"Types: deb\nURIs: https://deb.debian.org/debian\nSuites: binary\n"
    )
    result = _apt_probe(tmp_path, "ID=debian", APT_MIRROR="https://mirror.invalid")
    assert result.returncode == 0, result.stderr
    assert "deb-src" not in result.stdout and "source-only" not in result.stdout
    assert result.stdout.count("Types: deb\n") == result.stdout.count("URIs: https://mirror.invalid") == 3
    for suite in ("mixed", "folded", "binary"):
        assert f"Suites: {suite}" in result.stdout


def test_mirror_and_registry():
    assert not network.validate_network({"apt_mirror": "http://mirror.internal:8080/ubuntu"})
    assert network.validate_network({"apt_mirror": "http://user:password@mirror.internal"})
    assert (
        network.pull_ref("push.local/news/image:tag", {"pull_registry": "pull.local/ns/"}) == "pull.local/ns/image:tag"
    )


@pytest.mark.parametrize("capture", [True, False])
def test_log_redaction(tmp_path, monkeypatch, capture):
    path = tmp_path / "build.log"
    monkeypatch.setenv("E2B_API_KEY", "example-secret")
    lines = []
    Runner(echo=lines.append).run(
        [sys.executable, "-c", "print('example-secret http://me:password@proxy:80')"],
        log_path=path,
        capture=capture,
        check=True,
    )
    result = path.read_text() + "".join(lines)
    assert "example-secret" not in result and "password" not in result
    assert result.count("[redacted]") >= 6


def test_image_env():
    assert list(safe_image_env(["PATH=/bin", "http_proxy=x", "API_KEY=secret", "URL=https://me:pass@host"])) == [
        "PATH=/bin"
    ]


@pytest.mark.parametrize(("ip", "expected"), [("127.0.0.2", "127.0.0.2"), ("::1", "[::1]")])
def test_named_loopback(monkeypatch, ip, expected):
    for key in ("HTTP_PROXY", "https_proxy"):
        monkeypatch.setenv(key, "http://machine.internal:8080")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(None, None, None, None, (ip, 0))])
    assert network.docker_network({})[0] == ["--network", "host", "--add-host", "machine.internal:" + expected]


def test_streamed_failure_tail(tmp_path, monkeypatch):
    log = tmp_path / "log"
    monkeypatch.setenv("E2B_API_KEY", "sensitive")
    result = Runner().run(
        [sys.executable, "-c", "import os;print('x'*5000);print('failed:',os.environ['E2B_API_KEY']);exit(1)"],
        log_path=log,
    )
    assert result.returncode and len(result.stderr) <= 1024
    assert "failed: [redacted]" in result.stderr
    assert "sensitive" not in log.read_text()
    assert log.read_text().count("failed: [redacted]") == 1


@pytest.mark.parametrize("base_only", [False, True])
def test_disposable_mirror_lists(tmp_path, base_only):
    parts = tmp_path / "sources.list.d"
    parts.mkdir()
    legacy = tmp_path / "sources.list"
    original = "deb [arch=arm64 signed-by=/key] http://ports.ubuntu.com/ubuntu-ports jammy-updates main universe\n"
    legacy.write_text(original + "deb https://third.example/foo jammy third\n", newline="\n")
    (parts / "ubuntu.sources").write_text(
        "Types: deb\nURIs: https://security.ubuntu.com/ubuntu\nSuites: jammy jammy-security\n"
        "Components: main restricted\nSigned-By: /key\n\n"
        "Types: deb\nURIs: https://third.example\nSuites: other\nComponents: third\n",
        newline="\n",
    )
    result = _apt_probe(
        tmp_path,
        "ID=ubuntu; VERSION_CODENAME=jammy",
        APT_MIRROR="http://mirror.internal/ubuntu",
        APT_BASE_ONLY=str(int(base_only)),
    )
    assert result.returncode == 0, result.stderr
    assert "third" not in result.stdout and "ubuntu.com" not in result.stdout
    if base_only:
        assert result.stdout.strip() == "deb http://mirror.internal/ubuntu jammy main universe"
    else:
        assert (
            "deb [arch=arm64 signed-by=/key] http://mirror.internal/ubuntu jammy-updates main universe" in result.stdout
        )
        assert (
            "URIs: http://mirror.internal/ubuntu\nSuites: jammy jammy-security\n"
            "Components: main restricted\nSigned-By: /key" in result.stdout
        )
    assert legacy.read_text().startswith(original)


@pytest.mark.parametrize("suffix", ["", "/"])
def test_debian_security_mirror_paths(tmp_path, suffix):
    parts = tmp_path / "sources.list.d"
    parts.mkdir()
    (tmp_path / "sources.list").write_text(
        "deb http://deb.debian.org/debian bullseye main\n"
        "deb https://security.debian.org/debian-security/ bullseye-security main\n",
        newline="\n",
    )
    (parts / "debian.sources").write_text(
        "Types: deb\nURIs: http://deb.debian.org/debian\nSuites: bookworm bookworm-updates\nComponents: main\n\n"
        "Types: deb\nURIs: http://deb.debian.org/debian-security\nSuites: bookworm-security\nComponents: main\n"
    )
    mirror = "http://mirror.internal/path/debian"
    result = _apt_probe(tmp_path, "ID=debian; VERSION_CODENAME=bookworm", APT_MIRROR=mirror + suffix)
    assert result.returncode == 0, result.stderr
    assert f"deb {mirror}{suffix} bullseye main" in result.stdout
    assert f"deb {mirror}-security bullseye-security main" in result.stdout
    assert f"URIs: {mirror}{suffix}\nSuites: bookworm bookworm-updates" in result.stdout
    assert f"URIs: {mirror}-security\nSuites: bookworm-security" in result.stdout


@pytest.mark.parametrize("kind", ["folded", "third-party", "disabled"])
def test_folded_and_empty_sources(tmp_path, kind):
    parts = tmp_path / "sources.list.d"
    parts.mkdir()
    official = "https://deb.debian.org/debian"
    lines = ["Types: deb", "URIs:", " https://third.invalid/debian"]
    if kind != "third-party":
        lines.append(" " + official)
    if kind == "disabled":
        lines.append("Enabled: no")
    lines.extend(["Suites: bookworm", "Components: main", "Signed-By: /key"])
    (parts / "debian.sources").write_text("\n".join(lines) + "\n", newline="\n")
    result = _apt_probe(tmp_path, "ID=debian")
    if kind == "folded":
        assert result.returncode == 0
        assert "URIs: " + official + "\nSuites: bookworm" in result.stdout
        assert "third.invalid" not in result.stdout
    else:
        assert result.returncode != 0 and "--apt-base-only" in result.stderr


def test_redact_token_and_url_boundaries(monkeypatch):
    from template_builder.runner import redact

    monkeypatch.setenv("E2B_ACCESS_TOKEN", "secret-token")
    record = '{"endpoint":"https://host","contact":"ops@example.com"}'
    assert redact(record) == record
    assert redact("secret-token http://user:pass@proxy/") == "[redacted] http://[redacted]@proxy/"
