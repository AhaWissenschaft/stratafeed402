"""Deterministic Cross-Venue & Structural Arbitrage Matrix Engine.

Pure, zero-LLM, zero-hallucination analysis over the live Polymarket + Kalshi
snapshot cache:
- Cross-venue spread & price-divergence detection (Polymarket vs Kalshi)
- Structural NegRisk sum & intra-event monotonicity spread extraction
- Multi-tier VWAP slippage ($500 / $2,500 / $10,000 / $50,000) & max fillable USD
- Settlement rule-risk AST aggregation & execution-readiness classification
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any, Optional

from app.engine import liquidity as liquidity_engine
from app.engine import rule_ast

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_STOPWORDS = frozenset({
    "a", "an", "and", "are", "at", "be", "before", "after", "by", "did", "do",
    "does", "event", "for", "from", "has", "have", "in", "into", "is", "it",
    "market", "next", "no", "of", "on", "or", "out", "over", "set", "that",
    "the", "this", "to", "under", "was", "what", "when", "where", "which",
    "who", "will", "with", "would", "yes", "above", "below", "between",
})
_GENERIC_LABELS = frozenset({"yes", "no", "true", "false", ""})
_DEFAULT_NOTIONAL_USD = 1000.0


def _iso_utc(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_tokens(text: str) -> tuple[set[str], set[str]]:
    raw = _TOKEN_RE.findall((text or "").lower())
    words = {tok for tok in raw if len(tok) >= 2 and tok not in _STOPWORDS}
    nums = set(_NUMBER_RE.findall((text or "").lower()))
    return words, nums


def _market_text_for_match(event: dict, market: dict) -> str:
    title = str(event.get("title") or "").strip()
    question = str(market.get("question") or "").strip()
    label = str(market.get("outcome_label") or "").strip()
    parts = [title]
    if question and question.lower() != title.lower():
        parts.append(question)
    if label and label.lower() not in _GENERIC_LABELS and label.lower() not in question.lower():
        parts.append(label)
    return " ".join(parts)


def _match_confidence(
    ev_pm: dict,
    m_pm: dict,
    ev_ks: dict,
    m_ks: dict,
) -> tuple[float, list[str]]:
    """Deterministic lexical + numeric/outcome overlap confidence in [0.0, 1.0]."""
    txt_pm = _market_text_for_match(ev_pm, m_pm)
    txt_ks = _market_text_for_match(ev_ks, m_ks)
    toks_pm, nums_pm = _normalize_tokens(txt_pm)
    toks_ks, nums_ks = _normalize_tokens(txt_ks)
    if not toks_pm or not toks_ks:
        return 0.0, []
    # Reject conflicting explicit numeric thresholds/years when both specify numbers
    if nums_pm and nums_ks and not (nums_pm & nums_ks):
        return 0.0, []

    lbl_pm = str(m_pm.get("outcome_label") or "").strip().lower()
    lbl_ks = str(m_ks.get("outcome_label") or "").strip().lower()
    if lbl_pm not in _GENERIC_LABELS and lbl_ks not in _GENERIC_LABELS:
        lbl_toks_pm, _ = _normalize_tokens(lbl_pm)
        lbl_toks_ks, _ = _normalize_tokens(lbl_ks)
        if lbl_toks_pm and lbl_toks_ks and not (lbl_toks_pm & lbl_toks_ks):
            return 0.0, []

    inter = toks_pm & toks_ks
    min_len = min(len(toks_pm), len(toks_ks))
    required_overlap = 2 if min_len <= 3 else 3
    if len(inter) < required_overlap:
        return 0.0, []

    union = toks_pm | toks_ks
    jaccard = len(inter) / len(union)
    containment = len(inter) / min_len
    if jaccard < 0.35 or containment < 0.6:
        return 0.0, []

    score = round(min(1.0, 0.55 * jaccard + 0.45 * containment), 4)
    return score, sorted(inter)


def _ensure_liquidity(market: dict) -> dict:
    liq = market.get("liquidity")
    if isinstance(liq, dict) and isinstance(liq.get("vwap"), dict):
        return liq
    return liquidity_engine.compute_liquidity_profile(
        market.get("market_key", ""),
        market.get("bids", []),
        market.get("asks", []),
        baseline=None,
        warmup=False,
    )


def _ensure_rule_risk(market: dict, now: float) -> dict:
    existing = market.get("rule_ast")
    if isinstance(existing, dict) and "risk_score" in existing:
        return existing
    days_to_expiry = None
    if market.get("end_date_ts"):
        days_to_expiry = max(0.0, (float(market["end_date_ts"]) - now) / 86400.0)
    min_side = None
    if market.get("bid_depth_usd") is not None and market.get("ask_depth_usd") is not None:
        min_side = min(float(market["bid_depth_usd"]), float(market["ask_depth_usd"]))
    return rule_ast.scan_rules(
        market.get("rules_text") or "",
        days_to_expiry=days_to_expiry,
        spread=market.get("spread"),
        min_side_depth_usd=min_side,
    )


def _market_leg_profile(event: dict, market: dict, now: float) -> dict:
    liq = _ensure_liquidity(market)
    rule_scan = _ensure_rule_risk(market, now)
    best_bid = market.get("best_bid")
    best_ask = market.get("best_ask")
    mid = market.get("mid")
    if mid is None and best_bid is not None and best_ask is not None:
        mid = round((float(best_bid) + float(best_ask)) / 2.0, 6)
    spread = market.get("spread")
    if spread is None and best_bid is not None and best_ask is not None:
        spread = round(float(best_ask) - float(best_bid), 6)
    return {
        "venue": event.get("venue"),
        "event_id": event.get("event_id"),
        "event_key": event.get("event_key"),
        "slug": event.get("slug"),
        "title": event.get("title"),
        "event_url": event.get("url"),
        "market_key": market.get("market_key"),
        "market_id": market.get("market_id"),
        "question": market.get("question"),
        "outcome_label": market.get("outcome_label"),
        "end_date_iso": market.get("end_date_iso"),
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid": mid,
        "spread": spread,
        "spread_bps": round(float(spread) * 10_000.0, 1) if spread is not None else None,
        "bid_depth_usd": liq.get("bid_depth_usd", 0.0),
        "ask_depth_usd": liq.get("ask_depth_usd", 0.0),
        "max_fillable_buy_usd": liq.get("max_fillable_buy_usd", 0.0),
        "max_fillable_sell_usd": liq.get("max_fillable_sell_usd", 0.0),
        "vwap_tiers": liq.get("vwap", {}),
        "rule_risk": {
            "risk_score": rule_scan.get("risk_score", 0.0),
            "trap_count": len(rule_scan.get("traps", [])),
            "traps": rule_scan.get("traps", []),
            "ast": rule_scan.get("ast"),
        },
    }


def _classify_readiness(max_fillable_usd: float, max_rule_risk: float, edge_bps: float) -> str:
    if edge_bps <= 0.0:
        return "MONITOR_ONLY"
    if max_fillable_usd < 500.0:
        return "THIN_LIQUIDITY"
    if max_rule_risk >= rule_ast.HARD_RISK_SCORE:
        return "RULE_RISK_WARNING"
    return "READY"


def _extract_cross_venue_pairs(snapshot: dict, now: float) -> list[dict[str, Any]]:
    pm_markets: list[tuple[dict, dict]] = []
    ks_markets: list[tuple[dict, dict]] = []
    for ev in snapshot.get("events", []):
        venue = ev.get("venue")
        for m in ev.get("markets", []):
            if m.get("best_bid") is None or m.get("best_ask") is None:
                continue
            if venue == "polymarket":
                pm_markets.append((ev, m))
            elif venue == "kalshi":
                ks_markets.append((ev, m))

    candidates: list[tuple[float, dict, dict, dict, dict, list[str]]] = []
    for ev_pm, m_pm in pm_markets:
        for ev_ks, m_ks in ks_markets:
            conf, shared = _match_confidence(ev_pm, m_pm, ev_ks, m_ks)
            if conf > 0.0:
                candidates.append((conf, ev_pm, m_pm, ev_ks, m_ks, shared))

    candidates.sort(key=lambda item: (-item[0], item[2].get("market_key", ""), item[4].get("market_key", "")))
    used_pm: set[str] = set()
    used_ks: set[str] = set()
    pairs: list[dict[str, Any]] = []

    for conf, ev_pm, m_pm, ev_ks, m_ks, shared in candidates:
        pm_key = str(m_pm.get("market_key") or "")
        ks_key = str(m_ks.get("market_key") or "")
        if pm_key in used_pm or ks_key in used_ks:
            continue
        used_pm.add(pm_key)
        used_ks.add(ks_key)

        pm_leg = _market_leg_profile(ev_pm, m_pm, now)
        ks_leg = _market_leg_profile(ev_ks, m_ks, now)

        pm_bid = float(pm_leg["best_bid"])
        pm_ask = float(pm_leg["best_ask"])
        pm_mid = float(pm_leg["mid"])
        ks_bid = float(ks_leg["best_bid"])
        ks_ask = float(ks_leg["best_ask"])
        ks_mid = float(ks_leg["mid"])

        buy_pm_sell_ks = ks_bid - pm_ask
        buy_ks_sell_pm = pm_bid - ks_ask
        if buy_pm_sell_ks >= buy_ks_sell_pm:
            best_crossed = buy_pm_sell_ks
            direction = "buy_polymarket_sell_kalshi"
            buy_leg, sell_leg = pm_leg, ks_leg
        else:
            best_crossed = buy_ks_sell_pm
            direction = "buy_kalshi_sell_polymarket"
            buy_leg, sell_leg = ks_leg, pm_leg

        crossed_bps = max(0.0, round(best_crossed * 10_000.0, 1))
        mid_div_bps = round(abs(pm_mid - ks_mid) * 10_000.0, 1)
        arb_kind = "crossed_arb" if crossed_bps > 0.0 else "cross_venue_divergence"
        headline_bps = crossed_bps if crossed_bps > 0.0 else mid_div_bps
        headline_usd_1k = round(headline_bps / 10_000.0 * _DEFAULT_NOTIONAL_USD, 2)

        max_fillable_arb = round(
            min(float(buy_leg["max_fillable_buy_usd"]), float(sell_leg["max_fillable_sell_usd"])),
            2,
        )

        # Multi-tier VWAP net edge ($500 - $50,000) along recommended direction
        vwap_net_by_tier: dict[str, dict[str, Any]] = {}
        buy_vwap_map = buy_leg["vwap_tiers"].get("buy", {})
        sell_vwap_map = sell_leg["vwap_tiers"].get("sell", {})
        for size in liquidity_engine.VWAP_SIZES:
            key = str(size)
            b_pt = buy_vwap_map.get(key) or {}
            s_pt = sell_vwap_map.get(key) or {}
            b_px = b_pt.get("vwap_price")
            s_px = s_pt.get("vwap_price")
            both_complete = bool(b_pt.get("complete") and s_pt.get("complete"))
            net_bps = round((float(s_px) - float(b_px)) * 10_000.0, 1) if (b_px is not None and s_px is not None) else None
            net_usd = round((net_bps / 10_000.0) * float(size), 2) if (net_bps is not None and both_complete) else None
            vwap_net_by_tier[key] = {
                "size_usd": size,
                "buy_vwap_price": b_px,
                "sell_vwap_price": s_px,
                "both_legs_fillable": both_complete,
                "net_edge_bps": net_bps,
                "estimated_net_pnl_usd": net_usd,
            }

        combined_rule_risk = max(
            float(pm_leg["rule_risk"]["risk_score"]),
            float(ks_leg["rule_risk"]["risk_score"]),
        )
        readiness = _classify_readiness(max_fillable_arb, combined_rule_risk, headline_bps)

        pairs.append({
            "pair_id": f"{pm_key}<->{ks_key}",
            "arbitrage_type": arb_kind,
            "match_confidence": conf,
            "matched_tokens": shared,
            "polymarket": pm_leg,
            "kalshi": ks_leg,
            "spread_analysis": {
                "direction": direction,
                "crossed_arb_bps": crossed_bps,
                "crossed_arb_usd_per_1k": round(crossed_bps / 10_000.0 * _DEFAULT_NOTIONAL_USD, 2),
                "mid_divergence_bps": mid_div_bps,
                "mid_divergence_usd_per_1k": round(mid_div_bps / 10_000.0 * _DEFAULT_NOTIONAL_USD, 2),
                "headline_bps": headline_bps,
                "headline_usd_per_1k": headline_usd_1k,
                "max_fillable_arb_usd": max_fillable_arb,
                "vwap_net_edge_by_tier": vwap_net_by_tier,
                "combined_rule_risk_score": combined_rule_risk,
                "execution_readiness": readiness,
            },
        })

    pairs.sort(
        key=lambda p: (
            0 if p["arbitrage_type"] == "crossed_arb" else 1,
            0 if p["spread_analysis"]["max_fillable_arb_usd"] >= 500.0 else 1,
            -p["spread_analysis"]["headline_bps"],
        )
    )
    return pairs


def _extract_structural_opportunities(snapshot: dict, now: float) -> list[dict[str, Any]]:
    event_map = {ev.get("event_id"): ev for ev in snapshot.get("events", []) if ev.get("event_id")}
    market_by_id: dict[str, tuple[dict, dict]] = {}
    market_by_key: dict[str, tuple[dict, dict]] = {}
    for ev in snapshot.get("events", []):
        for m in ev.get("markets", []):
            if m.get("market_id"):
                market_by_id[str(m["market_id"])] = (ev, m)
            if m.get("market_key"):
                market_by_key[str(m["market_key"])] = (ev, m)

    opportunities: list[dict[str, Any]] = []
    for anom in snapshot.get("anomalies", []):
        atype = anom.get("type")
        if atype not in ("negrisk_sum", "monotonicity"):
            continue
        event_id = anom.get("event_id", "")
        event = event_map.get(event_id) or {}
        details = anom.get("details") or {}
        delta_pct = float(anom.get("delta_pct") or 0.0)
        delta_bps = round(delta_pct * 100.0, 1)
        delta_usd_1k = round(delta_pct / 100.0 * _DEFAULT_NOTIONAL_USD, 2)

        legs: list[dict] = []
        side = "buy"
        if atype == "negrisk_sum":
            violation = details.get("violation")
            side = "sell" if violation == "bid_sum_above_one" else "buy"
            for o in details.get("outcomes", []):
                pair = market_by_key.get(str(o.get("market_key") or "")) or market_by_id.get(str(o.get("market_id") or ""))
                if pair:
                    legs.append(_market_leg_profile(pair[0], pair[1], now))
        else:  # monotonicity
            for leg_key in ("early", "late"):
                leg_info = details.get(leg_key) or {}
                pair = market_by_key.get(str(leg_info.get("market_key") or "")) or market_by_id.get(str(leg_info.get("market_id") or ""))
                if pair:
                    legs.append(_market_leg_profile(pair[0], pair[1], now))

        if atype == "negrisk_sum":
            fillable_list = [
                float(lg["max_fillable_sell_usd"] if side == "sell" else lg["max_fillable_buy_usd"])
                for lg in legs
            ]
        else:
            # Monotonicity arb: sell early, buy late
            fillable_list = []
            if len(legs) >= 2:
                fillable_list = [float(legs[0]["max_fillable_sell_usd"]), float(legs[1]["max_fillable_buy_usd"])]
            elif legs:
                fillable_list = [float(legs[0]["max_fillable_buy_usd"])]

        max_fillable = round(min(fillable_list), 2) if fillable_list else 0.0
        max_rule_risk = max((float(lg["rule_risk"]["risk_score"]) for lg in legs), default=0.0)
        readiness = _classify_readiness(max_fillable, max_rule_risk, delta_bps)

        vwap_basket_impact: dict[str, dict[str, Any]] = {}
        for size in liquidity_engine.VWAP_SIZES:
            key = str(size)
            if atype == "negrisk_sum" and legs:
                per_leg = float(size) / max(1, len(legs))
                all_ok = True
                sum_vwap = 0.0
                for lg in legs:
                    pts = lg["vwap_tiers"].get(side, {})
                    # Approximate using closest tier >= per_leg or exact tier key
                    tier_key = key if len(legs) == 1 else ("500" if per_leg <= 500 else ("2500" if per_leg <= 2500 else ("10000" if per_leg <= 10000 else "50000")))
                    pt = pts.get(tier_key) or {}
                    if not pt.get("complete") or pt.get("vwap_price") is None:
                        all_ok = False
                    if pt.get("vwap_price") is not None:
                        sum_vwap += float(pt["vwap_price"])
                vwap_basket_impact[key] = {
                    "size_usd": size,
                    "basket_vwap_sum": round(sum_vwap, 6) if sum_vwap > 0 else None,
                    "all_legs_fillable": all_ok,
                }
            elif atype == "monotonicity" and len(legs) >= 2:
                sell_early = (legs[0]["vwap_tiers"].get("sell", {}).get(key) or {})
                buy_late = (legs[1]["vwap_tiers"].get("buy", {}).get(key) or {})
                s_px = sell_early.get("vwap_price")
                b_px = buy_late.get("vwap_price")
                both_ok = bool(sell_early.get("complete") and buy_late.get("complete"))
                net_bps = round((float(s_px) - float(b_px)) * 10_000.0, 1) if (s_px is not None and b_px is not None) else None
                vwap_basket_impact[key] = {
                    "size_usd": size,
                    "early_sell_vwap": s_px,
                    "late_buy_vwap": b_px,
                    "both_legs_fillable": both_ok,
                    "net_edge_bps": net_bps,
                }

        opportunities.append({
            "opportunity_id": anom.get("uid"),
            "type": atype,
            "venue": anom.get("venue"),
            "event_id": event_id,
            "slug": event.get("slug") or anom.get("event_key"),
            "title": anom.get("title") or event.get("title"),
            "event_url": anom.get("event_url") or event.get("url"),
            "market_ids": anom.get("market_ids", []),
            "hard": bool(anom.get("hard")),
            "severity": round(float(anom.get("severity") or 0.0), 2),
            "delta_pct": round(delta_pct, 4),
            "delta_bps": delta_bps,
            "delta_usd_per_1k": delta_usd_1k,
            "ask_sum": details.get("ask_sum"),
            "bid_sum": details.get("bid_sum"),
            "violation": details.get("violation"),
            "max_fillable_usd": max_fillable,
            "max_rule_risk_score": max_rule_risk,
            "execution_readiness": readiness,
            "vwap_basket_impact": vwap_basket_impact,
            "legs": legs,
        })

    opportunities.sort(
        key=lambda op: (
            0 if op["execution_readiness"] == "READY" else (1 if op["execution_readiness"] == "RULE_RISK_WARNING" else 2),
            -op["delta_bps"],
            op["opportunity_id"] or "",
        )
    )
    return opportunities


def build_teaser_payload(
    snapshot: Optional[dict],
    snapshot_age_sec: Optional[float],
    *,
    cache_fresh: bool,
    limit: int = 5,
) -> dict[str, Any]:
    """Build FREE GET /v1/arbitrage/teaser payload strictly from live snapshot cache."""
    bounded_limit = max(1, min(int(limit), 15))
    cta = {
        "message": "Unlock full Polymarket-vs-Kalshi matrix, multi-tier VWAP slippage ($500-$50,000), max fillable size, settlement rule-risk AST flags, and SHA-256 execution receipt.",
        "endpoint": "/v1/arbitrage/pro-matrix",
        "method": "GET",
        "price_usdc": "2.50",
        "amount_atomic": "2500000",
        "rails": ["eip155:8453", "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"],
    }
    if not snapshot or not snapshot.get("events"):
        return {
            "status": "warming_up",
            "cache_fresh": False,
            "snapshot_timestamp": None,
            "snapshot_timestamp_iso": None,
            "snapshot_age_sec": round(snapshot_age_sec, 1) if snapshot_age_sec is not None else None,
            "venues_active": [],
            "events_scanned": 0,
            "markets_scanned": 0,
            "cross_venue_count": 0,
            "structural_count": 0,
            "cross_venue_opportunities": [],
            "structural_opportunities": [],
            "top_opportunities": [],
            "cta": cta,
        }

    now = time.time()
    cross_pairs = _extract_cross_venue_pairs(snapshot, now)
    structural = _extract_structural_opportunities(snapshot, now)

    cross_teasers = []
    for p in cross_pairs[:bounded_limit]:
        sa = p["spread_analysis"]
        pm = p["polymarket"]
        ks = p["kalshi"]
        cross_teasers.append({
            "kind": p["arbitrage_type"],
            "pair_id": p["pair_id"],
            "match_confidence": p["match_confidence"],
            "polymarket": {
                "title": pm["title"],
                "question": pm["question"],
                "slug": pm["slug"],
                "event_id": pm["event_id"],
                "market_id": pm["market_id"],
                "best_bid": pm["best_bid"],
                "best_ask": pm["best_ask"],
                "url": pm["event_url"],
            },
            "kalshi": {
                "title": ks["title"],
                "question": ks["question"],
                "slug": ks["slug"],
                "event_id": ks["event_id"],
                "market_id": ks["market_id"],
                "best_bid": ks["best_bid"],
                "best_ask": ks["best_ask"],
                "url": ks["event_url"],
            },
            "direction": sa["direction"],
            "spread_bps": sa["headline_bps"],
            "spread_usd_per_1k": sa["headline_usd_per_1k"],
            "crossed_arb_bps": sa["crossed_arb_bps"],
            "mid_divergence_bps": sa["mid_divergence_bps"],
            "max_fillable_arb_usd": sa["max_fillable_arb_usd"],
            "execution_readiness": sa["execution_readiness"],
        })

    struct_teasers = []
    for s in structural[:bounded_limit]:
        leg_quotes = [
            {
                "market_id": lg["market_id"],
                "question": lg["question"],
                "best_bid": lg["best_bid"],
                "best_ask": lg["best_ask"],
            }
            for lg in s["legs"][:4]
        ]
        struct_teasers.append({
            "kind": s["type"],
            "venue": s["venue"],
            "event_id": s["event_id"],
            "slug": s["slug"],
            "title": s["title"],
            "event_url": s["event_url"],
            "best_bid": s["legs"][0]["best_bid"] if s["legs"] else None,
            "best_ask": s["legs"][0]["best_ask"] if s["legs"] else None,
            "ask_sum": s["ask_sum"],
            "bid_sum": s["bid_sum"],
            "leg_quotes": leg_quotes,
            "delta_bps": s["delta_bps"],
            "delta_usd_per_1k": s["delta_usd_per_1k"],
            "max_fillable_usd": s["max_fillable_usd"],
            "execution_readiness": s["execution_readiness"],
            "hard": s["hard"],
        })

    combined: list[dict[str, Any]] = []
    for c in cross_teasers:
        combined.append({
            "category": "cross_venue",
            "kind": c["kind"],
            "title": f"{c['polymarket']['title']} vs {c['kalshi']['title']}",
            "slugs": [c["polymarket"]["slug"], c["kalshi"]["slug"]],
            "spread_bps": c["spread_bps"],
            "spread_usd_per_1k": c["spread_usd_per_1k"],
            "polymarket_bid_ask": [c["polymarket"]["best_bid"], c["polymarket"]["best_ask"]],
            "kalshi_bid_ask": [c["kalshi"]["best_bid"], c["kalshi"]["best_ask"]],
            "max_fillable_usd": c["max_fillable_arb_usd"],
            "execution_readiness": c["execution_readiness"],
        })
    for s in struct_teasers:
        combined.append({
            "category": "structural",
            "kind": s["kind"],
            "venue": s["venue"],
            "title": s["title"],
            "slug": s["slug"],
            "spread_bps": s["delta_bps"],
            "spread_usd_per_1k": s["delta_usd_per_1k"],
            "best_bid": s["best_bid"],
            "best_ask": s["best_ask"],
            "ask_sum": s["ask_sum"],
            "bid_sum": s["bid_sum"],
            "max_fillable_usd": s["max_fillable_usd"],
            "execution_readiness": s["execution_readiness"],
        })
    combined.sort(
        key=lambda item: (
            0 if item["execution_readiness"] == "READY" else (1 if item["execution_readiness"] == "RULE_RISK_WARNING" else 2),
            -float(item["spread_bps"]),
        )
    )

    gen_at = snapshot.get("generated_at")
    return {
        "status": "ok" if cache_fresh else "stale",
        "cache_fresh": cache_fresh,
        "snapshot_timestamp": gen_at,
        "snapshot_timestamp_iso": _iso_utc(gen_at),
        "snapshot_age_sec": round(snapshot_age_sec, 1) if snapshot_age_sec is not None else None,
        "venues_active": sorted({e.get("venue") for e in snapshot.get("events", []) if e.get("venue")}),
        "events_scanned": snapshot.get("stats", {}).get("events", len(snapshot.get("events", []))),
        "markets_scanned": snapshot.get("stats", {}).get("markets", 0),
        "cross_venue_count": len(cross_pairs),
        "structural_count": len(structural),
        "cross_venue_opportunities": cross_teasers,
        "structural_opportunities": struct_teasers,
        "top_opportunities": combined[:bounded_limit],
        "cta": cta,
    }


def build_pro_matrix_payload(
    snapshot: dict,
    snapshot_age_sec: Optional[float],
    *,
    min_edge_bps: float = 0.0,
    limit: int = 50,
) -> dict[str, Any]:
    """Build PAID GET /v1/arbitrage/pro-matrix full execution & rule-risk matrix."""
    bounded_limit = max(1, min(int(limit), 200))
    now = time.time()
    cross_pairs = [
        p for p in _extract_cross_venue_pairs(snapshot, now)
        if p["spread_analysis"]["headline_bps"] >= min_edge_bps
    ]
    structural = [
        s for s in _extract_structural_opportunities(snapshot, now)
        if s["delta_bps"] >= min_edge_bps
    ]

    cross_sliced = cross_pairs[:bounded_limit]
    struct_sliced = structural[:bounded_limit]

    readiness_counts = {"READY": 0, "RULE_RISK_WARNING": 0, "THIN_LIQUIDITY": 0, "MONITOR_ONLY": 0}
    max_fillable_total = 0.0
    highest_edge_bps = 0.0

    for p in cross_sliced:
        st = p["spread_analysis"]["execution_readiness"]
        readiness_counts[st] = readiness_counts.get(st, 0) + 1
        max_fillable_total += float(p["spread_analysis"]["max_fillable_arb_usd"])
        highest_edge_bps = max(highest_edge_bps, float(p["spread_analysis"]["headline_bps"]))

    for s in struct_sliced:
        st = s["execution_readiness"]
        readiness_counts[st] = readiness_counts.get(st, 0) + 1
        max_fillable_total += float(s["max_fillable_usd"])
        highest_edge_bps = max(highest_edge_bps, float(s["delta_bps"]))

    gen_at = snapshot.get("generated_at")
    return {
        "status": "ok",
        "schema": "stratafeed402.arbitrage-pro-matrix.v1",
        "snapshot_timestamp": gen_at,
        "snapshot_timestamp_iso": _iso_utc(gen_at),
        "snapshot_age_sec": round(snapshot_age_sec, 1) if snapshot_age_sec is not None else None,
        "venues_covered": sorted({e.get("venue") for e in snapshot.get("events", []) if e.get("venue")}),
        "vwap_tiers_usd": list(liquidity_engine.VWAP_SIZES),
        "filters": {"min_edge_bps": min_edge_bps, "limit": bounded_limit},
        "stats": {
            "events_scanned": snapshot.get("stats", {}).get("events", len(snapshot.get("events", []))),
            "markets_scanned": snapshot.get("stats", {}).get("markets", 0),
            "cross_venue_pairs_total": len(cross_pairs),
            "cross_venue_pairs_returned": len(cross_sliced),
            "structural_total": len(structural),
            "structural_returned": len(struct_sliced),
        },
        "execution_readiness_summary": {
            "counts": readiness_counts,
            "total_max_fillable_usd": round(max_fillable_total, 2),
            "highest_edge_bps": round(highest_edge_bps, 1),
        },
        "cross_venue_matrix": cross_sliced,
        "structural_matrix": struct_sliced,
    }
