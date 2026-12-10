"""SQLite WAL-Mode Layer: Thread-safe ueber asyncio.to_thread mit eigenem Lock.

Tabellen: api_keys, used_payments, snapshots, depth_history, webhooks, feed_events.
Atomare Credit-Abbuchung + atomarer Replay-Schutz (UNIQUE).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from app.config import get_settings

LOGGER = logging.getLogger("stratafeed402.db")

_PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA busy_timeout=5000;",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    key_hash TEXT PRIMARY KEY,
    credits_remaining INTEGER NOT NULL,
    tier TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS used_payments (
    tx_ref TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    amount_micro INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    sha256_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS depth_history (
    market_key TEXT NOT NULL,
    ts INTEGER NOT NULL,
    bid_depth_usd REAL NOT NULL,
    ask_depth_usd REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_depth_history_market_ts ON depth_history (market_key, ts);
CREATE TABLE IF NOT EXISTS webhooks (
    id TEXT PRIMARY KEY,
    key_hash TEXT NOT NULL,
    target_url TEXT NOT NULL,
    secret TEXT NOT NULL,
    min_severity REAL NOT NULL,
    failure_count INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS feed_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_uid TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    link TEXT NOT NULL,
    severity REAL NOT NULL,
    created_at INTEGER NOT NULL
);
"""


