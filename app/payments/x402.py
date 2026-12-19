"""x402-Zahlungsschicht (x402 v2 + Bazaar + Dual-Header X-PAYMENT v1 / PAYMENT-SIGNATURE v2):
X-TX-PROOF (base:<tx_hash> / solana:<signature>), Bearer-API-Key-Credits,
strikte Facilitator-Reihenfolge Verify -> Settle und Pre-Flight-Cache-Gate
(503 vor jeder Zahlung bei aktivem Zahlungsversuch - niemand zahlt fuer einen Upstream-Ausfall,
waehrend unbezahlte Discovery-Probes sauber die 402-Challenge + Bazaar-Schemas erhalten)."""
from __future__ import annotations

import base64
import json
import logging
from typing import Any, Optional

import httpx
from fastapi import HTTPException, Request

from app import db as db_module
from app.config import (
    BASE_CHAIN_ID,
    BASE_NETWORK,
    BASE_USDC_CONTRACT,
    DEFAULT_SOLANA_FEE_PAYER,
    SOLANA_NETWORK,
    SOLANA_USDC_MINT,
    USDC_DECIMALS,
    get_settings,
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
    "arbitrage_pro_matrix": (250, 2_500_000),
    "sse_session": (1, 10_000),
    "mcp_get_live_anomalies": (5, 50_000),
    "mcp_get_event_forensics": (2, 20_000),
    "mcp_simulate_order_impact": (2, 20_000),
}

