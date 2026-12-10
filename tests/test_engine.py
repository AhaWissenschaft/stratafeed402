"""Unit-Tests: Monotonie, NegRisk, VWAP, Kalshi-Inversion, Polymarket-Strings,
Depth-Drain, Rule-AST."""
from __future__ import annotations

import time

from app.engine.liquidity import (
    compute_depth_drain, compute_liquidity_profile, vwap_curve, walk_levels,
)
from app.engine.monotonicity import detect_monotonicity
from app.engine.negrisk import detect_negrisk
from app.engine.rule_ast import scan_rules
from app.fetchers.kalshi import invert_orderbook, normalize_price
from app.fetchers.polymarket import parse_string_or_list


def _market(key, mid, end_ts, price, question="q", best_bid=None, best_ask=None, rules=""):
    bb = best_bid if best_bid is not None else price - 0.01
    ba = best_ask if best_ask is not None else price + 0.01
    return {
        "market_key": key, "market_id": mid, "question": question,
        "end_date_iso": "x", "end_date_ts": end_ts, "rules_text": rules,
        "best_bid": bb, "best_ask": ba, "mid": price, "yes_price": price,
    }


def _event(markets, neg_risk=False, venue="pm", key="1"):
    return {"venue": venue, "event_key": key, "event_id": f"{venue}-{key}", "title": "T",
            "url": "https://example.com", "neg_risk": neg_risk, "markets": markets}


# -- 1. Monotonie -----------------------------------------------------------
def test_monotonicity_violation():
    event = _event([
        _market("pm:1:0", "a", 1000, 0.62, "early"),
        _market("pm:1:1", "b", 2000, 0.55, "late"),
    ])
    findings = detect_monotonicity(event)
    assert len(findings) == 1
    f = findings[0]
    assert f["type"] == "monotonicity"
    assert abs(f["delta_pct"] - 7.0) < 1e-6
    assert f["hard"] is True  # >= 3%
    assert f["details"]["implied_forward_probability"] < 0  # negative Forward-Wahrscheinlichkeit
    assert f["details"]["early"]["market_id"] == "a"
    assert f["details"]["late"]["market_id"] == "b"


def test_monotonicity_no_violation_when_ordered():
    event = _event([
        _market("pm:1:0", "a", 1000, 0.55),
        _market("pm:1:1", "b", 2000, 0.62),
    ])
    assert detect_monotonicity(event) == []


def test_monotonicity_needs_two_dated_markets():
    assert detect_monotonicity(_event([_market("pm:1:0", "a", None, 0.9)])) == []


# -- 2. NegRisk ---------------------------------------------------------------
def test_negrisk_ask_sum_below_one():
    markets = [
        {"market_key": f"pm:1:{i}", "market_id": f"m{i}", "outcome_label": f"o{i}",
         "question": f"q{i}", "best_bid": b, "best_ask": a}
        for i, (b, a) in enumerate([(0.24, 0.28), (0.23, 0.27), (0.19, 0.22), (0.15, 0.17)])
    ]
    findings = detect_negrisk(_event(markets, neg_risk=True))
    assert len(findings) == 1
    f = findings[0]
    assert f["details"]["violation"] == "ask_sum_below_one"
    assert abs(f["details"]["ask_sum"] - 0.94) < 1e-6
    assert abs(f["delta_pct"] - 6.0) < 1e-6
    assert f["hard"] is True


def test_negrisk_bid_sum_above_one():
    markets = [
        {"market_key": f"pm:1:{i}", "market_id": f"m{i}", "outcome_label": f"o{i}",
         "question": f"q{i}", "best_bid": b, "best_ask": a}
        for i, (b, a) in enumerate([(0.30, 0.34), (0.30, 0.34), (0.30, 0.34), (0.15, 0.19)])
    ]
    findings = detect_negrisk(_event(markets, neg_risk=True))
    assert len(findings) == 1
    assert findings[0]["details"]["violation"] == "bid_sum_above_one"


def test_negrisk_clean_sums_no_finding():
    markets = [
        {"market_key": f"pm:1:{i}", "market_id": f"m{i}", "outcome_label": f"o{i}",
         "question": f"q{i}", "best_bid": b, "best_ask": a}
        for i, (b, a) in enumerate([(0.24, 0.30), (0.23, 0.28), (0.19, 0.24), (0.15, 0.19)])
    ]
    assert detect_negrisk(_event(markets, neg_risk=True)) == []


# -- 3. VWAP --------------------------------------------------------------------
def test_walk_levels_exact_math():
    asks = [{"price": 0.50, "size": 1000}, {"price": 0.60, "size": 1000}]
    result = walk_levels(asks, 1000.0)
    assert result["complete"] is True
    assert result["filled_usd"] == 1000.0
    assert abs(result["shares"] - 1833.3333) < 1e-3
    assert abs(result["vwap_price"] - 0.545455) < 1e-6
    assert result["marginal_price"] == 0.60


def test_walk_levels_exhausted_book():
    asks = [{"price": 0.50, "size": 1000}, {"price": 0.60, "size": 1000}]
    result = walk_levels(asks, 5000.0)
    assert result["complete"] is False
    assert result["filled_usd"] == 1100.0  # max fuellbar
    assert abs(result["vwap_price"] - 0.55) < 1e-6


