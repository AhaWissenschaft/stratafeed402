"""Fail-Closed PayPal Orders v2 Async Client.

Nur aktiv, wenn PAYPAL_CLIENT_ID UND PAYPAL_CLIENT_SECRET gesetzt sind
(Boot-Time Capability Detection). Serverseitige Pruefung von
status == "COMPLETED", Waehrung EUR und exaktem Paketbetrag liegt im Router.
"""
from __future__ import annotations

import logging
from typing import Optional

import httpx

from app.config import get_settings
from app.models import PACKAGES

LOGGER = logging.getLogger("stratafeed402.paypal")


class PayPalNotConfigured(Exception):
    """Fail-Closed: ohne Credentials wird PayPal nie angefasst."""


class PayPalClient:
    def __init__(self) -> None:
        settings = get_settings()
        if not settings.paypal_active:
            raise PayPalNotConfigured("PAYPAL_CLIENT_ID / PAYPAL_CLIENT_SECRET nicht gesetzt")
        self.base = settings.paypal_api_base
        self._token: Optional[str] = None

    async def _access_token(self, client: httpx.AsyncClient) -> str:
        if self._token:
            return self._token
        settings = get_settings()
        resp = await client.post(
            f"{self.base}/v1/oauth2/token",
            data={"grant_type": "client_credentials"},
            auth=(settings.paypal_client_id, settings.paypal_client_secret),
        )
        resp.raise_for_status()
        self._token = resp.json().get("access_token")
        if not self._token:
            raise ValueError("paypal: access_token fehlt in Antwort")
        return self._token

    async def create_order(self, package_id: str) -> dict:
        package = PACKAGES[package_id]
        async with httpx.AsyncClient(timeout=10.0) as client:
            token = await self._access_token(client)
            resp = await client.post(
                f"{self.base}/v2/checkout/orders",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={
                    "intent": "CAPTURE",
                    "purchase_units": [{
                        "reference_id": package_id,
                        "amount": {"currency_code": "EUR", "value": package["price_eur"]},
                        "description": f"StrataFeed402 {package_id}: {package['credits']} API credits",
                    }],
                },
            )
            resp.raise_for_status()
            order = resp.json()
        approve_url = None
        for link in order.get("links") or []:
            if link.get("rel") == "approve":
                approve_url = link.get("href")
                break
        return {"order_id": order["id"], "approve_url": approve_url, "status": order.get("status")}

    async def capture_order(self, order_id: str) -> dict:
        async with httpx.AsyncClient(timeout=10.0) as client:
            token = await self._access_token(client)
            resp = await client.post(
                f"{self.base}/v2/checkout/orders/{order_id}/capture",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    def validate_capture(captured: dict, package_id: str) -> tuple[bool, str, float]:
        """Strikte Pruefung: COMPLETED + EUR + exakter Paketbetrag."""
        package = PACKAGES[package_id]
        if captured.get("status") != "COMPLETED":
            return False, f"order status {captured.get('status')} != COMPLETED", 0.0
        for unit in captured.get("purchase_units") or []:
            for capture in unit.get("payments", {}).get("captures") or []:
                amount = capture.get("amount") or {}
                if amount.get("currency_code") != "EUR":
                    return False, f"currency {amount.get('currency_code')} != EUR", 0.0
                try:
                    value = float(amount.get("value") or 0)
                except (TypeError, ValueError):
                    return False, "invalid amount value", 0.0
                expected = float(package["price_eur"])
                if abs(value - expected) > 0.005:
                    return False, f"amount {value} EUR != expected {expected} EUR", value
                return True, "captured", value
        return False, "no capture found in order", 0.0
