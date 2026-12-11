"""Telemetrie: /v1/public/* (Summary, uncensored Rank-#3-Proof, SSRF-sicherer
check-url) sowie die bezahlten Endpoints /v1/anomalies/live,
/v1/events/{event_id}/forensics und /v1/execution/impact."""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError

from app.config import get_settings
from app.engine import worker
from app.engine.arbitrage import build_pro_matrix_payload, build_teaser_payload
from app.engine.liquidity import walk_levels
from app.models import (
    CheckUrlRequest, CheckUrlResponse, ImpactRequest, PaymentRequiredBody, PaymentUnavailableBody,
)
from app.payments import x402
from app.security import RATE_LIMITER, client_ip, extract_market_ref

LOGGER = logging.getLogger("stratafeed402.telemetry")

router = APIRouter()

PAID_RESPONSES = {
    402: {"model": PaymentRequiredBody, "description": "Payment Required (x402)"},
    503: {"model": PaymentUnavailableBody, "description": "Snapshot stale - Pre-Flight-Cache-Gate"},
}


def _rate_limit(request: Request, limit: int = 30, window: float = 60.0) -> None:
    if not RATE_LIMITER.allow(client_ip(request), limit, window):
        raise HTTPException(status_code=429, detail={"error": "RATE_LIMITED", "message": "Too many requests - slow down."})


@router.get("/v1/public/summary")
async def public_summary(request: Request) -> dict:
    _rate_limit(request, limit=60)
    snapshot = worker.get_snapshot()
    anomalies = (snapshot or {}).get("anomalies", [])
    age = worker.get_snapshot_age_sec()
    return {
        "status": "warming_up" if worker.warmup_active() else ("ok" if snapshot else "no_data"),
        "warmup_remaining_sec": max(0, int(get_settings().warmup_sec - (worker.get_snapshot_age_sec() or 0))) if worker.warmup_active() else 0,
        "cache_age_sec": round(age, 1) if age is not None else None,
        "cache_fresh": worker.is_cache_fresh(),
        "active_venues": sorted({e["venue"] for e in (snapshot or {}).get("events", [])}),
        "venue_status": worker.venue_status(),
        "active_events": (snapshot or {}).get("stats", {}).get("events", 0),
        "active_markets": (snapshot or {}).get("stats", {}).get("markets", 0),
        "anomalies_live": len(anomalies),
        "anomalies_hard": sum(1 for a in anomalies if a.get("hard")),
        "top_anomaly_strengths": [round(float(a.get("severity", 0)), 2) for a in anomalies[:5]],
        "payment_rails": [rail["id"] for rail in x402.build_accepts(50_000)],
        "generated_at": (snapshot or {}).get("generated_at"),
    }


@router.get("/v1/public/sample")
async def public_sample(request: Request) -> dict:
    """Rang #3 zu 100% unzensiert - jeder Bot kann die Rechengenauigkeit nachpruefen."""
    _rate_limit(request, limit=30)
    snapshot = worker.get_snapshot()
    if not snapshot:
        raise HTTPException(status_code=404, detail={"error": "NO_DATA", "message": "Engine warming up - no snapshot yet."})
    anomalies = snapshot.get("anomalies", [])
    if len(anomalies) < 3:
        raise HTTPException(status_code=404, detail={"error": "INSUFFICIENT_ANOMALIES", "message": f"Only {len(anomalies)} live anomalies - need at least 3.", "available": len(anomalies)})
    sample = anomalies[2]
    event = worker.find_event(sample.get("event_id", "")) or {}
    payload = {
        "rank": 3,
        "anomaly": sample,
        "event_markets": [
            {
                "market_key": m["market_key"], "market_id": m["market_id"],
                "question": m.get("question"), "venue_url": event.get("url"),
                "best_bid": m.get("best_bid"), "best_ask": m.get("best_ask"),
                "bid_depth_usd": m.get("bid_depth_usd"), "ask_depth_usd": m.get("ask_depth_usd"),
                "vwap_curve": m.get("liquidity", {}).get("vwap"),
                "rule_ast": m.get("rule_ast"),
            }
            for m in event.get("markets", [])
        ],
        "masked_hint": "Ranks #1 and #2 plus full snapshots are behind the paywall (GET /v1/anomalies/live).",
    }
    payload["receipt"] = worker.build_receipt(payload)
    return payload


