"""Webhooks CRUD (API-Key-pflichtig, DNS-SSRF-Guard) + authentifizierter SSE-Stream
GET /v1/stream mit hartem Client-Limit MAX_SSE_CLIENTS=25, try/finally-Cleanup
und Credit-Verbrauch (1 Credit pro Session-Start / Poll-Intervall)."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from app import db as db_module
from app.config import get_settings
from app.engine import worker
from app.models import WebhookCreateRequest, WebhookCreated
from app.security import generate_secret, hash_api_key, validate_outbound_https_url

LOGGER = logging.getLogger("stratafeed402.webhooks")

router = APIRouter()

HEARTBEAT_SEC = 15.0


async def _require_bearer(request: Request) -> dict:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail={"error": "API_KEY_REQUIRED", "message": "Send Authorization: Bearer <sf402_live_...> (POST /v1/billing/crypto/provision)."})
    key_hash = hash_api_key(auth[7:].strip())
    record = await db_module.get_database().get_api_key(key_hash)
    if record is None:
        raise HTTPException(status_code=401, detail={"error": "INVALID_API_KEY"})
    if record["expires_at"] <= int(time.time()):
        raise HTTPException(status_code=401, detail={"error": "API_KEY_EXPIRED"})
    return record


@router.post("/v1/webhooks", response_model=WebhookCreated, status_code=201)
async def create_webhook(body: WebhookCreateRequest, request: Request) -> WebhookCreated:
    record = await _require_bearer(request)
    ok, reason = await validate_outbound_https_url(body.target_url)
    if not ok:
        raise HTTPException(status_code=400, detail={"error": "TARGET_URL_BLOCKED", "message": f"Webhook target rejected by SSRF guard: {reason}"})
    wh_id = uuid.uuid4().hex[:16]
    secret = generate_secret()
    await db_module.get_database().add_webhook(wh_id, record["key_hash"], body.target_url, secret, body.min_severity)
    return WebhookCreated(id=wh_id, target_url=body.target_url, min_severity=body.min_severity, secret=secret)


@router.get("/v1/webhooks")
async def list_webhooks(request: Request) -> dict:
    record = await _require_bearer(request)
    hooks = await db_module.get_database().list_webhooks(key_hash=record["key_hash"])
    return {"count": len(hooks), "webhooks": [
        {"id": h["id"], "target_url": h["target_url"], "min_severity": h["min_severity"],
         "failure_count": h["failure_count"], "active": bool(h["active"]), "created_at": h["created_at"]}
        for h in hooks
    ]}


@router.delete("/v1/webhooks/{wh_id}")
async def delete_webhook(wh_id: str, request: Request) -> dict:
    record = await _require_bearer(request)
    deleted = await db_module.get_database().delete_webhook(wh_id, record["key_hash"])
    if not deleted:
        raise HTTPException(status_code=404, detail={"error": "WEBHOOK_NOT_FOUND"})
    return {"deleted": True, "id": wh_id}


@router.get("/v1/stream")
async def sse_stream(request: Request) -> StreamingResponse:
    record = await _require_bearer(request)
    settings = get_settings()
    if len(worker.sse_queues) >= settings.max_sse_clients:
        raise HTTPException(status_code=503, detail={"error": "SSE_LIMIT_REACHED", "message": f"Maximale Anzahl gleichzeitiger SSE-Clients erreicht ({settings.max_sse_clients})."})
    if not await db_module.get_database().deduct_credits(record["key_hash"], 1):
        raise HTTPException(status_code=402, detail={"error": "INSUFFICIENT_CREDITS", "message": "Mindestens 1 Credit pro Session-Start noetig."})
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    worker.sse_queues.add(queue)
    key_hash = record["key_hash"]
    poll_interval = settings.poll_interval_sec

    async def event_stream():
        last_charge = time.time()
        try:
            yield f"event: session\ndata: {json.dumps({'session': 'ok', 'credits_remaining': (await db_module.get_database().get_api_key(key_hash) or {}).get('credits_remaining'), 'heartbeat_sec': HEARTBEAT_SEC})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SEC)
                    yield f"event: anomaly\ndata: {json.dumps({'events': payload}, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                if time.time() - last_charge >= poll_interval:
                    if not await db_module.get_database().deduct_credits(key_hash, 1):
                        yield "event: payment_required\ndata: {\"error\": \"INSUFFICIENT_CREDITS\"}\n\n"
                        break
                    last_charge = time.time()
        finally:
            worker.sse_queues.discard(queue)  # haarter Cleanup bei Disconnect

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
