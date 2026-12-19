"""Fail-closed preflight for publishing StrataFeed402 registry metadata."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

MAX_RESPONSE_BYTES = 1024 * 1024
REQUIRED_PATHS = ("/health", "/.well-known/x402.json")


def verify_public_endpoint(
    base_url: str,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[str, ...]:
    parsed = urllib.parse.urlsplit(base_url.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Public endpoint must be an HTTPS URL without embedded credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("Public endpoint must not contain a query string or fragment.")

    base = base_url.rstrip("/")
    verified = []
    for path in REQUIRED_PATHS:
        request = urllib.request.Request(
            base + path,
            headers={"Accept": "application/json", "User-Agent": "StrataFeed402-registry-preflight/1.0"},
            method="GET",
        )
        try:
            with opener(request, timeout=15) as response:
                status = getattr(response, "status", None) or response.getcode()
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"Endpoint preflight failed for {path}: {exc}") from exc

        if status != 200:
            raise RuntimeError(f"Endpoint preflight failed for {path}: HTTP {status}.")
        if len(body) > MAX_RESPONSE_BYTES:
            raise RuntimeError(f"Endpoint preflight failed for {path}: response exceeds 1 MiB.")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Endpoint preflight failed for {path}: invalid JSON.") from exc

        if path == "/health" and (not isinstance(payload, dict) or payload.get("ok") is not True):
            raise RuntimeError("Endpoint preflight failed: /health must return JSON with ok=true.")
        if path == "/.well-known/x402.json" and not isinstance(payload, dict):
            raise RuntimeError("Endpoint preflight failed: x402 discovery must be a JSON object.")
        verified.append(path)
    return tuple(verified)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="Verified public HTTPS service base URL")
    args = parser.parse_args(argv)
    try:
        for path in verify_public_endpoint(args.base_url):
            print(f"LIVE_PREFLIGHT_PASS {path}")
    except (ValueError, RuntimeError) as exc:
        print(f"LIVE_PREFLIGHT_FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
