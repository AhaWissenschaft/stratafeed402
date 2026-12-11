"""Tests for GET /v1/arbitrage/teaser (free) and GET /v1/arbitrage/pro-matrix ($2.50 USDC)."""
from __future__ import annotations

import base64
import copy
import json
import time

from app.engine import worker
from app.engine.liquidity import compute_liquidity_profile
from app.engine.synthetic import build_demo_snapshot
from app.security import canonical_json, sha256_hex


def _decode_payment_required_header(resp) -> dict:
    raw = resp.headers.get("payment-required")
    assert raw, "missing PAYMENT-REQUIRED header"
    return json.loads(base64.b64decode(raw).decode("utf-8"))


def _inject_cross_venue_snapshot() -> dict:
    snap = copy.deepcopy(build_demo_snapshot())
    now = snap["generated_at"]
    end_ts = now + 45 * 86400
    rules_pm = "Resolves Yes if Bitcoin trades above $120,000 by Dec 31 2026 via UMA oracle at 8 PM ET."
    rules_ks = "Resolves Yes if Bitcoin trades above $120,000 by Dec 31 2026 per CF Benchmarks UTC."

    pm_event = {
        "event_key": "pm-btc-120k-2026",
        "event_id": "pm-btc-120k-2026",
        "venue": "polymarket",
        "title": "Bitcoin above $120,000 in 2026",
        "slug": "bitcoin-above-120000-2026",
        "url": "https://polymarket.com/event/bitcoin-above-120000-2026",
        "neg_risk": False,
        "volume_24h_usd": 250000.0,
        "markets": [{
            "market_key": "pm:btc120:0",
            "market_id": "pm-tok-btc120",
            "question": "Will Bitcoin trade above 120000 in 2026?",
            "outcome_label": "Yes",
            "outcomes": ["Yes", "No"],
            "end_date_iso": "2026-12-31T23:59:59Z",
            "end_date_ts": end_ts,
            "rules_text": rules_pm,
            "bids": [{"price": 0.41, "size": 10000}],
            "asks": [{"price": 0.43, "size": 12000}, {"price": 0.45, "size": 25000}],
            "best_bid": 0.41,
            "best_ask": 0.43,
            "mid": 0.42,
            "spread": 0.02,
            "yes_price": 0.42,
            "bid_depth_usd": 4100.0,
            "ask_depth_usd": 16410.0,
        }],
    }
    ks_event = {
        "event_key": "KXBTC120K-26",
        "event_id": "ks-KXBTC120K-26",
        "venue": "kalshi",
        "title": "Bitcoin above $120,000 in 2026",
        "slug": "KXBTC120K-26",
        "url": "https://kalshi.com/markets/KXBTC120K-26/trade",
        "neg_risk": False,
        "volume_24h_usd": 175000.0,
        "markets": [{
            "market_key": "ks:KXBTC120K-26:0",
            "market_id": "KXBTC120K-26-YES",
            "question": "Will Bitcoin trade above 120000 in 2026?",
            "outcome_label": "Yes",
            "outcomes": ["Yes", "No"],
            "end_date_iso": "2026-12-31T23:59:59Z",
            "end_date_ts": end_ts,
            "rules_text": rules_ks,
            "bids": [{"price": 0.49, "size": 10000}, {"price": 0.47, "size": 15000}],
            "asks": [{"price": 0.51, "size": 10000}],
            "best_bid": 0.49,
            "best_ask": 0.51,
            "mid": 0.50,
            "spread": 0.02,
            "yes_price": 0.50,
            "bid_depth_usd": 11950.0,
            "ask_depth_usd": 5100.0,
        }],
    }
    for ev in (pm_event, ks_event):
        for m in ev["markets"]:
            m["liquidity"] = compute_liquidity_profile(m["market_key"], m["bids"], m["asks"], warmup=False)
    snap["events"].extend([pm_event, ks_event])
    snap["stats"]["events"] = len(snap["events"])
    snap["stats"]["markets"] = sum(len(e["markets"]) for e in snap["events"])
    worker.inject_snapshot(snap)
    return snap


def test_arbitrage_teaser_warming_up_when_cache_empty(client):
    r = client.get("/v1/arbitrage/teaser")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "warming_up"
    assert body["cache_fresh"] is False
    assert body["opportunities"] if "opportunities" in body else body["top_opportunities"] == []
    assert body["cta"]["endpoint"] == "/v1/arbitrage/pro-matrix"
    assert body["cta"]["amount_atomic"] == "2500000"


