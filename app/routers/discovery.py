"""Discovery-Endpoints: /.well-known/x402.json, /.well-known/agent.json,
/feed.xml (Atom + WebSub), /sitemap.xml. Alles strikt escaped (html.escape)."""
from __future__ import annotations

import html
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse

from app import db as db_module
from app.config import get_settings
from app.engine import worker
from app.payments.x402 import PRICE_TABLE, build_accepts

router = APIRouter()


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


@router.get("/.well-known/x402.json")
async def x402_manifest() -> dict:
    settings = get_settings()
    return {
        "name": "StrataFeed402",
        "version": "1.0.0",
        "description": "Deterministic Prediction-Market Execution & Structural Telemetry Engine for Polymarket and Kalshi. Zero LLM cost, zero paid RPC, no browser automation, no hallucinations.",
        "base_url": settings.public_base_url,
        "documentation": f"{settings.public_base_url}/openapi.json",
        "payment": {
            "schemes": ["x402-v1 (X-PAYMENT)", "x402-v2 (PAYMENT-SIGNATURE)", "x402-tx-proof (X-TX-PROOF)", "api-key-credits (Authorization: Bearer)"],
            "facilitator": settings.x402_facilitator_url,
            "assets": build_accepts(50_000),
        },
        "paid_endpoints": [
            {
                "path": "/v1/anomalies/live",
                "method": "GET",
                "credits": PRICE_TABLE["anomalies_live"][0],
                "price_usdc": f"{PRICE_TABLE['anomalies_live'][1] / 1_000_000:.2f}",
                "input_schema": None,
                "output_schema": {"type": "object", "properties": {"count": {"type": "integer"}, "anomalies": {"type": "array"}, "receipt": {"type": "object"}}},
            },
            {
                "path": "/v1/events/{event_id}/forensics",
                "method": "GET",
                "credits": PRICE_TABLE["event_forensics"][0],
                "price_usdc": f"{PRICE_TABLE['event_forensics'][1] / 1_000_000:.2f}",
                "input_schema": None,
                "output_schema": {"type": "object", "properties": {"event": {"type": "object"}, "anomalies": {"type": "array"}, "receipt": {"type": "object"}}},
            },
            {
                "path": "/v1/execution/impact",
                "method": "POST",
                "credits": PRICE_TABLE["execution_impact"][0],
                "price_usdc": f"{PRICE_TABLE['execution_impact'][1] / 1_000_000:.2f}",
                "input_schema": {"type": "object", "required": ["market_key", "size_usd"], "properties": {"market_key": {"type": "string"}, "side": {"enum": ["buy", "sell"]}, "size_usd": {"type": "number"}}},
                "output_schema": {"type": "object", "properties": {"result": {"type": "object"}, "receipt": {"type": "object"}}},
            },
        ],
        "free_endpoints": ["/health", "/v1/public/summary", "/v1/public/sample", "/v1/public/check-url", "/v1/billing/status", "/feed.xml", "/sitemap.xml"],
        "zero_custody": True,
        "server_private_keys": 0,
    }


@router.get("/.well-known/agent.json")
async def agent_card() -> dict:
    settings = get_settings()
    return {
        "name": "StrataFeed402",
        "description": "Deterministic structural telemetry and execution forensics for prediction markets (Polymarket, Kalshi): monotonicity breaks, NegRisk sum deviations, VWAP impact curves, depth drains and settlement-trap AST scans.",
        "url": settings.public_base_url,
        "version": "1.0.0",
        "protocol_versions": ["a2a-jsonrpc", "mcp-streamable-http"],
        "capabilities": {
            "streaming": True,
            "push_notifications": True,
            "state_transition_history": False,
        },
        "endpoints": {
            "mcp": f"{settings.public_base_url}/mcp",
            "sse": f"{settings.public_base_url}/v1/stream",
            "webhooks": f"{settings.public_base_url}/v1/webhooks",
            "openapi": f"{settings.public_base_url}/openapi.json",
        },
        "skills": [
            {"id": "monotonicity", "description": "Intra-event time-series monotonicity breaks between staggered deadlines."},
            {"id": "negrisk_sum", "description": "Exclusive multi-outcome ask/bid sums vs 1.00 with spread buffer."},
            {"id": "liquidity_profile", "description": "VWAP impact curve ($500/$2.5k/$10k/$50k), marginal slippage, 5-minute depth drain."},
            {"id": "rule_risk", "description": "Deterministic settlement-trap AST on official market rules (UMA, timezone, source ambiguity)."},
            {"id": "integrity_receipts", "description": "SHA-256 receipts over canonical JSON payloads and upstream timestamps."},
        ],
        "billing": {
            "type": "x402",
            "facilitator": settings.x402_facilitator_url,
            "accepts": build_accepts(50_000),
            "packages": {
                "starter_500": {"credits": 500, "price_usdc": "2.00", "price_eur": "2.49"},
                "pro_2500": {"credits": 2500, "price_usdc": "8.00", "price_eur": "8.99"},
            },
        },
        "provider": {"name": "StrataFeed402", "url": settings.public_base_url},
    }


@router.get("/feed.xml")
async def atom_feed() -> Response:
    settings = get_settings()
    entries = await db_module.get_database().list_feed_events(50)
    updated = datetime.fromtimestamp(entries[0]["created_at"], tz=timezone.utc).isoformat() if entries else datetime.now(tz=timezone.utc).isoformat()
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        f"  <id>{_esc(settings.public_base_url)}/feed.xml</id>",
        "  <title>StrataFeed402 Hard Anomaly Feed</title>",
        f"  <updated>{_esc(updated)}</updated>",
        f'  <link href="{_esc(settings.public_base_url)}/feed.xml" rel="self"/>',
        f'  <link href="{_esc(settings.web_sub_hub_url)}" rel="hub"/>',
        f"  <generator>StrataFeed402</generator>",
    ]
    for entry in entries:
        link = entry["link"] if str(entry["link"]).startswith("http") else f"{settings.public_base_url}{entry['link']}"
        lines.extend([
            "  <entry>",
            f"    <id>{_esc(settings.public_base_url)}/feed#{entry['id']}</id>",
            f"    <title>{_esc(entry['title'])}</title>",
            f"    <summary>{_esc(entry['summary'])}</summary>",
            f'    <link href="{_esc(link)}"/>',
            f"    <updated>{datetime.fromtimestamp(entry['created_at'], tz=timezone.utc).isoformat()}</updated>",
            f"    <category term=\"hard_anomaly\"/>",
            "  </entry>",
        ])
    lines.append("</feed>")
    return Response(content="\n".join(lines), media_type="application/atom+xml; charset=utf-8")


@router.get("/sitemap.xml")
async def sitemap() -> Response:
    settings = get_settings()
    urls = [f"{settings.public_base_url}/", f"{settings.public_base_url}/status", f"{settings.public_base_url}/feed.xml"]
    snapshot = worker.get_snapshot() or {}
    for event in snapshot.get("events", []):
        urls.append(f"{settings.public_base_url}/events/{event.get('event_id', '')}")
    body = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for url in urls:
        body.extend(["  <url>", f"    <loc>{_esc(url)}</loc>", f"    <lastmod>{time.strftime('%Y-%m-%d', time.gmtime())}</lastmod>", "  </url>"])
    body.append("</urlset>")
    return Response(content="\n".join(body), media_type="application/xml; charset=utf-8")