def test_vwap_curve_slippage_signs():
    asks = [{"price": 0.50, "size": 1000}, {"price": 0.60, "size": 1000}]
    bids = [{"price": 0.48, "size": 1000}, {"price": 0.40, "size": 1000}]
    curve = vwap_curve(bids, asks)
    assert set(curve["buy"].keys()) == {"500", "2500", "10000", "50000"}
    curve = vwap_curve(bids, asks, sizes=(1000,))
    buy = curve["buy"]["1000"]
    assert abs(buy["slippage_vs_top_pct"] - 9.0909) < 1e-3  # (0.545455-0.5)/0.5
    sell = curve["sell"]["1000"]
    # Sell: VWAP 0.44 vs Top-Bid 0.48 -> +8.33% (schlechter fuer Verkaeufer, positives Vorzeichen)
    assert abs(sell["slippage_vs_top_pct"] - 8.3333) < 1e-3


def test_liquidity_profile_depth_values():
    bids = [{"price": 0.48, "size": 5000}]
    asks = [{"price": 0.50, "size": 6000}]
    profile = compute_liquidity_profile("m", bids, asks, baseline=None, warmup=False)
    assert profile["bid_depth_usd"] == 2400.0
    assert profile["ask_depth_usd"] == 3000.0
    assert profile["max_fillable_buy_usd"] == 3000.0
    assert profile["drain_status"] == "no_baseline"


# -- 4. Kalshi-Inversion ------------------------------------------------------------
def test_kalshi_orderbook_inversion():
    # yes-Bid 0.55x100, no-Bid 0.60x50 -> yes-Ask (1.0-0.60)=0.40x50
    book = invert_orderbook([(0.55, 100.0)], [(0.60, 50.0)])
    assert book["bids"] == [{"price": 0.55, "size": 100.0}]
    assert book["asks"] == [{"price": 0.4, "size": 50.0}]


def test_kalshi_inversion_multiple_levels_sorted():
    book = invert_orderbook(
        [(0.40, 10.0), (0.55, 100.0)],
        [(0.60, 50.0), (0.52, 70.0)],
    )
    assert [lv["price"] for lv in book["bids"]] == [0.55, 0.40]
    assert [lv["price"] for lv in book["asks"]] == [0.40, 0.48]  # 1-0.60, 1-0.52


def test_kalshi_normalize_price_cents_and_dollars():
    assert normalize_price(55) == 0.55     # Cent
    assert normalize_price("55") == 0.55
    assert normalize_price(0.55) == 0.55   # Dollar
    assert normalize_price(0) is None
    assert normalize_price(100) is None    # 1.00 Dollar -> ungueltig
    assert normalize_price(-5) is None
    assert normalize_price("abc") is None


# -- 5. Polymarket-JSON-String-Normalisierung ------------------------------------------
def test_parse_string_or_list():
    assert parse_string_or_list('["Yes","No"]') == ["Yes", "No"]
    assert parse_string_or_list(["A", "B"]) == ["A", "B"]
    assert parse_string_or_list('["\\"123\\"", "\\"456\\""]') == ['"123"', '"456"']  # doppelt gekapselt
    assert parse_string_or_list("broken") == []
    assert parse_string_or_list(None) == []
    assert parse_string_or_list('{"a": 1}') == []
    assert parse_string_or_list(42) == []


# -- 6. Depth-Drain + Warmup-Guard ---------------------------------------------------
def test_depth_drain_computed():
    now = time.time()
    bid, ask, status, window = compute_depth_drain(400.0, 950.0, (int(now - 300), 1000.0, 1000.0), False, now=now)
    assert abs(bid - 60.0) < 1e-6
    assert abs(ask - 5.0) < 1e-6
    assert status == "draining"
    assert window >= 299


def test_depth_drain_warming_up():
    result = compute_depth_drain(400.0, 400.0, (int(time.time() - 300), 1000.0, 1000.0), True)
    assert result == (None, None, "warming_up", None)


def test_depth_drain_no_baseline():
    result = compute_depth_drain(400.0, 400.0, None, False)
    assert result == (None, None, "no_baseline", None)


# -- 7. Rule-AST ----------------------------------------------------------------------
def test_rule_ast_traps_detected():
    scan = scan_rules(
        "Resolves via the UMA optimistic oracle. If a dispute occurs, resolution is at UMA's sole discretion. "
        "Announced during the broadcast at 8 PM ET.",
        days_to_expiry=30,
        spread=0.02,
        min_side_depth_usd=100000,
    )
    codes = {t["code"] for t in scan["traps"]}
    assert "uma_dispute" in codes
    assert "timezone_trap" in codes
    assert "ambiguous_source" in codes
    assert scan["risk_score"] == 63.0
    assert scan["ast"]["root"] == "rule_risk"
    assert scan["ast"]["trap_count"] == 3


def test_rule_ast_critical_expiry_context_trap():
    scan = scan_rules("Clean rules.", days_to_expiry=1.0, spread=0.06, min_side_depth_usd=1200.0)
    assert any(t["code"] == "critical_expiry_thin" for t in scan["traps"])


def test_rule_ast_clean_text():
    scan = scan_rules("Resolves YES if the official statement confirms the outcome.", days_to_expiry=90, spread=0.01, min_side_depth_usd=50000)
    assert scan["risk_score"] == 0.0
    assert scan["traps"] == []
