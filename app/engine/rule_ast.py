"""Signal 4: Deterministischer Settlement-Trap-AST (rule_risk).

Analysiert offizielle Markt-Regeltexte regelbasiert (kein LLM, keine Halluzinationen)
auf Auflösungsfallen:
- UMA-Dispute-Marker (optimistic oracle / dispute clauses)
- Zeitzonen-Fallen (ET/EST/EDT/CT/CST/UTC/GMT)
- Mehrdeutige Quellen-Klauseln (sole discretion, sources may differ, ...)
- Kritische Restlaufzeit bei weitem Spread und duenner Gegenseite (Kontext-Trap)
"""
from __future__ import annotations

import re
import time

RISK_FINDING_THRESHOLD = 40
RISK_SEVERITY_CAP = 25  # Ranking-Cap: Rule-Risk ist eine Vertrauens-, keine Preisdimension
HARD_RISK_SCORE = 70

_TRAP_PATTERNS: list[tuple[str, re.Pattern, float, str]] = [
    (
        "uma_dispute",
        re.compile(r"\bUMA\b|optimistic oracle|\bdispute(?:d|s)?\b", re.IGNORECASE),
        25.0,
        "UMA/Optimistic-Oracle-Dispute-Marker im Regeltext: Settlement kann angefochten werden.",
    ),
    (
        "timezone_trap",
        re.compile(r"\b(?:ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT|UTC|GMT)\b"),
        18.0,
        "Zeitzonen-Falle: Regeltext referenziert eine spezifische Zeitzone (z.B. ET vs UTC).",
    ),
    (
        "ambiguous_source",
        re.compile(
            r"sole discretion|at the discretion|multiple (?:sources|data sources)|sources? (?:may|might) differ|"
            r"in the event of (?:a |any )?(?:discrepancy|ambiguity|disagreement|conflict)|conflicting (?:sources|data|reports)|"
            r"another (?:source|provider)|preponderance of (?:the )?evidence",
            re.IGNORECASE,
        ),
        20.0,
        "Mehrdeutige Quellen-Klausel: Aufloesung haengt von Interpretation/Quellenwahl ab.",
    ),
    (
        "vague_deadline",
        re.compile(r"\bby end of (?:the )?day\b|\bbusiness day\b|\btrading day\b|\bmidnight\b|\bnoon\b", re.IGNORECASE),
        12.0,
        "Unschaerfe bei Stichtag/Zeitpunkt der Aufloesung.",
    ),
]


def scan_rules(
    text: str | None,
    *,
    days_to_expiry: float | None = None,
    spread: float | None = None,
    min_side_depth_usd: float | None = None,
) -> dict:
    """Deterministischer Regeltext-Scan -> {risk_score, traps, ast}."""
    text = (text or "").strip()
    traps: list[dict] = []
    if text:
        for code, pattern, weight, description in _TRAP_PATTERNS:
            match = pattern.search(text)
            if match:
                start = max(0, match.start() - 40)
                end = min(len(text), match.end() + 40)
                snippet = " ".join(text[start:end].split())
                traps.append({
                    "code": code,
                    "severity": weight,
                    "matched": match.group(0),
                    "snippet": snippet[:160],
                    "description": description,
                })
        # Kontext-Trap: kritische Restlaufzeit + weiter Spread + duenne Gegenseite
        if (
            days_to_expiry is not None and 0.0 <= days_to_expiry <= 3.0
            and spread is not None and spread >= 0.05
            and min_side_depth_usd is not None and min_side_depth_usd <= 2500.0
        ):
            traps.append({
                "code": "critical_expiry_thin",
                "severity": 22.0,
                "matched": "ctx:expiry+spread+thin",
                "snippet": f"days_to_expiry={days_to_expiry:.2f}, spread={spread:.3f}, min_side_depth_usd={min_side_depth_usd:.0f}",
                "description": "Kritische Restlaufzeit bei weitem Spread und duenner Gegenseite.",
            })
    risk_score = min(100.0, sum(t["severity"] for t in traps))
    ast = {
        "root": "rule_risk",
        "risk_score": risk_score,
        "trap_count": len(traps),
        "children": [{"code": t["code"], "severity": t["severity"]} for t in traps],
    }
    return {"risk_score": risk_score, "traps": traps, "ast": ast}


def detect_rule_findings(event: dict, market: dict, now: float | None = None) -> list[dict]:
    rules_text = market.get("rules_text") or ""
    if not rules_text.strip():
        return []
    now = now if now is not None else time.time()
    days_to_expiry = None
    if market.get("end_date_ts"):
        days_to_expiry = max(0.0, (float(market["end_date_ts"]) - now) / 86400.0)
    spread = market.get("spread")
    min_side = None
    if market.get("bid_depth_usd") is not None and market.get("ask_depth_usd") is not None:
        min_side = min(float(market["bid_depth_usd"]), float(market["ask_depth_usd"]))
    scan = scan_rules(
        rules_text,
        days_to_expiry=days_to_expiry,
        spread=spread,
        min_side_depth_usd=min_side,
    )
    market["rule_ast"] = scan  # fuer Forensics/Proof-of-Sample
    if scan["risk_score"] < RISK_FINDING_THRESHOLD:
        return []
    return [{
        "uid": f"{event['venue']}:{event['event_key']}:rule_risk:{market['market_key']}",
        "type": "rule_risk",
        "venue": event["venue"],
        "event_id": event.get("event_id", event["event_key"]),
        "event_key": event["event_key"],
        "title": event.get("title", ""),
        "event_url": event.get("url", ""),
        "market_ids": [market["market_id"]],
        "severity": min(scan["risk_score"], RISK_SEVERITY_CAP),
        "delta_pct": scan["risk_score"],
        "hard": scan["risk_score"] >= HARD_RISK_SCORE,
        "detected_at": now,
        "details": {
            "kind": "settlement_trap",
            "market_key": market["market_key"],
            "market_id": market["market_id"],
            "question": market.get("question", ""),
            "risk_score": scan["risk_score"],
            "traps": scan["traps"],
            "ast": scan["ast"],
        },
    }]
