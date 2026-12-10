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
from fastapi.responses import JSONResponse

from app import db as db_module
from app.config import get_settings
from app.engine import worker
from app.payments.x402 import PaymentRequired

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

from app.routers import billing, discovery, mcp, telemetry, ui, webhooks  # noqa: E402

app.include_router(discovery.router)
app.include_router(mcp.router)
app.include_router(telemetry.router)
app.include_router(billing.router)
app.include_router(webhooks.router)
app.include_router(ui.router)


@app.exception_handler(PaymentRequired)
async def payment_required_handler(request: Request, exc: PaymentRequired) -> JSONResponse:
    return JSONResponse(
        status_code=402,
        headers={"PAYMENT-REQUIRED": "x402"},
        content={
            "error": exc.error,
            "message": exc.message,
            "credits": exc.credits,
            "price_usdc": f"{exc.price_micro / 1_000_000:.2f}" if exc.price_micro else "0.00",
            "accepts": exc.accepts,
            "instructions": (
                "Retry with one of: X-PAYMENT: <x402 v1 header>, PAYMENT-SIGNATURE: <x402 v2 header>, "
                "X-TX-PROOF: base:<tx_hash> or solana:<signature>, "
                "Authorization: Bearer <sf402_live_... key from POST /v1/billing/crypto/provision>."
            ),
        },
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
            "paypal_active": settings.paypal_active,
            "x402_facilitator": settings.x402_facilitator_url,
            "mcp": "/mcp",
            "sse": "/v1/stream",
            "webhooks": "/v1/webhooks",
            "poller_disabled": settings.stratafeed_disable_poller,
        },
        "version": "1.0.0",
    }
