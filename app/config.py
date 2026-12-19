"""Pydantic-Settings, Boot-Time Capability Detection und DATA_DIR-Fallback.

Alle URLs sind nackter Klartext (keine Markdown-Verlinkung).
"""
from __future__ import annotations

import logging
import re
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import PrivateAttr
from pydantic_settings import BaseSettings, SettingsConfigDict

LOGGER = logging.getLogger("stratafeed402.config")

# Chain-Konstanten (Base Mainnet + Solana Mainnet, USDC, CAIP-2)
BASE_CHAIN_ID = 8453
BASE_NETWORK = "eip155:8453"
BASE_USDC_CONTRACT = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
BASE_BUILDER_CODE = "bc_wm53pxng"
ERC8021_DATA_SUFFIX = "0x62635f776d353370786e670b0080218021802180218021802180218021"
SOLANA_NETWORK = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
SOLANA_USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
DEFAULT_SOLANA_FEE_PAYER = "CjNFTjvBhbJJd2B5ePPMHRLx1ELZpa8dwQgGL727eKww"
USDC_DECIMALS = 6

# Upstream-APIs (Klartext)
POLYMARKET_GAMMA_URL = "https://gamma-api.polymarket.com/events"
POLYMARKET_CLOB_BOOKS_URL = "https://clob.polymarket.com/books"
KALSHI_MARKETS_URL = "https://api.elections.kalshi.com/trade-api/v2/markets"
KALSHI_ORDERBOOK_URL = "https://api.elections.kalshi.com/trade-api/v2/markets/{ticker}/orderbook"

_EVM_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_SOL_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

_FALLBACK_DATA_DIR = "/tmp/stratafeed_data"


class Settings(BaseSettings):
    """Alle Umgebungsvariablen, Zero-Config-faehig mit Defaults."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Payment remains fail-closed until DATA_DIR is backed by a durable volume.
    persistent_storage_confirmed: bool = False

    # Zero-Custody-Empfaenger (KEINE Private Keys)
    evm_receiver_address: str = ""
    solana_receiver_address: str = ""

    # PayPal Orders v2 (fail-closed: nur aktiv wenn BEIDE gesetzt)
    paypal_client_id: str = ""
    paypal_client_secret: str = ""
    paypal_mode: str = "live"

    x402_facilitator_url: str = "https://facilitator.payai.network"
    public_base_url: str = "http://localhost:8000"
    data_dir: str = "./data"
    signing_secret: str = ""
    poll_interval_sec: int = 45
    max_events_per_venue: int = 50
    max_stale_sec: int = 300
    warmup_sec: int = 300
    max_tx_age_sec: int = 3600
    max_sse_clients: int = 25
    base_rpc_url: str = "https://mainnet.base.org"
    solana_rpc_url: str = "https://api.mainnet-beta.solana.com"
    web_sub_hub_url: str = "https://pubsubhubbub.appspot.com/"
    log_level: str = "INFO"
    stratafeed_disable_poller: bool = False

    _resolved_data_dir: Optional[Path] = PrivateAttr(default=None)

    # ------------------------------------------------------------------
    @property
    def paypal_active(self) -> bool:
        """Boot-Time Capability Detection: PayPal nur bei vollen Credentials."""
        return bool(self.paypal_client_id.strip() and self.paypal_client_secret.strip())

    @property
    def valid_evm_receiver(self) -> str:
        return self.evm_receiver_address if _EVM_RE.match(self.evm_receiver_address or "") else ""

    @property
    def valid_solana_receiver(self) -> str:
        return self.solana_receiver_address if _SOL_RE.match(self.solana_receiver_address or "") else ""

    @property
    def payment_rails_configured(self) -> bool:
        # Payment replay protection and customer credits require durable storage.
        return bool(
            self.persistent_storage_confirmed
            and (self.valid_evm_receiver or self.valid_solana_receiver)
        )

    @property
    def paypal_api_base(self) -> str:
        return "https://api-m.paypal.com" if self.paypal_mode.lower() != "sandbox" else "https://api-m.sandbox.paypal.com"

    @property
    def resolved_data_dir(self) -> Path:
        """Schreibbares DATA_DIR mit fail-safe Fallback auf /tmp/stratafeed_data."""
        if self._resolved_data_dir is None:
            candidate = Path(self.data_dir)
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                probe = candidate / ".write_probe"
                probe.write_text("ok", encoding="utf-8")
                probe.unlink(missing_ok=True)
                self._resolved_data_dir = candidate
            except OSError as exc:
                fallback = Path(tempfile.gettempdir()) / "stratafeed_data"
                LOGGER.warning(
                    "DATA_DIR '%s' ist nicht beschreibbar (%s) - fail-safe Fallback auf %s",
                    self.data_dir, exc, fallback,
                )
                fallback.mkdir(parents=True, exist_ok=True)
                self._resolved_data_dir = fallback
        return self._resolved_data_dir

    @property
    def db_path(self) -> Path:
        return self.resolved_data_dir / "stratafeed402.db"


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    configure_logging(settings.log_level)
    if not settings.persistent_storage_confirmed:
        LOGGER.warning(
            "Persistente Speicherung nicht bestaetigt - bezahlte Endpoints bleiben fail-closed "
            "(PERSISTENT_STORAGE_CONFIRMED=true erst nach Volume-/Restore-Nachweis setzen)."
        )
    elif not settings.payment_rails_configured:
        LOGGER.warning(
            "Keine gueltige Empfaenger-Adresse konfiguriert - bezahlte Endpoints antworten 503."
        )
    return settings