class Database:
    """Eine Connection (check_same_thread=False), jede Operation unter threading.Lock
    und via asyncio.to_thread ausgefuehrt -> thread-safe gegenueber der Event-Loop."""

    def __init__(self, path: Path) -> None:
        self._path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        for pragma in _PRAGMAS:
            self._conn.execute(pragma)
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # -- interne sync-Helper (immer unter self._lock) ------------------
    def _execute(self, sql: str, params: tuple = (), *, commit: bool = False) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            if commit:
                self._conn.commit()
            return cur

    async def _run(self, fn, *args):
        return await asyncio.to_thread(fn, *args)

    # -- API-Keys & Credits ---------------------------------------------
    def _insert_api_key(self, key_hash: str, credits: int, tier: str, expires_at: int) -> None:
        self._execute(
            "INSERT INTO api_keys (key_hash, credits_remaining, tier, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            (key_hash, credits, tier, expires_at, int(time.time())), commit=True,
        )

    async def insert_api_key(self, key_hash: str, credits: int, tier: str, expires_at: int) -> None:
        await self._run(self._insert_api_key, key_hash, credits, tier, expires_at)

    def insert_api_key_sync(self, key_hash: str, credits: int, tier: str, expires_at: int) -> None:
        """Sync-Variante fuer Tests/Self-Test."""
        self._insert_api_key(key_hash, credits, tier, expires_at)

    def _get_api_key(self, key_hash: str) -> Optional[dict]:
        row = self._execute("SELECT * FROM api_keys WHERE key_hash = ?", (key_hash,)).fetchone()
        return dict(row) if row else None

    async def get_api_key(self, key_hash: str) -> Optional[dict]:
        return await self._run(self._get_api_key, key_hash)

    def get_api_key_sync(self, key_hash: str) -> Optional[dict]:
        """Sync-Variante fuer Tests/Self-Test."""
        return self._get_api_key(key_hash)

    def _deduct_credits(self, key_hash: str, amount: int, now: int) -> bool:
        """Strikt atomare Abbuchung: nur wenn genuegend Credits UND nicht abgelaufen."""
        cur = self._execute(
            "UPDATE api_keys SET credits_remaining = credits_remaining - ? "
            "WHERE key_hash = ? AND credits_remaining >= ? AND expires_at > ?",
            (amount, key_hash, amount, now), commit=True,
        )
        return cur.rowcount == 1

    async def deduct_credits(self, key_hash: str, amount: int) -> bool:
        return await self._run(self._deduct_credits, key_hash, amount, int(time.time()))

    # -- Replay-Schutz ----------------------------------------------------
    def _record_payment(self, tx_ref: str, provider: str, amount_micro: int) -> bool:
        try:
            self._execute(
                "INSERT INTO used_payments (tx_ref, provider, amount_micro, created_at) VALUES (?, ?, ?, ?)",
                (tx_ref, provider, amount_micro, int(time.time())), commit=True,
            )
            return True
        except sqlite3.IntegrityError:
            return False

    async def record_payment(self, tx_ref: str, provider: str, amount_micro: int) -> bool:
        """Atomar: True = eingetragen, False = Replay (tx_ref existiert bereits)."""
        return await self._run(self._record_payment, tx_ref, provider, amount_micro)

    def _payment_used(self, tx_ref: str) -> bool:
        return self._execute("SELECT 1 FROM used_payments WHERE tx_ref = ?", (tx_ref,)).fetchone() is not None

    async def payment_used(self, tx_ref: str) -> bool:
        return await self._run(self._payment_used, tx_ref)

    # -- Snapshots (Audit-Trail) -------------------------------------------
    def _save_snapshot(self, payload_json: str, sha256_hash: str) -> None:
        self._execute(
            "INSERT INTO snapshots (created_at, payload_json, sha256_hash) VALUES (?, ?, ?)",
            (int(time.time()), payload_json, sha256_hash), commit=True,
        )
        self._execute(
            "DELETE FROM snapshots WHERE id < (SELECT COALESCE(MAX(id), 0) - 99 FROM snapshots)", commit=True,
        )

    async def save_snapshot(self, payload: dict) -> str:
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        sha = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        await self._run(self._save_snapshot, payload_json, sha)
        return sha

    # -- Depth-History -------------------------------------------------------
    def _record_depth(self, market_key: str, ts: int, bid_usd: float, ask_usd: float) -> None:
        self._execute(
            "INSERT INTO depth_history (market_key, ts, bid_depth_usd, ask_depth_usd) VALUES (?, ?, ?, ?)",
            (market_key, ts, bid_usd, ask_usd), commit=True,
        )

    async def record_depth(self, market_key: str, ts: int, bid_usd: float, ask_usd: float) -> None:
        await self._run(self._record_depth, market_key, ts, bid_usd, ask_usd)

    def _depth_baseline(self, market_key: str, now: float, min_age_sec: float = 180.0) -> Optional[tuple]:
        """Aeltester-verfuegbarer Sample im 5-Minuten-Fenster: letzter Stand vor now-min_age."""
        row = self._execute(
            "SELECT ts, bid_depth_usd, ask_depth_usd FROM depth_history "
            "WHERE market_key = ? AND ts <= ? ORDER BY ts DESC LIMIT 1",
            (market_key, int(now - min_age_sec)),
        ).fetchone()
        return (row["ts"], row["bid_depth_usd"], row["ask_depth_usd"]) if row else None

    async def depth_baseline(self, market_key: str, min_age_sec: float = 180.0) -> Optional[tuple]:
        return await self._run(self._depth_baseline, market_key, time.time(), min_age_sec)

    def _prune_depth(self, older_than_ts: int) -> None:
        self._execute("DELETE FROM depth_history WHERE ts < ?", (older_than_ts,), commit=True)

    async def prune_depth(self, older_than_sec: float = 7200.0) -> None:
        await self._run(self._prune_depth, int(time.time() - older_than_sec))

    # -- Webhooks ---------------------------------------------------------
    def _add_webhook(self, wh_id: str, key_hash: str, target_url: str, secret: str, min_severity: float) -> None:
        self._execute(
            "INSERT INTO webhooks (id, key_hash, target_url, secret, min_severity, failure_count, active, created_at) "
            "VALUES (?, ?, ?, ?, ?, 0, 1, ?)",
            (wh_id, key_hash, target_url, secret, min_severity, int(time.time())), commit=True,
        )

    async def add_webhook(self, wh_id: str, key_hash: str, target_url: str, secret: str, min_severity: float) -> None:
        await self._run(self._add_webhook, wh_id, key_hash, target_url, secret, min_severity)

    def _list_webhooks(self, key_hash: Optional[str] = None, active_only: bool = False) -> list[dict]:
        sql, params = "SELECT * FROM webhooks WHERE 1=1", []
        if key_hash:
            sql += " AND key_hash = ?"
            params.append(key_hash)
        if active_only:
            sql += " AND active = 1"
        sql += " ORDER BY created_at DESC"
        return [dict(r) for r in self._execute(sql, tuple(params)).fetchall()]

    async def list_webhooks(self, key_hash: Optional[str] = None, active_only: bool = False) -> list[dict]:
        return await self._run(self._list_webhooks, key_hash, active_only)

    def _delete_webhook(self, wh_id: str, key_hash: str) -> bool:
        cur = self._execute("DELETE FROM webhooks WHERE id = ? AND key_hash = ?", (wh_id, key_hash), commit=True)
        return cur.rowcount == 1

    async def delete_webhook(self, wh_id: str, key_hash: str) -> bool:
        return await self._run(self._delete_webhook, wh_id, key_hash)

    def _bump_webhook_failure(self, wh_id: str, deactivate_after: int = 20) -> None:
        self._execute(
            "UPDATE webhooks SET failure_count = failure_count + 1, "
            "active = CASE WHEN failure_count + 1 >= ? THEN 0 ELSE 1 END WHERE id = ?",
            (deactivate_after, wh_id), commit=True,
        )

    async def bump_webhook_failure(self, wh_id: str) -> None:
        await self._run(self._bump_webhook_failure, wh_id)

    async def reset_webhook_failures(self, wh_id: str) -> None:
        self._execute("UPDATE webhooks SET failure_count = 0 WHERE id = ?", (wh_id,), commit=True)

    # -- Feed-Events (Atom) --------------------------------------------------
    def _add_feed_event(self, event_uid: str, title: str, summary: str, link: str, severity: float) -> bool:
        try:
            self._execute(
                "INSERT INTO feed_events (event_uid, title, summary, link, severity, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (event_uid, title, summary, link, severity, int(time.time())), commit=True,
            )
            return True
        except sqlite3.IntegrityError:
            return False

    async def add_feed_event(self, event_uid: str, title: str, summary: str, link: str, severity: float) -> bool:
        """False = Duplicate (event_uid UNIQUE)."""
        return await self._run(self._add_feed_event, event_uid, title, summary, link, severity)

    def add_feed_event_sync(self, event_uid: str, title: str, summary: str, link: str, severity: float) -> bool:
        """Sync-Variante (z.B. Snapshot-Injektion im Test-Kontext ohne Event-Loop)."""
        return self._add_feed_event(event_uid, title, summary, link, severity)

    def _list_feed_events(self, limit: int) -> list[dict]:
        rows = self._execute(
            "SELECT * FROM feed_events ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    async def list_feed_events(self, limit: int = 50) -> list[dict]:
        return await self._run(self._list_feed_events, limit)

    # -- Counts fuer /status ---------------------------------------------------
    def _counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for table in ("api_keys", "used_payments", "webhooks", "feed_events"):
            row = self._execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
            out[table] = int(row["c"])
        return out

    async def counts(self) -> dict[str, int]:
        return await self._run(self._counts)

    def close(self) -> None:
        with self._lock:
            self._conn.commit()
            self._conn.close()


# ---------------------------------------------------------------------------
_instance: Optional[Database] = None


def init_database(path: Path) -> Database:
    global _instance
    if _instance is not None:
        _instance.close()
    _instance = Database(path)
    LOGGER.info("SQLite (WAL) initialisiert: %s", path)
    return _instance


def get_database() -> Database:
    """Lazy Auto-Init mit Settings-Pfad (idempotent)."""
    global _instance
    if _instance is None:
        _instance = Database(get_settings().db_path)
        LOGGER.info("SQLite (WAL) lazy-initialisiert: %s", _instance._path)
    return _instance


def reset_database() -> None:
    """Nur fuer Tests/Self-Test: Instanz verwerfen (naechster Zugriff re-initialisiert)."""
    global _instance
    if _instance is not None:
        try:
            _instance.close()
        except sqlite3.Error:
            pass
        _instance = None
