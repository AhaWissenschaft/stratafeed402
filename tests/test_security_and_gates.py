"""Tests: 503-vor-402-Gate, Replay-Schutz (inkl. X-TX-PROOF), SSRF-Blocker,
URL-Allowlist, SVG/XML-Escaping, API-Key-Flow, SSE-Limits."""
from __future__ import annotations

import asyncio
import base64
import json
import time

from app.security import canonical_json, extract_market_ref, sha256_hex, validate_outbound_https_url


def _decode_payment_required_header(resp) -> dict:
    raw = resp.headers.get("payment-required")
    assert raw, "missing PAYMENT-REQUIRED header"
    return json.loads(base64.b64decode(raw).decode("utf-8"))


# -- 1. Pre-Flight-Cache-Gate: 503 bei Zahlungsversuch, 402 fuer unpaid Discovery --
def test_paid_endpoint_503_when_cache_empty(client, api_key):
    # Unpaid discovery probe sees 402 even on cold start (never charges, allows x402scan indexing)
    probe = client.get("/v1/anomalies/live")
    assert probe.status_code == 402
    assert _decode_payment_required_header(probe)["x402Version"] == 2

    # Paid/authenticated caller gets fail-closed 503 before any credit/payment processing
    r = client.get("/v1/anomalies/live", headers={"Authorization": f"Bearer {api_key}"})
    assert r.status_code == 503
    assert r.json()["detail"]["error"] == "SNAPSHOT_STALE"


def test_paid_endpoint_503_when_cache_stale(client, seeded, api_key):
    from app.engine import worker
    worker._snapshot_at = time.time() - 10_000  # aelter als MAX_STALE_SEC
    headers = {"Authorization": f"Bearer {api_key}"}
    r = client.get("/v1/anomalies/live", headers=headers)
    assert r.status_code == 503
    r = client.get("/v1/events/pm-best-picture-2026-demo/forensics", headers=headers)
    assert r.status_code == 503
    r = client.post("/v1/execution/impact", json={"market_key": "pm:900001:0", "size_usd": 100}, headers=headers)
    assert r.status_code == 503

    # Unpaid x402 probes still get 402 challenge without hitting facilitator or charging
    for fn in (
        lambda: client.get("/v1/anomalies/live"),
        lambda: client.get("/v1/events/demo/forensics"),
        lambda: client.post("/v1/execution/impact", json={}),
    ):
        resp = fn()
        assert resp.status_code == 402


def test_no_payment_ever_when_stale_even_with_api_key(client, seeded, api_key):
    from app.engine import worker
    worker._snapshot_at = time.time() - 10_000
    r = client.get("/v1/anomalies/live", headers={"Authorization": f"Bearer {api_key}"})
    assert r.status_code == 503  # Gate greift VOR jeder Payment-Pruefung
    r_x402 = client.get("/v1/anomalies/live", headers={"PAYMENT-SIGNATURE": "dummy-sig"})
    assert r_x402.status_code == 503


# -- 2. 402 + Base64 PAYMENT-REQUIRED-Header + x402 v2 accepts + Bazaar ----------
def test_402_with_accepts_array(client, seeded):
    r = client.get("/v1/anomalies/live")
    assert r.status_code == 402
    hdr = _decode_payment_required_header(r)
    body = r.json()
    assert hdr == body
    assert body["x402Version"] == 2
    assert body["error"] == "Payment Required"
    assert body["resource"]["url"].endswith("/v1/anomalies/live")
    assert body["resource"]["mimeType"] == "application/json"

    networks = {rail["network"] for rail in body["accepts"]}
    assert networks == {"eip155:8453", "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"}
    base_rail = next(rail for rail in body["accepts"] if rail["network"] == "eip155:8453")
    assert base_rail["scheme"] == "exact"
    assert base_rail["asset"] == "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    assert base_rail["amount"] == "50000"
    assert base_rail["payTo"].startswith("0x")
    assert base_rail["extra"] == {"name": "USD Coin", "version": "2"}
    sol_rail = next(rail for rail in body["accepts"] if rail["network"] == "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp")
    assert sol_rail["asset"] == "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
    assert sol_rail["amount"] == "50000"

    bazaar = body["extensions"]["bazaar"]
    assert bazaar["discoverable"] is True
    assert bazaar["info"]["input"]["method"] == "GET"
    assert "queryParams" in bazaar["info"]["input"]
    assert "bodyType" not in bazaar["info"]["input"]

    # POST /v1/execution/impact must return 402 even on empty {} body when unpaid
    r_post = client.post("/v1/execution/impact", json={})
    assert r_post.status_code == 402
    post_hdr = _decode_payment_required_header(r_post)
    assert post_hdr["x402Version"] == 2
    assert post_hdr["extensions"]["bazaar"]["info"]["input"]["method"] == "POST"
    assert post_hdr["extensions"]["bazaar"]["info"]["input"]["bodyType"] == "json"
    assert post_hdr["extensions"]["bazaar"]["info"]["input"]["body"]["market_key"] == "pm:900001:0"


