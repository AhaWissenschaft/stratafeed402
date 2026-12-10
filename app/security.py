"""Security-Utilities: Key-Hashing, HMAC-SHA256-Signing, DNS-SSRF-Guard,
URL-Allowlist fuer check-url, Rate-Limiter, kanonisches JSON + SHA-256."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import socket
import time
from urllib.parse import urlparse

API_KEY_PREFIX = "sf402_live_"

# Strikte Hostname-Allowlist fuer /v1/public/check-url (der Endpoint fetcht NIE die Nutzer-URL!)
CHECK_URL_ALLOWED_HOSTS = {"polymarket.com", "www.polymarket.com", "kalshi.com", "www.kalshi.com"}
SLUG_RE = re.compile(r"^[a-zA-Z0-9-_]+$")
EVENT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


# ---------------------------------------------------------------------------
# Hashing / HMAC / kanonisches JSON
# ---------------------------------------------------------------------------
def sha256_hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj) -> str:
    """Deterministische, kanonische JSON-Serialisierung (fuer SHA-256-Receipts)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def generate_api_key() -> str:
    return API_KEY_PREFIX + secrets.token_hex(24)


def hash_api_key(key: str) -> str:
    return sha256_hex(key.strip())


def hmac_sha256_hex(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def generate_secret() -> str:
    return secrets.token_hex(24)


# ---------------------------------------------------------------------------
# DNS-SSRF-Guard (Webhook-Registration UND unmittelbar vor jedem Outbound-Versand)
# ---------------------------------------------------------------------------
def ip_is_blocked(ip_text: str) -> bool:
    """Blockt private, Loopback-, Link-Local-, Multicast- und Reserved-IPs (v4+v6)."""
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return True
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_multicast or ip.is_reserved or ip.is_unspecified
    )


def _resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    return [info[4][0] for info in infos]


async def validate_outbound_https_url(url: str) -> tuple[bool, str]:
    """Prueft: nur https://, DNS-Aufloesung, alle IPs muessen oeffentlich sein.
    Verhindert DNS-Rebinding, wenn VOR jedem Versand erneut aufgerufen."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False, "invalid url"
    if parsed.scheme != "https":
        return False, "only https:// target urls are allowed"
    host = parsed.hostname
    if not host:
        return False, "missing hostname"
    try:
        port = parsed.port or 443
    except ValueError:
        return False, "invalid port"
    # Literal-IP-Hostnames direkt pruefen
    try:
        ipaddress.ip_address(host)
        if ip_is_blocked(host):
            return False, f"blocked target ip: {host}"
        return True, "ok"
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    try:
        ips = await loop.run_in_executor(None, _resolve, host, port)
    except (socket.gaierror, OSError):
        return False, f"dns resolution failed for {host}"
    if not ips:
        return False, f"dns resolution empty for {host}"
    for ip in ips:
        if ip_is_blocked(ip):
            return False, f"blocked resolved ip: {ip}"
    return True, "ok"


# ---------------------------------------------------------------------------
# URL-Allowlist + Slug/Ticker-Extraktion (fuer check-url)
# ---------------------------------------------------------------------------
def extract_market_ref(url: str) -> tuple[bool, str, str | None, str]:
    """Liefert (ok, venue, ref, error). Parst NUR die URL - es wird nie gefetcht."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False, "", None, "invalid url"
    if parsed.scheme not in ("http", "https"):
        return False, "", None, f"scheme not allowed: {parsed.scheme or '(none)'} - only http/https"
    host = (parsed.hostname or "").lower()
    if host not in CHECK_URL_ALLOWED_HOSTS:
        return False, "", None, f"host not allowed: {host or '(none)'} - allowed: polymarket.com, kalshi.com"
    segments = [seg for seg in parsed.path.split("/") if seg]
    venue = "polymarket" if "polymarket" in host else "kalshi"
    ref: str | None = None
    if venue == "polymarket":
        if "event" in segments:
            idx = segments.index("event")
            if idx + 1 < len(segments):
                ref = segments[idx + 1]
        elif segments:
            ref = segments[-1]
    else:
        for marker in ("markets", "market"):
            if marker in segments:
                idx = segments.index(marker)
                if idx + 1 < len(segments):
                    ref = segments[idx + 1]
                break
        if ref is None and segments:
            ref = segments[-1]
    if ref is None:
        return False, venue, None, "no market slug or ticker found in url path"
    if not SLUG_RE.match(ref):
        return False, venue, None, f"invalid slug/ticker: {ref}"
    return True, venue, ref, "ok"


def sanitize_event_id(text: str) -> str:
    """Baut einen URL-sicheren oeffentlichen event_id: venue-<slug>."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", text).strip("-")
    return cleaned[:80] if cleaned else "event"


# ---------------------------------------------------------------------------
# Rate-Limiter (in-memory, pro Prozess / Worker 1)
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, tuple[float, int]] = {}

    def allow(self, key: str, limit: int, window_sec: float) -> bool:
        now = time.time()
        start, count = self._hits.get(key, (now, 0))
        if now - start >= window_sec:
            start, count = now, 0
        count += 1
        self._hits[key] = (start, count)
        if count > limit:
            return False
        if len(self._hits) > 4096:  # Grob-Pruning gegen Speicher-Leck
            cutoff = now - window_sec
            self._hits = {k: v for k, v in self._hits.items() if v[0] > cutoff}
        return True


RATE_LIMITER = RateLimiter()


def client_ip(request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"
