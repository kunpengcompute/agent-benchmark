import socket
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
