"""Network inputs used only by disposable Docker build stages."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import unquote, urlsplit

PROXIES = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")
PROXY_OPTIONS = ("http_proxy", "https_proxy", "no_proxy")
logger = logging.getLogger(__name__)


def proxy_env(enabled: bool, options: Mapping[str, Any] | None = None) -> dict[str, str]:
    """Pass both spellings to Docker without modifying the builder's own environment."""
    options = options or {}
    result = {}
    if enabled:
        for key in PROXIES:
            value = options.get(key) or os.getenv(key) or os.getenv(key.upper())
            if value:
                result[key] = result[key.upper()] = value
    return result


def proxy_secrets(options: Mapping[str, Any]) -> tuple[str, ...]:
    """Keep proxy values out of logs, including errors printed by child processes."""
    values = set(proxy_env(True, options).values())
    for key in PROXIES[:-1]:
        if value := options.get(key) or os.getenv(key) or os.getenv(key.upper()):
            try:
                password = urlsplit(value).password
            except ValueError:
                continue
            if password:
                values.update((password, unquote(password)))
    return tuple(sorted(values, key=len, reverse=True))


def warn_missing_network(options: Mapping[str, Any], phases: Sequence[str]) -> None:
    if "build_proxy" not in options or not {"build", "prebake"}.intersection(phases) or options.get("apt_mirror"):
        return
    env = proxy_env(options["build_proxy"] and options.get("build_network") != "none", options)
    if not any(key in env for key in PROXIES[:-1]):
        logger.warning("No build proxy or APT mirror configured. Package installation requires reachable APT sources.")


def docker_network(options: Mapping[str, Any], dry_run: bool = False) -> tuple[list[str], dict[str, str]]:
    mode = options.get("build_network", "default")
    env = proxy_env(options.get("build_proxy", True) and mode != "none", options)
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
            elif not dry_run and host not in hosts:
                try:
                    ip = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)[0][4][0]
                except OSError:
                    continue
                if ipaddress.ip_address(ip).is_loopback:
                    mode = "host"
                hosts[host] = f"[{ip}]" if ":" in ip else ip
        else:
            if address.is_loopback:
                mode = "host"
    argv = ["--network", mode]
    for host, ip in hosts.items():
        argv.extend(["--add-host", f"{host}:{ip}"])
    return argv, env


def validate_network(options: Mapping[str, Any]) -> list[str]:
    errors = []
    for key in PROXY_OPTIONS:
        value = options.get(key)
        if value is None:
            continue
        if not options.get("build_proxy", True):
            errors.append(f"{key} conflicts with --no-build-proxy (build_proxy: false)")
        if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\0"):
            errors.append(f"invalid {key}")
            continue
        if key == "no_proxy":
            continue
        try:
            url = urlsplit(value)
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.port == 0
                or url.path not in ("", "/")
                or url.query
                or url.fragment
                or re.search(r"\s", value)
            ):
                raise ValueError
        except ValueError:
            errors.append(f"{key} must be an HTTP(S) proxy URL")
    mirror = options.get("apt_mirror")
    if options.get("apt_base_only") and not mirror:
        errors.append("apt_base_only requires apt_mirror")
    if mirror and (
        not isinstance(mirror, str) or not re.fullmatch(r"https?://[a-zA-Z0-9.-]+(?::\d+)?(?:/[\w/.-]*)?", mirror)
    ):
        errors.append("apt_mirror must be an HTTP(S) URL without credentials")
    if options.get("build_network", "default") not in ("default", "host", "none"):
        errors.append("invalid build_network")
    return errors


def pull_ref(ref: str, options: Mapping[str, Any]) -> str:
    """Resolve the backend's image reference, including the legacy CubeSandbox prefix."""
    prefix = options.get("cube_registry") or options.get("pull_registry")
    return prefix.rstrip("/") + "/" + ref.rsplit("/", 1)[-1] if prefix else ref


# Do not edit the base's sources. Apt sees only a temporary official-source list.
APT = r"""set -eu
. /etc/os-release
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/parts"
: > "$tmp/base.list"
case "$ID" in ubuntu|debian) ;; *) echo 'unsupported apt distribution' >&2; exit 1 ;; esac
if [ "${APT_BASE_ONLY:-0}" = 1 ]; then
    components=main
    if [ "$ID" = ubuntu ]; then components="main universe"; fi
    printf 'deb %s %s %s\n' "$APT_MIRROR" "$VERSION_CODENAME" "$components" > "$tmp/base.list"
else
    for file in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do
        [ -f "$file" ] || continue
        case "$file" in
            *.sources) out="$tmp/parts/$ID.sources" ;;
            *) out="$tmp/base.list" ;;
        esac
        awk -v mirror="${APT_MIRROR:-}" '
        function official(uri) {
            return uri ~ /^https?:\/\/([a-zA-Z0-9-]+\.)*(ubuntu\.com|debian\.org)\//
        }
        function mapped(uri,    root) {
            if (mirror=="") return uri
            if (uri ~ /\/debian-security\/*$/ && mirror ~ /\/debian\/*$/) {
                root=mirror
                sub(/\/+$/, "", root)
                return root "-security"
            }
            return mirror
        }
        BEGIN { multi = ARGV[1] ~ /\.sources$/; if (multi) { RS=""; FS="\n" } }
        !multi && $1=="deb" {
            i=2
            if ($2 ~ /^\[/) { while (i<=NF && $i !~ /\]$/) i++; i++ }
            if (i<=NF && official($i)) { if (mirror!="") $i=mapped($i); print }
        }
        multi {
            found=0
            binary=0
            for (i=1;i<=NF;i++) {
                if (tolower($i) ~ /^enabled:[ \t]*(no|false|0)[ \t]*$/) next
                if (tolower($i) !~ /^(uris|types):/) continue
                field=i
                value=$i
                while (i<NF && $(i+1) ~ /^[ \t]/) { i++; value=value " " $i; $i="" }
                if (tolower(value) ~ /^types:/) {
                    sub(/^[^:]*:/, "", value)
                    if (value !~ /(^|[ \t])deb([ \t]|$)/) next
                    $field="Types: deb"
                    binary=1
                    continue
                }
                n=split(value, words, /[ \t]+/)
                uris=""
                for (j=2;j<=n;j++) if (official(words[j])) {
                    uri=mapped(words[j])
                    if (!index(uris " ", " " uri " ")) uris=uris " " uri
                }
                if (uris!="") { found=1; $field="URIs:" uris }
            }
            if (found && binary) { for (i=1;i<=NF;i++) if ($i!="") print $i; print "" }
        }' "$file" >> "$out"
    done
fi
if [ ! -s "$tmp/base.list" ] && [ ! -s "$tmp/parts/$ID.sources" ]; then
    echo 'No usable official APT sources. Check sources or specify --apt-mirror with --apt-base-only.' >&2
    exit 1
fi
set -- -o Dir::Etc::sourcelist="$tmp/base.list" -o Dir::Etc::sourceparts="$tmp/parts" \
    -o Acquire::Retries=2 -o APT::Update::Error-Mode=any
apt-get "$@" update
apt-get "$@" install -y --no-install-recommends """
