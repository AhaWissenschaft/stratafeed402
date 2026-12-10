"""x402-Zahlungsschicht: Dual-Header (X-PAYMENT v1 + PAYMENT-SIGNATURE v2),
X-TX-PROOF (base:<tx_hash> / solana:<signature>), Bearer-API-Key-Credits,
strikte Facilitator-Reihenfolge Verify -> Settle und Pre-Flight-Cache-Gate
(503 VOR jeder Zahlungspruefung - niemand zahlt fuer einen Upstream-Ausfall)."""
from __future__ import annotations

import logging
from typing import Optional

import httpx
from fastapi import HTTPException, Request

from app import db as db_module
from app.config import (
    BASE_CHAIN_ID, BASE_USDC_CONTRACT, SOLANA_USDC_MINT, USDC_DECIMALS, get_settings,
)
from app.payments import evm_verify, solana_verify
from app.security import hash_api_key

LOGGER = logging.getLogger("stratafeed402.x402")

MICRO_PER_CREDIT = 10_000  # 1 Credit = 0.01 USDC

PRICE_TABLE: dict[str, tuple[int, int]] = {
    # endpoint-key -> (credits, micro-usdc)
    "anomalies_live": (5, 50_000),
    "event_forensics": (2, 20_000),
    "execution_impact": (2, 20_000),
    "sse_session": (1, 10_000),
    "mcp_get_live_anomalies": (5, 50_000),
    "mcp_get_event_forensics": (2, 20_000),
    "mcp_simulate_order_impact": (2, 20_000),
}


class PaymentRequired(Exception):
    """402 mit PAYMENT-REQUIRED-Header + vollem accepts-Array (Handler in main.py)."""

    def __init__(self, message: str, accepts: list[dict], credits: int, price_micro: int, error: str = "PAYMENT_REQUIRED") -> None:
        super().__init__(message)
        self.message = message
        self.accepts = accepts
        self.credits = credits
        self.price_micro = price_micro
        self.error = error


def build_accepts(price_micro: int) -> list[dict]:
    """Bezahl-Rails: Base Mainnet USDC + Solana Mainnet SPL-USDC (nur konfigurierte Empfaenger)."""
    settings = get_settings()
    amount_usdc = f"{price_micro / 10 ** USDC_DECIMALS:.2f}"
    rails: list[dict] = []
    if settings.valid_evm_receiver:
        rails.append({
            "id": "base-usdc",
            "chain": "base",
            "network": "base-mainnet",
            "chain_id": BASE_CHAIN_ID,
            "asset": BASE_USDC_CONTRACT,
            "asset_type": "erc20",
            "units": "micro-usdc",
            "decimals": USDC_DECIMALS,
            "recipient": settings.valid_evm_receiver,
            "amount": str(price_micro),
            "amount_usdc": amount_usdc,
            "facilitator": settings.x402_facilitator_url,
        })
    if settings.valid_solana_receiver:
        rails.append({
            "id": "solana-usdc",
            "chain": "solana",
            "network": "mainnet",
            "asset": SOLANA_USDC_MINT,
            "asset_type": "spl",
            "units": "micro-usdc",
            "decimals": USDC_DECIMALS,
            "recipient": settings.valid_solana_receiver,
            "amount": str(price_micro),
            "amount_usdc": amount_usdc,
            "facilitator": settings.x402_facilitator_url,
        })
    return rails


def _gate_preconditions() -> None:
    """Pre-Flight-Cache-Gate: 503 VOR JEDER Zahlungspruefung (FAIL-CLOSED)."""
    from app.engine import worker
    if not worker.is_cache_fresh():
        raise HTTPException(
            status_code=503,
            detail={
                "error": "SNAPSHOT_STALE",
                "message": "No fresh upstream snapshot available (empty or older than MAX_STALE_SEC). You will never be charged while upstream is down.",
            },
        )
    if not get_settings().payment_rails_configured:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "PAYMENT_RAILS_NOT_CONFIGURED",
                "message": "No receiver address configured (EVM_RECEIVER_ADDRESS / SOLANA_RECEIVER_ADDRESS).",
            },
        )


# ---------------------------------------------------------------------------
# Facilitator (strikte Reihenfolge: verify -> settle, settle muss success==True)
# ---------------------------------------------------------------------------
async def facilitator_verify(http: httpx.AsyncClient, header_name: str, header_value: str, price_micro: int) -> dict:
    settings = get_settings()
    resp = await http.post(
        f"{settings.x402_facilitator_url}/verify",
        json={"paymentHeader": header_value, "version": 1 if header_name == "X-PAYMENT" else 2, "amountMicro": price_micro},
        headers={header_name: header_value},
        timeout=8.0,
    )
    resp.raise_for_status()
    return resp.json()


