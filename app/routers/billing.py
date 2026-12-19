"""Billing: /v1/billing/crypto/provision (On-Chain-Verify ohne SDKs),
/v1/billing/paypal/* (fail-closed Orders v2), /v1/billing/status."""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from app import db as db_module
from app.config import get_settings
from app.models import (
    PACKAGES, ApiKeyIssued, PayPalCaptureRequest, PayPalCreateRequest, ProvisionRequest,
)
from app.payments import evm_verify, solana_verify
from app.payments.paypal import PayPalClient, PayPalNotConfigured
from app.security import generate_api_key, hash_api_key

LOGGER = logging.getLogger("stratafeed402.billing")

router = APIRouter()

VALIDITY_DAYS = 30


def _ensure_persistent_storage() -> None:
    if not get_settings().persistent_storage_confirmed:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "PERSISTENT_STORAGE_NOT_CONFIRMED",
                "message": (
                    "Payment provisioning is disabled until DATA_DIR is backed by durable storage "
                    "and PERSISTENT_STORAGE_CONFIRMED=true is explicitly set."
                ),
            },
        )


async def _issue_api_key(package_id: str, network: str, verified_amount_micro: int) -> ApiKeyIssued:
    package = PACKAGES[package_id]
    api_key = generate_api_key()
    key_hash = hash_api_key(api_key)
    expires_at = int(time.time()) + VALIDITY_DAYS * 86400
    await db_module.get_database().insert_api_key(key_hash, package["credits"], package_id, expires_at)
    return ApiKeyIssued(
        api_key=api_key, package=package_id, network=network,
        credits=package["credits"], expires_at=expires_at,
        verified_amount_micro=verified_amount_micro,
    )


@router.post("/v1/billing/crypto/provision", response_model=ApiKeyIssued)
async def crypto_provision(body: ProvisionRequest) -> ApiKeyIssued:
    """Verifiziert On-Chain-USDC-Zahlungen ueber Public RPCs und stellt Credit-Keys aus."""
    _ensure_persistent_storage()
    package = PACKAGES[body.package]
    required_micro = package["price_micro_usdc"]
    settings = get_settings()

    if body.network == "base":
        receiver = settings.valid_evm_receiver
        if not receiver:
            raise HTTPException(status_code=503, detail={"error": "RAIL_NOT_CONFIGURED", "message": "EVM_RECEIVER_ADDRESS fehlt/ungueltig."})
        if await db_module.get_database().payment_used(f"base:{body.tx_ref}"):
            raise HTTPException(status_code=409, detail={"error": "REPLAY_BLOCKED", "message": "TX wurde bereits verwendet."})
        result = await evm_verify.verify_base_usdc_payment(body.tx_ref, receiver, required_micro)
    else:
        receiver = settings.valid_solana_receiver
        if not receiver:
            raise HTTPException(status_code=503, detail={"error": "RAIL_NOT_CONFIGURED", "message": "SOLANA_RECEIVER_ADDRESS fehlt/ungueltig."})
        if await db_module.get_database().payment_used(f"solana:{body.tx_ref}"):
            raise HTTPException(status_code=409, detail={"error": "REPLAY_BLOCKED", "message": "Signature wurde bereits verwendet."})
        result = await solana_verify.verify_solana_usdc_payment(body.tx_ref, receiver, required_micro)

    if not result.get("ok"):
        raise HTTPException(status_code=400, detail={
            "error": "PAYMENT_VERIFICATION_FAILED", "reason": result.get("reason"),
            "required_micro_usdc": required_micro, "network": body.network,
        })
    if not await db_module.get_database().record_payment(f"{body.network}:{body.tx_ref}", f"onchain:{body.network}", int(result.get("amount_micro", 0))):
        raise HTTPException(status_code=409, detail={"error": "REPLAY_BLOCKED", "message": "TX wurde bereits verwendet (Race)."})
    issued = await _issue_api_key(body.package, body.network, int(result.get("amount_micro", 0)))
    LOGGER.info("API-Key ausgestellt: package=%s network=%s", body.package, body.network)
    return issued


