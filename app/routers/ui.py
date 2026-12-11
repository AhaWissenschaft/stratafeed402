"""Developer-Cockpit /, Ops-Status /status mit 1-Klick-Ignition-Check,
teilbare Event-Seite /events/{event_id} und Live-SVG-Beweiskarte /og/{event_id}.svg.
Alle externen Strings werden via html.escape(..., quote=True) escaped (XSS/XML-Schutz)."""
from __future__ import annotations

import html
import logging
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates

from app import db as db_module
from app.config import BASE_BUILDER_CODE, ERC8021_DATA_SUFFIX, get_settings
from app.engine import worker
from app.engine.liquidity import walk_levels
from app.models import PACKAGES
from app.payments.x402 import PRICE_TABLE, build_accepts
from app.security import RATE_LIMITER, client_ip

LOGGER = logging.getLogger("stratafeed402.ui")

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _mask_title(title: str) -> str:
    return (title[:18] + "...") if len(title) > 18 else title


@router.get("/", response_class=Response)
async def index(request: Request) -> Response:
    settings = get_settings()
    snapshot = worker.get_snapshot() or {}
    anomalies = snapshot.get("anomalies", [])
    sample = anomalies[2] if len(anomalies) >= 3 else None
    masked = [
        {"rank": a.get("rank"), "type": a.get("type"), "severity": round(float(a.get("severity", 0)), 2),
         "venue": a.get("venue"), "title_masked": _mask_title(a.get("title", ""))}
        for a in anomalies[:2]
    ]
    return templates.TemplateResponse(request, "index.html", {
        "sample": sample,
        "masked_top": masked,
        "anomaly_count": len(anomalies),
        "hard_count": sum(1 for a in anomalies if a.get("hard")),
        "stats": snapshot.get("stats", {"events": 0, "markets": 0}),
        "cache_age_sec": round(worker.get_snapshot_age_sec(), 1) if worker.get_snapshot_age_sec() is not None else None,
        "warmup": worker.warmup_active(),
        "packages": [{"id": pid, **pkg} for pid, pkg in PACKAGES.items()],
        "rails": build_accepts(50_000),
        "paypal_active": settings.paypal_active,
        "base_url": settings.public_base_url,
        "prices": {k: v for k, v in PRICE_TABLE.items()},
        "base_builder_code": BASE_BUILDER_CODE,
        "erc8021_data_suffix": ERC8021_DATA_SUFFIX,
    })


@router.get("/status")
async def status_page(request: Request) -> Response:
    settings = get_settings()
    snapshot = worker.get_snapshot() or {}
    counts = await db_module.get_database().counts()
    return templates.TemplateResponse(request, "status.html", {
        "cache_age_sec": round(worker.get_snapshot_age_sec(), 1) if worker.get_snapshot_age_sec() is not None else None,
        "cache_fresh": worker.is_cache_fresh(),
        "warmup_remaining_sec": max(0, int(settings.warmup_sec - (time.time() - worker.ENGINE_STARTED_AT))) if worker.warmup_active() else 0,
        "venue_status": worker.venue_status(),
        "stats": snapshot.get("stats", {"events": 0, "markets": 0}),
        "anomaly_count": len(snapshot.get("anomalies", [])),
        "counts": counts,
        "rails": build_accepts(50_000),
        "paypal_active": settings.paypal_active,
        "poller_disabled": settings.stratafeed_disable_poller,
        "poll_interval_sec": settings.poll_interval_sec,
        "base_url": settings.public_base_url,
    })


@router.get("/events/{event_id}")
async def event_page(event_id: str, request: Request) -> Response:
    event = worker.find_event(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail={"error": "EVENT_NOT_FOUND"})
    settings = get_settings()
    anomalies = worker.event_anomalies(event.get("event_id", ""))
    worst = anomalies[0] if anomalies else None
    bars = []
    first_market = event["markets"][0] if event.get("markets") else None
    if first_market:
        for size in (1000, 5000, 25000):
            point = walk_levels(first_market.get("asks", []), float(size))
            bars.append({"size_usd": size, "vwap": point["vwap_price"], "complete": point["complete"], "filled_usd": point["filled_usd"]})
    status = "RED" if any(a.get("hard") for a in anomalies) else ("YELLOW" if anomalies else "GREEN")
    return templates.TemplateResponse(request, "event.html", {
        "event": event, "anomalies": anomalies, "worst": worst, "bars": bars, "status": status,
        "base_url": settings.public_base_url,
        "og_image_url": f"{settings.public_base_url}/og/{event.get('event_id', '')}.svg",
    })


def _severity_color(severity: float) -> str:
    if severity >= 50:
        return "#ff5470"
    if severity >= 10:
        return "#ffb020"
    return "#2dd4a7"


