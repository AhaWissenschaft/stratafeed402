"""Strikte Pydantic-v2-Schemas fuer Telemetrie, x402, Billing und Webhooks."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

PackageId = Literal["starter_500", "pro_2500"]
Side = Literal["buy", "sell"]


# -- Oeffentliche Endpoints ------------------------------------------------
class CheckUrlRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=512)


class CheckUrlResponse(BaseModel):
    url: str
    venue: Optional[str] = None
    ref: Optional[str] = None
    status: Literal["GREEN", "YELLOW", "RED", "NOT_FOUND"] = "GREEN"
    top_warning: Optional[str] = None
    event_id: Optional[str] = None
    share_url: Optional[str] = None
    details_hint: Optional[str] = None


# -- Bezahlte Telemetrie ----------------------------------------------------
class ImpactRequest(BaseModel):
    market_key: str = Field(..., min_length=3, max_length=128)
    side: Side = "buy"
    size_usd: float = Field(..., gt=0, le=1_000_000)


# -- x402 / Payment ----------------------------------------------------------
class AcceptRail(BaseModel):
    scheme: str = "exact"
    network: str
    amount: str
    asset: str
    payTo: str
    maxTimeoutSeconds: int = 60
    resource: str
    description: str = ""
    mimeType: str = "application/json"
    extra: dict = Field(default_factory=dict)


class PaymentRequiredResource(BaseModel):
    url: str
    description: str = ""
    mimeType: str = "application/json"


class PaymentRequiredBody(BaseModel):
    x402Version: int = 2
    error: str = "Payment Required"
    resource: Optional[PaymentRequiredResource] = None
    accepts: list[AcceptRail] = Field(default_factory=list)
    extensions: dict = Field(default_factory=dict)


class PaymentUnavailableBody(BaseModel):
    error: str = "SNAPSHOT_STALE"
    message: str = "No fresh upstream snapshot available. You will never be charged while upstream is down."


# -- Billing ------------------------------------------------------------------
class ProvisionRequest(BaseModel):
    package: PackageId
    network: Literal["base", "solana"]
    tx_ref: str = Field(..., min_length=10, max_length=128)


class ApiKeyIssued(BaseModel):
    api_key: str
    package: str
    network: str
    credits: int
    expires_at: int
    verified_amount_micro: int
    note: str = "Store this key now - it is shown exactly once."


class PayPalCreateRequest(BaseModel):
    package: PackageId


class PayPalCaptureRequest(BaseModel):
    order_id: str = Field(..., min_length=5, max_length=64)
    package: PackageId


# -- Webhooks ------------------------------------------------------------------
class WebhookCreateRequest(BaseModel):
    target_url: str = Field(..., max_length=512)
    min_severity: float = Field(3.0, ge=0.0, le=100.0)


class WebhookCreated(BaseModel):
    id: str
    target_url: str
    min_severity: float
    secret: str
    signature_header: str = "X-StrataFeed-Signature"
    algorithm: str = "hmac-sha256"


# -- Pakete (Preise) --------------------------------------------------------------
class PackageInfo(BaseModel):
    id: PackageId
    credits: int
    price_usdc: str
    price_eur: str
    validity_days: int


PACKAGES: dict[str, dict] = {
    "starter_500": {"credits": 500, "price_usdc": "2.00", "price_micro_usdc": 2_000_000, "price_eur": "2.49", "validity_days": 30},
    "pro_2500": {"credits": 2500, "price_usdc": "8.00", "price_micro_usdc": 8_000_000, "price_eur": "8.99", "validity_days": 30},
}
