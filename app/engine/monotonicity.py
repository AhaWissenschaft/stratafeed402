"""Signal 1: Intra-Event-Zeitreihen-Monotonie.

Erkennt innerhalb derselben event_id (kein Cross-Venue-Textmatching!)
deterministische Preisbrueche zwischen gestaffelten Stichtagen:
P(t_frueh) > P(t_spaet) inklusive impliziter negativer Forward-Wahrscheinlichkeit.
"""
from __future__ import annotations

import time

EPS = 0.005  # 0.5ct Noise-Floor
HARD_DELTA_PCT = 3.0  # >= 3% -> harte Anomalie (Feed-Publikation)


def market_price(market: dict) -> float | None:
    """Repraesentativer YES-Preis: Mid, sonst Best Bid/Ask."""
    return market.get("yes_price") if market.get("yes_price") is not None else market.get("best_bid") or market.get("best_ask")


def detect_monotonicity(event: dict) -> list[dict]:
    markets = [m for m in event.get("markets", []) if m.get("end_date_ts") is not None]
    priced = []
    for m in markets:
        price = market_price(m)
        if price is not None:
            priced.append((float(m["end_date_ts"]), price, m))
    if len(priced) < 2:
        return []
    priced.sort(key=lambda x: x[0])
    findings: list[dict] = []
    for i in range(len(priced)):
        for j in range(i + 1, len(priced)):
            ts_early, p_early, m_early = priced[i]
            ts_late, p_late, m_late = priced[j]
            if ts_late <= ts_early:
                continue
            delta = p_early - p_late
            if delta <= EPS:
                continue
            delta_pct = round(delta * 100.0, 4)
            findings.append({
                "uid": f"{event['venue']}:{event['event_key']}:monotonicity:{m_early['market_key']}:{m_late['market_key']}",
                "type": "monotonicity",
                "venue": event["venue"],
                "event_id": event.get("event_id", event["event_key"]),
                "event_key": event["event_key"],
                "title": event.get("title", ""),
                "event_url": event.get("url", ""),
                "market_ids": [m_early["market_id"], m_late["market_id"]],
                "severity": min(100.0, delta_pct),
                "delta_pct": delta_pct,
                "hard": delta_pct >= HARD_DELTA_PCT,
                "detected_at": time.time(),
                "details": {
                    "early": {
                        "market_key": m_early["market_key"],
                        "market_id": m_early["market_id"],
                        "question": m_early.get("question", ""),
                        "end_date_iso": m_early.get("end_date_iso"),
                        "price": p_early,
                    },
                    "late": {
                        "market_key": m_late["market_key"],
                        "market_id": m_late["market_id"],
                        "question": m_late.get("question", ""),
                        "end_date_iso": m_late.get("end_date_iso"),
                        "price": p_late,
                    },
                    "delta_pct": delta_pct,
                    "implied_forward_probability": round(p_late - p_early, 6),
                    "implied_forward_probability_negative": True,
                    "note": "P(early deadline) > P(late deadline): implizite negative Forward-Wahrscheinlichkeit - deterministischer Strukturbruch.",
                },
            })
    return findings
