"""Streamable-HTTP MCP-Server unter /mcp (JSON-RPC 2.0).

1 kostenloses Proof-of-Work-Tool (get_public_sample_anomaly) und
3 bezahlte Forensik-Tools (get_live_anomalies, get_event_forensics,
simulate_order_impact) - bezahlte Calls laufen durch dasselbe x402-Gate
(402 + PAYMENT-REQUIRED-Header + accepts-Array) wie die REST-Endpoints.
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.engine import worker
from app.payments import x402
from app.security import canonical_json

LOGGER = logging.getLogger("stratafeed402.mcp")

router = APIRouter()

PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "stratafeed402", "version": "1.0.0", "title": "StrataFeed402 Forensics"}

TOOLS = [
    {
        "name": "get_public_sample_anomaly",
        "description": "FREE proof-of-work tool: returns the current rank #3 live anomaly 100% uncensored (market ids, VWAP curve, rule AST, SHA-256 receipt) so any agent can verify computation accuracy against Polymarket/Kalshi.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
        "paid": False,
    },
    {
        "name": "get_live_anomalies",
        "description": "PAID (5 credits / 0.05 USDC): all live structural anomalies across venues, ranked by severity, with SHA-256 receipt.",
        "inputSchema": {"type": "object", "properties": {"type_filter": {"type": "string", "description": "monotonicity|negrisk_sum|liquidity_profile|rule_risk"}}, "required": []},
        "paid": True,
        "price_key": "mcp_get_live_anomalies",
    },
    {
        "name": "get_event_forensics",
        "description": "PAID (2 credits / 0.02 USDC): full forensics for one event - live orderbooks, VWAP curves, NegRisk sums, monotonicity pairs, settlement-trap AST, receipt.",
        "inputSchema": {"type": "object", "properties": {"event_id": {"type": "string"}}, "required": ["event_id"]},
        "paid": True,
        "price_key": "mcp_get_event_forensics",
    },
    {
        "name": "simulate_order_impact",
        "description": "PAID (2 credits / 0.02 USDC): simulate an arbitrary order size against the live orderbook (exact VWAP, marginal price, slippage, max fillable).",
        "inputSchema": {"type": "object", "properties": {"market_key": {"type": "string"}, "side": {"enum": ["buy", "sell"]}, "size_usd": {"type": "number"}}, "required": ["market_key", "size_usd"]},
        "paid": True,
        "price_key": "mcp_simulate_order_impact",
    },
]


def _tool_by_name(name: str):
    for tool in TOOLS:
        if tool["name"] == name:
            return tool
    return None


def _text_result(payload) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}


async def _execute_tool(name: str, arguments: dict, request: Request) -> dict:
    if name == "get_public_sample_anomaly":
        snapshot = worker.get_snapshot() or {}
        anomalies = snapshot.get("anomalies", [])
        if len(anomalies) < 3:
            return _text_result({"error": "INSUFFICIENT_ANOMALIES", "available": len(anomalies)})
        sample = anomalies[2]
        event = worker.find_event(sample.get("event_id", ""))
        payload = {
            "rank": 3,
            "anomaly": sample,
            "event_markets": [
                {"market_key": m["market_key"], "market_id": m["market_id"], "question": m.get("question"),
                 "best_bid": m.get("best_bid"), "best_ask": m.get("best_ask"), "liquidity": m.get("liquidity"),
                 "rule_ast": m.get("rule_ast")}
                for m in (event or {}).get("markets", [])
            ],
        }
        payload["receipt"] = worker.build_receipt(payload)
        return _text_result(payload)
    if name == "get_live_anomalies":
        await x402.require_payment(request, "mcp_get_live_anomalies")
        snapshot = worker.get_snapshot() or {}
        type_filter = arguments.get("type_filter")
        anomalies = [a for a in snapshot.get("anomalies", []) if not type_filter or a.get("type") == type_filter]
        return _text_result({"count": len(anomalies), "anomalies": anomalies, "receipt": worker.build_receipt({"anomalies": anomalies})})
    if name == "get_event_forensics":
        await x402.require_payment(request, "mcp_get_event_forensics")
        event_id = str(arguments.get("event_id") or "")
        event = worker.find_event(event_id)
        if event is None:
            return _text_result({"error": "EVENT_NOT_FOUND", "event_id": event_id})
        payload = {"event": event, "anomalies": worker.event_anomalies(event.get("event_id", ""))}
        payload["receipt"] = worker.build_receipt(payload)
        return _text_result(payload)
    if name == "simulate_order_impact":
        await x402.require_payment(request, "mcp_simulate_order_impact")
        from app.engine.liquidity import walk_levels
        snapshot = worker.get_snapshot() or {}
        market_key = str(arguments.get("market_key") or "")
        side = "sell" if str(arguments.get("side") or "buy") == "sell" else "buy"
        size_usd = float(arguments.get("size_usd") or 0)
        if size_usd <= 0:
            return _text_result({"error": "INVALID_SIZE"})
        market = None
        for event in snapshot.get("events", []):
            for m in event.get("markets", []):
                if m["market_key"] == market_key:
                    market = m
                    break
        if market is None:
            return _text_result({"error": "MARKET_NOT_FOUND", "market_key": market_key})
        levels = market.get("bids", []) if side == "sell" else market.get("asks", [])
        top = (levels[0]["price"] if levels else None)
        result = walk_levels(levels, size_usd)
        if result["vwap_price"] is not None and top:
            slip = (result["vwap_price"] - top) / top * 100 if side == "buy" else (top - result["vwap_price"]) / top * 100
            result["slippage_vs_top_pct"] = round(slip, 4)
        payload = {"market_key": market_key, "market_id": market.get("market_id"), "side": side, "size_usd": size_usd, "result": result}
        payload["receipt"] = worker.build_receipt(payload)
        return _text_result(payload)
    return {"error": {"code": -32601, "message": f"Unknown tool: {name}"}}


async def _handle_message(message: dict, request: Request) -> dict | None:
    method = message.get("method")
    msg_id = message.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}, "logging": {}},
            "serverInfo": SERVER_INFO,
        }}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [
            {k: v for k, v in tool.items() if k not in ("paid", "price_key")} | ({"x402_paid": True} if tool.get("paid") else {})
            for tool in TOOLS
        ]}}
    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        tool = _tool_by_name(name)
        if tool is None:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        try:
            result = await _execute_tool(name, params.get("arguments") or {}, request)
        except x402.PaymentRequired as exc:
            raise exc  # HTTP 402 mit accepts (Handler in main.py)
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    if method in ("resources/list", "prompts/list"):
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": [] if method == "resources/list" else {"prompts": []}}}
    if msg_id is None:
        return None
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


@router.get("/mcp")
async def mcp_info() -> JSONResponse:
    return JSONResponse({
        "status": "ok",
        "endpoint": "/mcp",
        "protocol": "streamable-http-mcp",
        "protocolVersion": PROTOCOL_VERSION,
        "serverInfo": SERVER_INFO,
        "transport": "POST JSON-RPC 2.0 (single message or batch)",
        "tools": [{"name": t["name"], "paid": bool(t.get("paid"))} for t in TOOLS],
    })


@router.post("/mcp")
async def mcp_post(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
    if isinstance(body, list):
        responses = []
        for message in body:
            if not isinstance(message, dict):
                continue
            response = await _handle_message(message, request)
            if response is not None:
                responses.append(response)
        return JSONResponse(responses)
    if not isinstance(body, dict):
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}, status_code=400)
    response = await _handle_message(body, request)
    if response is None:
        return JSONResponse(None, status_code=202)
    return JSONResponse(response)
