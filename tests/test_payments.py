"""Gemockte Payment-Tests: Base ERC-20 Verify + Freshness, Solana v0 owner-Delta
+ Freshness, x402 Verify+Settle, PayPal Fail-Closed."""
from __future__ import annotations

import time

import httpx
import pytest

from app.config import BASE_USDC_CONTRACT
from app.payments import evm_verify, solana_verify
from app.payments.evm_verify import ERC20_TRANSFER_TOPIC0

RECEIVER = "0x1234567890abcdef1234567890abcdef12345678"
SOL_RECEIVER = "TestSoLReceiver23456789ABCDEFGHJKLMNPQRSTUVW"


# ---------------------------------------------------------------------------
# Fake-RPC-Clients (kein Netzwerk)
# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._payload


class FakeEvmClient:
    """Beantwortet eth_getTransactionReceipt + eth_getBlockByNumber."""

    def __init__(self, receipt, block_ts):
        self.receipt = receipt
        self.block_ts = block_ts
        self.calls = []

    async def post(self, url, json=None, **kwargs):
        method = (json or {}).get("method")
        self.calls.append((method, json))
        if method == "eth_getTransactionReceipt":
            return FakeResponse({"jsonrpc": "2.0", "id": 1, "result": self.receipt})
        if method == "eth_getBlockByNumber":
            return FakeResponse({"jsonrpc": "2.0", "id": 1, "result": {"timestamp": hex(int(self.block_ts))}})
        raise AssertionError(f"unexpected method {method}")


def _receipt(*, status="0x1", to=RECEIVER, amount=2_000_000, block="0x64", usdc=BASE_USDC_CONTRACT):
    to_topic = "0x" + "0" * 24 + to.lower().removeprefix("0x")
    return {
        "status": status,
        "blockNumber": block,
        "logs": [{
            "address": usdc,
            "topics": [ERC20_TRANSFER_TOPIC0, "0x" + "0" * 24 + "abcd" * 10, to_topic],
            "data": hex(amount),
        }],
    }


# -- Base EVM ----------------------------------------------------------------
async def test_base_verify_success_with_freshness():
    client = FakeEvmClient(_receipt(), time.time() - 120)
    result = await evm_verify.verify_base_usdc_payment("0xgoodtx", RECEIVER, 2_000_000, client=client)
    assert result["ok"] is True
    assert result["amount_micro"] == 2_000_000
    # v0-Parametrisierung: Receipt + Block-Abfrage
    methods = [c[0] for c in client.calls]
    assert methods == ["eth_getTransactionReceipt", "eth_getBlockByNumber"]


async def test_base_verify_reverted_tx():
    client = FakeEvmClient(_receipt(status="0x0"), time.time())
    result = await evm_verify.verify_base_usdc_payment("0xbad", RECEIVER, 1000, client=client)
    assert result["ok"] is False
    assert "status" in result["reason"]


async def test_base_verify_wrong_receiver_topic():
    client = FakeEvmClient(_receipt(to="0xdeadbeef" + "00" * 16), time.time())
    result = await evm_verify.verify_base_usdc_payment("0xwrong", RECEIVER, 1000, client=client)
    assert result["ok"] is False
    assert "no ERC-20" in result["reason"]


async def test_base_verify_insufficient_amount():
    client = FakeEvmClient(_receipt(amount=1_000), time.time())
    result = await evm_verify.verify_base_usdc_payment("0xlow", RECEIVER, 2_000_000, client=client)
    assert result["ok"] is False
    assert "amount" in result["reason"]


async def test_base_verify_stale_block_replay_blocked():
    client = FakeEvmClient(_receipt(), time.time() - 7200)  # 2h alt > 1h MAX_TX_AGE
    result = await evm_verify.verify_base_usdc_payment("0xold", RECEIVER, 2_000_000, client=client)
    assert result["ok"] is False
    assert "not fresh" in result["reason"]


# -- Solana SPL ----------------------------------------------------------------
def _solana_result(*, err=None, block_time=None, pre=1_000_000, post=3_000_000, owner=SOL_RECEIVER, mint="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"):
    return {
        "meta": {
            "err": err,
            "preTokenBalances": [{"accountIndex": 0, "owner": owner, "mint": mint, "tokenAmount": {"amount": str(pre), "decimals": 6}}],
            "postTokenBalances": [{"accountIndex": 0, "owner": owner, "mint": mint, "tokenAmount": {"amount": str(post), "decimals": 6}}],
        },
        "blockTime": block_time if block_time is not None else int(time.time() - 100),
    }