@router.get("/og/{event_id}.svg")
async def og_svg(event_id: str) -> Response:
    """Dynamische Live-SVG-Beweiskarte: Delta, $1k/$5k/$25k-Slippage-Balken, Trap-Ampel.
    Jeglicher externe String wird via html.escape(..., quote=True) escaped."""
    event = worker.find_event(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail={"error": "EVENT_NOT_FOUND"})
    anomalies = worker.event_anomalies(event.get("event_id", ""))
    worst = anomalies[0] if anomalies else None
    title = _esc(event.get("title", ""))[:110]
    venue = _esc(event.get("venue", "")).upper()
    question = _esc(event["markets"][0].get("question", ""))[:90] if event.get("markets") else ""

    if worst:
        severity = float(worst.get("severity", 0))
        delta_text = f"{worst.get('delta_pct'):.2f}%" if worst.get("delta_pct") is not None else f"risk {severity:.0f}/100"
        anomaly_type = _esc(worst.get("type", ""))
    else:
        severity, delta_text, anomaly_type = 0.0, "clean", "no anomaly"
    color = _severity_color(severity)

    bars_svg = []
    bar_x = 60
    if event.get("markets"):
        asks = event["markets"][0].get("asks", [])
        top = asks[0]["price"] if asks else None
        for size in (1000, 5000, 25000):
            point = walk_levels(asks, float(size))
            if point["vwap_price"] is not None and top:
                slip = (point["vwap_price"] - top) / top * 100.0
            else:
                slip = 100.0
            bar_height = min(180, max(6, slip * 3.6))
            bars_svg.append(
                f'<rect x="{bar_x}" y="{430 - bar_height}" width="120" height="{bar_height:.0f}" rx="6" fill="{color}" fill-opacity="0.85"/>'
                f'<text x="{bar_x + 60}" y="458" font-family="monospace" font-size="20" fill="#8b9bb4" text-anchor="middle">${size // 1000}k</text>'
                f'<text x="{bar_x + 60}" y="{430 - bar_height - 12}" font-family="monospace" font-size="20" fill="#e8eefc" text-anchor="middle">{slip:.1f}%</text>'
            )
            bar_x += 180

    ampel = ("#ff5470" if any(a.get("hard") for a in anomalies) else ("#ffb020" if anomalies else "#2dd4a7"))

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#0b1220"/><stop offset="100%" stop-color="#131c33"/>
    </linearGradient>
  </defs>
  <rect width="1200" height="630" fill="url(#bg)"/>
  <rect x="0" y="0" width="1200" height="8" fill="{color}"/>
  <text x="60" y="86" font-family="monospace" font-size="30" letter-spacing="6" fill="{color}">STRATAFEED402 // {venue}</text>
  <text x="60" y="150" font-family="sans-serif" font-size="42" font-weight="bold" fill="#e8eefc">{title}</text>
  <text x="60" y="200" font-family="sans-serif" font-size="26" fill="#8b9bb4">{question}</text>
  <text x="60" y="320" font-family="monospace" font-size="96" font-weight="bold" fill="{color}">{_esc(delta_text)}</text>
  <text x="60" y="365" font-family="monospace" font-size="26" fill="#8b9bb4">worst signal: {_esc(anomaly_type)} // severity {_esc(f"{severity:.1f}")}/100</text>
  <text x="60" y="420" font-family="monospace" font-size="22" fill="#8b9bb4">BUY-SLIPPAGE vs TOP-OF-BOOK (VWAP):</text>
  {''.join(bars_svg) if bars_svg else '<text x="60" y="430" font-family="monospace" font-size="22" fill="#8b9bb4">no live orderbook</text>'}
  <circle cx="1140" cy="86" r="26" fill="{ampel}"/>
  <text x="60" y="590" font-family="monospace" font-size="20" fill="#4a5a75">deterministic telemetry - zero LLM - zero paid RPC - sha256 receipt on every paid response</text>
</svg>"""
    return Response(content=svg, media_type="image/svg+xml; charset=utf-8")


@router.post("/v1/ops/ignition")
async def ignition_check(request: Request) -> dict:
    """1-Klick 0.01 USDC Payment Smoke-Test & x402-Ignition-Check (kostenlos, einmalig pro Deploy)."""
    if not RATE_LIMITER.allow(client_ip(request), 6, 300.0):
        raise HTTPException(status_code=429, detail={"error": "RATE_LIMITED"})
    settings = get_settings()
    smoke_micro = 10_000  # 0.01 USDC
    rails = build_accepts(smoke_micro)
    facilitator_reachable, facilitator_status, facilitator_note = False, None, "not configured"
    if settings.payment_rails_configured:
        try:
            http: httpx.AsyncClient | None = getattr(request.app.state, "http", None)
            owns = http is None
            http = http or httpx.AsyncClient(timeout=6.0)
            try:
                resp = await http.post(
                    f"{settings.x402_facilitator_url}/verify",
                    json={"paymentHeader": "stratafeed402-ignition-smoke-test", "version": 1, "amountMicro": smoke_micro},
                    headers={"X-PAYMENT": "stratafeed402-ignition-smoke-test"},
                )
                facilitator_reachable = True
                facilitator_status = resp.status_code
                facilitator_note = "reachable (structured response expected for dummy header)"
            finally:
                if owns:
                    await http.aclose()
        except httpx.HTTPError as exc:
            facilitator_note = f"unreachable: {type(exc).__name__}"
    verdict = "IGNITION OK" if (worker.is_cache_fresh() and settings.payment_rails_configured) else "DEGRADED - check snapshot poller and receiver addresses"
    return {
        "snapshot_fresh": worker.is_cache_fresh(),
        "cache_age_sec": round(worker.get_snapshot_age_sec(), 1) if worker.get_snapshot_age_sec() is not None else None,
        "payment_rails": [r["id"] for r in rails],
        "smoke_test": {"price_usdc": "0.01", "amount_micro": smoke_micro, "accepts": rails},
        "facilitator": {"url": settings.x402_facilitator_url, "reachable": facilitator_reachable, "status": facilitator_status, "note": facilitator_note},
        "poller_disabled": settings.stratafeed_disable_poller,
        "venue_status": worker.venue_status(),
        "verdict": verdict,
        "checked_at": time.time(),
    }
