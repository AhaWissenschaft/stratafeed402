"""Synthetischer Demo-Snapshot fuer Self-Test und pytest.

Erzeugt deterministisch 3 Events mit 4 kontrollierten Anomalien:
1. Kalshi-Depth-Drain ~57% (hart, Rang #1)
2. Polymarket Rule-Risk 63/100 (Rang #2)
3. NegRisk Ask-Summe 0.94 vs 1.00 (hart, Rang #3 -> oeffentlicher Proof-of-Sample)
4. Monotonie-Bruch 5.5 Pkt (hart, Rang #4)
Event C enthaelt zusaetzlich einen XSS-Titel fuer den Escaping-Nachweis.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _levels(raw: list) -> list[dict]:
    """Akzeptiert (price, size)-Tupel oder fertige Level-Dicts."""
    if raw and isinstance(raw[0], dict):
        return list(raw)
    return [{"price": float(p), "size": float(q)} for p, q in raw]


def _market(market_key: str, market_id: str, question: str, bids: list, asks: list,
            end_ts: float, rules: str, outcome_label: str = "Yes") -> dict:
    bids = _levels(bids)
    asks = _levels(asks)
    best_bid = bids[0]["price"]
    best_ask = asks[0]["price"]
    return {
        "market_key": market_key,
        "market_id": market_id,
        "question": question,
        "outcome_label": outcome_label,
        "outcomes": ["Yes", "No"],
        "end_date_iso": _iso(end_ts),
        "end_date_ts": end_ts,
        "rules_text": rules,
        "bids": bids,
        "asks": asks,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid": round((best_bid + best_ask) / 2.0, 6),
        "spread": round(best_ask - best_bid, 6),
        "yes_price": round((best_bid + best_ask) / 2.0, 6),
        "bid_depth_usd": round(sum(lv["price"] * lv["size"] for lv in bids), 2),
        "ask_depth_usd": round(sum(lv["price"] * lv["size"] for lv in asks), 2),
        "upstream_ts": None,
    }


def build_demo_snapshot(now: float | None = None) -> dict:
    now = now if now is not None else time.time()
    end_a = now + 75 * 86400
    end_b1 = now + 90 * 86400
    end_b2 = now + 180 * 86400
    end_c1 = now + 30 * 86400
    end_c2 = now + 31 * 86400

    # -- Event A: Polymarket NegRisk Multi-Outcome (Ask-Summe 0.94, Rule-Traps) --
    rules_a = (
        "This market resolves to the movie that wins Best Picture at the 2026 ceremony. "
        "If sources may differ, resolution occurs via the UMA optimistic oracle. "
        "Results are final once announced on the broadcast at 8 PM ET. "
        "In case of a dispute, resolution is at UMA's sole discretion."
    )
    contenders = [
        ("a1", "Contender Alpha", [(0.24, 12000)], [(0.28, 12000)]),
        ("a2", "Contender Beta", [(0.23, 11000)], [(0.27, 11000)]),
        ("a3", "Contender Gamma", [(0.19, 14000)], [(0.22, 12000)]),
        ("a4", "Contender Delta", [(0.15, 16000)], [(0.17, 15000)]),
    ]
    event_a = {
        "event_key": "900001",
        "event_id": "pm-best-picture-2026-demo",
        "venue": "polymarket",
        "title": "Best Picture Winner 2026 (Oscar Demo)",
        "slug": "best-picture-2026-demo",
        "url": "https://polymarket.com/event/best-picture-2026-demo",
        "neg_risk": True,
        "volume_24h_usd": 184500.0,
        "markets": [
            _market(
                f"pm:900001:{i}", f"pm-token-{tag}", question, bids, asks, end_a,
                rules_a if i == 0 else "",
                outcome_label=question,
            )
            for i, (tag, question, bids, asks) in enumerate(contenders)
        ],
    }

    # -- Event B: Polymarket gestaffelte Stichtage (Monotonie-Bruch 5.5 Pkt) --
    rules_b = "Resolves YES if the committee announces the decision by the stated deadline. Source: official press release. All times ET."
    event_b = {
        "event_key": "900002",
        "event_id": "pm-fed-rate-cut-demo",
        "venue": "polymarket",
        "title": "Federal Reserve Rate Cut Timing (Demo)",
        "slug": "fed-rate-cut-demo",
        "url": "https://polymarket.com/event/fed-rate-cut-demo",
        "neg_risk": False,
        "volume_24h_usd": 96200.0,
        "markets": [
            _market("pm:900002:0", "pm-token-b1", "Decision happens by March (Demo)",
                    [{"price": 0.69, "size": 20000}], [{"price": 0.71, "size": 20000}], end_b1, rules_b),
            _market("pm:900002:1", "pm-token-b2", "Decision happens by June (Demo)",
                    [{"price": 0.63, "size": 15000}], [{"price": 0.66, "size": 15000}], end_b2, ""),
        ],
    }

    # -- Event C: Kalshi mit Depth-Drain (57.1% Ask-Drain) + XSS-Titel --------
    rules_c = "Resolution source: official exchange announcement. All times in UTC."
    event_c = {
        "event_key": "KS-DEMO",
        "event_id": "ks-KS-DEMO",
        "venue": "kalshi",
        "title": 'Kalshi Demo Index <script>alert("XSS")</script> & "quotes"',
        "slug": "KS-DEMO",
        "url": "https://kalshi.com/markets/KSDEMO-26MAR/trade",
        "neg_risk": False,
        "volume_24h_usd": 45100.0,
        "markets": [
            _market("ks:KS-DEMO:0", "KSDEMO-26MAR", "Kalshi Demo Index above 400 on Mar 26",
                    [{"price": 0.48, "size": 5000}], [{"price": 0.50, "size": 6000}], end_c1, rules_c),
            _market("ks:KS-DEMO:1", "KSDEMO-27MAR", "Kalshi Demo Index above 400 on Mar 27",
                    [{"price": 0.45, "size": 8000}], [{"price": 0.54, "size": 9000}], end_c2, ""),
        ],
    }

    events = [event_a, event_b, event_c]

    # Liquidity-Profile: Event C Markt 0 erhaelt Baseline vor 310s mit hoeherem Ask-Depth
    # -> ask_depth_drain_pct = (7000 - 3000) / 7000 = 57.14 % (harte Anomalie).
    from app.engine.liquidity import compute_liquidity_profile
    baselines = {
        "ks:KS-DEMO:0": (int(now - 310), 2400.0, 7000.0),   # bid gleich, ask -57.14%
        "ks:KS-DEMO:1": (int(now - 310), 3600.0, 4860.0),   # stabil
    }
    for event in events:
        for market in event["markets"]:
            market["liquidity"] = compute_liquidity_profile(
                market["market_key"], market["bids"], market["asks"],
                baseline=baselines.get(market["market_key"]), warmup=False,
            )

    return {
        "generated_at": now,
        "warmup": False,
        "upstream": {
            "polymarket": {"ok": True, "fetched_at": now - 2, "reused": False},
            "kalshi": {"ok": True, "fetched_at": now - 3, "reused": False},
        },
        "events": events,
        "stats": {
            "events": len(events),
            "markets": sum(len(e["markets"]) for e in events),
            "venues_ok": 2,
        },
    }