class FakeSolanaClient:
    def __init__(self, result):
        self.result = result
        self.last_request = None

    async def post(self, url, json=None, **kwargs):
        self.last_request = json
        return FakeResponse({"jsonrpc": "2.0", "id": 1, "result": self.result})


async def test_solana_verify_success_v0_params_and_owner_delta():
    client = FakeSolanaClient(_solana_result())
    result = await solana_verify.verify_solana_usdc_payment("sigGood", SOL_RECEIVER, 2_000_000, client=client)
    assert result["ok"] is True
    assert result["amount_micro"] == 2_000_000  # post - pre = Owner-Delta
    params = client.last_request["params"]
    assert params[1] == {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}  # v0-Pflicht


async def test_solana_verify_failed_tx():
    client = FakeSolanaClient(_solana_result(err={"InstructionError": [0, {"Custom": 1}]}))
    result = await solana_verify.verify_solana_usdc_payment("sigErr", SOL_RECEIVER, 1000, client=client)
    assert result["ok"] is False
    assert "tx failed" in result["reason"]


async def test_solana_verify_stale_blocktime():
    client = FakeSolanaClient(_solana_result(block_time=int(time.time() - 7200)))
    result = await solana_verify.verify_solana_usdc_payment("sigOld", SOL_RECEIVER, 1000, client=client)
    assert result["ok"] is False
    assert "not fresh" in result["reason"]


async def test_solana_verify_wrong_owner_no_delta():
    client = FakeSolanaClient(_solana_result(owner="SomeoneElse1111111111111111111111111111111"))
    result = await solana_verify.verify_solana_usdc_payment("sigWrong", SOL_RECEIVER, 1000, client=client)
    assert result["ok"] is False
    assert "delta 0" in result["reason"]


# -- x402 Facilitator -------------------------------------------------------------
async def test_x402_facilitator_verify_and_settle_success(client, seeded, monkeypatch):
    from app.payments import x402

    async def fake_verify(http, header_name, header_value, price_micro):
        return {"valid": True}

    async def fake_settle(http, header_name, header_value, price_micro):
        return {"success": True, "txHash": "0xsettled123"}

    monkeypatch.setattr(x402, "facilitator_verify", fake_verify)
    monkeypatch.setattr(x402, "facilitator_settle", fake_settle)
    r = client.get("/v1/anomalies/live", headers={"X-PAYMENT": '{"x402Version":1}'})
    assert r.status_code == 200
    assert r.json()["receipt"]["receipt_sha256"]


async def test_x402_settle_must_return_success_true(client, seeded, monkeypatch):
    from app.payments import x402

    monkeypatch.setattr(x402, "facilitator_verify", _make_async({"valid": True}))
    monkeypatch.setattr(x402, "facilitator_settle", _make_async({"success": False}))
    r = client.get("/v1/anomalies/live", headers={"X-PAYMENT": "x"})
    assert r.status_code == 402
    assert r.json()["error"] == "X402_SETTLE_FAILED"


async def test_x402_verify_rejection(client, seeded, monkeypatch):
    from app.payments import x402

    monkeypatch.setattr(x402, "facilitator_verify", _make_async({"valid": False}))
    r = client.get("/v1/anomalies/live", headers={"PAYMENT-SIGNATURE": "v2sig"})
    assert r.status_code == 402
    assert r.json()["error"] == "X402_VERIFY_FAILED"


async def test_x402_facilitator_unreachable_502(client, seeded, monkeypatch):
    from app.payments import x402

    async def boom(*a, **k):
        raise httpx.ConnectError("facilitator down")

    monkeypatch.setattr(x402, "facilitator_verify", boom)
    r = client.get("/v1/anomalies/live", headers={"X-PAYMENT": "x"})
    assert r.status_code == 502
    assert r.json()["detail"]["error"] == "FACILITATOR_UNAVAILABLE"


def _make_async(value):
    async def _inner(*args, **kwargs):
        return value
    return _inner


