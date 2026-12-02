import unittest
from unittest.mock import patch

import httpx

from app.models import APIProvider
from app.provider_connector import (
    decrypt_secret,
    encrypt_secret,
    test_connection,
    validate_provider_urls,
    verify_transaction,
)


def provider(**overrides):
    values = dict(
        id=1, slug="mock-bank", name="Mock Bank", provider_type="bank",
        base_url="https://mock-provider.example", verification_endpoint="/verify",
        token_endpoint=None, auth_type="none", api_key_header="X-API-Key",
        request_method="POST", request_format="JSON",
        request_mapping={"reference": "transactionId", "amount": "amount"},
        response_mapping={"status": "result.status", "reference": "result.reference", "amount": "result.amount"},
        timeout_seconds=5, active=True,
    )
    values.update(overrides)
    return APIProvider(**values)


class ProviderConnectorTests(unittest.TestCase):
    def test_credentials_are_encrypted_and_round_trip(self):
        encrypted = encrypt_secret("test-secret")
        self.assertNotEqual(encrypted, "test-secret")
        self.assertEqual(decrypt_secret(encrypted), "test-secret")

    def test_urls_require_public_https_and_relative_path(self):
        with self.assertRaises(ValueError):
            validate_provider_urls("http://provider.example", "/verify")
        with self.assertRaises(ValueError):
            validate_provider_urls("https://127.0.0.1", "/verify")
        with self.assertRaises(ValueError):
            validate_provider_urls("https://provider.example", "//attacker.example/verify")
        with patch("app.provider_connector.socket.getaddrinfo", return_value=[]):
            validate_provider_urls("https://public-provider.example", "/v1/verify")

    def test_only_explicit_provider_result_can_be_verified(self):
        api = provider()
        valid = httpx.Response(200, json={"result": {"status": "completed", "reference": "REF-1", "amount": 250}})
        with patch("app.provider_connector._send", return_value=valid):
            result = verify_transaction(api, None, reference="REF-1", amount=250)
        self.assertEqual(result.status, "verified")

        mismatch = httpx.Response(200, json={"result": {"status": "completed", "reference": "OTHER", "amount": 250}})
        with patch("app.provider_connector._send", return_value=mismatch):
            result = verify_transaction(api, None, reference="REF-1", amount=250)
        self.assertEqual(result.status, "not_verified")

        unrecognized = httpx.Response(200, json={"message": "OK"})
        with patch("app.provider_connector._send", return_value=unrecognized):
            result = verify_transaction(api, None, reference="REF-1", amount=250)
        self.assertEqual(result.status, "unable_to_verify")

    def test_pending_and_connection_test_never_claim_transaction_verified(self):
        api = provider()
        pending = httpx.Response(200, json={"result": {"status": "pending"}})
        with patch("app.provider_connector._send", return_value=pending):
            result = verify_transaction(api, None, reference="REF-1")
        self.assertEqual(result.status, "pending")

        endpoint_reply = httpx.Response(200, json={"result": {"status": "not_found"}})
        with patch("app.provider_connector._send", return_value=endpoint_reply):
            status, _, message = test_connection(api, None)
        self.assertEqual(status, "reachable")
        self.assertIn("does not verify a transaction", message)

    def test_bad_credentials_and_timeouts_are_distinguished(self):
        api = provider()
        denied = httpx.Response(401, json={"error": "unauthorized"})
        with patch("app.provider_connector._send", return_value=denied):
            status, _, _ = test_connection(api, None)
        self.assertEqual(status, "authentication_failed")
        with patch("app.provider_connector._send", side_effect=httpx.TimeoutException("timeout")):
            status, _, _ = test_connection(api, None)
        self.assertEqual(status, "timeout")


if __name__ == "__main__":
    unittest.main()
