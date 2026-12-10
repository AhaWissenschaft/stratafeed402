"""Polymarket-Fetcher: Gamma Events API + CLOB Batch-Orderbooks (POST /books).

Härtungsregeln:
- Gamma liefert clobTokenIds/outcomes/outcomePrices haeufig als JSON-kodierte Strings
  -> parse_string_or_list() normalisiert defensiv.
- Orderbuecher NUR ueber den Batch-Endpoint in Chunks (keine hunderte Einzel-Calls).
- Alles mit hartem Timeout; Circuit-Breaker-Handling passiert im worker.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from app.config import POLYMARKET_CLOB_BOOKS_URL, POLYMARKET_GAMMA_URL, get_settings

LOGGER = logging.getLogger("stratafeed402.polymarket")

CHUNK_SIZE = 40  # Batch-Chunks a 25-50 Token-IDs
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def parse_string_or_list(value: Any) -> list:
    """Normalisiert echte Listen UND JSON-kodierte Strings; defekte Felder -> []."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _unwrap_quoted(value: Any) -> Any:
    """Polymarket verpackt Listenelemente teils nochmal in JSON-Strings ('"123"').
    Achtung: reine Ziffern-Strings (Token-IDs!) werden NICHT als Zahl geparst."""
    if isinstance(value, str) and len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            inner = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return value
        return inner if isinstance(inner, str) else value
    return value


def parse_iso_ts(text: Optional[str]) -> Optional[float]:
    if not text or not isinstance(text, str):
        return None
    raw = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def strip_html(text: Optional[str]) -> str:
    if not text or not isinstance(text, str):
        return ""
    return _HTML_TAG_RE.sub(" ", text).strip()


def normalize_levels(raw_bids: Any, raw_asks: Any) -> tuple[list[dict], list[dict]]:
    """Bids absteigend, Asks aufsteigend - als {'price': float, 'size': float}."""

    def _levels(raw: Any) -> list[dict]:
        out = []
        for lv in parse_string_or_list(raw) if not isinstance(raw, list) else (raw or []):
            if not isinstance(lv, dict):
                continue
            try:
                price = float(lv.get("price"))
                size = float(lv.get("size"))
            except (TypeError, ValueError):
                continue
            if price > 0.0 and size > 0.0:
                out.append({"price": price, "size": size})
        return out

    bids = sorted(_levels(raw_bids), key=lambda x: -x["price"])
    asks = sorted(_levels(raw_asks), key=lambda x: x["price"])
    return bids, asks


def book_stats(bids: list[dict], asks: list[dict]) -> dict:
    best_bid = bids[0]["price"] if bids else None
    best_ask = asks[0]["price"] if asks else None
    mid = (best_bid + best_ask) / 2.0 if best_bid is not None and best_ask is not None else None
    spread = (best_ask - best_bid) if best_bid is not None and best_ask is not None else None
    bid_depth = sum(lv["price"] * lv["size"] for lv in bids)
    ask_depth = sum(lv["price"] * lv["size"] for lv in asks)
    yes_price = mid if mid is not None else (best_bid if best_bid is not None else best_ask)
    return {
        "best_bid": best_bid, "best_ask": best_ask, "mid": mid, "spread": spread,
        "yes_price": yes_price, "bid_depth_usd": round(bid_depth, 2), "ask_depth_usd": round(ask_depth, 2),
    }


async def fetch_events(client: httpx.AsyncClient, limit: int) -> list[dict]:
    """Top-Events nach 24h-Volumen (closed=false)."""
    params = {"closed": "false", "order": "volume24hr", "ascending": "false", "limit": str(limit)}
    resp = await client.get(POLYMARKET_GAMMA_URL, params=params)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        raise ValueError(f"gamma-api: unerwartetes Format {type(data).__name__}")
    return data


async def fetch_books_batched(client: httpx.AsyncClient, token_ids: list[str], semaphore: asyncio.Semaphore) -> dict[str, dict]:
    """POST https://clob.polymarket.com/books in Chunks à 25-50 Token-IDs."""
    books: dict[str, dict] = {}
    chunks = [token_ids[i:i + CHUNK_SIZE] for i in range(0, len(token_ids), CHUNK_SIZE)] or [[]]
    for chunk in chunks:
        payload = [{"token_id": tid} for tid in chunk]
        async with semaphore:
            resp = await client.post(POLYMARKET_CLOB_BOOKS_URL, json=payload)
        resp.raise_for_status()
        for entry in resp.json() or []:
            # Wichtig: 'asset_id' ist die Token-ID; 'market' enthaelt die Condition-ID
            tid = entry.get("asset_id") or entry.get("market")
            if not tid:
                continue
            bids, asks = normalize_levels(entry.get("bids"), entry.get("asks"))
            books[tid] = {"bids": bids, "asks": asks, "upstream_ts": entry.get("timestamp")}
    return books


