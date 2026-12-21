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


def validate_network(options):
    errors = []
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
            for (i=1;i<=NF;i++) {
                if (tolower($i) ~ /^enabled:[ \t]*(no|false|0)[ \t]*$/) next
                if (tolower($i) !~ /^uris:/) continue
                field=i
                value=$i
                while (i<NF && $(i+1) ~ /^[ \t]/) { i++; value=value " " $i; $i="" }
                n=split(value, words, /[ \t]+/)
                uris=""
                for (j=2;j<=n;j++) if (official(words[j])) {
                    uri=mapped(words[j])
                    if (!index(uris " ", " " uri " ")) uris=uris " " uri
                }
                if (uris!="") { found=1; $field="URIs:" uris }
            }
            if (found) { for (i=1;i<=NF;i++) if ($i!="") print $i; print "" }
        }' "$file" >> "$out"
    done
fi
if [ ! -s "$tmp/base.list" ] && [ ! -s "$tmp/parts/$ID.sources" ]; then
    echo 'No usable official APT sources. Check sources or specify --apt-mirror with --apt-base-only.' >&2
    exit 1
fi
set -- -o Dir::Etc::sourcelist="$tmp/base.list" -o Dir::Etc::sourceparts="$tmp/parts" -o Acquire::Retries=2 -o APT::Update::Error-Mode=any
apt-get "$@" update
apt-get "$@" install -y --no-install-recommends """
