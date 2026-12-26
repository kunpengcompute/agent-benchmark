"""Shared validation and atomic state persistence."""

from __future__ import annotations

import argparse
import http.client
import json
import math
import re
import tempfile
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def valid_url(value: str | None, *, allow_path: bool = False) -> bool:
    try:
        url = urlsplit(value)
        return bool(
            url.scheme in ("http", "https")
            and url.hostname
            and url.username is None
            and not url.query
            and not url.fragment
            and (allow_path or url.path in ("", "/"))
            and url.port != 0
            and not re.search(r"\s", value)
        )
    except (ValueError, TypeError, AttributeError):
        return False


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def validate(options: Mapping[str, Any], defaults: Mapping[str, Any], nullable: Collection[str] = ()) -> list[str]:
    problems = []
    for key, value in options.items():
        if key not in defaults:
            problems.append(f"unknown option {key!r}")
        elif value is None and key in nullable:
            continue
        elif key == "pull_registry" and value is None:
            continue
        elif key in ("registry", "pull_registry"):
            if not isinstance(value, str) or not re.fullmatch(
                r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?(?:/[a-z0-9][a-z0-9_.-]*)*/?", value
            ):
                problems.append("registry must be an image prefix without a URL scheme")
        elif isinstance(defaults[key], bool):
            if not isinstance(value, bool):
                problems.append(f"{key} must be boolean")
        elif isinstance(defaults[key], (int, float)):
            if (
                type(value) not in (int, float)
                or value <= 0
                or (isinstance(defaults[key], int) and type(value) is not int)
                or (type(value) is float and not math.isfinite(value))
            ):
                problems.append(f"{key} must be a positive {type(defaults[key]).__name__}")
        elif isinstance(defaults[key], list):
            if not isinstance(value, list) or not all(isinstance(x, str) and x for x in value):
                problems.append(f"{key} must be a list of strings")
        elif not isinstance(value, str) or not value.strip():
            problems.append(f"{key} must be a non-empty string")
    if "registry" not in options and "registry" not in nullable:
        problems.append("registry is required")
    return problems


class ApiError(ValueError):
    def __init__(self, cause):
        self.status = getattr(cause, "code", None)
        super().__init__(f"API request failed ({self.status or type(cause).__name__})")


def api_json(url: str, key: str | None, body: Any = None, timeout: float = 30) -> Any:
    import urllib.request

    request = urllib.request.Request(
        url, data=json.dumps(body).encode() if body is not None else None, headers={"Content-Type": "application/json"}
    )
    if key:
        request.add_unredirected_header("X-API-Key", key)
    import time

    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read() or b"{}")
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            error = ApiError(exc)
            if body is not None or attempt == 2 or error.status not in (429, 500, 502, 503, 504):
                raise error from None
            time.sleep(0.5 * 2**attempt)