async def facilitator_settle(http: httpx.AsyncClient, header_name: str, header_value: str, price_micro: int) -> dict:
    settings = get_settings()
    resp = await http.post(
        f"{settings.x402_facilitator_url}/settle",
        json={"paymentHeader": header_value, "version": 1 if header_name == "X-PAYMENT" else 2, "amountMicro": price_micro},
        headers={header_name: header_value},
        timeout=8.0,
    )
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# X-TX-PROOF (direkte On-Chain-Zahlung ohne Facilitator)
# ---------------------------------------------------------------------------
async def verify_tx_proof(proof: str, required_micro: int) -> dict:
    settings = get_settings()
    proof = proof.strip()
    if proof.lower().startswith("base:"):
        tx_hash = proof[5:].strip()
        receiver = settings.valid_evm_receiver
        if not receiver:
            raise PaymentRequired("Base rail not configured", [], 0, required_micro, "RAIL_NOT_CONFIGURED")
        result = await evm_verify.verify_base_usdc_payment(tx_hash, receiver, required_micro)
        provider = "base"
    elif proof.lower().startswith("solana:"):
        signature = proof[7:].strip()
        receiver = settings.valid_solana_receiver
        if not receiver:
            raise PaymentRequired("Solana rail not configured", [], 0, required_micro, "RAIL_NOT_CONFIGURED")
        result = await solana_verify.verify_solana_usdc_payment(signature, receiver, required_micro)
        provider = "solana"
    else:
        raise PaymentRequired(
            "X-TX-PROOF must be 'base:<tx_hash>' or 'solana:<signature>'",
            build_accepts(required_micro), 0, required_micro, "INVALID_TX_PROOF",
        )
    if not result.get("ok"):
        raise PaymentRequired(
            f"On-chain verification failed: {result.get('reason')}",
            build_accepts(required_micro), 0, required_micro, "TX_PROOF_INVALID",
        )
    tx_ref = result["tx_hash"]
    if not await db_module.get_database().record_payment(f"{provider}:{tx_ref}", f"onchain:{provider}", int(result.get("amount_micro", 0))):
        raise PaymentRequired(
            "Replay detected: this transaction was already used.",
            build_accepts(required_micro), 0, required_micro, "REPLAY_BLOCKED",
        )
    return {"method": "tx_proof", "provider": provider, "tx_ref": tx_ref, "amount_micro": result.get("amount_micro")}


# ---------------------------------------------------------------------------
# Haupt-Gate fuer alle bezahlten Endpoints
# ---------------------------------------------------------------------------
async def require_payment(request: Request, price_key: str) -> dict:
    """Pre-Flight-Gate -> Credits / TX-Proof / x402-Facilitator -> 402."""
    credits, price_micro = PRICE_TABLE[price_key]
    _gate_preconditions()
    accepts = build_accepts(price_micro)
    auth_header = request.headers.get("authorization", "")
    x402_v1 = request.headers.get("x-payment")
    x402_v2 = request.headers.get("payment-signature")
    tx_proof = request.headers.get("x-tx-proof")

    # Schiene B: API-Key-Credits (atomar)
    if auth_header.lower().startswith("bearer "):
        api_key = auth_header[7:].strip()
        key_hash = hash_api_key(api_key)
        record = await db_module.get_database().get_api_key(key_hash)
        if record is None:
            raise PaymentRequired("Unknown API key.", accepts, credits, price_micro, "INVALID_API_KEY")
        if not await db_module.get_database().deduct_credits(key_hash, credits):
            raise PaymentRequired(
                "Insufficient credits or key expired - top up via POST /v1/billing/crypto/provision.",
                accepts, credits, price_micro, "INSUFFICIENT_CREDITS",
            )
        return {"method": "credits", "key_hash": key_hash, "credits_remaining": record["credits_remaining"] - credits}

    # Schiene A: direkter On-Chain-Nachweis
    if tx_proof:
        return await verify_tx_proof(tx_proof, price_micro)

    # Schiene A: x402 v1/v2 Facilitator (Verify + Settle, settle muss success==True)
    if x402_v1 or x402_v2:
        header_name = "X-PAYMENT" if x402_v1 else "PAYMENT-SIGNATURE"
        header_value = x402_v1 or x402_v2
        http: Optional[httpx.AsyncClient] = getattr(request.app.state, "http", None)
        owns = http is None
        http = http or httpx.AsyncClient(timeout=8.0)
        try:
            try:
                verify_result = await facilitator_verify(http, header_name, header_value, price_micro)
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail={"error": "FACILITATOR_UNAVAILABLE", "message": str(exc)}) from exc
            if not (verify_result.get("valid") is True or verify_result.get("success") is True):
                raise PaymentRequired(f"Facilitator verify rejected payment: {verify_result}", accepts, credits, price_micro, "X402_VERIFY_FAILED")
            try:
                settle_result = await facilitator_settle(http, header_name, header_value, price_micro)
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail={"error": "FACILITATOR_UNAVAILABLE", "message": str(exc)}) from exc
            if settle_result.get("success") is not True:
                raise PaymentRequired(f"Facilitator settle failed: {settle_result}", accepts, credits, price_micro, "X402_SETTLE_FAILED")
            settle_ref = settle_result.get("txHash") or settle_result.get("tx_hash") or ""
            if settle_ref:
                fresh_tx = await db_module.get_database().record_payment(f"x402:{settle_ref}", "x402-facilitator", price_micro)
                if not fresh_tx:
                    raise PaymentRequired(
                        "Replay detected: this settlement transaction was already used.",
                        accepts, credits, price_micro, "REPLAY_BLOCKED",
                    )
            return {"method": "x402", "version": 1 if header_name == "X-PAYMENT" else 2, "settle_ref": settle_ref}
        finally:
            if owns:
                await http.aclose()

    raise PaymentRequired(
        "Payment required. Send X-PAYMENT (x402 v1), PAYMENT-SIGNATURE (x402 v2), "
        "X-TX-PROOF (base:<tx_hash> or solana:<signature>) or Authorization: Bearer <api_key>.",
        accepts, credits, price_micro,
    )
