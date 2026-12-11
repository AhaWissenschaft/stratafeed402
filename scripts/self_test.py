#!/usr/bin/env python3
"""StrataFeed402 - Vollautomatischer End-to-End-Selbsttest.

Fuehrt die App ueber FastAPI TestClient (temporaere SQLite, injizierter
Demo-Snapshot) aus und prueft die 9 Kern-Garantien. Exit-Code 0 nur bei
'ALL CHECKS PASSED'.

Aufruf:  python scripts/self_test.py
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Umgebung VOR dem App-Import deterministisch setzen
_DATA_DIR = tempfile.mkdtemp(prefix="sf402_selftest_")
os.environ["DATA_DIR"] = _DATA_DIR
os.environ["STRATAFEED_DISABLE_POLLER"] = "1"
os.environ.setdefault("EVM_RECEIVER_ADDRESS", "0x1234567890abcdef1234567890abcdef12345678")
os.environ.setdefault("SOLANA_RECEIVER_ADDRESS", "TestSoLReceiver23456789ABCDEFGHJKLMNPQRSTUVW")
os.environ["X402_FACILITATOR_URL"] = "http://127.0.0.1:9"
os.environ.setdefault("WARMUP_SEC", "300")

from fastapi.testclient import TestClient  # noqa: E402

from app import db as db_module  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.engine import worker  # noqa: E402
from app.engine.synthetic import build_demo_snapshot  # noqa: E402
from app.main import app  # noqa: E402
from app.security import canonical_json, sha256_hex  # noqa: E402

get_settings.cache_clear()
db_module.reset_database()
worker.reset_engine_state()

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    status = "PASS" if ok else "FAIL"
    print(f"  [{status}] {name}" + (f"  -- {detail}" if (detail and not ok) else ""))


def main() -> int:
    print("=" * 72)
    print("StrataFeed402 Self-Test (End-to-End, TestClient, Temp-DB, Demo-Snapshot)")
    print("=" * 72)

    with TestClient(app) as client:
        # 1. /health --------------------------------------------------------
        print("\n[1/9] /health + Boot-Time Capabilities")
        r = client.get("/health")
        check("GET /health -> 200", r.status_code == 200, f"status={r.status_code}")
        health = r.json()
        check("capabilities enthalten (rails, paypal, poller)", isinstance(health.get("capabilities"), dict) and "payment_rails" in health["capabilities"])
        check("cache_fresh Feld vorhanden", "cache_fresh" in health)

        # 2. Discovery-Endpunkte ---------------------------------------------
        print("\n[2/9] Discovery-Endpunkte")
        for path in ("/.well-known/x402", "/.well-known/x402.json", "/.well-known/agent.json", "/openapi.json", "/feed.xml", "/sitemap.xml", "/mcp"):
            r = client.get(path)
            ok = r.status_code == 200
            detail = ""
            if path in ("/.well-known/x402", "/.well-known/x402.json") and ok:
                manifest = r.json()
                ok = (
                    manifest.get("zero_custody") is True
                    and manifest.get("x402Version") == 2
                    and len(manifest.get("resources", [])) == 4
                    and len(manifest.get("paid_endpoints", [])) == 4
                )
                detail = "Manifest-Inhalt unvollstaendig"
            if path == "/openapi.json" and ok:
                paths = r.json().get("paths", {})
                ok = (
                    "/v1/anomalies/live" in paths
                    and "x-payment-info" in paths.get("/v1/anomalies/live", {}).get("get", {})
                    and "402" in str(paths.get("/v1/anomalies/live", {}).get("get", {}).get("responses", {}))
                )
                detail = "402/x-payment-info fehlt in OpenAPI"
            check(f"GET {path} -> 200 & valide", ok, detail or f"status={r.status_code}")

        # 3. Pre-Flight-Cache-Gate: 503 VOR 402 bei Zahlung, 402 fuer Discovery -
        print("\n[3/9] Pre-Flight-Cache-Gate (503 vor Zahlung; Discovery bleibt 402)")
        r_probe = client.get("/v1/anomalies/live")
        check("leerer Cache ohne Zahlungsheader -> 402 Discovery", r_probe.status_code == 402, f"status={r_probe.status_code}")
        r = client.get("/v1/anomalies/live", headers={"PAYMENT-SIGNATURE": "dummy"})
        check("leerer Cache mit Zahlungsheader -> 503 Service Unavailable", r.status_code == 503, f"status={r.status_code}")
        worker.inject_snapshot(build_demo_snapshot())
        worker._snapshot_at = time.time() - (get_settings().max_stale_sec + 60)  # veraltet
        r = client.get("/v1/anomalies/live", headers={"PAYMENT-SIGNATURE": "dummy"})
        check("veralteter Cache mit Zahlungsheader -> 503 (vor jeder Zahlungspruefung)", r.status_code == 503, f"status={r.status_code}")

        # Frischen Snapshot injizieren
        worker.inject_snapshot(build_demo_snapshot())

        # 4. 402 + Base64 PAYMENT-REQUIRED + x402 v2 accepts + Bazaar ------------
        print("\n[4/9] x402-Paywall: 402 + Base64 PAYMENT-REQUIRED + x402-v2-accepts")
        r = client.get("/v1/anomalies/live")
        check("frischer Cache ohne Auth -> 402 Payment Required", r.status_code == 402, f"status={r.status_code}")
        raw_hdr = r.headers.get("payment-required") or ""
        try:
            decoded_hdr = json.loads(base64.b64decode(raw_hdr).decode("utf-8"))
        except Exception as exc:
            decoded_hdr = {}
            check("Header PAYMENT-REQUIRED Base64-JSON valide", False, str(exc))
        else:
            check("Header PAYMENT-REQUIRED Base64-JSON valide", decoded_hdr.get("x402Version") == 2 and decoded_hdr == r.json())
        body = r.json()
        rails = {rail.get("network"): rail for rail in body.get("accepts", [])}
        check("accepts: Base Mainnet USDC (eip155:8453)", "eip155:8453" in rails and rails["eip155:8453"].get("scheme") == "exact")
        check("accepts: Base-USDC-Contract & Amount korrekt", rails.get("eip155:8453", {}).get("asset") == "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913" and rails.get("eip155:8453", {}).get("amount") == "50000")
        check("accepts: Solana SPL-USDC-Mint korrekt", rails.get("solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp", {}).get("asset") == "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
        check("extensions.bazaar vorhanden (GET queryParams)", body.get("extensions", {}).get("bazaar", {}).get("info", {}).get("input", {}).get("method") == "GET")
        r_post_empty = client.post("/v1/execution/impact", json={})
        check("POST /v1/execution/impact {} -> 402 (nicht 422)", r_post_empty.status_code == 402, f"status={r_post_empty.status_code}")

        # 5. Public Sample: Rang #3 unzensiert + SHA-256 --------------------------
        print("\n[5/9] Public Sample: Rang #3 zu 100% unzensiert + gueltige SHA-256-Pruefsumme")
        r = client.get("/v1/public/sample")
        check("GET /v1/public/sample -> 200", r.status_code == 200, f"status={r.status_code} body={r.text[:200]}")
        data = r.json()
        check("rank == 3", data.get("rank") == 3)
        check("unzensiert: Markt-IDs enthalten", bool(data.get("anomaly", {}).get("market_ids")))
        check("VWAP-Kurve enthalten", bool(data.get("event_markets", [{}])[0].get("vwap_curve", {}).get("buy", {}).get("2500")))
        receipt = data.pop("receipt", {})
        check("Receipt: payload_sha256 reproduzierbar", sha256_hex(canonical_json(data)) == receipt.get("payload_sha256"))
        inner = {k: receipt[k] for k in ("payload_sha256", "snapshot_age_sec", "snapshot_generated_at", "upstream_timestamps") if k in receipt}
        check("Receipt: receipt_sha256 reproduzierbar", sha256_hex(canonical_json(inner)) == receipt.get("receipt_sha256"))

        # 6. check-url: SSRF/Allowlist -------------------------------------------
        print("\n[6/9] POST /v1/public/check-url: blockt fremde Domains & Cloud-Metadata")
        for bad_url in ("https://evil.example.com/x", "http://169.254.169.254/latest/meta-data/"):
            r = client.post("/v1/public/check-url", json={"url": bad_url})
            check(f"blockt {bad_url} mit 400", r.status_code == 400, f"status={r.status_code}")
        r = client.post("/v1/public/check-url", json={"url": "https://polymarket.com/event/best-picture-2026-demo"})
        check("erlaubte Domain + bekannter Slug -> 200 + Ampel", r.status_code == 200 and r.json().get("status") in ("GREEN", "YELLOW", "RED"), f"status={r.status_code}")

        # 7. Webhooks: DNS-SSRF-Guard ----------------------------------------------
        print("\n[7/9] POST /v1/webhooks: blockt private/Loopback-IPs")
        from app.security import generate_api_key, hash_api_key
        test_key = generate_api_key()
        db_module.get_database().insert_api_key_sync(hash_api_key(test_key), 50, "starter_500", int(time.time()) + 3600)
        headers = {"Authorization": f"Bearer {test_key}"}
        r = client.post("/v1/webhooks", json={"target_url": "https://127.0.0.1/hook"}, headers=headers)
        check("blockt https://127.0.0.1/hook mit 400", r.status_code == 400, f"status={r.status_code}")
        r = client.post("/v1/webhooks", json={"target_url": "https://169.254.169.254/hook"}, headers=headers)
        check("blockt Link-Local/Metadata-IP mit 400", r.status_code == 400, f"status={r.status_code}")

        # 8. OG-SVG: XSS-Escaping -------------------------------------------------
        print("\n[8/9] GET /og/{event_id}.svg: valides SVG mit korrekt escapedem Titel")
        r = client.get("/og/ks-KS-DEMO.svg")
        check("liefert 200 + image/svg+xml", r.status_code == 200 and "svg+xml" in r.headers.get("content-type", ""), f"status={r.status_code}")
        check("kein rohes <script> im SVG", "<script>" not in r.text)
        check("Titel als &lt;script&gt; escaped", "&lt;script&gt;" in r.text)

        # 9. Replay-Schutz ---------------------------------------------------------
        print("\n[9/9] Atomarer Replay-Schutz in used_payments")
        from app.payments import evm_verify

        async def fake_verify(tx_hash, receiver, required_micro, max_age_sec=None, client=None):
            return {"ok": True, "reason": "verified", "amount_micro": 2_000_000, "block_ts": int(time.time()), "tx_hash": tx_hash}

        evm_verify.verify_base_usdc_payment = fake_verify
        provision = {"package": "starter_500", "network": "base", "tx_ref": "0xselftestreplaytx001234567890abcdef"}
        r1 = client.post("/v1/billing/crypto/provision", json=provision)
        check("erste Provisionierung -> 200 + sf402_live_-Key", r1.status_code == 200 and r1.json().get("api_key", "").startswith("sf402_live_"), f"status={r1.status_code}")
        r2 = client.post("/v1/billing/crypto/provision", json=provision)
        check("doppelte TX -> 409 REPLAY_BLOCKED", r2.status_code == 409 and r2.json().get("detail", {}).get("error") == "REPLAY_BLOCKED", f"status={r2.status_code}")

        # Bonus: bezahlter Call mit API-Key + Receipt
        if r1.status_code == 200:
            key = r1.json()["api_key"]
            r = client.get("/v1/anomalies/live", headers={"Authorization": f"Bearer {key}"})
            check("BONUS: bezahlter Call mit API-Key -> 200 + Receipt", r.status_code == 200 and bool(r.json().get("receipt", {}).get("receipt_sha256")), f"status={r.status_code}")
            r = client.post("/v1/execution/impact", json={"market_key": "pm:900001:0", "side": "buy", "size_usd": 2500}, headers={"Authorization": f"Bearer {key}"})
            check("BONUS: Execution-Impact-Simulation -> 200 mit VWAP", r.status_code == 200 and r.json().get("result", {}).get("vwap_price") is not None, f"status={r.status_code}")
            r_teaser = client.get("/v1/arbitrage/teaser")
            check("BONUS: GET /v1/arbitrage/teaser -> 200", r_teaser.status_code == 200 and r_teaser.json().get("status") == "ok", f"status={r_teaser.status_code}")
            r_pro_402 = client.get("/v1/arbitrage/pro-matrix")
            check("BONUS: GET /v1/arbitrage/pro-matrix unpaid -> 402 ($2.50)", r_pro_402.status_code == 402 and r_pro_402.json()["accepts"][0]["amount"] == "2500000", f"status={r_pro_402.status_code}")
            r_pro = client.get("/v1/arbitrage/pro-matrix", headers={"Authorization": f"Bearer {key}"})
            check("BONUS: GET /v1/arbitrage/pro-matrix paid -> 200 + Receipt", r_pro.status_code == 200 and bool(r_pro.json().get("receipt", {}).get("receipt_sha256")), f"status={r_pro.status_code}")

    # Report ------------------------------------------------------------------
    print("\n" + "=" * 72)
    failed = [name for name, ok, _ in RESULTS if not ok]
    if failed:
        print(f"RESULT: {len(RESULTS) - len(failed)}/{len(RESULTS)} Checks bestanden - FEHLER:")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  - {name}: {detail}")
        return 1
    print(f"RESULT: ALL CHECKS PASSED ({len(RESULTS)}/{len(RESULTS)})")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        print(f"\n(Temp-Datenbank: {_DATA_DIR})")