def _extract_market(raw_event: dict, raw_market: dict, index: int) -> Optional[dict]:
    token_ids = [_unwrap_quoted(v) for v in parse_string_or_list(raw_market.get("clobTokenIds"))]
    token_ids = [t for t in token_ids if isinstance(t, str) and t]
    if not token_ids:
        return None
    yes_token = token_ids[0]
    outcomes = [_unwrap_quoted(v) for v in parse_string_or_list(raw_market.get("outcomes"))]
    question = raw_market.get("question") or raw_market.get("groupItemTitle") or ""
    end_date_iso = raw_market.get("endDate") or raw_event.get("endDate")
    rules_text = strip_html(raw_market.get("description") or raw_event.get("description") or "")
    event_id = str(raw_event.get("id") or "")
    return {
        "market_key": f"pm:{event_id}:{index}",
        "market_id": yes_token,
        "question": question,
        "outcome_label": str(outcomes[0]) if outcomes and outcomes[0] else question,
        "outcomes": [str(o) for o in outcomes] if outcomes else ["Yes", "No"],
        "end_date_iso": end_date_iso,
        "end_date_ts": parse_iso_ts(end_date_iso),
        "rules_text": rules_text,
    }


async def build_snapshot(client: httpx.AsyncClient, max_events: int, semaphore: asyncio.Semaphore) -> list[dict]:
    """Liefert normalisierte Polymarket-Events (mit Live-Orderbuechern)."""
    raw_events = await fetch_events(client, max_events)
    # Defensive Client-Sortierung nach 24h-Volumen, dann Cap
    def _vol(ev: dict) -> float:
        try:
            return float(ev.get("volume24hr") or 0.0)
        except (TypeError, ValueError):
            return 0.0
    raw_events = sorted(raw_events, key=_vol, reverse=True)[:max_events]

    prepared: list[tuple[dict, list[dict]]] = []
    token_index: dict[str, tuple[int, int]] = {}
    for raw in raw_events:
        try:
            event_id = str(raw.get("id") or "")
            if not event_id:
                continue
            markets = []
            raw_markets = raw.get("markets")
            if not isinstance(raw_markets, list):
                continue
            for idx, rm in enumerate(raw_markets):
                if not isinstance(rm, dict):
                    continue
                market = _extract_market(raw, rm, idx)
                if market is None:
                    continue
                markets.append(market)
                token_index[market["market_id"]] = (len(prepared), len(markets) - 1)
            if not markets:
                continue
            slug = raw.get("slug") or event_id
            prepared.append((
                {
                    "event_key": event_id,
                    "venue": "polymarket",
                    "title": raw.get("title") or slug,
                    "slug": slug,
                    "url": f"https://polymarket.com/event/{slug}",
                    "neg_risk": bool(raw.get("negRisk", False)),
                    "volume_24h_usd": _vol(raw),
                    "markets": markets,
                },
                markets,
            ))
        except Exception as exc:  # defensiv: defektes Event ueberspringen
            LOGGER.debug("Polymarket-Event uebersprungen: %s", exc)

    token_ids = list(token_index.keys())
    if token_ids:
        books = await fetch_books_batched(client, token_ids, semaphore)
        for tid, (ev_i, mk_i) in token_index.items():
            book = books.get(tid)
            event, _ = prepared[ev_i]
            market = event["markets"][mk_i]
            if book is None:
                market.update({"bids": [], "asks": [], **{k: None for k in ("best_bid", "best_ask", "mid", "spread", "yes_price")}, "bid_depth_usd": 0.0, "ask_depth_usd": 0.0, "upstream_ts": None})
                continue
            stats = book_stats(book["bids"], book["asks"])
            market.update({"bids": book["bids"], "asks": book["asks"], "upstream_ts": book.get("upstream_ts"), **stats})
            if stats["mid"] is None:  # kein Orderbuch -> Market verwerfen
                event["markets"][mk_i] = None
        for event, _ in prepared:
            event["markets"] = [m for m in event["markets"] if m is not None]
    prepared = [(ev, mks) for ev, mks in prepared if ev["markets"]]
    LOGGER.info("Polymarket: %d Events mit Live-Orderbuechern geladen", len(prepared))
    return [ev for ev, _ in prepared]