@router.post("/v1/billing/paypal/create")
async def paypal_create(body: PayPalCreateRequest) -> dict:
    """Fail-Closed: ohne dauerhafte Speicherung oder Credentials -> kein Checkout."""
    _ensure_persistent_storage()
    if not get_settings().paypal_active:
        raise HTTPException(status_code=501, detail={"error": "PAYPAL_NOT_CONFIGURED", "message": "PayPal ist fail-closed deaktiviert: PAYPAL_CLIENT_ID und PAYPAL_CLIENT_SECRET setzen."})
    try:
        client = PayPalClient()
        order = await client.create_order(body.package)
    except PayPalNotConfigured as exc:
        raise HTTPException(status_code=501, detail={"error": "PAYPAL_NOT_CONFIGURED", "message": str(exc)}) from exc
    except Exception as exc:  # noqa: BLE001 - PayPal-Fehler sauber nach oben reichen
        LOGGER.warning("PayPal create fehlgeschlagen: %s", exc)
        raise HTTPException(status_code=502, detail={"error": "PAYPAL_ERROR", "message": str(exc)}) from exc
    return {"order_id": order["order_id"], "approve_url": order["approve_url"], "package": body.package, "status": order["status"]}


@router.post("/v1/billing/paypal/capture", response_model=ApiKeyIssued)
async def paypal_capture(body: PayPalCaptureRequest) -> ApiKeyIssued:
    _ensure_persistent_storage()
    if not get_settings().paypal_active:
        raise HTTPException(status_code=501, detail={"error": "PAYPAL_NOT_CONFIGURED", "message": "PayPal ist fail-closed deaktiviert."})
    if await db_module.get_database().payment_used(f"paypal:{body.order_id}"):
        raise HTTPException(status_code=409, detail={"error": "REPLAY_BLOCKED", "message": "Order wurde bereits eingeloescht."})
    try:
        client = PayPalClient()
        captured = await client.capture_order(body.order_id)
    except PayPalNotConfigured as exc:
        raise HTTPException(status_code=501, detail={"error": "PAYPAL_NOT_CONFIGURED", "message": str(exc)}) from exc
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("PayPal capture fehlgeschlagen: %s", exc)
        raise HTTPException(status_code=502, detail={"error": "PAYPAL_ERROR", "message": str(exc)}) from exc
    ok, reason, _value = PayPalClient.validate_capture(captured, body.package)
    if not ok:
        raise HTTPException(status_code=400, detail={"error": "CAPTURE_INVALID", "reason": reason})
    if not await db_module.get_database().record_payment(f"paypal:{body.order_id}", "paypal", int(float(PACKAGES[body.package]["price_eur"]) * 100)):
        raise HTTPException(status_code=409, detail={"error": "REPLAY_BLOCKED", "message": "Order wurde bereits eingeloesst (Race)."})
    return await _issue_api_key(body.package, "paypal", int(float(PACKAGES[body.package]["price_eur"]) * 100))


@router.get("/v1/billing/status")
async def billing_status() -> dict:
    from app.payments.x402 import PRICE_TABLE, build_accepts
    settings = get_settings()
    return {
        "packages": [
            {"id": pid, "credits": p["credits"], "price_usdc": p["price_usdc"], "price_eur": p["price_eur"], "validity_days": VALIDITY_DAYS}
            for pid, p in PACKAGES.items()
        ],
        "per_call_pricing": {
            "GET /v1/anomalies/live": {"credits": PRICE_TABLE["anomalies_live"][0], "usdc": "0.05"},
            "GET /v1/events/{event_id}/forensics": {"credits": PRICE_TABLE["event_forensics"][0], "usdc": "0.02"},
            "POST /v1/execution/impact": {"credits": PRICE_TABLE["execution_impact"][0], "usdc": "0.02"},
            "GET /v1/stream (SSE)": {"credits": "1 pro Session-Start/Poll-Intervall", "usdc": "0.01"},
        },
        "payment_rails": build_accepts(50_000),
        "paypal_active": settings.paypal_active,
        "x402_facilitator": settings.x402_facilitator_url,
        "zero_custody": True,
    }
