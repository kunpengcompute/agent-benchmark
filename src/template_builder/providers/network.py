"""Network inputs used only by disposable Docker build stages."""

import ipaddress
import os
import re
import socket
from urllib.parse import urlsplit

PROXIES = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")


def proxy_env(enabled):
    result = {}
    if enabled:
        for key in PROXIES:
            value = os.getenv(key) or os.getenv(key.upper())
            if value:
                result[key] = result[key.upper()] = value
    return result


def docker_network(options, dry_run=False):
    mode = options.get("build_network", "default")
    env = proxy_env(options.get("build_proxy", True) and mode != "none")
    hosts = {}
    for key in PROXIES[:-1]:
        raw = env.get(key)
        if not raw:
            continue
        try:
            host = urlsplit(raw if "://" in raw else "http://" + raw).hostname
        except ValueError:
            raise ValueError("invalid proxy hostname") from None
        if not host:
            raise ValueError("missing proxy hostname")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if host == "localhost":
                mode = "host"
            elif not dry_run:
                try:
                    ip = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)[0][4][0]
                except OSError:
                    continue
                if ipaddress.ip_address(ip).is_loopback:
                    mode = "host"
                hosts[host] = ip
        else:
            if address.is_loopback:
                mode = "host"
    argv = ["--network", mode]
    for host, ip in hosts.items():
        argv.extend(["--add-host", f"{host}:{ip}"])
    return argv, env


def validate_network(options):
    errors = []
    mirror = options.get("apt_mirror")
    if mirror and (
        not isinstance(mirror, str) or not re.fullmatch(r"https?://[a-zA-Z0-9.-]+(?::\d+)?(?:/[\w/.-]*)?", mirror)
    ):
        errors.append("apt_mirror must be an HTTP(S) URL without credentials")
    if options.get("build_network", "default") not in ("default", "host", "none"):
        errors.append("invalid build_network")
    return errors


def pull_ref(ref, options):
    prefix = options.get("pull_registry")
    return prefix.rstrip("/") + "/" + ref.rsplit("/", 1)[-1] if prefix else ref


# Do not edit the base's sources. Apt sees only a temporary official-source list.
APT = r"""set -eu
. /etc/os-release
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/parts"
: > "$tmp/base.list"
if [ -n "${APT_MIRROR:-}" ]; then
    case "$ID" in
        ubuntu) printf 'deb %s %s main universe\n' "$APT_MIRROR" "$VERSION_CODENAME" > "$tmp/base.list" ;;
        debian) printf 'deb %s %s main\n' "$APT_MIRROR" "$VERSION_CODENAME" > "$tmp/base.list" ;;
        *) echo 'unsupported apt distribution' >&2; exit 1 ;;
    esac
else
    case "$ID" in ubuntu|debian) ;; *) echo 'unsupported apt distribution' >&2; exit 1 ;; esac
    if [ -f /etc/apt/sources.list ]; then
        grep -E '^[[:space:]]*deb[[:space:]]+(\[[^]]+\][[:space:]]+)?https?://([a-zA-Z0-9-]+\.)*(ubuntu\.com|debian\.org)/' /etc/apt/sources.list > "$tmp/base.list" || :
    fi
    if [ -f "/etc/apt/sources.list.d/$ID.sources" ]; then
        cp "/etc/apt/sources.list.d/$ID.sources" "$tmp/parts/"
    fi
fi
set -- -o Dir::Etc::sourcelist="$tmp/base.list" -o Dir::Etc::sourceparts="$tmp/parts" -o Acquire::Retries=2 -o APT::Update::Error-Mode=any
apt-get "$@" update
apt-get "$@" install -y --no-install-recommends """