PAID_ENDPOINT_SPECS: dict[str, dict[str, Any]] = {
    "anomalies_live": {
        "path": "/v1/anomalies/live",
        "method": "GET",
        "name": "StrataFeed402 Live Prediction-Market Anomalies",
        "description": (
            "All live structural anomalies across Polymarket and Kalshi (monotonicity breaks, "
            "NegRisk sum deviations, liquidity depth drains, settlement-trap AST risk), ranked by severity "
            "with deterministic SHA-256 receipt."
        ),
        "price_usd": 0.05,
        "query_params_example": {"limit": "50"},
        "query_params_schema": {
            "type": "object",
            "properties": {
                "type_filter": {
                    "type": "string",
                    "enum": ["monotonicity", "negrisk_sum", "liquidity_profile", "rule_risk"],
                    "description": "Optional anomaly category filter",
                },
                "limit": {
                    "type": "string",
                    "description": "Maximum number of anomalies to return (1-500, default 100)",
                },
            },
            "additionalProperties": True,
        },
        "output_example": {
            "count": 4,
            "anomalies": [
                {
                    "event_id": "pm-best-picture-2026-demo",
                    "type": "negrisk_sum",
                    "hard": True,
                    "severity": 92.0,
                }
            ],
            "receipt": {"payload_sha256": "demo", "receipt_sha256": "demo"},
        },
        "output_schema": {
            "type": "object",
            "required": ["count", "anomalies", "receipt"],
            "properties": {
                "count": {"type": "integer"},
                "anomalies": {"type": "array", "items": {"type": "object"}},
                "receipt": {"type": "object"},
            },
            "additionalProperties": True,
        },
    },
    "event_forensics": {
        "path": "/v1/events/demo/forensics",
        "path_template": "/v1/events/{event_id}/forensics",
        "method": "GET",
        "name": "StrataFeed402 Event Structural Forensics",
        "description": (
            "Full deterministic forensics for a Polymarket or Kalshi event: live orderbooks, "
            "VWAP impact curves ($500/$2.5k/$10k/$50k), NegRisk sums, monotonicity pairs, "
            "settlement-trap AST, and SHA-256 receipt."
        ),
        "price_usd": 0.02,
        "query_params_example": {},
        "query_params_schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": True,
        },
        "output_example": {
            "event": {
                "event_id": "pm-best-picture-2026-demo",
                "venue": "polymarket",
                "title": "Best Picture 2026",
            },
            "anomalies": [
                {
                    "type": "negrisk_sum",
                    "hard": True,
                    "severity": 92.0,
                }
            ],
            "receipt": {"payload_sha256": "demo", "receipt_sha256": "demo"},
        },
        "output_schema": {
            "type": "object",
            "required": ["event", "anomalies", "receipt"],
            "properties": {
                "event": {"type": "object"},
                "anomalies": {"type": "array", "items": {"type": "object"}},
                "receipt": {"type": "object"},
            },
            "additionalProperties": True,
        },
    },
    "execution_impact": {
        "path": "/v1/execution/impact",
        "method": "POST",
        "name": "StrataFeed402 Orderbook Execution Impact Simulator",
        "description": (
            "Simulate an arbitrary USD order size against the live Polymarket/Kalshi orderbook: "
            "exact VWAP, marginal execution price, slippage vs top-of-book, max fillable USD, "
            "and SHA-256 receipt."
        ),
        "price_usd": 0.02,
        "input_example": {
            "market_key": "pm:900001:0",
            "side": "buy",
            "size_usd": 2500,
        },
        "input_schema": {
            "type": "object",
            "required": ["market_key", "size_usd"],
            "properties": {
                "market_key": {
                    "type": "string",
                    "description": "Market key or ID from /v1/anomalies/live or /v1/public/sample",
                },
                "side": {
                    "type": "string",
                    "enum": ["buy", "sell"],
                    "description": "Order side (buy or sell)",
                },
                "size_usd": {
                    "type": "number",
                    "description": "Order size in USD (> 0 and <= 1000000)",
                },
            },
            "additionalProperties": True,
        },
        "output_example": {
            "event_id": "pm-best-picture-2026-demo",
            "market_key": "pm:900001:0",
            "side": "buy",
            "size_usd": 2500,
            "result": {"vwap_price": 0.42, "filled_usd": 2500.0, "complete": True},
            "receipt": {"payload_sha256": "demo", "receipt_sha256": "demo"},
        },
        "output_schema": {
            "type": "object",
            "required": ["event_id", "market_key", "side", "size_usd", "result", "receipt"],
            "properties": {
                "event_id": {"type": "string"},
                "market_key": {"type": "string"},
                "market_id": {"type": "string"},
                "question": {"type": "string"},
                "venue": {"type": "string"},
                "side": {"type": "string"},
                "size_usd": {"type": "number"},
                "result": {"type": "object"},
                "receipt": {"type": "object"},
            },
            "additionalProperties": True,
        },
    },
    "mcp_get_live_anomalies": {
        "path": "/mcp",
        "method": "POST",
        "name": "StrataFeed402 MCP: get_live_anomalies",
        "description": "Paid MCP tool: all live structural anomalies across Polymarket and Kalshi with SHA-256 receipt.",
        "price_usd": 0.05,
        "input_example": {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_live_anomalies", "arguments": {}}},
        "input_schema": {"type": "object", "required": ["jsonrpc", "method", "params"], "additionalProperties": True},
        "output_example": {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "{}"}]}},
        "output_schema": {"type": "object", "additionalProperties": True},
    },
    "mcp_get_event_forensics": {
        "path": "/mcp",
        "method": "POST",
        "name": "StrataFeed402 MCP: get_event_forensics",
        "description": "Paid MCP tool: full structural forensics for a prediction-market event with SHA-256 receipt.",
        "price_usd": 0.02,
        "input_example": {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_event_forensics", "arguments": {"event_id": "demo"}}},
        "input_schema": {"type": "object", "required": ["jsonrpc", "method", "params"], "additionalProperties": True},
        "output_example": {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "{}"}]}},
        "output_schema": {"type": "object", "additionalProperties": True},
    },
    "mcp_simulate_order_impact": {
        "path": "/mcp",
        "method": "POST",
        "name": "StrataFeed402 MCP: simulate_order_impact",
        "description": "Paid MCP tool: simulate USD order execution impact against live orderbook with SHA-256 receipt.",
        "price_usd": 0.02,
        "input_example": {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "simulate_order_impact", "arguments": {"market_key": "pm:900001:0", "side": "buy", "size_usd": 2500}}},
        "input_schema": {"type": "object", "required": ["jsonrpc", "method", "params"], "additionalProperties": True},
        "output_example": {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "{}"}]}},
        "output_schema": {"type": "object", "additionalProperties": True},
    },
    "arbitrage_pro_matrix": {
        "path": "/v1/arbitrage/pro-matrix",
        "method": "GET",
        "name": "StrataFeed402 Cross-Venue Arbitrage & Execution Pro-Matrix",
        "description": (
            "Full machine-readable Polymarket-vs-Kalshi cross-venue spread & structural arbitrage matrix "
            "(NegRisk sum + monotonicity), multi-tier VWAP slippage ($500/$2.5k/$10k/$50k), max fillable USD, "
            "settlement rule-risk AST flags, execution-readiness classification, and canonical SHA-256 receipt."
        ),
        "price_usd": 2.50,
        "query_params_example": {"min_edge_bps": "0", "limit": "50"},
        "query_params_schema": {
            "type": "object",
            "properties": {
                "min_edge_bps": {
                    "type": "string",
                    "description": "Minimum spread or structural delta in basis points (default 0)",
                },
                "limit": {
                    "type": "string",
                    "description": "Maximum opportunities per category to return (1-200, default 50)",
                },
            },
            "additionalProperties": True,
        },
        "output_example": {
            "status": "ok",
            "schema": "stratafeed402.arbitrage-pro-matrix.v1",
            "vwap_tiers_usd": [500, 2500, 10000, 50000],
            "execution_readiness_summary": {
                "counts": {"READY": 2, "RULE_RISK_WARNING": 1, "THIN_LIQUIDITY": 0, "MONITOR_ONLY": 0},
                "total_max_fillable_usd": 14500.0,
                "highest_edge_bps": 600.0,
            },
            "cross_venue_matrix": [],
            "structural_matrix": [],
            "receipt": {"payload_sha256": "demo", "receipt_sha256": "demo"},
        },
        "output_schema": {
            "type": "object",
            "required": [
                "status",
                "schema",
                "vwap_tiers_usd",
                "execution_readiness_summary",
                "cross_venue_matrix",
                "structural_matrix",
                "receipt",
            ],
            "properties": {
                "status": {"type": "string"},
                "schema": {"type": "string"},
                "snapshot_timestamp": {"type": ["number", "null"]},
                "snapshot_age_sec": {"type": ["number", "null"]},
                "vwap_tiers_usd": {"type": "array", "items": {"type": "integer"}},
                "execution_readiness_summary": {"type": "object"},
                "cross_venue_matrix": {"type": "array", "items": {"type": "object"}},
                "structural_matrix": {"type": "array", "items": {"type": "object"}},
                "receipt": {"type": "object"},
            },
            "additionalProperties": True,
        },
    },
}

