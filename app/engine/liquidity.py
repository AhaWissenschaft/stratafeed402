"""Signal 3: Mehrstufige VWAP-Impact-Kurve & 5-Minuten-Depth-Drain.

Berechnet direkt aus den Live-Orderbuechern exakte VWAP-Ausfuehrungspreise,
Marginal-Slippage und maximal fuellbare Groesse fuer $500 / $2.500 / $10.000 /
$50.000 sowie den 5-Minuten-Liquidity-Pull (bid/ask_depth_drain_pct).
In den ersten WARMUP_SEC nach Kaltstart: drain_status = 'warming_up'.
"""
from __future__ import annotations

import time
from typing import Optional

VWAP_SIZES = (500, 2500, 10000, 50000)
DRAIN_WINDOW_SEC = 300.0
DRAIN_FINDING_PCT = 30.0
DRAIN_HARD_PCT = 50.0
SLIPPAGE_FINDING_PCT = 3.0  # Marginal-Slippage bei $2.500


def walk_levels(levels: list[dict], target_usd: float) -> dict:
    """Laeuft das Orderbuch (best-first) ab, bis target_usd gefuellt oder Buch leer."""
    cost = 0.0
    shares = 0.0
    marginal: Optional[float] = None
    for lv in levels:
        price, size = lv["price"], lv["size"]
        level_usd = price * size
        if cost + level_usd >= target_usd:
            need = target_usd - cost
            shares += need / price
            cost = target_usd
            marginal = price
            break
        cost += level_usd
        shares += size
        marginal = price
    complete = cost >= target_usd - 1e-9
    vwap = (cost / shares) if shares > 1e-12 else None
    return {
        "size_usd": target_usd,
        "filled_usd": round(cost, 2),
        "shares": round(shares, 4),
        "vwap_price": round(vwap, 6) if vwap is not None else None,
        "marginal_price": marginal,
        "complete": complete,
    }


def vwap_curve(bids: list[dict], asks: list[dict], sizes: tuple = VWAP_SIZES) -> dict:
    def _side(levels: list[dict], top_price: Optional[float], *, buy: bool) -> dict:
        out = {}
        for size in sizes:
            point = walk_levels(levels, float(size))
            if point["vwap_price"] is not None and top_price is not None and top_price > 0:
                slippage = (point["vwap_price"] - top_price) / top_price * 100.0 if buy else (top_price - point["vwap_price"]) / top_price * 100.0
                point["slippage_vs_top_pct"] = round(slippage, 4)
            else:
                point["slippage_vs_top_pct"] = None
            out[str(size)] = point
        return out

    best_ask = asks[0]["price"] if asks else None
    best_bid = bids[0]["price"] if bids else None
    return {
        "buy": _side(asks, best_ask, buy=True),
        "sell": _side(bids, best_bid, buy=False),
    }


def compute_depth_drain(
    current_bid_usd: float,
    current_ask_usd: float,
    baseline: Optional[tuple],
    warmup: bool,
    now: Optional[float] = None,
) -> tuple[Optional[float], Optional[float], str, Optional[float]]:
    """Liefert (bid_drain_pct, ask_drain_pct, status, drain_window_sec)."""
    if warmup:
        return None, None, "warming_up", None
    if baseline is None:
        return None, None, "no_baseline", None
    ts, bid0, ask0 = baseline
    now = now if now is not None else time.time()
    window = max(1.0, now - float(ts))

    def _drain(before: float, after: float) -> float:
        if before <= 0:
            return 100.0 if after <= 0 else 0.0
        return round(max(0.0, (before - after) / before * 100.0), 4)

    bid_drain = _drain(bid0, current_bid_usd)
    ask_drain = _drain(ask0, current_ask_usd)
    status = "draining" if max(bid_drain, ask_drain) >= DRAIN_FINDING_PCT else "ok"
    return bid_drain, ask_drain, status, round(window, 1)


