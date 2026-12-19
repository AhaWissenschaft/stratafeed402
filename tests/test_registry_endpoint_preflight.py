import io
import json
import unittest
from unittest import mock

from scripts.check_registry_endpoint import verify_public_endpoint


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.payload


class RegistryEndpointPreflightTests(unittest.TestCase):
    def test_requires_https_without_embedded_credentials_or_query(self):
        for url in (
            "http://example.com",
            "https://user:pass@example.com",
            "https://example.com?token=secret",
            "https://example.com#fragment",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                verify_public_endpoint(url)

    def test_requires_health_ok_and_valid_x402_discovery(self):
        responses = [
            FakeResponse(200, json.dumps({"ok": True, "service": "stratafeed402"}).encode()),
            FakeResponse(200, json.dumps({"x402Version": 2}).encode()),
        ]
        seen = []

        def opener(request, timeout):
            seen.append((request.full_url, timeout))
            return responses.pop(0)

        verified = verify_public_endpoint("https://example.com/", opener=opener)
        self.assertEqual(verified, ("/health", "/.well-known/x402.json"))
        self.assertEqual(
            [url for url, _timeout in seen],
            [
                "https://example.com/health",
                "https://example.com/.well-known/x402.json",
            ],
        )
        self.assertTrue(all(timeout == 15 for _url, timeout in seen))

    def test_rejects_suspended_or_non_ok_health_endpoint(self):
        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            verify_public_endpoint(
                "https://example.com",
                opener=lambda *_args, **_kwargs: FakeResponse(503, b"Service Suspended"),
            )

        with self.assertRaisesRegex(RuntimeError, "ok=true"):
            verify_public_endpoint(
                "https://example.com",
                opener=lambda *_args, **_kwargs: FakeResponse(200, b'{"ok": false}'),
            )

    def test_rejects_invalid_discovery_document(self):
        responses = [
            FakeResponse(200, b'{"ok": true}'),
            FakeResponse(200, b"<html>not json</html>"),
        ]
        def opener(*_args, **_kwargs):
            return responses.pop(0)

        with self.assertRaisesRegex(RuntimeError, "invalid JSON"):
            verify_public_endpoint("https://example.com", opener=opener)


if __name__ == "__main__":
    unittest.main()