REST_PAID_PRICE_KEYS: tuple[str, ...] = (
    "anomalies_live",
    "event_forensics",
    "execution_impact",
    "arbitrage_pro_matrix",
)


class PaymentRequired(Exception):
    """402 mit Base64-PAYMENT-REQUIRED-Header + x402-v2-Challenge + Bazaar-Metadaten."""

    def __init__(
        self,
        message: str,
        accepts: list[dict],
        credits: int,
        price_micro: int,
        error: str = "PAYMENT_REQUIRED",
        *,
        price_key: str = "anomalies_live",
        resource_url: Optional[str] = None,
        settlement_error: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.accepts = accepts
        self.credits = credits
        self.price_micro = price_micro
        self.error = error
        self.price_key = price_key
        self.resource_url = resource_url
        self.settlement_error = settlement_error


def build_accepts(price_micro: int) -> list[dict]:
    """UI/Billing/Agent-Card Rails (Base Mainnet USDC + Solana Mainnet SPL-USDC)."""
    settings = get_settings()
    amount_usdc = f"{price_micro / 10 ** USDC_DECIMALS:.2f}"
    rails: list[dict] = []
    if settings.payment_rails_configured and settings.valid_evm_receiver:
        rails.append({
            "id": "base-usdc",
            "chain": "base",
            "network": BASE_NETWORK,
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
    if settings.payment_rails_configured and settings.valid_solana_receiver:
        rails.append({
            "id": "solana-usdc",
            "chain": "solana",
            "network": SOLANA_NETWORK,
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


def _resolve_resource_url(price_key: str, resource_url: Optional[str] = None) -> str:
    if resource_url:
        return resource_url.split("?")[0]
    settings = get_settings()
    spec = PAID_ENDPOINT_SPECS.get(price_key) or PAID_ENDPOINT_SPECS["anomalies_live"]
    return f"{settings.public_base_url.rstrip('/')}{spec['path']}"


def build_x402_accepts(
    price_key: str,
    resource_url: Optional[str] = None,
    *,
    x402_version: int = 2,
) -> list[dict[str, Any]]:
    """Standardkonformes x402-v2-accepts-Array (CAIP-2, scheme=exact, payTo, amount, extra)."""
    settings = get_settings()
    _, price_micro = PRICE_TABLE[price_key]
    spec = PAID_ENDPOINT_SPECS.get(price_key) or PAID_ENDPOINT_SPECS["anomalies_live"]
    res_url = _resolve_resource_url(price_key, resource_url)
    rails: list[dict[str, Any]] = []
    if settings.valid_evm_receiver:
        if x402_version == 1:
            rails.append({
                "scheme": "exact",
                "network": "base",
                "maxAmountRequired": str(price_micro),
                "resource": res_url,
                "description": spec["description"],
                "mimeType": "application/json",
                "payTo": settings.valid_evm_receiver,
                "maxTimeoutSeconds": 60,
                "asset": BASE_USDC_CONTRACT,
                "extra": {"name": "USD Coin", "version": "2"},
            })
        else:
            rails.append({
                "scheme": "exact",
                "network": BASE_NETWORK,
                "amount": str(price_micro),
                "asset": BASE_USDC_CONTRACT,
                "payTo": settings.valid_evm_receiver,
                "maxTimeoutSeconds": 60,
                "resource": res_url,
                "description": spec["description"],
                "mimeType": "application/json",
                "extra": {"name": "USD Coin", "version": "2"},
            })
    if settings.valid_solana_receiver:
        if x402_version == 1:
            rails.append({
                "scheme": "exact",
                "network": "solana",
                "maxAmountRequired": str(price_micro),
                "resource": res_url,
                "description": spec["description"],
                "mimeType": "application/json",
                "payTo": settings.valid_solana_receiver,
                "maxTimeoutSeconds": 60,
                "asset": SOLANA_USDC_MINT,
                "extra": {"feePayer": DEFAULT_SOLANA_FEE_PAYER},
            })
        else:
            rails.append({
                "scheme": "exact",
                "network": SOLANA_NETWORK,
                "amount": str(price_micro),
                "asset": SOLANA_USDC_MINT,
                "payTo": settings.valid_solana_receiver,
                "maxTimeoutSeconds": 60,
                "resource": res_url,
                "description": spec["description"],
                "mimeType": "application/json",
                "extra": {"feePayer": DEFAULT_SOLANA_FEE_PAYER},
            })
    return rails


def build_bazaar_extension(price_key: str) -> dict[str, Any]:
    """x402 v2 Bazaar Discovery Extension (GET -> queryParams, POST -> bodyType=json)."""
    spec = PAID_ENDPOINT_SPECS.get(price_key) or PAID_ENDPOINT_SPECS["anomalies_live"]
    method = spec["method"].upper()
    if method == "GET":
        input_info: dict[str, Any] = {
            "type": "http",
            "method": "GET",
            "queryParams": spec.get("query_params_example", {}),
        }
        input_schema: dict[str, Any] = {
            "type": "object",
            "required": ["type", "method", "queryParams"],
            "properties": {
                "type": {"type": "string", "const": "http"},
                "method": {"type": "string", "const": "GET"},
                "queryParams": spec.get("query_params_schema", {"type": "object", "additionalProperties": True}),
            },
        }
    else:
        input_info = {
            "type": "http",
            "method": "POST",
            "bodyType": "json",
            "body": spec.get("input_example", {}),
        }
        input_schema = {
            "type": "object",
            "required": ["type", "method", "bodyType", "body"],
            "properties": {
                "type": {"type": "string", "const": "http"},
                "method": {"type": "string", "const": "POST"},
                "bodyType": {"type": "string", "const": "json"},
                "body": spec.get("input_schema", {"type": "object", "additionalProperties": True}),
            },
        }

    return {
        "discoverable": True,
        "info": {
            "input": input_info,
            "output": {
                "type": "json",
                "example": spec.get("output_example", {"ok": True}),
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": input_schema,
                "output": {
                    "type": "object",
                    "required": ["type", "example"],
                    "properties": {
                        "type": {"type": "string", "const": "json"},
                        "example": spec.get("output_schema", {"type": "object", "additionalProperties": True}),
                    },
                },
            },
            "required": ["input", "output"],
        },
    }


def build_402_challenge(
    price_key: str,
    resource_url: Optional[str] = None,
    *,
    error: str = "PAYMENT_REQUIRED",
    settlement_error: Optional[str] = None,
) -> tuple[dict[str, Any], str]:
    """Erstellt x402-v2-Challenge-Body und Base64-codierten PAYMENT-REQUIRED-Header."""
    spec = PAID_ENDPOINT_SPECS.get(price_key) or PAID_ENDPOINT_SPECS["anomalies_live"]
    res_url = _resolve_resource_url(price_key, resource_url)
    accepts = build_x402_accepts(price_key, res_url, x402_version=2)
    error_text = "Payment Required" if error == "PAYMENT_REQUIRED" else error
    payload: dict[str, Any] = {
        "x402Version": 2,
        "error": error_text,
        "resource": {
            "url": res_url,
            "description": spec["description"],
            "mimeType": "application/json",
        },
        "accepts": accepts,
        "extensions": {
            "bazaar": build_bazaar_extension(price_key),
        },
    }
    encoded = base64.b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    if settlement_error:
        payload["settlementError"] = settlement_error
    return payload, encoded


def has_payment_credential(request: Request) -> bool:
    """True sobald irgendein Zahlungs- oder API-Key-Credential mitgesendet wird."""
    auth_header = request.headers.get("authorization", "")
    return bool(
        auth_header.lower().startswith("bearer ")
        or request.headers.get("x-payment")
        or request.headers.get("payment-signature")
        or request.headers.get("x-tx-proof")
    )


def ensure_rails_configured() -> None:
    settings = get_settings()
    if not settings.persistent_storage_confirmed:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "PERSISTENT_STORAGE_NOT_CONFIRMED",
                "message": (
                    "Paid endpoints are disabled until DATA_DIR is backed by durable storage "
                    "and PERSISTENT_STORAGE_CONFIRMED=true is explicitly set."
                ),
            },
        )
    if not settings.payment_rails_configured:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "PAYMENT_RAILS_NOT_CONFIGURED",
                "message": "No valid receiver address configured (EVM_RECEIVER_ADDRESS / SOLANA_RECEIVER_ADDRESS).",
            },
        )


def ensure_cache_fresh() -> None:
    from app.engine import worker
    if not worker.is_cache_fresh():
        raise HTTPException(
            status_code=503,
            detail={
                "error": "SNAPSHOT_STALE",
                "message": "No fresh upstream snapshot available (empty or older than MAX_STALE_SEC). You will never be charged while upstream is down.",
            },
        )


def _gate_preconditions(*, has_credential: bool = True) -> None:
    """Pre-Flight-Gate: Rails immer pruefen; Snapshot-Frische (503) zwingend vor jedem Zahlungsversuch."""
    ensure_rails_configured()
    if has_credential:
        ensure_cache_fresh()


# ---------------------------------------------------------------------------
# Facilitator (strikte Reihenfolge: verify -> settle, settle muss success==True)
# ---------------------------------------------------------------------------
def _decode_x402_header(header_value: str) -> Optional[dict[str, Any]]:
    raw = (header_value or "").strip()
    if not raw:
        return None
    for candidate in (raw,):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        padded = candidate + ("=" * ((4 - len(candidate) % 4) % 4))
        try:
            decoded = base64.b64decode(padded, validate=False).decode("utf-8")
            parsed = json.loads(decoded)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return None


def _build_facilitator_body(
    header_name: str,
    header_value: str,
    price_micro: int,
    price_key: str = "anomalies_live",
    resource_url: Optional[str] = None,
) -> dict[str, Any]:
    decoded = _decode_x402_header(header_value)
    if decoded is not None:
        pay_ver = 1 if (header_name == "X-PAYMENT" or int(decoded.get("x402Version") or 2) == 1) else 2
        res_obj = decoded.get("resource")
        inferred_url = resource_url or (res_obj.get("url") if isinstance(res_obj, dict) else None)
        reqs = build_x402_accepts(price_key, inferred_url, x402_version=pay_ver)
        selected_req = dict(reqs[0]) if reqs else {}
        accepted = decoded.get("accepted")
        if isinstance(accepted, dict) and str(accepted.get("network") or "").startswith("solana") and len(reqs) > 1:
            selected_req = dict(reqs[1])
        elif str(decoded.get("network") or "").startswith("solana") and len(reqs) > 1:
            selected_req = dict(reqs[1])
        if selected_req:
            if pay_ver == 1:
                selected_req["maxAmountRequired"] = str(price_micro)
            else:
                selected_req["amount"] = str(price_micro)
        return {
            "x402Version": pay_ver,
            "paymentPayload": decoded,
            "paymentRequirements": selected_req,
        }
    return {
        "paymentHeader": header_value,
        "version": 1 if header_name == "X-PAYMENT" else 2,
        "amountMicro": price_micro,
    }


async def facilitator_verify(http: httpx.AsyncClient, header_name: str, header_value: str, price_micro: int) -> dict:
    settings = get_settings()
    resp = await http.post(
        f"{settings.x402_facilitator_url}/verify",
        json=_build_facilitator_body(header_name, header_value, price_micro),
        headers={header_name: header_value},
        timeout=8.0,
    )
    resp.raise_for_status()
    return resp.json()


async def facilitator_settle(http: httpx.AsyncClient, header_name: str, header_value: str, price_micro: int) -> dict:
    settings = get_settings()
    resp = await http.post(
        f"{settings.x402_facilitator_url}/settle",
        json=_build_facilitator_body(header_name, header_value, price_micro),
        headers={header_name: header_value},
        timeout=8.0,
    )
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# X-TX-PROOF (direkte On-Chain-Zahlung ohne Facilitator)
# ---------------------------------------------------------------------------
async def verify_tx_proof(
    proof: str,
    required_micro: int,
    *,
    price_key: str = "anomalies_live",
    resource_url: Optional[str] = None,
) -> dict:
    settings = get_settings()
    proof = proof.strip()
    accepts = build_x402_accepts(price_key, resource_url)
    if proof.lower().startswith("base:"):
        tx_hash = proof[5:].strip()
        receiver = settings.valid_evm_receiver
        if not receiver:
            raise PaymentRequired(
                "Base rail not configured", [], 0, required_micro, "RAIL_NOT_CONFIGURED",
                price_key=price_key, resource_url=resource_url,
            )
        result = await evm_verify.verify_base_usdc_payment(tx_hash, receiver, required_micro)
        provider = "base"
    elif proof.lower().startswith("solana:"):
        signature = proof[7:].strip()
        receiver = settings.valid_solana_receiver
        if not receiver:
            raise PaymentRequired(
                "Solana rail not configured", [], 0, required_micro, "RAIL_NOT_CONFIGURED",
                price_key=price_key, resource_url=resource_url,
            )
        result = await solana_verify.verify_solana_usdc_payment(signature, receiver, required_micro)
        provider = "solana"
    else:
        raise PaymentRequired(
            "X-TX-PROOF must be 'base:<tx_hash>' or 'solana:<signature>'",
            accepts, 0, required_micro, "INVALID_TX_PROOF",
            price_key=price_key, resource_url=resource_url,
            settlement_error="X-TX-PROOF must be 'base:<tx_hash>' or 'solana:<signature>'",
        )
    if not result.get("ok"):
        reason = f"On-chain verification failed: {result.get('reason')}"
        raise PaymentRequired(
            reason, accepts, 0, required_micro, "TX_PROOF_INVALID",
            price_key=price_key, resource_url=resource_url, settlement_error=reason,
        )
    tx_ref = result["tx_hash"]
    if not await db_module.get_database().record_payment(f"{provider}:{tx_ref}", f"onchain:{provider}", int(result.get("amount_micro", 0))):
        reason = "Replay detected: this transaction was already used."
        raise PaymentRequired(
            reason, accepts, 0, required_micro, "REPLAY_BLOCKED",
            price_key=price_key, resource_url=resource_url, settlement_error=reason,
        )
    return {"method": "tx_proof", "provider": provider, "tx_ref": tx_ref, "amount_micro": result.get("amount_micro")}


# ---------------------------------------------------------------------------
# Haupt-Gate fuer alle bezahlten Endpoints
# ---------------------------------------------------------------------------
async def require_payment(request: Request, price_key: str) -> dict:
    """Pre-Flight-Gate -> Credits / TX-Proof / x402-Facilitator -> 402."""
    credits, price_micro = PRICE_TABLE[price_key]
    has_cred = has_payment_credential(request)
    _gate_preconditions(has_credential=has_cred)

    settings = get_settings()
    resource_url = f"{settings.public_base_url.rstrip('/')}{request.url.path}"
    accepts = build_x402_accepts(price_key, resource_url)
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
            raise PaymentRequired(
                "Unknown API key.", accepts, credits, price_micro, "INVALID_API_KEY",
                price_key=price_key, resource_url=resource_url, settlement_error="Unknown API key.",
            )
        if not await db_module.get_database().deduct_credits(key_hash, credits):
            msg = "Insufficient credits or key expired - top up via POST /v1/billing/crypto/provision."
            raise PaymentRequired(
                msg, accepts, credits, price_micro, "INSUFFICIENT_CREDITS",
                price_key=price_key, resource_url=resource_url, settlement_error=msg,
            )
        return {"method": "credits", "key_hash": key_hash, "credits_remaining": record["credits_remaining"] - credits}

    # Schiene A: direkter On-Chain-Nachweis
    if tx_proof:
        return await verify_tx_proof(tx_proof, price_micro, price_key=price_key, resource_url=resource_url)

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
            if not (verify_result.get("isValid") is True or verify_result.get("valid") is True or verify_result.get("success") is True):
                msg = f"Facilitator verify rejected payment: {verify_result}"
                raise PaymentRequired(
                    msg, accepts, credits, price_micro, "X402_VERIFY_FAILED",
                    price_key=price_key, resource_url=resource_url, settlement_error=msg,
                )
            try:
                settle_result = await facilitator_settle(http, header_name, header_value, price_micro)
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail={"error": "FACILITATOR_UNAVAILABLE", "message": str(exc)}) from exc
            if settle_result.get("success") is not True:
                msg = f"Facilitator settle failed: {settle_result}"
                raise PaymentRequired(
                    msg, accepts, credits, price_micro, "X402_SETTLE_FAILED",
                    price_key=price_key, resource_url=resource_url, settlement_error=msg,
                )
            settle_ref = settle_result.get("transaction") or settle_result.get("txHash") or settle_result.get("tx_hash") or ""
            if settle_ref:
                fresh_tx = await db_module.get_database().record_payment(f"x402:{settle_ref}", "x402-facilitator", price_micro)
                if not fresh_tx:
                    msg = "Replay detected: this settlement transaction was already used."
                    raise PaymentRequired(
                        msg, accepts, credits, price_micro, "REPLAY_BLOCKED",
                        price_key=price_key, resource_url=resource_url, settlement_error=msg,
                    )
            return {"method": "x402", "version": 1 if header_name == "X-PAYMENT" else 2, "settle_ref": settle_ref}
        finally:
            if owns:
                await http.aclose()

    raise PaymentRequired(
        "Payment required.",
        accepts,
        credits,
        price_micro,
        price_key=price_key,
        resource_url=resource_url,
    )
