"""Async Polling-Orchestrator: Top-50-Events pro Venue, Circuit-Breaker bei 429/5xx,
Liquidity-Aufbau, Anomalie-Berechnung, Atom-Feed + WebSub-Ping, Webhook-Dispatch,
SSE-Broadcast und SHA-256-Receipts. Laeuft genau EINMAL pro Prozess (--workers 1)."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

import httpx

from app import db as db_module
from app.config import get_settings
from app.engine import liquidity as liquidity_engine
from app.engine import monotonicity, negrisk, rule_ast
from app.engine.liquidity import DRAIN_HARD_PCT
from app.security import canonical_json, hmac_sha256_hex, sha256_hex, validate_outbound_https_url

LOGGER = logging.getLogger("stratafeed402.worker")

FETCH_TIMEOUT = 8.0
SEMAPHORE_LIMIT = 8
CIRCUIT_MAX_BACKOFF_SEC = 600.0
VENUE_REUSE_MAX_SEC = 900.0  # Letzte gute Venue-Daten max. 15 Min wiederverwenden

MONO_HARD_PCT = monotonicity.HARD_DELTA_PCT
NEGRISK_HARD_PCT = negrisk.HARD_DEVIATION_PCT
RULE_HARD_SCORE = rule_ast.HARD_RISK_SCORE

# ---------------------------------------------------------------------------
# Engine-Zustand
# ---------------------------------------------------------------------------
ENGINE_STARTED_AT = time.time()
_snapshot: Optional[dict] = None
_snapshot_at: Optional[float] = None

sse_queues: set[asyncio.Queue] = set()

VENUE_STATE: dict[str, dict] = {
    venue: {"ok": False, "last_success": None, "last_error": None, "consecutive_failures": 0, "open_until": 0.0, "events": []}
    for venue in ("polymarket", "kalshi")
}


def reset_engine_state() -> None:
    """Nur fuer Tests/Self-Test: vollen Engine-Zustand zuruecksetzen."""
    global ENGINE_STARTED_AT, _snapshot, _snapshot_at
    ENGINE_STARTED_AT = time.time()
    _snapshot = None
    _snapshot_at = None
    sse_queues.clear()
    for state in VENUE_STATE.values():
        state.update({"ok": False, "last_success": None, "last_error": None, "consecutive_failures": 0, "open_until": 0.0, "events": []})


# ---------------------------------------------------------------------------
# Snapshot-Cache + Pre-Flight-Gate
# ---------------------------------------------------------------------------
def set_snapshot(snapshot: dict, *, persist: bool = True) -> None:
    global _snapshot, _snapshot_at
    _snapshot = snapshot
    _snapshot_at = time.time()
    if persist:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            asyncio.ensure_future(db_module.get_database().save_snapshot(snapshot))


def get_snapshot() -> Optional[dict]:
    return _snapshot


def get_snapshot_age_sec() -> Optional[float]:
    return (time.time() - _snapshot_at) if _snapshot_at is not None else None


def is_cache_fresh() -> bool:
    if _snapshot is None or _snapshot_at is None:
        return False
    return (time.time() - _snapshot_at) <= get_settings().max_stale_sec


def warmup_active() -> bool:
    return (time.time() - ENGINE_STARTED_AT) < get_settings().warmup_sec


def clear_snapshot() -> None:
    global _snapshot, _snapshot_at
    _snapshot = None
    _snapshot_at = None


def inject_snapshot(snapshot: dict, *, seed_feed: bool = True, mark_warmup_done: bool = True) -> None:
    """Test/Self-Test-Hook: Snapshot injizieren, Warmup als abgeschlossen markieren,
    harte Anomalien synchron in den Atom-Feed seeden (kein Hub-Ping, keine Webhooks)."""
    global ENGINE_STARTED_AT
    snapshot["anomalies"] = compute_anomalies(snapshot)
    if mark_warmup_done:
        ENGINE_STARTED_AT = min(ENGINE_STARTED_AT, time.time() - (get_settings().warmup_sec + 1.0))
    set_snapshot(snapshot, persist=False)
    if seed_feed:
        settings = get_settings()
        database = db_module.get_database()
        for finding in snapshot["anomalies"]:
            if not finding.get("hard"):
                continue
            event_uid = f"{finding['uid']}#{_day_bucket(finding.get('detected_at', time.time()))}"
            title = f"[{finding['type'].upper()}] {finding.get('title', '')[:120]}"
            delta = finding.get("delta_pct")
            summary = (
                f"{finding['venue']}: {finding['type']} mit Delta {delta:.2f}" if delta is not None
                else f"{finding['venue']}: {finding['type']} (risk_score {finding.get('severity', 0):.0f})"
            )
            link = f"{settings.public_base_url}/events/{finding.get('event_id', '')}"
            database.add_feed_event_sync(event_uid, title, summary, link, float(finding.get("severity", 0)))


# ---------------------------------------------------------------------------
# Anomalie-Berechnung (pure, deterministisch)
# ---------------------------------------------------------------------------
def compute_anomalies(snapshot: dict) -> list[dict]:
    findings: list[dict] = []
    for event in snapshot.get("events", []):
        findings.extend(monotonicity.detect_monotonicity(event))
        findings.extend(negrisk.detect_negrisk(event))
        for market in event.get("markets", []):
            findings.extend(liquidity_engine.detect_liquidity_findings(event, market))
            findings.extend(rule_ast.detect_rule_findings(event, market))
    findings.sort(key=lambda f: (-float(f.get("severity") or 0.0), f.get("uid", "")))
    for rank, finding in enumerate(findings, start=1):
        finding["rank"] = rank
    return findings


def find_event(event_id: str) -> Optional[dict]:
    for event in (_snapshot or {}).get("events", []):
        if event.get("event_id") == event_id or event.get("event_key") == event_id:
            return event
    return None


def event_anomalies(event_id: str) -> list[dict]:
    return [a for a in (_snapshot or {}).get("anomalies", []) if a.get("event_id") == event_id]


# ---------------------------------------------------------------------------
# SHA-256-Receipt (Signal 5: kryptografische Datenintegritaet)
# ---------------------------------------------------------------------------
def build_receipt(payload: dict) -> dict:
    snap = get_snapshot() or {}
    inner = {
        "payload_sha256": sha256_hex(canonical_json(payload)),
        "snapshot_age_sec": round(get_snapshot_age_sec(), 3) if get_snapshot_age_sec() is not None else None,
        "snapshot_generated_at": snap.get("generated_at"),
        "upstream_timestamps": snap.get("upstream", {}),
    }
    inner["receipt_sha256"] = sha256_hex(canonical_json(inner))
    return inner


# ---------------------------------------------------------------------------
# Venue-Fetch inkl. Circuit-Breaker + kurzer Wiederverwendung letzter Daten
# ---------------------------------------------------------------------------
def _circuit_hit(venue: str, error: str) -> None:
    state = VENUE_STATE[venue]
    state["ok"] = False
    state["last_error"] = error[:300]
    state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
    backoff = min(15.0 * (2 ** (state["consecutive_failures"] - 1)), CIRCUIT_MAX_BACKOFF_SEC)
    state["open_until"] = time.time() + backoff
    LOGGER.warning("Circuit-Breaker %s: %s (Failures=%d, Backoff=%.0fs)", venue, error, state["consecutive_failures"], backoff)


def _circuit_ok(venue: str, events: list[dict]) -> None:
    state = VENUE_STATE[venue]
    state.update({"ok": True, "last_success": time.time(), "last_error": None, "consecutive_failures": 0, "open_until": 0.0, "events": events})


def circuit_open(venue: str) -> bool:
    return time.time() < VENUE_STATE[venue].get("open_until", 0.0)


def venue_status() -> dict:
    out = {}
    now = time.time()
    for venue, state in VENUE_STATE.items():
        out[venue] = {
            "ok": bool(state["ok"]),
            "circuit_open": now < state.get("open_until", 0.0),
            "consecutive_failures": state.get("consecutive_failures", 0),
            "last_success": state.get("last_success"),
            "last_success_age_sec": round(now - state["last_success"], 1) if state.get("last_success") else None,
            "last_error": state.get("last_error"),
            "events": len(state.get("events") or []),
        }
    return out


def _venue_events(venue: str) -> list[dict]:
    state = VENUE_STATE[venue]
    events = state.get("events") or []
    last_success = state.get("last_success")
    if events and last_success and (time.time() - last_success) <= VENUE_REUSE_MAX_SEC:
        return events  # kurze Wiederverwendung letzter guter Daten (Upstream-Ausfall)
    return []


async def _fetch_venue(venue: str, http: httpx.AsyncClient, semaphore: asyncio.Semaphore) -> list[dict]:
    if circuit_open(venue):
        LOGGER.info("Circuit offen fuer %s - ueberspringe Durchlauf", venue)
        return _venue_events(venue)
    settings = get_settings()
    if venue == "polymarket":
        from app.fetchers import polymarket
        events = await polymarket.build_snapshot(http, settings.max_events_per_venue, semaphore)
    else:
        from app.fetchers import kalshi
        events = await kalshi.build_snapshot(http, settings.max_events_per_venue, semaphore)
    _circuit_ok(venue, events)
    return events


async def build_snapshot(http: httpx.AsyncClient) -> dict:
    """Voller Snapshot beider Venues inkl. Liquidity-Profilen + Depth-History."""
    settings = get_settings()
    semaphore = asyncio.Semaphore(SEMAPHORE_LIMIT)
    now = time.time()
    upstream: dict[str, dict] = {}
    events: list[dict] = []

    for venue in ("polymarket", "kalshi"):
        try:
            venue_events = await _fetch_venue(venue, http, semaphore)
        except httpx.HTTPStatusError as exc:
            _circuit_hit(venue, f"HTTP {exc.response.status_code}")
            venue_events = _venue_events(venue)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            _circuit_hit(venue, f"{type(exc).__name__}: {exc}")
            venue_events = _venue_events(venue)
        upstream[venue] = {
            "ok": VENUE_STATE[venue]["ok"],
            "fetched_at": VENUE_STATE[venue].get("last_success"),
            "reused": not VENUE_STATE[venue]["ok"],
        }
        events.extend(venue_events)

    database = db_module.get_database()
    warmup = warmup_active()
    for event in events:
        event.setdefault("event_id", f"{event['venue']}-{event.get('slug') or event['event_key']}")
        for market in event.get("markets", []):
            baseline = await database.depth_baseline(market["market_key"])
            market["liquidity"] = liquidity_engine.compute_liquidity_profile(
                market["market_key"], market.get("bids", []), market.get("asks", []),
                baseline=baseline, warmup=warmup,
            )
            await database.record_depth(market["market_key"], int(now), market["liquidity"]["bid_depth_usd"], market["liquidity"]["ask_depth_usd"])
    await database.prune_depth(7200.0)

    snapshot = {
        "generated_at": now,
        "upstream": upstream,
        "warmup": warmup,
        "events": events,
        "stats": {
            "events": len(events),
            "markets": sum(len(e.get("markets", [])) for e in events),
            "venues_ok": sum(1 for v in upstream.values() if v["ok"]),
        },
    }
    snapshot["anomalies"] = compute_anomalies(snapshot)
    return snapshot


# ---------------------------------------------------------------------------
# Hard-Anomalie-Publikation: Atom-Feed + WebSub + Webhooks + SSE
# ---------------------------------------------------------------------------
def _day_bucket(ts: float) -> str:
    return time.strftime("%Y%m%d", time.gmtime(ts))


async def publish_hard_anomalies(anomalies: list[dict], *, ping_hub: bool = True, dispatch: bool = True) -> list[dict]:
    """Neue harte Anomalien -> feed_events (UNIQUE-Dedupe), WebSub-Ping, Webhooks, SSE."""
    settings = get_settings()
    published: list[dict] = []
    for finding in anomalies:
        if not finding.get("hard"):
            continue
        event_uid = f"{finding['uid']}#{_day_bucket(finding.get('detected_at', time.time()))}"
        title = f"[{finding['type'].upper()}] {finding.get('title', '')[:120]}"
        delta = finding.get("delta_pct")
        summary = (
            f"{finding['venue']}: {finding['type']} mit Delta {delta:.2f}" if delta is not None
            else f"{finding['venue']}: {finding['type']} (risk_score {finding.get('severity', 0):.0f})"
        )
        link = f"{settings.public_base_url}/events/{finding.get('event_id', '')}"
        created = await db_module.get_database().add_feed_event(event_uid, title, summary, link, float(finding.get("severity", 0)))
        if created:
            published.append(finding)
    if published:
        LOGGER.info("%d neue harte Anomalien publiziert", len(published))
        if ping_hub:
            await websub_ping()
        if dispatch:
            await dispatch_webhooks(published)
        broadcast_sse(published)
    return published


async def websub_ping() -> bool:
    """Standardkonformer WebSub-Publish-Ping (hub.mode=publish) - best effort."""
    settings = get_settings()
    feed_url = f"{settings.public_base_url}/feed.xml"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                settings.web_sub_hub_url,
                data={"hub.mode": "publish", "hub.url": feed_url},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        LOGGER.info("WebSub-Ping an %s: HTTP %s", settings.web_sub_hub_url, resp.status_code)
        return True
    except httpx.HTTPError as exc:
        LOGGER.warning("WebSub-Ping fehlgeschlagen: %s", exc)
        return False


async def dispatch_webhooks(findings: list[dict]) -> None:
    """HMAC-signierte Pushes an registrierte Webhooks - mit SSRF-Re-Check vor jedem Versand."""
    database = db_module.get_database()
    try:
        hooks = await database.list_webhooks(active_only=True)
    except Exception as exc:  # noqa: BLE001 - DB-Fehler darf Poller nie killen
        LOGGER.warning("Webhook-Load fehlgeschlagen: %s", exc)
        return
    for hook in hooks:
        targets = [f for f in findings if float(f.get("severity", 0)) >= float(hook["min_severity"])]
        if not targets:
            continue
        ok, reason = await validate_outbound_https_url(hook["target_url"])
        if not ok:
            LOGGER.warning("Webhook %s geblockt (SSRF-Guard): %s", hook["id"], reason)
            await database.bump_webhook_failure(hook["id"])
            continue
        body = canonical_json({"events": targets}).encode("utf-8")
        signature = hmac_sha256_hex(hook["secret"], body)
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    hook["target_url"], content=body,
                    headers={"Content-Type": "application/json", "X-StrataFeed-Signature": signature},
                )
            if resp.status_code >= 400:
                await database.bump_webhook_failure(hook["id"])
            else:
                await database.reset_webhook_failures(hook["id"])
        except httpx.HTTPError as exc:
            LOGGER.warning("Webhook-Dispatch an %s fehlgeschlagen: %s", hook["target_url"], exc)
            await database.bump_webhook_failure(hook["id"])


def broadcast_sse(payload: list[dict]) -> None:
    for queue in list(sse_queues):
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass  # langsamer Client verliert nur dieses Update, keine Blockade


# ---------------------------------------------------------------------------
# Poll-Loop
# ---------------------------------------------------------------------------
async def poll_once() -> Optional[dict]:
    settings = get_settings()
    http: httpx.AsyncClient | None = getattr(_HTTP_HOLDER, "client", None)
    owns_client = http is None
    if owns_client:
        http = httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=True)
    try:
        snapshot = await build_snapshot(http)
        previous_uids = {a["uid"] for a in (_snapshot or {}).get("anomalies", [])}
        set_snapshot(snapshot)
        fresh_hard = [a for a in snapshot["anomalies"] if a.get("hard") and a["uid"] not in previous_uids]
        if fresh_hard:
            await publish_hard_anomalies(fresh_hard)
        LOGGER.info(
            "Poll fertig: %d Events / %d Markets / %d Anomalien (%d hart)",
            snapshot["stats"]["events"], snapshot["stats"]["markets"],
            len(snapshot["anomalies"]), sum(1 for a in snapshot["anomalies"] if a.get("hard")),
        )
        return snapshot
    finally:
        if owns_client:
            await http.aclose()


class _HTTP_HOLDER:
    client: Optional[httpx.AsyncClient] = None


def attach_http_client(client: Optional[httpx.AsyncClient]) -> None:
    """main.py setzt den geteilten AsyncClient (Timeout 8s) fuer den Poller."""
    _HTTP_HOLDER.client = client


async def run_poller(stop: asyncio.Event) -> None:
    settings = get_settings()
    LOGGER.info("Poller gestartet (Interval=%ds, Top-%d Events/Venue, Warmup=%ds)",
                settings.poll_interval_sec, settings.max_events_per_venue, settings.warmup_sec)
    while not stop.is_set():
        try:
            await poll_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - Poller muss 24/7 ueberleben
            LOGGER.exception("Poll-Durchlauf fehlgeschlagen: %s", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.poll_interval_sec)
        except asyncio.TimeoutError:
            pass
    LOGGER.info("Poller gestoppt")