def compute_liquidity_profile(
    market_key: str,
    bids: list[dict],
    asks: list[dict],
    baseline: Optional[tuple] = None,
    warmup: bool = False,
    sizes: tuple = VWAP_SIZES,
) -> dict:
    bid_depth = sum(lv["price"] * lv["size"] for lv in bids)
    ask_depth = sum(lv["price"] * lv["size"] for lv in asks)
    bid_drain, ask_drain, drain_status, window = compute_depth_drain(bid_depth, ask_depth, baseline, warmup)
    return {
        "market_key": market_key,
        "bid_depth_usd": round(bid_depth, 2),
        "ask_depth_usd": round(ask_depth, 2),
        "max_fillable_buy_usd": round(ask_depth, 2),
        "max_fillable_sell_usd": round(bid_depth, 2),
        "vwap": vwap_curve(bids, asks, sizes),
        "bid_depth_drain_pct": bid_drain,
        "ask_depth_drain_pct": ask_drain,
        "drain_status": drain_status,
        "drain_window_sec": window,
    }


def detect_liquidity_findings(event: dict, market: dict) -> list[dict]:
    profile = market.get("liquidity")
    if not profile:
        return []
    findings: list[dict] = []
    base = {
        "venue": event["venue"],
        "event_id": event.get("event_id", event["event_key"]),
        "event_key": event["event_key"],
        "title": event.get("title", ""),
        "event_url": event.get("url", ""),
        "detected_at": time.time(),
    }

    if profile.get("drain_status") == "draining":
        bid_drain = profile.get("bid_depth_drain_pct") or 0.0
        ask_drain = profile.get("ask_depth_drain_pct") or 0.0
        if max(bid_drain, ask_drain) >= DRAIN_FINDING_PCT:
            severity = round(max(bid_drain, ask_drain), 4)
            findings.append({
                **base,
                "uid": f"{event['venue']}:{event['event_key']}:liquidity:depth_drain:{market['market_key']}",
                "type": "liquidity_profile",
                "market_ids": [market["market_id"]],
                "severity": severity,
                "delta_pct": severity,
                "hard": max(bid_drain, ask_drain) >= DRAIN_HARD_PCT,
                "details": {
                    "kind": "depth_drain",
                    "market_key": market["market_key"],
                    "market_id": market["market_id"],
                    "question": market.get("question", ""),
                    "bid_depth_drain_pct": bid_drain,
                    "ask_depth_drain_pct": ask_drain,
                    "drain_window_sec": profile.get("drain_window_sec"),
                    "bid_depth_usd": profile.get("bid_depth_usd"),
                    "ask_depth_usd": profile.get("ask_depth_usd"),
                    "note": "5-Minuten-Liquidity-Pull: deutlicher Depth-Rueckzug im Live-Orderbuch.",
                },
            })

    point = profile["vwap"]["buy"].get("2500") or {}
    slippage = point.get("slippage_vs_top_pct")
    if not point.get("complete", False):
        findings.append({
            **base,
            "uid": f"{event['venue']}:{event['event_key']}:liquidity:thin_book:{market['market_key']}",
            "type": "liquidity_profile",
            "market_ids": [market["market_id"]],
            "severity": 50.0,
            "delta_pct": None,
            "hard": False,
            "details": {
                "kind": "thin_book",
                "market_key": market["market_key"],
                "market_id": market["market_id"],
                "question": market.get("question", ""),
                "max_fillable_buy_usd": profile.get("max_fillable_buy_usd"),
                "note": "Ask-Seite zu duenn fuer eine $2.500-Order: keine vollstaendige Ausfuehrung moeglich.",
            },
        })
    elif slippage is not None and slippage >= SLIPPAGE_FINDING_PCT:
        findings.append({
            **base,
            "uid": f"{event['venue']}:{event['event_key']}:liquidity:slippage:{market['market_key']}",
            "type": "liquidity_profile",
            "market_ids": [market["market_id"]],
            "severity": min(100.0, round(slippage, 4)),
            "delta_pct": round(slippage, 4),
            "hard": False,
            "details": {
                "kind": "slippage",
                "market_key": market["market_key"],
                "market_id": market["market_id"],
                "question": market.get("question", ""),
                "vwap_2500": point,
                "note": "Marginal-Slippage bei $2.500 Kauforder ueber Schwellenwert.",
            },
        })
    return findings