def test_arbitrage_teaser_returns_live_cross_venue_and_structural_spreads(client):
    _inject_cross_venue_snapshot()
    r = client.get("/v1/arbitrage/teaser")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok"
    assert data["cache_fresh"] is True
    assert data["snapshot_timestamp"] is not None
    assert data["snapshot_age_sec"] is not None
    assert data["cross_venue_count"] >= 1
    assert data["structural_count"] >= 2  # NegRisk + Monotonicity from demo snapshot

    cv = data["cross_venue_opportunities"][0]
    assert cv["kind"] == "crossed_arb"
    assert cv["polymarket"]["slug"] == "bitcoin-above-120000-2026"
    assert cv["kalshi"]["slug"] == "KXBTC120K-26"
    assert cv["polymarket"]["best_ask"] == 0.43
    assert cv["kalshi"]["best_bid"] == 0.49
    assert cv["crossed_arb_bps"] == 600.0
    assert cv["spread_usd_per_1k"] == 60.0

    kinds = {s["kind"] for s in data["structural_opportunities"]}
    assert "negrisk_sum" in kinds
    assert "monotonicity" in kinds
    assert data["cta"]["endpoint"] == "/v1/arbitrage/pro-matrix"
    assert data["cta"]["price_usdc"] == "2.50"


def test_arbitrage_pro_matrix_402_discovery_503_stale_and_paid_receipt(client, api_key):
    # Unpaid probe returns 402 with $2.50 USDC (2500000 atomic) on Base & Solana + Bazaar
    r402 = client.get("/v1/arbitrage/pro-matrix")
    assert r402.status_code == 402
    hdr = _decode_payment_required_header(r402)
    body = r402.json()
    assert hdr == body
    assert body["x402Version"] == 2
    rails = {rail["network"]: rail for rail in body["accepts"]}
    assert set(rails.keys()) == {"eip155:8453", "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"}
    assert rails["eip155:8453"]["amount"] == "2500000"
    assert rails["solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"]["amount"] == "2500000"
    assert body["extensions"]["bazaar"]["discoverable"] is True

    # Paid caller with empty cache -> 503 fail-closed
    r503 = client.get("/v1/arbitrage/pro-matrix", headers={"Authorization": f"Bearer {api_key}"})
    assert r503.status_code == 503

    # Inject live snapshot and verify full paid pro-matrix response + canonical SHA-256 receipt
    _inject_cross_venue_snapshot()
    r200 = client.get("/v1/arbitrage/pro-matrix", headers={"Authorization": f"Bearer {api_key}"})
    assert r200.status_code == 200
    pro = r200.json()
    assert pro["status"] == "ok"
    assert pro["schema"] == "stratafeed402.arbitrage-pro-matrix.v1"
    assert pro["vwap_tiers_usd"] == [500, 2500, 10000, 50000]
    assert len(pro["cross_venue_matrix"]) >= 1
    assert len(pro["structural_matrix"]) >= 2

    cv = pro["cross_venue_matrix"][0]
    assert cv["spread_analysis"]["crossed_arb_bps"] == 600.0
    assert cv["spread_analysis"]["max_fillable_arb_usd"] > 0
    assert set(cv["spread_analysis"]["vwap_net_edge_by_tier"].keys()) == {"500", "2500", "10000", "50000"}
    assert cv["polymarket"]["rule_risk"]["risk_score"] > 0  # UMA + ET timezone trap detected

    receipt = pro.pop("receipt")
    assert sha256_hex(canonical_json(pro)) == receipt["payload_sha256"]
    inner = {k: receipt[k] for k in ("payload_sha256", "snapshot_age_sec", "snapshot_generated_at", "upstream_timestamps")}
    assert sha256_hex(canonical_json(inner)) == receipt["receipt_sha256"]

    # Check /.well-known/x402 and /openapi.json advertise the new endpoint
    wk = client.get("/.well-known/x402").json()
    urls = {res["url"] for res in wk["resources"]}
    assert any(u.endswith("/v1/arbitrage/pro-matrix") for u in urls)
    oa = client.get("/openapi.json").json()
    op = oa["paths"]["/v1/arbitrage/pro-matrix"]["get"]
    assert op["x-payment-info"]["price"]["amount"] == "2.50"
    assert op["x-x402"]["amountAtomic"] == "2500000"
