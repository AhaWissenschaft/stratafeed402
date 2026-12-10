"""Solana-SPL-USDC-Verifikation direkt ueber Public RPC (kein Solana-SDK).

- getTransaction mit encoding=jsonParsed UND maxSupportedTransactionVersion=0
  (Pflicht fuer moderne Phantom v0-Transaktionen!)
- meta.err muss None sein, blockTime innerhalb MAX_TX_AGE_SEC
- Netto-USDC-Delta ausschliesslich ueber preTokenBalances vs. postTokenBalances
  nach owner == SOLANA_RECEIVER_ADDRESS und mint == USDC-Mint
  (keine ATA-Ableitung, keine schweren SDKs).
"""
from __future__ import annotations

import logging
import time
from typing import Optional

import httpx

from app.config import SOLANA_USDC_MINT, get_settings

LOGGER = logging.getLogger("stratafeed402.solana_verify")


def _token_delta(result: dict, receiver: str) -> int:
    """Netto-Delta (raw amount, 6 Dezimalen) fuer receiver + USDC-Mint."""
    meta = result.get("meta") or {}
    pre = {tb.get("accountIndex"): tb for tb in (meta.get("preTokenBalances") or [])}
    post = {tb.get("accountIndex"): tb for tb in (meta.get("postTokenBalances") or [])}
    delta = 0
    for idx, tb in post.items():
        if (tb.get("owner") or "") != receiver:
            continue
        if (tb.get("mint") or "") != SOLANA_USDC_MINT:
            continue
        try:
            after = int(tb.get("tokenAmount", {}).get("amount") or 0)
        except (TypeError, ValueError):
            after = 0
        before_tb = pre.get(idx) or {}
        try:
            before = int(before_tb.get("tokenAmount", {}).get("amount") or 0) if before_tb.get("owner") == receiver and before_tb.get("mint") == SOLANA_USDC_MINT else 0
        except (TypeError, ValueError):
            before = 0
        delta += after - before
    return delta


async def verify_solana_usdc_payment(
    signature: str,
    receiver: str,
    required_micro_usdc: int,
    max_age_sec: Optional[int] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> dict:
    """Liefert {ok, reason, amount_micro, block_ts, tx_hash}."""
    settings = get_settings()
    max_age = max_age_sec if max_age_sec is not None else settings.max_tx_age_sec
    owns = client is None
    client = client or httpx.AsyncClient(timeout=8.0)
    try:
        resp = await client.post(
            settings.solana_rpc_url,
            json={
                "jsonrpc": "2.0", "id": 1, "method": "getTransaction",
                "params": [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        if "error" in payload:
            return {"ok": False, "reason": f"rpc error: {payload['error']}", "amount_micro": 0, "block_ts": None, "tx_hash": signature}
        result = payload.get("result")
        if not result:
            return {"ok": False, "reason": "transaction not found", "amount_micro": 0, "block_ts": None, "tx_hash": signature}
        meta = result.get("meta") or {}
        if meta.get("err") is not None:
            return {"ok": False, "reason": f"tx failed: {meta.get('err')}", "amount_micro": 0, "block_ts": None, "tx_hash": signature}
        block_time = result.get("blockTime")
        if not block_time:
            return {"ok": False, "reason": "blockTime unavailable", "amount_micro": 0, "block_ts": None, "tx_hash": signature}
        age = time.time() - int(block_time)
        if age > max_age:
            return {"ok": False, "reason": f"tx not fresh: age {int(age)}s > {max_age}s (replay protection)", "amount_micro": 0, "block_ts": int(block_time), "tx_hash": signature}
        delta = _token_delta(result, receiver)
        if delta < required_micro_usdc:
            return {"ok": False, "reason": f"net USDC delta {delta} micro < required {required_micro_usdc}", "amount_micro": delta, "block_ts": int(block_time), "tx_hash": signature}
        return {"ok": True, "reason": "verified", "amount_micro": delta, "block_ts": int(block_time), "tx_hash": signature}
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        LOGGER.warning("Solana-Verify-Fehler fuer %s: %s", signature, exc)
        return {"ok": False, "reason": f"rpc error: {exc}", "amount_micro": 0, "block_ts": None, "tx_hash": signature}
    finally:
        if owns:
            await client.aclose()
