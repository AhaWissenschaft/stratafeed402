"""Signal 2: NegRisk-Multi-Outcome-Strukturabweichung.

Berechnet fuer exklusive Outcome-Buckets innerhalb desselben Events die reale
Ask- und Bid-Summe gegen 1.00 inklusive Spread-Puffer:
- ask_sum < 1.00 - Puffer  -> alle Outcomes kaufen kostet < $1 (Arbitrage)
- bid_sum > 1.00 + Puffer  -> alle Outcomes verkaufen bringt > $1 (Arbitrage)
"""
from __future__ import annotations

import time

SPREAD_BUFFER = 0.005  # 0.5ct Puffer pro Seite
HARD_DEVIATION_PCT = 3.0
SEVERITY_CAP = 100.0  # Ranking auf 100er-Skala gedeckelt (Details bleiben exakt)


def detect_negrisk(event: dict) -> list[dict]:
    markets = event.get("markets", [])
    if len(markets) < 2:
        return []
    # Nur exklusive Outcome-Buckets: Polymarket negRisk-Flag bzw. Kalshi-Events,
    # deren Markets alle denselben Stichtag teilen (vom Fetcher gesetzt).
    if not event.get("neg_risk"):
        return []
    outcomes = []
    for m in markets:
        best_ask = m.get("best_ask")
        best_bid = m.get("best_bid")
        if best_ask is None or best_bid is None:
            continue
        outcomes.append({
            "market_key": m["market_key"],
            "market_id": m["market_id"],
            "label": m.get("outcome_label") or m.get("question", ""),
            "best_ask": best_ask,
            "best_bid": best_bid,
        })
    if len(outcomes) < 2:
        return []
    ask_sum = round(sum(o["best_ask"] for o in outcomes), 6)
    bid_sum = round(sum(o["best_bid"] for o in outcomes), 6)
    findings: list[dict] = []
    base = {
        "venue": event["venue"],
        "event_id": event.get("event_id", event["event_key"]),
        "event_key": event["event_key"],
        "title": event.get("title", ""),
        "event_url": event.get("url", ""),
        "market_ids": [o["market_id"] for o in outcomes],
        "detected_at": time.time(),
        "details": {
            "ask_sum": ask_sum,
            "bid_sum": bid_sum,
            "reference": 1.0,
            "spread_buffer": SPREAD_BUFFER,
            "outcome_count": len(outcomes),
            "outcomes": outcomes,
        },
    }
    if ask_sum < 1.0 - SPREAD_BUFFER:
        dev_pct = min(100.0, round((1.0 - ask_sum) * 100.0, 4))
        findings.append({
            **base,
            "uid": f"{event['venue']}:{event['event_key']}:negrisk_sum:ask_below_one",
            "type": "negrisk_sum",
            "severity": dev_pct,
            "delta_pct": dev_pct,
            "hard": dev_pct >= HARD_DEVIATION_PCT,
            "details": {
                **base["details"],
                "violation": "ask_sum_below_one",
                "note": f"Summe der besten Asks ({ask_sum:.4f}) liegt unter 1.00: kompletter Outcome-Korb fuer unter $1 kaufbar.",
            },
        })
    if bid_sum > 1.0 + SPREAD_BUFFER:
        dev_pct = min(100.0, round((bid_sum - 1.0) * 100.0, 4))
        findings.append({
            **base,
            "uid": f"{event['venue']}:{event['event_key']}:negrisk_sum:bid_above_one",
            "type": "negrisk_sum",
            "severity": dev_pct,
            "delta_pct": dev_pct,
            "hard": dev_pct >= HARD_DEVIATION_PCT,
            "details": {
                **base["details"],
                "violation": "bid_sum_above_one",
                "note": f"Summe der besten Bids ({bid_sum:.4f}) liegt ueber 1.00: kompletter Outcome-Korb fuer ueber $1 verkaufbar.",
            },
        })
    return findings