# -- PayPal Fail-Closed ------------------------------------------------------------
def test_paypal_fail_closed_without_credentials(client, seeded):
    r = client.post("/v1/billing/paypal/create", json={"package": "starter_500"})
    assert r.status_code == 501
    r2 = client.post("/v1/billing/paypal/capture", json={"order_id": "ORDER123", "package": "starter_500"})
    assert r2.status_code == 501


def test_paypal_create_and_capture_with_credentials(client, seeded, monkeypatch):
    from app.config import get_settings
    from app.payments.paypal import PayPalClient

    monkeypatch.setenv("PAYPAL_CLIENT_ID", "test-id")
    monkeypatch.setenv("PAYPAL_CLIENT_SECRET", "test-secret")
    get_settings.cache_clear()
    assert get_settings().paypal_active is True

    async def fake_create(self, package_id):
        return {"order_id": "ORDER-OK-1", "approve_url": "https://www.paypal.com/checkoutnow?token=ORDER-OK-1", "status": "CREATED"}

    async def fake_capture(self, order_id):
        return {"status": "COMPLETED", "purchase_units": [{"payments": {"captures": [{"amount": {"currency_code": "EUR", "value": "2.49"}}]}}]}

    monkeypatch.setattr(PayPalClient, "create_order", fake_create)
    monkeypatch.setattr(PayPalClient, "capture_order", fake_capture)

    r = client.post("/v1/billing/paypal/create", json={"package": "starter_500"})
    assert r.status_code == 200
    assert r.json()["approve_url"].startswith("https://www.paypal.com/")

    r2 = client.post("/v1/billing/paypal/capture", json={"order_id": "ORDER-OK-1", "package": "starter_500"})
    assert r2.status_code == 200
    assert r2.json()["api_key"].startswith("sf402_live_")
    assert r2.json()["credits"] == 500

    r3 = client.post("/v1/billing/paypal/capture", json={"order_id": "ORDER-OK-1", "package": "starter_500"})
    assert r3.status_code == 409  # Replay-Schutz


def test_paypal_capture_wrong_amount_rejected(client, seeded, monkeypatch):
    from app.config import get_settings
    from app.payments.paypal import PayPalClient

    monkeypatch.setenv("PAYPAL_CLIENT_ID", "test-id")
    monkeypatch.setenv("PAYPAL_CLIENT_SECRET", "test-secret")
    get_settings.cache_clear()

    async def fake_capture(self, order_id):
        return {"status": "COMPLETED", "purchase_units": [{"payments": {"captures": [{"amount": {"currency_code": "EUR", "value": "9.99"}}]}}]}

    monkeypatch.setattr(PayPalClient, "capture_order", fake_capture)
    r = client.post("/v1/billing/paypal/capture", json={"order_id": "ORDER-BAD", "package": "starter_500"})
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "CAPTURE_INVALID"


def test_paypal_status_flag(client, seeded):
    status = client.get("/v1/billing/status").json()
    assert status["paypal_active"] is False  # fail-closed ohne Credentials
    assert {p["id"] for p in status["packages"]} == {"starter_500", "pro_2500"}


def test_erc8021_builder_code_attribution_and_discovery(client, seeded):
    from app.config import BASE_BUILDER_CODE, ERC8021_DATA_SUFFIX

    assert BASE_BUILDER_CODE == "bc_wm53pxng"
    raw_code = BASE_BUILDER_CODE.encode("ascii")
    expected_suffix = "0x" + (raw_code + bytes([len(raw_code), 0]) + bytes.fromhex("8021" * 8)).hex()
    assert ERC8021_DATA_SUFFIX == expected_suffix

    health = client.get("/health").json()
    assert health["capabilities"]["base_builder_code"] == BASE_BUILDER_CODE
    assert health["capabilities"]["erc8021_data_suffix"] == ERC8021_DATA_SUFFIX

    manifest = client.get("/.well-known/x402").json()
    assert manifest["baseBuilderCode"] == BASE_BUILDER_CODE
    assert manifest["erc8021DataSuffix"] == ERC8021_DATA_SUFFIX

    html_page = client.get("/").text
    assert BASE_BUILDER_CODE in html_page
    assert ERC8021_DATA_SUFFIX in html_page
