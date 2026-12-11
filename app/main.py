"""StrataFeed402 FastAPI-App: Lifespan (DB-Init + 1 Async-Poller), Logging, Routing,
402-Exception-Handler mit PAYMENT-REQUIRED-Header."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse

from app import db as db_module
from app.config import BASE_BUILDER_CODE, BASE_NETWORK, BASE_USDC_CONTRACT, ERC8021_DATA_SUFFIX, get_settings
from app.engine import worker
from app.models import ImpactRequest
from app.payments.x402 import PAID_ENDPOINT_SPECS, PRICE_TABLE, PaymentRequired, build_402_challenge

LOGGER = logging.getLogger("stratafeed402.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    db_module.get_database()  # idempotenter DB-Init (WAL-Mode)
    app.state.http = httpx.AsyncClient(timeout=8.0, follow_redirects=True)
    worker.attach_http_client(app.state.http)
    stop = asyncio.Event()
    app.state.poller_stop = stop
    app.state.poller_task = None
    if settings.stratafeed_disable_poller:
        LOGGER.info("Background-Poller deaktiviert (STRATAFEED_DISABLE_POLLER) - nur Snapshot-Injektion moeglich.")
    else:
        app.state.poller_task = asyncio.create_task(worker.run_poller(stop))
    LOGGER.info(
        "StrataFeed402 gestartet: base_url=%s rails=%s paypal=%s poll_interval=%ds",
        settings.public_base_url,
        [r for r in ("evm", "solana") if getattr(settings, f"valid_{r}_receiver")],
        settings.paypal_active,
        settings.poll_interval_sec,
    )
    try:
        yield
    finally:
        stop.set()
        if app.state.poller_task is not None:
            app.state.poller_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await app.state.poller_task
        await app.state.http.aclose()
        LOGGER.info("StrataFeed402 heruntergefahren.")


app = FastAPI(
    title="StrataFeed402",
    version="1.0.0",
    description=(
        "Deterministic Prediction-Market Execution & Structural Telemetry Engine "
        "(Polymarket + Kalshi). Zero LLM cost, zero paid RPC, no Playwright/Chromium, "
        "no server private keys, no hallucinations. Paid endpoints use x402 "
        "(X-PAYMENT v1 / PAYMENT-SIGNATURE v2), X-TX-PROOF (base:/solana:) or API-key credits."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["PAYMENT-REQUIRED", "PAYMENT-RESPONSE"],
)

from app.routers import billing, discovery, mcp, telemetry, ui, webhooks  # noqa: E402

app.include_router(discovery.router)
app.include_router(mcp.router)
app.include_router(telemetry.router)
app.include_router(billing.router)
app.include_router(webhooks.router)
app.include_router(ui.router)


def custom_openapi() -> dict:
    if app.openapi_schema:
        return app.openapi_schema
    settings = get_settings()
    base = settings.public_base_url.rstrip("/")
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    schema["servers"] = [{"url": base}]
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    if "ImpactRequest" not in components:
        components["ImpactRequest"] = ImpactRequest.model_json_schema(ref_template="#/components/schemas/{model}")

    paid_map = {
        ("/v1/anomalies/live", "get"): "anomalies_live",
        ("/v1/events/{event_id}/forensics", "get"): "event_forensics",
        ("/v1/execution/impact", "post"): "execution_impact",
        ("/v1/arbitrage/pro-matrix", "get"): "arbitrage_pro_matrix",
    }
    paths = schema.get("paths", {})
    for (path_str, method_name), price_key in paid_map.items():
        op = paths.get(path_str, {}).get(method_name)
        if not isinstance(op, dict):
            continue
        spec = PAID_ENDPOINT_SPECS[price_key]
        _, price_micro = PRICE_TABLE[price_key]
        op["x-payment-info"] = {
            "protocols": ["x402"],
            "price": {
                "mode": "fixed",
                "currency": "USD",
                "amount": f"{spec['price_usd']:.2f}",
            },
        }
        op["x-x402"] = {
            "priceUsd": spec["price_usd"],
            "amountAtomic": str(price_micro),
            "network": BASE_NETWORK,
            "asset": BASE_USDC_CONTRACT,
            "payTo": settings.valid_evm_receiver,
            "facilitator": settings.x402_facilitator_url,
        }
        if price_key == "execution_impact" and "requestBody" not in op:
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/ImpactRequest"},
                        "example": spec["input_example"],
                    }
                },
            }
        if price_key == "event_forensics":
            for param in op.get("parameters", []):
                if isinstance(param, dict) and param.get("name") == "event_id":
                    param["example"] = "demo"
        responses = op.setdefault("responses", {})
        resp_402 = responses.setdefault("402", {"description": "x402 v2 Payment Required"})
        resp_402["headers"] = {
            "PAYMENT-REQUIRED": {
                "description": "Base64-encoded x402 v2 payment challenge JSON",
                "schema": {"type": "string"},
            }
        }
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = custom_openapi  # type: ignore[method-assign]


@app.exception_handler(PaymentRequired)
async def payment_required_handler(request: Request, exc: PaymentRequired) -> JSONResponse:
    challenge, encoded = build_402_challenge(
        exc.price_key,
        exc.resource_url,
        error=exc.error,
        settlement_error=exc.settlement_error,
    )
    return JSONResponse(
        status_code=402,
        headers={
            "PAYMENT-REQUIRED": encoded,
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "PAYMENT-REQUIRED,PAYMENT-RESPONSE",
            "Cache-Control": "no-store",
        },
        content=challenge,
    )


@app.get("/health")
async def health() -> dict:
    settings = get_settings()
    age = worker.get_snapshot_age_sec()
    return {
        "status": "ok",
        "time": time.time(),
        "cache_age_sec": round(age, 1) if age is not None else None,
        "cache_fresh": worker.is_cache_fresh(),
        "warmup": worker.warmup_active(),
        "capabilities": {
            "payment_rails": {
                "base_usdc": bool(settings.valid_evm_receiver),
                "solana_usdc": bool(settings.valid_solana_receiver),
            },
            "base_builder_code": BASE_BUILDER_CODE,
            "erc8021_data_suffix": ERC8021_DATA_SUFFIX,
            "paypal_active": settings.paypal_active,
            "x402_facilitator": settings.x402_facilitator_url,
            "mcp": "/mcp",
            "sse": "/v1/stream",
            "webhooks": "/v1/webhooks",
            "poller_disabled": settings.stratafeed_disable_poller,
        },
        "version": "1.0.0",
    }