@router.post("/v1/public/check-url", response_model=CheckUrlResponse)
async def public_check_url(body: CheckUrlRequest, request: Request) -> dict:
    """Kostenloser Ampelcheck. Fetcht NIEMALS die Nutzer-URL: strikte Hostname-Allowlist,
    nur Slug/Ticker-Extraktion per Regex, Abfrage ausschliesslich gegen den lokalen Snapshot."""
    _rate_limit(request, limit=20)
    ok, venue, ref, error = extract_market_ref(body.url)
    if not ok:
        raise HTTPException(status_code=400, detail={"error": "URL_BLOCKED", "message": error})
    snapshot = worker.get_snapshot() or {}
    match = None
    for event in snapshot.get("events", []):
        if event.get("venue") != venue:
            continue
        if ref in (event.get("slug"), event.get("event_key"), event.get("url").rstrip("/").rsplit("/", 1)[-1]):
            match = event
            break
        for m in event.get("markets", []):
            if ref in (m.get("market_id"), m.get("market_key")):
                match = event
                break
        if match:
            break
    if match is None:
        return {"url": body.url, "venue": venue, "ref": ref, "status": "NOT_FOUND",
                "top_warning": None, "event_id": None, "share_url": None,
                "details_hint": "Slug/Ticker nicht im lokalen Snapshot (warming up oder unbekannt)."}
    event_anoms = worker.event_anomalies(match.get("event_id", ""))
    hard = [a for a in event_anoms if a.get("hard")]
    if hard:
        status = "RED"
        top = hard[0]
        top_warning = f"{top['type']}: " + (f"delta {top.get('delta_pct'):.2f}%" if top.get("delta_pct") is not None else f"risk {top.get('severity', 0):.0f}/100")
    elif event_anoms:
        status = "YELLOW"
        top = event_anoms[0]
        top_warning = f"{top['type']}: " + (f"delta {top.get('delta_pct'):.2f}%" if top.get("delta_pct") is not None else f"risk {top.get('severity', 0):.0f}/100")
    else:
        status, top_warning = "GREEN", None
    settings = get_settings()
    return {
        "url": body.url, "venue": venue, "ref": ref, "status": status, "top_warning": top_warning,
        "event_id": match.get("event_id"),
        "share_url": f"{settings.public_base_url}/events/{match.get('event_id', '')}",
        "details_hint": f"Full forensics: GET /v1/events/{match.get('event_id', '')}/forensics (2 credits / 0.02 USDC).",
    }


@router.get("/v1/anomalies/live", responses=PAID_RESPONSES)
async def anomalies_live(request: Request, type_filter: str | None = None, limit: int = 100) -> dict:
    await x402.require_payment(request, "anomalies_live")
    snapshot = worker.get_snapshot() or {}
    anomalies = [a for a in snapshot.get("anomalies", []) if not type_filter or a.get("type") == type_filter]
    payload = {"count": len(anomalies), "anomalies": anomalies[:max(1, min(limit, 500))]}
    payload["receipt"] = worker.build_receipt(payload)
    return payload


@router.get("/v1/events/{event_id}/forensics", responses=PAID_RESPONSES)
async def event_forensics(event_id: str, request: Request) -> dict:
    await x402.require_payment(request, "event_forensics")
    event = worker.find_event(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail={"error": "EVENT_NOT_FOUND", "event_id": event_id})
    payload = {"event": event, "anomalies": worker.event_anomalies(event.get("event_id", ""))}
    payload["receipt"] = worker.build_receipt(payload)
    return payload


@router.post("/v1/execution/impact", responses=PAID_RESPONSES)
async def execution_impact(request: Request) -> dict:
    # Unpaid discovery probes (even with {} or empty body) MUST receive 402 before body validation.
    if not x402.has_payment_credential(request):
        await x402.require_payment(request, "execution_impact")

    # Paid callers: fail-closed 503 if cache is stale/empty BEFORE validating/charging.
    x402.ensure_rails_configured()
    x402.ensure_cache_fresh()

    try:
        raw_body = await request.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=[{"type": "json_invalid", "loc": ["body"], "msg": str(exc)}]) from exc
    try:
        body = ImpactRequest.model_validate(raw_body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    await x402.require_payment(request, "execution_impact")
    snapshot = worker.get_snapshot() or {}
    market = None
    event = None
    for ev in snapshot.get("events", []):
        for m in ev.get("markets", []):
            if m.get("market_key") == body.market_key or m.get("market_id") == body.market_key:
                market, event = m, ev
                break
        if market:
            break
    if market is None:
        raise HTTPException(status_code=404, detail={"error": "MARKET_NOT_FOUND", "market_key": body.market_key})
    levels = market.get("bids", []) if body.side == "sell" else market.get("asks", [])
    top = levels[0]["price"] if levels else None
    result = walk_levels(levels, body.size_usd)
    if result["vwap_price"] is not None and top:
        slip = (result["vwap_price"] - top) / top * 100 if body.side == "buy" else (top - result["vwap_price"]) / top * 100
        result["slippage_vs_top_pct"] = round(slip, 4)
    payload = {
        "event_id": event.get("event_id"), "market_key": market["market_key"],
        "market_id": market.get("market_id"), "question": market.get("question"),
        "venue": event.get("venue"), "side": body.side, "size_usd": body.size_usd,
        "result": result,
    }
    payload["receipt"] = worker.build_receipt(payload)
    return payload


@router.get("/v1/arbitrage/teaser")
async def arbitrage_teaser(request: Request, limit: int = 5) -> dict:
    """Free rate-limited teaser of real live cross-venue & structural spread opportunities."""
    _rate_limit(request, limit=30)
    snapshot = worker.get_snapshot()
    age = worker.get_snapshot_age_sec()
    return build_teaser_payload(
        snapshot,
        age,
        cache_fresh=worker.is_cache_fresh(),
        limit=limit,
    )


@router.get("/v1/arbitrage/pro-matrix", responses=PAID_RESPONSES)
async def arbitrage_pro_matrix(
    request: Request,
    min_edge_bps: float = 0.0,
    limit: int = 50,
) -> dict:
    """Paid ($2.50 USDC): full Polymarket-vs-Kalshi spread, VWAP slippage, fillable size & rule-risk matrix."""
    await x402.require_payment(request, "arbitrage_pro_matrix")
    snapshot = worker.get_snapshot() or {}
    age = worker.get_snapshot_age_sec()
    payload = build_pro_matrix_payload(
        snapshot,
        age,
        min_edge_bps=max(0.0, float(min_edge_bps)),
        limit=limit,
    )
    payload["receipt"] = worker.build_receipt(payload)
    return payload
