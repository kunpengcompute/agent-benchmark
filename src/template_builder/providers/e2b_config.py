"""Read source image metadata via registry manifests or the local Docker engine."""

from __future__ import annotations

import hashlib
import json
import re
import ssl
import urllib.request
from collections.abc import Iterable, Iterator
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from template_builder import runner
from template_builder.providers.common import api_json
from template_builder.providers.network import PROXIES


def _split_ref(ref):
    repo, tag = ref.rsplit(":", 1)
    host, sep, path = repo.partition("/")
    if not sep or ("." not in host and ":" not in host and host != "localhost"):
        path = repo if sep else "library/" + repo
        host = "registry-1.docker.io"
    return ("registry-1.docker.io" if host == "docker.io" else host), path, tag


def fetch_image_config(
    remote: str, arch: str, registry_http: bool = False, *, manifest_only: bool = False
) -> dict[str, Any]:
    host, repo, tag = _split_ref(remote)
    headers = {
        "Accept": ", ".join(
            [
                "application/vnd.docker.distribution.manifest.v2+json",
                "application/vnd.docker.distribution.manifest.list.v2+json",
                "application/vnd.oci.image.index.v1+json",
                "application/vnd.oci.image.manifest.v1+json",
            ]
        )
    }

    scheme = "https"
    manifest_digest = None

    def get(path):
        nonlocal scheme, manifest_digest
        req = urllib.request.Request(f"{scheme}://{host}/v2/{repo}/{path}", headers={"Accept": headers["Accept"]})
        if "Authorization" in headers:
            req.add_unredirected_header("Authorization", headers["Authorization"])
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                body = response.read()
                if path.startswith("manifests/"):
                    raw = body.encode() if isinstance(body, str) else body
                    manifest_digest = "sha256:" + hashlib.sha256(raw).hexdigest()
                return json.loads(body)
        except HTTPError as exc:
            if exc.code != 401 or "Authorization" in headers or scheme != "https":
                raise
            challenge = exc.headers.get("WWW-Authenticate", "")
            params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
            realm = params.get("realm", "")
            if not realm.startswith("https://"):
                raise
            url = realm + "?" + urlencode({"service": params.get("service", host), "scope": f"repository:{repo}:pull"})
            token = api_json(url, None)
            headers["Authorization"] = "Bearer " + (token.get("token") or token["access_token"])
            return get(path)
        except URLError as exc:
            # Only retry the initial anonymous request to an explicitly named registry.
            if (
                scheme != "https"
                or path != "manifests/" + tag
                or "Authorization" in headers
                or host != remote.partition("/")[0]
                or not isinstance(exc.reason, ssl.SSLError)
                or getattr(exc.reason, "reason", None) not in ("WRONG_VERSION_NUMBER", "HTTP_REQUEST")
            ):
                raise
            if not registry_http:
                raise ValueError(f"{host} appears to use HTTP; pass --registry-http only if trusted") from exc
            scheme = "http"
            return get(path)

    manifest = get("manifests/" + tag)
    cpu = runner.platform_for(arch).split("/")[1]
    if "manifests" in manifest:
        digest = next(
            (
                x.get("digest")
                for x in manifest["manifests"]
                if (x.get("platform") or {}).get("architecture") == cpu and x["platform"].get("os") == "linux"
            ),
            None,
        )
        if not digest:
            raise ValueError(f"{remote} has no linux/{cpu} manifest")
        manifest = get("manifests/" + digest)
    digest = manifest["config"]["digest"]
    if manifest_only:
        return dict(digest=digest, manifest_digest=manifest_digest)
    blob = get("blobs/" + digest)
    if blob.get("architecture") != cpu or blob.get("os") != "linux":
        raise ValueError("image architecture mismatch")
    cfg = blob.get("config") or {}
    return dict(
        env=cfg.get("Env") or [],
        workdir=cfg.get("WorkingDir") or "/",
        user=cfg.get("User") or "root",
        digest=digest,
        manifest_digest=manifest_digest,
    )


def _local_config(remote, arch, executor):
    result = executor.run(["docker", "image", "inspect", remote], timeout=30, capture=True)
    if result.returncode:
        detail = runner.redact(result.stderr).strip()[-400:]
        raise ValueError(
            f"docker image inspect failed for {remote}: {detail}; check local image or use --phase pull,e2b"
        )
    record = json.loads(result.stdout)[0]
    if record["Os"] + "/" + record["Architecture"] != runner.platform_for(arch):
        raise ValueError("wrong platform")
    cfg = record.get("Config") or {}
    return dict(
        env=cfg.get("Env") or [],
        workdir=cfg.get("WorkingDir") or "/",
        user=cfg.get("User") or "root",
        digest=record["Id"],
    )


def safe_image_env(entries: Iterable[str]) -> Iterator[str]:
    """Never persist proxy settings or credentials from source image metadata."""
    for item in entries:
        key, sep, value = item.partition("=")
        if (
            not sep
            or key.lower() in PROXIES
            or re.search("TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL|ACCESS_?KEY", key, re.I)
            or (
                "AUTH" in key.upper()
                and key.upper() not in {"GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE", "AUTH_MODE"}
            )
        ):
            continue
        if re.search(r"://[^/\s]*@", value):
            continue
        yield item