def test_paid_post_invalid_body_does_not_deduct_credits(client, seeded, api_key):
    from app import db as db_module
    from app.security import hash_api_key
    r = client.post("/v1/execution/impact", json={}, headers={"Authorization": f"Bearer {api_key}"})
    assert r.status_code == 422
    record = db_module.get_database().get_api_key_sync(hash_api_key(api_key))
    assert record["credits_remaining"] == 500


def test_api_key_flow_deducts_credits_atomically(client, seeded, api_key):
    from app import db as db_module
    from app.security import hash_api_key
    r = client.get("/v1/anomalies/live", headers={"Authorization": f"Bearer {api_key}"})
    assert r.status_code == 200
    assert r.json()["count"] >= 3
    assert r.json()["receipt"]["receipt_sha256"]
    r2 = client.get("/v1/anomalies/live", headers={"Authorization": f"Bearer {api_key}"})
    assert r2.status_code == 200
    record = db_module.get_database().get_api_key_sync(hash_api_key(api_key))
    assert record["credits_remaining"] == 500 - 10  # 2 Calls a 5 Credits, atomar abgezogen


def test_unknown_api_key_402(client, seeded):
    r = client.get("/v1/anomalies/live", headers={"Authorization": "Bearer sf402_live_doesnotexist"})
    assert r.status_code == 402
    assert r.json()["error"] == "INVALID_API_KEY"


# -- 3. Public Sample: Rang #3 unzensiert + Receipt --------------------------------
def test_public_sample_rank3_uncensored_with_valid_sha256(client, seeded):
    r = client.get("/v1/public/sample")
    assert r.status_code == 200
    data = r.json()
    assert data["rank"] == 3
    assert data["anomaly"]["type"] == "negrisk_sum"
    assert data["anomaly"]["market_ids"]  # unzensiert: echte Markt-IDs
    assert data["event_markets"][0]["vwap_curve"]["buy"]["2500"]
    receipt = data.pop("receipt")
    assert sha256_hex(canonical_json(data)) == receipt["payload_sha256"]
    inner = {k: receipt[k] for k in ("payload_sha256", "snapshot_age_sec", "snapshot_generated_at", "upstream_timestamps")}
    assert sha256_hex(canonical_json(inner)) == receipt["receipt_sha256"]


def test_public_summary_masks_ids(client, seeded):
    r = client.get("/v1/public/summary")
    assert r.status_code == 200
    data = r.json()
    assert data["anomalies_live"] == 4
    assert data["anomalies_hard"] == 3
    assert data["top_anomaly_strengths"]
    assert "ticker" not in r.text and "market_id" not in r.text  # keine IDs/Ticker


# -- 4. check-url: Allowlist + SSRF --------------------------------------------------
def test_check_url_blocks_foreign_domains(client, seeded):
    for url in ("https://evil.example.com/x", "http://169.254.169.254/latest/meta-data/",
                "https://polymarket.evil.com/event/x", "ftp://kalshi.com/x", "not a url"):
        r = client.post("/v1/public/check-url", json={"url": url})
        assert r.status_code == 400, url


def test_check_url_allows_known_slug(client, seeded):
    r = client.post("/v1/public/check-url", json={"url": "https://polymarket.com/event/best-picture-2026-demo"})
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "RED"  # NegRisk 6.0 = harte Anomalie
    assert data["event_id"] == "pm-best-picture-2026-demo"
    r2 = client.post("/v1/public/check-url", json={"url": "https://kalshi.com/markets/KSDEMO-27MAR/trade"})
    assert r2.status_code == 200
    assert r2.json()["status"] in ("GREEN", "YELLOW", "RED", "NOT_FOUND")


