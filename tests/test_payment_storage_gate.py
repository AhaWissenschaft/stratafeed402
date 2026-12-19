import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.config import Settings
from app.payments import x402
from app.routers.billing import _ensure_persistent_storage


VALID_EVM = "0x" + "1" * 40


class PaymentStorageGateTests(unittest.TestCase):
    def test_payment_rails_require_explicit_persistent_storage_confirmation(self):
        ephemeral = Settings(
            evm_receiver_address=VALID_EVM,
            persistent_storage_confirmed=False,
        )
        durable = Settings(
            evm_receiver_address=VALID_EVM,
            persistent_storage_confirmed=True,
        )
        self.assertFalse(ephemeral.payment_rails_configured)
        self.assertTrue(durable.payment_rails_configured)

    def test_unconfirmed_storage_does_not_advertise_payment_rails(self):
        settings = Settings(
            evm_receiver_address=VALID_EVM,
            persistent_storage_confirmed=False,
        )
        with patch("app.payments.x402.get_settings", return_value=settings):
            self.assertEqual(x402.build_accepts(50_000), [])
            self.assertEqual(x402.build_x402_accepts("anomalies_live"), [])

    def test_payment_gate_fails_closed_before_any_payment_attempt(self):
        settings = Settings(
            evm_receiver_address=VALID_EVM,
            persistent_storage_confirmed=False,
        )
        with patch("app.payments.x402.get_settings", return_value=settings):
            with self.assertRaises(HTTPException) as raised:
                x402.ensure_rails_configured()
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(
            raised.exception.detail["error"],
            "PERSISTENT_STORAGE_NOT_CONFIRMED",
        )

    def test_billing_provisioning_fails_closed_without_durable_storage(self):
        settings = Settings(
            evm_receiver_address=VALID_EVM,
            persistent_storage_confirmed=False,
        )
        with patch("app.routers.billing.get_settings", return_value=settings):
            with self.assertRaises(HTTPException) as raised:
                _ensure_persistent_storage()
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(
            raised.exception.detail["error"],
            "PERSISTENT_STORAGE_NOT_CONFIRMED",
        )

    def test_confirmed_storage_still_requires_a_valid_receiver(self):
        settings = Settings(
            persistent_storage_confirmed=True,
            evm_receiver_address="invalid",
            solana_receiver_address="invalid",
        )
        with patch("app.payments.x402.get_settings", return_value=settings):
            with self.assertRaises(HTTPException) as raised:
                x402.ensure_rails_configured()
        self.assertEqual(raised.exception.detail["error"], "PAYMENT_RAILS_NOT_CONFIGURED")


if __name__ == "__main__":
    unittest.main()
