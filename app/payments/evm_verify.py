"""Base-Mainnet-USDC-Verifikation direkt ueber Public RPC (kein Web3-SDK).

Prueft zwingend:
- receipt["status"] == "0x1" und nicht-leerer blockNumber
- ERC-20 Transfer-Event-Log: Topic0 0xddf252ad..., Contract == Base-USDC,
  Topic2 == gepaddete EVM_RECEIVER_ADDRESS, Integer-Wert >= required_micro_usdc
- TX-Freshness per eth_getBlockByNumber (Block-Timestamp innerhalb MAX_TX_AGE_SEC),
  um historische BaseScan-TX-Replays komplett zu blocken.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

import httpx

from app.config import BASE_USDC_CONTRACT, get_settings

LOGGER = logging.getLogger("stratafeed402.evm_verify")

ERC20_TRANSFER_TOPIC0 = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


async def _rpc(client: httpx.AsyncClient, method: str, params: list) -> Any:
    resp = await client.post(
        get_settings().base_rpc_url,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    resp.raise_for_status()
    payload = resp.json()
    if "error" in payload:
        raise ValueError(f"RPC error: {payload['error']}")
    return payload.get("result")


def _padded_topic_address(address: str) -> str:
    return "0x" + "0" * 24 + address.lower().removeprefix("0x")


def _find_transfer_log(receipt: dict, receiver: str) -> Optional[dict]:
    receiver_topic = _padded_topic_address(receiver)
    usdc = BASE_USDC_CONTRACT.lower()
    for log in receipt.get("logs") or []:
        topics = log.get("topics") or []
        if len(topics) < 3:
            continue
        if (topics[0] or "").lower() != ERC20_TRANSFER_TOPIC0:
            continue
        if (log.get("address") or "").lower() != usdc:
            continue
        if (topics[2] or "").lower() != receiver_topic:
            continue
        return log
    return None


async def verify_base_usdc_payment(
    tx_hash: str,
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
        receipt = await _rpc(client, "eth_getTransactionReceipt", [tx_hash])
        if not receipt:
            return {"ok": False, "reason": "transaction receipt not found", "amount_micro": 0, "block_ts": None, "tx_hash": tx_hash}
        if receipt.get("status") != "0x1":
            return {"ok": False, "reason": f"tx status {receipt.get('status')} != 0x1 (reverted/failed)", "amount_micro": 0, "block_ts": None, "tx_hash": tx_hash}
        if not receipt.get("blockNumber"):
            return {"ok": False, "reason": "empty blockNumber", "amount_micro": 0, "block_ts": None, "tx_hash": tx_hash}
        log = _find_transfer_log(receipt, receiver)
        if log is None:
            return {"ok": False, "reason": "no ERC-20 USDC Transfer event to receiver found", "amount_micro": 0, "block_ts": None, "tx_hash": tx_hash}
        try:
            amount = int(log.get("data") or "0x0", 16)
        except ValueError:
            return {"ok": False, "reason": "invalid transfer amount data", "amount_micro": 0, "block_ts": None, "tx_hash": tx_hash}
        if amount < required_micro_usdc:
            return {"ok": False, "reason": f"amount {amount} micro-USDC < required {required_micro_usdc}", "amount_micro": amount, "block_ts": None, "tx_hash": tx_hash}
        block = await _rpc(client, "eth_getBlockByNumber", [receipt["blockNumber"], False])
        block_ts = None
        if isinstance(block, dict) and block.get("timestamp"):
            block_ts = int(block["timestamp"], 16)
        if block_ts is None:
            return {"ok": False, "reason": "block timestamp unavailable", "amount_micro": amount, "block_ts": None, "tx_hash": tx_hash}
        age = time.time() - block_ts
        if age > max_age:
            return {"ok": False, "reason": f"tx not fresh: block age {int(age)}s > {max_age}s (replay protection)", "amount_micro": amount, "block_ts": block_ts, "tx_hash": tx_hash}
        return {"ok": True, "reason": "verified", "amount_micro": amount, "block_ts": block_ts, "tx_hash": tx_hash}
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        LOGGER.warning("Base-Verify-Fehler fuer %s: %s", tx_hash, exc)
        return {"ok": False, "reason": f"rpc error: {exc}", "amount_micro": 0, "block_ts": None, "tx_hash": tx_hash}
    finally:
        if owns:
            await client.aclose()
