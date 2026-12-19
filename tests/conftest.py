"""pytest-Fixtures: isolierte Umgebung pro Test (Temp-DB, deaktivierter Poller,
konfigurierte Empfaenger, zurueckgesetzter Engine-State)."""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

TEST_EVM_RECEIVER = "0x1234567890abcdef1234567890abcdef12345678"
TEST_SOLANA_RECEIVER = "TestSoLReceiver23456789ABCDEFGHJKLMNPQRSTUVW"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Pro Test: frische Settings, frische Temp-SQLite, leerer Engine-State."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("STRATAFEED_DISABLE_POLLER", "1")
    monkeypatch.setenv("EVM_RECEIVER_ADDRESS", TEST_EVM_RECEIVER)
    monkeypatch.setenv("SOLANA_RECEIVER_ADDRESS", TEST_SOLANA_RECEIVER)
    # Test database lives in isolated tmp_path for the full test duration.
    monkeypatch.setenv("PERSISTENT_STORAGE_CONFIRMED", "true")
    monkeypatch.setenv("WARMUP_SEC", "300")
    monkeypatch.setenv("X402_FACILITATOR_URL", "http://127.0.0.1:9")
    monkeypatch.delenv("PAYPAL_CLIENT_ID", raising=False)
    monkeypatch.delenv("PAYPAL_CLIENT_SECRET", raising=False)

    from app import db as db_module
    from app.config import get_settings
    from app.engine import worker

    get_settings.cache_clear()
    db_module.reset_database()
    worker.reset_engine_state()
    yield
    get_settings.cache_clear()
    db_module.reset_database()
    worker.reset_engine_state()


@pytest.fixture()
def client():
    from app.main import app
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def seeded(client):
    """Injiziert den deterministischen Demo-Snapshot (4 Anomalien, Rang #3 = negrisk)."""
    from app.engine import worker
    from app.engine.synthetic import build_demo_snapshot
    worker.inject_snapshot(build_demo_snapshot())
    return worker.get_snapshot()


@pytest.fixture()
def api_key(client):
    """Legt direkt einen 500-Credit-Key an und liefert (key, key_hash)."""
    import time as _time

    from app import db as db_module
    from app.security import generate_api_key, hash_api_key

    key = generate_api_key()
    key_hash = hash_api_key(key)
    db_module.get_database().insert_api_key_sync(key_hash, 500, "starter_500", int(_time.time()) + 86400)
    return key