def test_extract_market_ref_unit():
    ok, venue, ref, err = extract_market_ref("https://www.kalshi.com/markets/KSHI-26MAR/trade")
    assert ok and venue == "kalshi" and ref == "KSHI-26MAR"
    ok, venue, ref, err = extract_market_ref("https://polymarket.com/event/will-x-happen")
    assert ok and venue == "polymarket" and ref == "will-x-happen"
    ok, _, _, err = extract_market_ref("https://evil.example.com/x")
    assert not ok


# -- 5. Webhook-SSRF-Guard ------------------------------------------------------------
def test_webhook_registration_blocks_private_targets(client, api_key):
    headers = {"Authorization": f"Bearer {api_key}"}
    for url in ("https://127.0.0.1/hook", "https://10.0.0.1/hook", "https://192.168.1.5/hook",
                "http://example.com/hook", "https://[::1]/hook", "https://169.254.169.254/hook"):
        r = client.post("/v1/webhooks", json={"target_url": url}, headers=headers)
        assert r.status_code == 400, url


def test_validate_outbound_url_dns_rebinding_block(monkeypatch):
    import socket

    async def run():
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, 1, 6, "", ("10.1.2.3", 443))])
        ok, reason = await validate_outbound_https_url("https://looks-public.example.com/hook")
        assert not ok and "10.1.2.3" in reason

    asyncio.run(run())


def test_webhook_crud_roundtrip(client, api_key):
    headers = {"Authorization": f"Bearer {api_key}"}
    r = client.post("/v1/webhooks", json={"target_url": "https://example.com/hook", "min_severity": 3.0}, headers=headers)
    assert r.status_code == 201
    wh = r.json()
    assert wh["signature_header"] == "X-StrataFeed-Signature"
    assert wh["secret"]
    listing = client.get("/v1/webhooks", headers=headers)
    assert listing.status_code == 200 and listing.json()["count"] == 1
    deleted = client.delete(f"/v1/webhooks/{wh['id']}", headers=headers)
    assert deleted.status_code == 200


# -- 6. SVG- & XML-Escaping ---------------------------------------------------------
def test_og_svg_escapes_xss_title(client, seeded):
    r = client.get("/og/ks-KS-DEMO.svg")
    assert r.status_code == 200
    assert "image/svg+xml" in r.headers["content-type"]
    assert "<script>" not in r.text
    assert "&lt;script&gt;" in r.text
    assert "&amp;quot;" in r.text or "&amp;" in r.text  # Anfuehrungszeichen escaped


def test_feed_xml_valid_and_escaped(client, seeded):
    r = client.get("/feed.xml")
    assert r.status_code == 200
    assert 'xmlns="http://www.w3.org/2005/Atom"' in r.text
    assert "<script>" not in r.text
    import xml.etree.ElementTree as ET
    ET.fromstring(r.text)  # valides XML


# -- 7. Replay-Schutz ----------------------------------------------------------------
def test_provision_replay_protection(client, seeded, monkeypatch):
    from app.payments import evm_verify

    async def fake_verify(tx_hash, receiver, required_micro, max_age_sec=None, client=None):
        if required_micro > 2_000_000:
            return {"ok": False, "reason": "amount too low", "amount_micro": 0, "block_ts": None, "tx_hash": tx_hash}
        return {"ok": True, "reason": "verified", "amount_micro": 2_000_000, "block_ts": int(time.time()), "tx_hash": tx_hash}

    monkeypatch.setattr(evm_verify, "verify_base_usdc_payment", fake_verify)
    body = {"package": "starter_500", "network": "base", "tx_ref": "0xabc123def4567890abcdef"}
    r1 = client.post("/v1/billing/crypto/provision", json=body)
    assert r1.status_code == 200
    key = r1.json()["api_key"]
    assert key.startswith("sf402_live_")
    assert r1.json()["credits"] == 500
    r2 = client.post("/v1/billing/crypto/provision", json=body)
    assert r2.status_code == 409
    assert r2.json()["detail"]["error"] == "REPLAY_BLOCKED"


