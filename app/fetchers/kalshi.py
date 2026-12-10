"""Kalshi-Fetcher: Public Markets API + Orderbook-Inversion.

Die oeffentliche Kalshi-API liefert pro Markt nur Bids fuer 'yes' und 'no'
(in Cent 1..99 oder normalisierten Dollar-Werten), keine direkten Asks.
Deterministische Inversion: jedes no-Bid zum Preis p_no mit Menge q
entspricht einem yes-Ask zum Preis 1.0 - p_no mit Menge q (und analog umgekehrt).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

import httpx

from app.config import KALSHI_MARKETS_URL, KALSHI_ORDERBOOK_URL
from app.fetchers.polymarket import book_stats, parse_iso_ts

LOGGER = logging.getLogger("stratafeed402.kalshi")

MAX_MARKETS_PER_EVENT = 8
MAX_ORDERBOOK_CALLS_PER_CYCLE = 200


def normalize_price(p: Any) -> Optional[float]:
    """Cent 1..99 -> Dollar; bereits normalisierte Dollar-Werte (0..1) bleiben."""
    try:
        value = float(p)
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    if value > 1.0:  # Cent-Notation
        value = value / 100.0
    if value <= 0.0 or value >= 1.0:
        return None
    return value


def invert_orderbook(yes_levels: list[dict], no_levels: list[dict]) -> dict:
    """Baut aus yes-Bids + no-Bids das echte YES-Orderbuch (Asks = 1.0 - NO-Bid)."""
    bids = sorted(
        [{"price": p, "size": q} for p, q in yes_levels if p is not None],
        key=lambda lv: -lv["price"],
    )
    asks = sorted(
        [{"price": round(1.0 - p, 6), "size": q} for p, q in no_levels if p is not None],
        key=lambda lv: lv["price"],
    )
    return {"bids": bids, "asks": asks}


def _volume(market: dict) -> float:
    """Neues API: volume_24h_fp; Legacy: volume_24h."""
    for key in ("volume_24h_fp", "volume_24h"):
        try:
            value = market.get(key)
            if value is not None:
                return float(value)
        except (TypeError, ValueError):
            pass
    return 0.0


def _parse_levels(raw: Any) -> list[tuple[Optional[float], float]]:
    """Unterstuetzt beide Kalshi-Formate:
    - Neu (orderbook_fp): [[price_str, count_str], ...] mit Dollar-Preisen
    - Legacy (orderbook): [{"price": 55, "count": 100}, ...] mit Cent-Preisen
    """
    out: list[tuple[Optional[float], float]] = []
    if not isinstance(raw, list):
        return out
    for lv in raw:
        if isinstance(lv, dict):
            price = normalize_price(lv.get("price"))
            try:
                count = float(lv.get("count") or 0)
            except (TypeError, ValueError):
                count = 0.0
        elif isinstance(lv, (list, tuple)) and len(lv) >= 2:
            price = normalize_price(lv[0])
            try:
                count = float(lv[1])
            except (TypeError, ValueError):
                count = 0.0
        else:
            continue
        if count > 0:
            out.append((price, count))
    return out


async def fetch_markets(client: httpx.AsyncClient, limit: int) -> list[dict]:
    resp = await client.get(KALSHI_MARKETS_URL, params={"status": "open", "limit": str(limit), "min_close_ts": str(int(time.time()))})
    resp.raise_for_status()
    data = resp.json() or {}
    markets = data.get("markets")
    if not isinstance(markets, list):
        raise ValueError(f"kalshi: unerwartetes Format {type(data).__name__}")
    return markets


async def fetch_orderbook(client: httpx.AsyncClient, ticker: str, semaphore: asyncio.Semaphore) -> dict:
    async with semaphore:
        resp = await client.get(KALSHI_ORDERBOOK_URL.format(ticker=ticker))
    resp.raise_for_status()
    payload = resp.json() or {}
    # Neues Format: orderbook_fp.yes_dollars / no_dollars (Dollar-Preise)
    if isinstance(payload.get("orderbook_fp"), dict):
        fp = payload["orderbook_fp"]
        yes_levels = _parse_levels(fp.get("yes_dollars"))
        no_levels = _parse_levels(fp.get("no_dollars"))
    else:  # Legacy-Format: orderbook.yes / no (Cent-Preise)
        orderbook = payload.get("orderbook") or {}
        yes_levels = _parse_levels(orderbook.get("yes"))
        no_levels = _parse_levels(orderbook.get("no"))
    return invert_orderbook(yes_levels, no_levels)


async def build_snapshot(client: httpx.AsyncClient, max_events: int, semaphore: asyncio.Semaphore) -> list[dict]:
    """Top-Kalshi-Events nach 24h-Volumen mit invertierten YES-Orderbuechern."""
    raw_markets = await fetch_markets(client, 1000)
    by_event: dict[str, list[dict]] = {}
    for rm in raw_markets:
        if not isinstance(rm, dict):
            continue
        event_ticker = rm.get("event_ticker")
        if event_ticker:
            by_event.setdefault(str(event_ticker), []).append(rm)

    def _event_volume(markets: list[dict]) -> float:
        return sum(_volume(m) for m in markets)

    top_events = sorted(by_event.items(), key=lambda kv: _event_volume(kv[1]), reverse=True)[:max_events]

    events: list[dict] = []
    fetch_plan: list[tuple[str, str, int]] = []  # (ticker, event_key, market index)
    for event_ticker, markets in top_events:
        markets = sorted(markets, key=_volume, reverse=True)[:MAX_MARKETS_PER_EVENT]
        event_markets = []
        first_ticker = None
        for idx, rm in enumerate(markets):
            ticker = rm.get("ticker")
            if not ticker:
                continue
            if first_ticker is None:
                first_ticker = ticker
            event_markets.append({
                "market_key": f"ks:{event_ticker}:{idx}",
                "market_id": ticker,
                "question": rm.get("title") or ticker,
                "outcome_label": rm.get("yes_sub_title") or "Yes",
                "outcomes": ["Yes", "No"],
                "end_date_iso": rm.get("close_time"),
                "end_date_ts": parse_iso_ts(rm.get("close_time")),
                "rules_text": rm.get("rules_primary") or "",
            })
            fetch_plan.append((ticker, event_ticker, len(event_markets) - 1))
        if not event_markets or first_ticker is None:
            continue
        # Exklusivitaets-Heuristik: >2 Markets mit identischem close_time im selben
        # Event = exklusive Outcome-Buckets (MVE-Mixed-Events haben unterschiedliche Stichtage).
        close_times = {m.get("close_time") for m in markets if m.get("close_time")}
        neg_risk = len(markets) > 2 and len(close_times) == 1
        events.append({
            "event_key": event_ticker,
            "venue": "kalshi",
            "title": (markets[0].get("title") or event_ticker) if markets else event_ticker,
            "slug": event_ticker,
            "url": f"https://kalshi.com/markets/{first_ticker}/trade",
            "neg_risk": neg_risk,
            "volume_24h_usd": _event_volume(markets),
            "markets": event_markets,
        })

    fetch_plan = fetch_plan[:MAX_ORDERBOOK_CALLS_PER_CYCLE]
    orderbooks: dict[str, dict] = {}
    if fetch_plan:
        results = await asyncio.gather(
            *(fetch_orderbook(client, ticker, semaphore) for ticker, _, _ in fetch_plan),
            return_exceptions=True,
        )
        for (ticker, _, _), result in zip(fetch_plan, results):
            orderbooks[ticker] = result if not isinstance(result, Exception) else None
        error_count = sum(1 for r in results if isinstance(r, Exception))
        if error_count:
            LOGGER.warning("Kalshi: %d Orderbook-Calls fehlgeschlagen", error_count)

    for ticker, event_key, mk_idx in fetch_plan:
        match = next(ev for ev in events if ev["event_key"] == event_key)
        market = match["markets"][mk_idx]
        book = orderbooks.get(ticker)
        if not book:
            market.update({"bids": [], "asks": [], "best_bid": None, "best_ask": None, "mid": None,
                           "spread": None, "yes_price": None, "bid_depth_usd": 0.0, "ask_depth_usd": 0.0,
                           "upstream_ts": None})
        else:
            stats = book_stats(book["bids"], book["asks"])
            market.update({"bids": book["bids"], "asks": book["asks"], "upstream_ts": None, **stats})
    for ev in events:
        ev["markets"] = [m for m in ev["markets"] if m.get("mid") is not None]
    events = [ev for ev in events if ev["markets"]]
    LOGGER.info("Kalshi: %d Events mit invertierten Orderbuechern geladen", len(events))
    return events