def test_tx_proof_replay_on_paid_endpoint(client, seeded, monkeypatch):
    from app.payments import solana_verify

    async def fake_verify(signature, receiver, required_micro, max_age_sec=None, client=None):
        if required_micro > 60_000:
            return {"ok": False, "reason": "amount too low", "amount_micro": 0, "block_ts": None, "tx_hash": signature}
        return {"ok": True, "reason": "verified", "amount_micro": 60_000, "block_ts": int(time.time()), "tx_hash": signature}

    monkeypatch.setattr(solana_verify, "verify_solana_usdc_payment", fake_verify)
    headers = {"X-TX-PROOF": "solana:FakeSignatureForReplayTest1111111111111111111111"}
    r1 = client.get("/v1/anomalies/live", headers=headers)
    assert r1.status_code == 200
    assert r1.json()["receipt"]["receipt_sha256"]
    r2 = client.get("/v1/anomalies/live", headers=headers)
    assert r2.status_code == 402
    assert r2.json()["error"] == "REPLAY_BLOCKED"


def test_tx_proof_insufficient_amount_rejected(client, seeded, monkeypatch):
    from app.payments import evm_verify

    async def fake_verify(tx_hash, receiver, required_micro, max_age_sec=None, client=None):
        return {"ok": False, "reason": f"amount 1000 micro-USDC < required {required_micro}", "amount_micro": 1000, "block_ts": None, "tx_hash": tx_hash}

    monkeypatch.setattr(evm_verify, "verify_base_usdc_payment", fake_verify)
    r = client.get("/v1/anomalies/live", headers={"X-TX-PROOF": "base:0xtooshort123"})
    assert r.status_code == 402
    assert r.json()["error"] == "TX_PROOF_INVALID"


# -- 8. SSE-Grenzen ------------------------------------------------------------------
def test_sse_requires_api_key(client, seeded):
    r = client.get("/v1/stream")
    assert r.status_code == 401


def test_sse_limit_reached(client, seeded, api_key):
    from app.config import get_settings
    from app.engine import worker
    limit = get_settings().max_sse_clients
    for _ in range(limit):
        worker.sse_queues.add(asyncio.Queue(maxsize=10))
    r = client.get("/v1/stream", headers={"Authorization": f"Bearer {api_key}"})
    assert r.status_code == 503
    assert r.json()["detail"]["error"] == "SSE_LIMIT_REACHED"
    worker.sse_queues.clear()


# -- 9. Discovery & MCP ---------------------------------------------------------------
def test_discovery_endpoints(client, seeded):
    for path in ("/.well-known/x402", "/.well-known/x402.json", "/.well-known/agent.json", "/openapi.json", "/feed.xml", "/sitemap.xml", "/mcp", "/v1/billing/status"):
        r = client.get(path)
        assert r.status_code == 200, path
    manifest = client.get("/.well-known/x402").json()
    assert manifest == client.get("/.well-known/x402.json").json()
    assert manifest["x402Version"] == 2
    assert manifest["network"] == "eip155:8453"
    assert manifest["zero_custody"] is True
    assert len(manifest["resources"]) == 4
    assert len(manifest["paid_endpoints"]) == 4
    for res in manifest["resources"]:
        assert res["network"] == "eip155:8453"
        assert res["accepts"][0]["scheme"] == "exact"
        assert res["accepts"][0]["payTo"].startswith("0x")

    oa = client.get("/openapi.json").json()
    assert "x-payment-info" in oa["paths"]["/v1/anomalies/live"]["get"]
    assert "x-payment-info" in oa["paths"]["/v1/execution/impact"]["post"]
    assert "x-payment-info" in oa["paths"]["/v1/arbitrage/pro-matrix"]["get"]
    assert oa["paths"]["/v1/arbitrage/pro-matrix"]["get"]["x-x402"]["amountAtomic"] == "2500000"
    assert "/v1/arbitrage/teaser" in oa["paths"]
    assert "requestBody" in oa["paths"]["/v1/execution/impact"]["post"]
    assert "PAYMENT-REQUIRED" in oa["paths"]["/v1/anomalies/live"]["get"]["responses"]["402"]["headers"]


def test_mcp_tools_list_and_free_sample_tool(client, seeded):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 200
    tools = r.json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"get_public_sample_anomaly", "get_live_anomalies", "get_event_forensics", "simulate_order_impact"}
    r2 = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                   "params": {"name": "get_public_sample_anomaly", "arguments": {}}})
    assert r2.status_code == 200
    import json as _json
    payload = _json.loads(r2.json()["result"]["content"][0]["text"])
    assert payload["rank"] == 3


def test_mcp_paid_tool_returns_402_without_payment(client, seeded):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                  "params": {"name": "get_live_anomalies", "arguments": {}}})
    assert r.status_code == 402
    assert _decode_payment_required_header(r)["x402Version"] == 2


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["capabilities"]["payment_rails"]["base_usdc"] is True
