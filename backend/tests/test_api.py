import os
import smtplib
import tempfile
import unittest
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_test_directory = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_test_directory.name, 'test.db').as_posix()}"
os.environ["JWT_SECRET"] = "test-only-secret-with-more-than-32-characters"
os.environ["ADMIN_EMAILS"] = "admin@example.com"

from fastapi.testclient import TestClient

from app.database import engine
from app.main import app


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()
        engine.dispose()
        _test_directory.cleanup()

    def register(self, email: str, password: str = "safe-password-123") -> str:
        response = self.client.post(
            "/auth/register", json={"email": email, "password": password}
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["access_token"]

    def test_ai_uses_groq_when_configured(self) -> None:
        from app.main import _get_ai_response

        with (
            patch("app.main.settings", SimpleNamespace(groq_api_key="test-key")),
            patch(
                "app.main._ask_groq",
                new_callable=AsyncMock,
                return_value="Stay safe.",
            ) as ask_groq,
        ):
            response = asyncio.run(_get_ai_response("Check a payment"))

        self.assertEqual(response, "Stay safe.")
        ask_groq.assert_awaited_once_with("Check a payment")

    def test_ai_requires_a_groq_key(self) -> None:
        from fastapi import HTTPException
        from app.main import _get_ai_response

        with (
            patch("app.main.settings", SimpleNamespace(groq_api_key=None)),
            patch("app.main._ask_groq", new_callable=AsyncMock) as ask_groq,
            self.assertRaises(HTTPException) as raised,
        ):
            asyncio.run(_get_ai_response("Check a payment"))

        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("GROQ_API_KEY", raised.exception.detail)
        ask_groq.assert_not_awaited()

    def test_health_and_registration(self) -> None:
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})
        token = self.register("user@example.com")
        response = self.client.get(
            "/auth/me", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["role"], "user")

    def test_sms_rules_are_persisted_and_duplicate_submission_is_idempotent(self) -> None:
        token = self.register("sms-rules@example.com")
        headers = {"Authorization": f"Bearer {token}"}
        body = {
            "sender": "Unknown Sender",
            "body": "Urgent! Share your OTP at https://bit.ly/payment",
            "received_at": "2026-12-02T12:30:00Z",
        }
        first = self.client.post("/transactions/sms", headers=headers, json=body)
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(first.json()["risk_level"], "high")
        triggered = first.json()["verification_details"]["triggered_rules"]
        self.assertEqual({rule["rule_id"] for rule in triggered}, {"R09", "R10", "R12"})

        duplicate = self.client.post("/transactions/sms", headers=headers, json=body)
        self.assertEqual(duplicate.status_code, 201, duplicate.text)
        self.assertEqual(duplicate.json()["id"], first.json()["id"])
        history = self.client.get("/transactions", headers=headers)
        sms_events = [item for item in history.json() if item["kind"] == "sms"]
        self.assertEqual(len(sms_events), 1)

    def test_velocity_failed_attempt_duplicate_reference_and_receipt_validation_rules(self) -> None:
        from app.cheki import ChekiResult

        token = self.register("db-rule-counts@example.com")
        headers = {"Authorization": f"Bearer {token}"}
        transfer = {
            "amount": 100,
            "hour": 12,
            "account_age_days": 100,
            "transactions_24h": 0,
        }
        for _ in range(10):
            response = self.client.post("/transactions/score", headers=headers, json=transfer)
            self.assertEqual(response.status_code, 201, response.text)
        eleventh = self.client.post("/transactions/score", headers=headers, json=transfer)
        self.assertIn("R07", {rule["rule_id"] for rule in eleventh.json()["verification_details"]["triggered_rules"]})

        failed_result = ChekiResult(False, False, True, 100, {}, ["Provider did not confirm the payment."])
        with patch("app.main.verify_with_cheki", return_value=failed_result):
            for index in range(3):
                failed = self.client.post(
                    "/transactions/verify", headers=headers,
                    json={"bank": "cbe", "reference": f"FAILED-{index}"},
                )
                self.assertEqual(failed.status_code, 201, failed.text)
            fourth = self.client.post(
                "/transactions/verify", headers=headers,
                json={"bank": "cbe", "reference": "FAILED-FOURTH"},
            )
        self.assertIn("R20", {rule["rule_id"] for rule in fourth.json()["verification_details"]["triggered_rules"]})

        verified_result = ChekiResult(True, False, True, 500, {}, ["Confirmed."])
        with patch("app.main.verify_with_cheki", return_value=verified_result):
            first = self.client.post("/transactions/verify", headers=headers,
                                     json={"bank": "cbe", "reference": "DUPLICATE-REF", "amount": 500})
            duplicate = self.client.post("/transactions/verify", headers=headers,
                                         json={"bank": "cbe", "reference": "DUPLICATE-REF", "amount": 450})
            incomplete = self.client.post("/transactions/verify", headers=headers,
                                          json={"bank": "cbe", "amount": 500})
        self.assertEqual(first.status_code, 201)
        duplicate_rules = {rule["rule_id"] for rule in duplicate.json()["verification_details"]["triggered_rules"]}
        self.assertIn("R04", duplicate_rules)
        self.assertIn("R16", duplicate_rules)
        self.assertIn("R17", {rule["rule_id"] for rule in incomplete.json()["verification_details"]["triggered_rules"]})

    def test_admin_provider_registry_secrets_connector_and_verification_history(self) -> None:
        from dataclasses import replace
        from app.provider_connector import ConnectorResult
        from app.config import settings as current_settings

        with patch("app.main.settings", replace(current_settings, admin_emails=frozenset({"api-provider-admin@example.com"}))):
            admin_token = self.register("api-provider-admin@example.com")
        user_token = self.register("dynamic-provider-user@example.com")
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        user_headers = {"Authorization": f"Bearer {user_token}"}
        body = {
            "name": "Mock Bank",
            "provider_type": "bank",
            "base_url": "https://mock-provider.example",
            "verification_endpoint": "/v1/verify",
            "api_key": "private-test-key",
            "auth_type": "api_key",
            "api_key_header": "X-Test-Key",
            "request_method": "POST",
            "request_format": "JSON",
            "request_mapping": {"reference": "transactionId", "amount": "amount"},
            "response_mapping": {"status": "status", "reference": "reference", "amount": "amount"},
            "timeout_seconds": 5,
            "active": True,
        }
        forbidden = self.client.post("/admin/api-providers", headers=user_headers, json=body)
        self.assertEqual(forbidden.status_code, 403)
        created = self.client.post("/admin/api-providers", headers=admin_headers, json=body)
        self.assertEqual(created.status_code, 201, created.text)
        provider = created.json()
        self.assertEqual(provider["slug"], "mock-bank")
        self.assertTrue(provider["has_api_key"])
        self.assertNotIn("private-test-key", created.text)

        from app.database import SessionLocal
        from app.models import APIProvider, ProviderCredential
        with SessionLocal() as db:
            item = db.get(APIProvider, provider["id"])
            credential = db.query(ProviderCredential).filter_by(provider_id=item.id).one()
            self.assertNotEqual(credential.api_key_encrypted, "private-test-key")

        available = self.client.get("/providers/available")
        self.assertIn("mock-bank", [item["id"] for item in available.json()])
        with patch("app.main.test_provider_connection", return_value=("reachable", 200, "Endpoint responded; transaction not checked.")):
            tested = self.client.post(f"/admin/api-providers/{provider['id']}/test", headers=admin_headers)
        self.assertEqual(tested.json()["status"], "reachable")
        refreshed = self.client.get("/admin/api-providers", headers=admin_headers).json()[0]
        self.assertEqual(refreshed["connection_status"], "reachable_unverified")

        with patch("app.main.verify_provider_transaction", return_value=ConnectorResult(
            "verified", 200, 100, {"provider_reference": "DYNAMIC-1"}, "Provider confirmed the transaction."
        )) as verify:
            result = self.client.post("/transactions/verify", headers=user_headers, json={
                "bank": "mock-bank", "reference": "DYNAMIC-1", "amount": 100,
            })
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(result.json()["verification_status"], "verified")
        verify.assert_called_once()
        history = self.client.get("/admin/api-verifications?provider_id=" + str(provider["id"]), headers=admin_headers)
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(history.json()[0]["status"], "verified")

    def test_bank_provider_defaults_are_independent_and_cheki_results_are_saved(self) -> None:
        from dataclasses import replace
        from app.cheki import ChekiResult
        from app.config import settings as current_settings

        with patch(
            "app.main.settings",
            replace(
                current_settings,
                admin_emails=frozenset({"bank-config-admin@example.com"}),
            ),
        ):
            admin_token = self.register("bank-config-admin@example.com")
        user_token = self.register("bank-config-user@example.com")
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        user_headers = {"Authorization": f"Bearer {user_token}"}

        configs_response = self.client.get(
            "/admin/bank-provider-configs", headers=admin_headers
        )
        self.assertEqual(configs_response.status_code, 200, configs_response.text)
        configs = configs_response.json()
        self.assertEqual(len(configs), 8)
        self.assertEqual(
            {item["bank_slug"] for item in configs},
            {"cbe", "awash", "dashen", "boa", "wegagen", "hibret", "nib", "zemen"},
        )
        self.assertTrue(all(item["temporary_provider"] for item in configs))
        cheki_id = configs[0]["provider_id"]
        self.assertTrue(all(item["provider_id"] == cheki_id for item in configs))

        with patch(
            "app.main.verify_with_cheki",
            return_value=ChekiResult(
                True, False, False, 120, {"receiverName": "TEST"}, ["Confirmed."]
            ),
        ) as verify:
            result = self.client.post(
                "/transactions/verify",
                headers=user_headers,
                json={"bank": "cbe", "reference": "CBE-DEFAULT", "amount": 120},
            )
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(result.json()["verification_status"], "verified")
        self.assertEqual(
            result.json()["verification_details"]["provider_name"],
            "Cheki (Temporary Provider)",
        )
        verify.assert_called_once_with(
            "cbe", "CBE-DEFAULT", account_number=None, phone_number=None, qr_data=None
        )

        created = self.client.post(
            "/admin/api-providers",
            headers=admin_headers,
            json={
                "name": "CBE Official API",
                "provider_type": "bank",
                "base_url": "https://cbe-provider.example",
                "verification_endpoint": "/verify",
                "active": True,
                "response_mapping": {"status": "status"},
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        cbe = self.client.patch(
            "/admin/bank-provider-configs/cbe",
            headers=admin_headers,
            json={"provider_id": created.json()["id"], "enabled": True},
        )
        self.assertEqual(cbe.status_code, 200, cbe.text)
        self.assertEqual(cbe.json()["provider_type"], "official_bank_api")
        self.assertFalse(cbe.json()["temporary_provider"])
        config_history = self.client.get(
            "/admin/bank-provider-config-history?bank_slug=cbe",
            headers=admin_headers,
        )
        self.assertEqual(config_history.status_code, 200, config_history.text)
        self.assertEqual(
            config_history.json()[0]["previous_provider_name"],
            "Cheki (Temporary Provider)",
        )
        self.assertEqual(
            config_history.json()[0]["provider_name"], "CBE Official API"
        )
        refreshed = self.client.get(
            "/admin/bank-provider-configs", headers=admin_headers
        ).json()
        awash = next(item for item in refreshed if item["bank_slug"] == "awash")
        self.assertEqual(awash["provider_id"], cheki_id)
        self.assertTrue(awash["temporary_provider"])

        disabled = self.client.patch(
            "/admin/bank-provider-configs/awash",
            headers=admin_headers,
            json={"provider_id": cheki_id, "enabled": False},
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        choices = self.client.get("/banks/providers").json()
        self.assertNotIn("awash", {item["id"] for item in choices})
        for bank_slug in ("cbe", "awash"):
            self.client.patch(
                f"/admin/bank-provider-configs/{bank_slug}",
                headers=admin_headers,
                json={"provider_id": cheki_id, "enabled": True},
            )

    def test_admin_can_add_bank_name_provider_and_logo(self) -> None:
        import base64
        from dataclasses import replace

        from app.config import settings as current_settings
        from app.database import SessionLocal
        from app.main import BANK_LOGO_UPLOAD_DIR
        from app.models import BankBrand, BankProviderConfig
        from sqlalchemy import select

        with patch(
            "app.main.settings",
            replace(
                current_settings,
                admin_emails=frozenset({"bank-branding-admin@example.com"}),
            ),
        ):
            admin_token = self.register("bank-branding-admin@example.com")
        user_token = self.register("bank-branding-user@example.com")
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        user_headers = {"Authorization": f"Bearer {user_token}"}
        existing = self.client.get(
            "/admin/bank-provider-configs", headers=admin_headers
        )
        self.assertEqual(existing.status_code, 200, existing.text)
        provider_id = existing.json()[0]["provider_id"]
        create_body = {
            "bank_slug": "test-regional-bank",
            "bank_name": "Test Regional Bank",
            "provider_id": provider_id,
            "enabled": True,
        }

        forbidden = self.client.post(
            "/admin/bank-provider-configs",
            headers=user_headers,
            json=create_body,
        )
        self.assertEqual(forbidden.status_code, 403)
        created = self.client.post(
            "/admin/bank-provider-configs",
            headers=admin_headers,
            json=create_body,
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["bank_name"], "Test Regional Bank")
        duplicate = self.client.post(
            "/admin/bank-provider-configs",
            headers=admin_headers,
            json=create_body,
        )
        self.assertEqual(duplicate.status_code, 409)

        updated = self.client.patch(
            "/admin/bank-provider-configs/test-regional-bank",
            headers=admin_headers,
            json={
                "provider_id": provider_id,
                "enabled": True,
                "bank_name": "Updated Regional Bank",
            },
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["bank_name"], "Updated Regional Bank")

        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jN9sAAAAASUVORK5CYII="
        )
        try:
            uploaded = self.client.post(
                "/admin/bank-provider-configs/test-regional-bank/logo",
                headers=admin_headers,
                files={"logo_file": ("bank.png", png, "image/png")},
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            logo_url = uploaded.json()["logo_url"]
            saved_logo = Path(BANK_LOGO_UPLOAD_DIR, logo_url.rsplit("/", 1)[-1])
            self.assertTrue(saved_logo.is_file())
            downloaded = self.client.get(logo_url)
            self.assertEqual(downloaded.status_code, 200, downloaded.text)

            public_banks = self.client.get("/banks/providers")
            self.assertEqual(public_banks.status_code, 200, public_banks.text)
            public_bank = next(
                item
                for item in public_banks.json()
                if item["id"] == "test-regional-bank"
            )
            self.assertEqual(public_bank["name"], "Updated Regional Bank")
            self.assertTrue(logo_url.startswith("/uploads/bank-logos/"))
        finally:
            if "saved_logo" in locals() and saved_logo.exists():
                saved_logo.unlink()
            with SessionLocal() as db:
                bank = db.scalar(
                    select(BankProviderConfig).where(
                        BankProviderConfig.bank_slug == "test-regional-bank"
                    )
                )
                if bank is not None:
                    db.delete(bank)
                brand = db.scalar(
                    select(BankBrand).where(
                        BankBrand.bank_slug == "test-regional-bank"
                    )
                )
                if brand is not None:
                    db.delete(brand)
                db.commit()

    def test_admin_can_add_bank_brand_without_provider(self) -> None:
        import base64
        from dataclasses import replace

        from app.config import settings as current_settings
        from app.database import SessionLocal
        from app.main import BANK_LOGO_UPLOAD_DIR
        from app.models import BankBrand, BankProviderConfig
        from sqlalchemy import select

        with patch(
            "app.main.settings",
            replace(
                current_settings,
                admin_emails=frozenset({"brand-only-admin@example.com"}),
            ),
        ):
            admin_token = self.register("brand-only-admin@example.com")
        user_token = self.register("brand-only-user@example.com")
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        user_headers = {"Authorization": f"Bearer {user_token}"}
        create_body = {
            "bank_slug": "brand-only-bank",
            "bank_name": "Brand Only Bank",
        }

        forbidden = self.client.post(
            "/admin/bank-brands", headers=user_headers, json=create_body
        )
        self.assertEqual(forbidden.status_code, 403)
        created = self.client.post(
            "/admin/bank-brands", headers=admin_headers, json=create_body
        )
        self.assertEqual(created.status_code, 201, created.text)

        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jN9sAAAAASUVORK5CYII="
        )
        saved_logo = None
        try:
            uploaded = self.client.post(
                "/admin/bank-brands/brand-only-bank/logo",
                headers=admin_headers,
                files={"logo_file": ("bank.png", png, "image/png")},
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            logo_url = uploaded.json()["logo_url"]
            saved_logo = Path(BANK_LOGO_UPLOAD_DIR, logo_url.rsplit("/", 1)[-1])
            self.assertTrue(saved_logo.is_file())

            updated = self.client.patch(
                "/admin/bank-brands/brand-only-bank",
                headers=admin_headers,
                json={"bank_name": "Updated Brand Only Bank"},
            )
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertEqual(updated.json()["bank_name"], "Updated Brand Only Bank")
            self.assertEqual(updated.json()["logo_url"], logo_url)

            brands = self.client.get("/banks/brands")
            self.assertEqual(brands.status_code, 200, brands.text)
            public_brand = next(
                item for item in brands.json() if item["bank_slug"] == "brand-only-bank"
            )
            self.assertEqual(
                public_brand["bank_name"], "Updated Brand Only Bank"
            )
            self.assertTrue(public_brand["logo_url"].startswith("/uploads/bank-logos/"))
            configs = self.client.get(
                "/admin/bank-provider-configs", headers=admin_headers
            )
            self.assertNotIn(
                "brand-only-bank",
                {item["bank_slug"] for item in configs.json()},
            )
            current_configs = self.client.get(
                "/admin/bank-provider-configs", headers=admin_headers
            )
            provider_id = current_configs.json()[0]["provider_id"]
            assigned = self.client.post(
                "/admin/bank-provider-configs",
                headers=admin_headers,
                json={
                    "bank_slug": "brand-only-bank",
                    "bank_name": "Updated Brand Only Bank",
                    "provider_id": provider_id,
                    "enabled": True,
                },
            )
            self.assertEqual(assigned.status_code, 201, assigned.text)
            choices = self.client.get("/banks/providers")
            self.assertIn(
                "brand-only-bank",
                {item["id"] for item in choices.json()},
            )
        finally:
            if saved_logo is not None and saved_logo.exists():
                saved_logo.unlink()
            with SessionLocal() as db:
                brand = db.scalar(
                    select(BankBrand).where(
                        BankBrand.bank_slug == "brand-only-bank"
                    )
                )
                config = db.scalar(
                    select(BankProviderConfig).where(
                        BankProviderConfig.bank_slug == "brand-only-bank"
                    )
                )
                if brand is not None:
                    db.delete(brand)
                if config is not None:
                    db.delete(config)
                db.commit()

    @patch("app.main.verify_with_cheki")
    def test_parsed_cheki_receipt_is_not_marked_verified(self, verify) -> None:
        from app.cheki import ChekiResult

        verify.return_value = ChekiResult(
            True,
            False,
            True,
            100,
            {"parsed": True},
            ["Receipt text was parsed but not confirmed by the bank."],
        )
        token = self.register("parsed-receipt@example.com")
        response = self.client.post(
            "/transactions/verify",
            headers={"Authorization": f"Bearer {token}"},
            json={"bank": "cbe", "reference": "PARSED-ONLY"},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["verification_status"], "unverified")
        self.assertEqual(
            response.json()["verification_details"]["verification_status"],
            "unable_to_verify",
        )

    @patch("app.main.verify_with_cheki")
    def test_geo_blocked_receipt_is_not_marked_verified(self, verify) -> None:
        from app.cheki import ChekiResult

        verify.return_value = ChekiResult(
            verified=False,
            decoded_only=False,
            parsed=False,
            amount=None,
            details={"fallbackUrl": "https://official.example/receipt"},
            reasons=["Provider is geo-blocked."],
        )
        token = self.register("receipt@example.com")
        response = self.client.post(
            "/transactions/verify",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "bank": "telebirr",
                "reference": "DET0SAMPLE",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        result = response.json()
        self.assertEqual(result["verification_status"], "unverified")
        self.assertGreaterEqual(result["risk_score"], 35)
        self.assertEqual(
            result["verification_details"]["fallbackUrl"],
            "https://official.example/receipt",
        )

    @patch("app.main.verify_with_cheki")
    def test_receipt_uses_cheki_amount_without_user_amount(self, verify) -> None:
        from app.cheki import ChekiResult

        verify.return_value = ChekiResult(
            verified=True,
            decoded_only=False,
            parsed=False,
            amount=1250.5,
            details={"senderName": "ABEBE", "receiverName": "TIGIST"},
            reasons=["The issuing bank confirmed this receipt."],
        )
        token = self.register("confirmed@example.com")
        response = self.client.post(
            "/transactions/verify",
            headers={"Authorization": f"Bearer {token}"},
            json={"bank": "cbe", "reference": "CBE-RECEIPT-LINK"},
        )
        self.assertEqual(response.status_code, 201, response.text)
        result = response.json()
        self.assertEqual(result["verification_status"], "verified")
        self.assertEqual(result["amount"], 1250.5)
        self.assertEqual(result["verification_details"]["receiverName"], "TIGIST")
        verify.assert_called_once_with(
            "cbe",
            "CBE-RECEIPT-LINK",
            account_number=None,
            phone_number=None,
            qr_data=None,
        )

    @patch("app.main.verify_with_cheki")
    def test_entered_amount_must_match_bank_record(self, verify) -> None:
        from app.cheki import ChekiResult

        verify.return_value = ChekiResult(
            verified=True,
            decoded_only=False,
            parsed=False,
            amount=1250.5,
            details={"amount": 1250.5},
            reasons=["The issuing bank confirmed this receipt."],
        )
        token = self.register("mismatch@example.com")
        response = self.client.post(
            "/transactions/verify",
            headers={"Authorization": f"Bearer {token}"},
            json={"bank": "cbe", "reference": "receipt123", "amount": 1500},
        )
        self.assertEqual(response.status_code, 201, response.text)
        result = response.json()
        self.assertEqual(result["verification_status"], "unverified")
        self.assertGreaterEqual(result["risk_score"], 80)
        self.assertTrue(any("Amount mismatch" in item for item in result["reasons"]))

    @patch("app.main.verify_with_cheki")
    def test_boa_decoded_only_is_not_verified(self, verify) -> None:
        from app.cheki import ChekiResult

        verify.return_value = ChekiResult(
            verified=False,
            decoded_only=True,
            parsed=False,
            amount=100,
            details={"decodedOnly": True},
            reasons=["QR was decoded but not confirmed."],
        )
        token = self.register("decoded@example.com")
        response = self.client.post(
            "/transactions/verify",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "bank": "boa",
                "reference": "AB12345678",
                "account_number": "12345",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["verification_status"], "unverified")
        self.assertTrue(response.json()["verification_details"]["decodedOnly"])

    @patch("app.main.verify_with_cheki")
    def test_geoblocked_bank_fallback_is_kept_unverified(self, verify) -> None:
        from app.cheki import ChekiResult

        verify.return_value = ChekiResult(
            verified=False,
            decoded_only=False,
            parsed=False,
            amount=None,
            details={"fallbackUrl": "https://official.example/receipt"},
            reasons=["Provider is geo-blocked."],
        )
        token = self.register("fallback@example.com")
        response = self.client.post(
            "/transactions/verify",
            headers={"Authorization": f"Bearer {token}"},
            json={"bank": "telebirr", "reference": "DET0SAMPLE"},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["verification_status"], "unverified")
        self.assertEqual(
            response.json()["verification_details"]["fallbackUrl"],
            "https://official.example/receipt",
        )

    def test_transfer_history_is_private_and_admin_can_review_alerts(self) -> None:
        user_token = self.register("merchant@example.com")
        admin_token = self.register("admin@example.com")
        response = self.client.post(
            "/transactions/score",
            headers={"Authorization": f"Bearer {user_token}"},
            json={
                "amount": 95000,
                "hour": 2,
                "account_age_days": 3,
                "transactions_24h": 1,
                "new_recipient": True,
                "sim_changed": True,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        transaction_id = response.json()["id"]
        self.assertGreaterEqual(response.json()["risk_score"], 80)
        self.assertEqual(len(self.client.get(
            "/transactions",
            headers={"Authorization": f"Bearer {user_token}"},
        ).json()), 1)
        self.assertEqual(len(self.client.get(
            "/transactions",
            headers={"Authorization": f"Bearer {admin_token}"},
        ).json()), 0)
        alerts = self.client.get(
            "/admin/alerts", headers={"Authorization": f"Bearer {admin_token}"}
        )
        self.assertEqual(alerts.status_code, 200)
        self.assertEqual(alerts.json()[0]["id"], transaction_id)
        updated = self.client.patch(
            f"/admin/alerts/{transaction_id}",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"status": "Confirmed Fraud"},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["review_status"], "Confirmed Fraud")

    def test_admin_route_rejects_regular_user(self) -> None:
        token = self.register("notadmin@example.com")
        response = self.client.get(
            "/admin/alerts", headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(response.status_code, 403)

    def test_community_reports_require_moderation_before_publication(self) -> None:
        user_token = self.register("reporter@example.com")
        other_user_token = self.register("other-reporter@example.com")
        with patch(
            "app.main.settings",
            SimpleNamespace(admin_emails=frozenset({"community-moderator@example.com"})),
        ):
            admin_token = self.register("community-moderator@example.com")
        report_body = {
            "category": "phishing",
            "title": "Fake bank support message",
            "description": "A message impersonated my bank and asked me to open a suspicious link.",
            "indicator": "https://example.invalid/fake-bank",
            "provider": "Example Bank",
        }

        unauthenticated = self.client.post(
            "/community/reports", json=report_body
        )
        self.assertEqual(unauthenticated.status_code, 401)

        submitted = self.client.post(
            "/community/reports",
            headers={"Authorization": f"Bearer {user_token}"},
            json=report_body,
        )
        self.assertEqual(submitted.status_code, 201, submitted.text)
        report = submitted.json()
        self.assertEqual(report["status"], "pending")
        self.assertNotIn("user_id", report)
        self.assertEqual(self.client.get("/community/reports").json(), [])
        my_reports = self.client.get(
            "/community/my-reports",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        self.assertEqual(my_reports.status_code, 200, my_reports.text)
        self.assertEqual([item["id"] for item in my_reports.json()], [report["id"]])
        self.assertEqual(my_reports.json()[0]["status"], "pending")
        self.assertEqual(
            self.client.get(
                "/community/my-reports",
                headers={"Authorization": f"Bearer {other_user_token}"},
            ).json(),
            [],
        )

        forbidden = self.client.get(
            "/admin/community/reports",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        self.assertEqual(forbidden.status_code, 403)

        admin_reports = self.client.get(
            "/admin/community/reports",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(admin_reports.status_code, 200, admin_reports.text)
        self.assertEqual(len(admin_reports.json()), 1)
        report_id = report["id"]
        published = self.client.patch(
            f"/admin/community/reports/{report_id}",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"status": "published"},
        )
        self.assertEqual(published.status_code, 200, published.text)
        self.assertEqual(published.json()["status"], "published")
        self.assertEqual(
            self.client.get(
                "/community/my-reports",
                headers={"Authorization": f"Bearer {user_token}"},
            ).json()[0]["status"],
            "published",
        )
        second_report = self.client.post(
            "/community/reports",
            headers={"Authorization": f"Bearer {user_token}"},
            json={
                **report_body,
                "title": "Another suspicious support message",
            },
        )
        self.assertEqual(second_report.status_code, 201, second_report.text)
        rejected = self.client.patch(
            f"/admin/community/reports/{second_report.json()['id']}",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"status": "rejected"},
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(
            {
                item["status"]
                for item in self.client.get(
                    "/community/my-reports",
                    headers={"Authorization": f"Bearer {user_token}"},
                ).json()
            },
            {"published", "rejected"},
        )
        admin_headers = admin_reports.request.headers
        trends = self.client.get(
            "/admin/community/report-trends?days=30",
            headers=admin_headers,
        )
        self.assertEqual(trends.status_code, 200, trends.text)
        self.assertEqual(trends.json()["total_reviewed"], 2)
        self.assertEqual(trends.json()["published"], 1)
        self.assertEqual(trends.json()["rejected"], 1)
        self.assertEqual(
            trends.json()["by_category"],
            [{"category": "phishing", "count": 2}],
        )
        self.assertEqual(
            trends.json()["by_provider"],
            [{"provider": "Example Bank", "count": 2}],
        )
        invalid_period = self.client.get(
            "/admin/community/report-trends?days=500",
            headers=admin_headers,
        )
        self.assertEqual(invalid_period.status_code, 422)
        public_reports = self.client.get("/community/reports")
        self.assertEqual(public_reports.status_code, 200)
        self.assertEqual(public_reports.json()[0]["id"], report_id)

        invalid_status = self.client.patch(
            f"/admin/community/reports/{report_id}",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"status": "pending"},
        )
        self.assertEqual(invalid_status.status_code, 422)

        blank_title = self.client.post(
            "/community/reports",
            headers={"Authorization": f"Bearer {user_token}"},
            json={**report_body, "title": "   "},
        )
        self.assertEqual(blank_title.status_code, 422)

        report_id_to_delete = second_report.json()["id"]
        forbidden_delete = self.client.delete(
            f"/admin/community/reports/{report_id_to_delete}",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        self.assertEqual(forbidden_delete.status_code, 403)
        deleted = self.client.delete(
            f"/admin/community/reports/{report_id_to_delete}",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(deleted.status_code, 204)
        remaining_reports = self.client.get(
            "/admin/community/reports",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(remaining_reports.status_code, 200)
        self.assertEqual(
            [item["id"] for item in remaining_reports.json()],
            [report_id],
        )

    @patch("app.main.verify_with_cheki")
    def test_payment_reconciliation_finds_mismatches_duplicates_and_private_data(
        self, verify
    ) -> None:
        from app.cheki import ChekiResult

        user_token = self.register("reconcile@example.com")
        other_user_token = self.register("other-reconcile@example.com")
        verify.side_effect = lambda bank, reference, **kwargs: ChekiResult(
            verified=True,
            decoded_only=False,
            parsed=False,
            amount={
                "DIFF-REF": 110,
                "DUP-REF": 250,
                "UNMATCHED-REF": 75,
                "MATCH-REF": 500,
            }[reference],
            details={},
            reasons=["The issuing bank confirmed this receipt."],
        )
        headers = {"Authorization": f"Bearer {user_token}"}

        for reference in (
            "DIFF-REF",
            "DUP-REF",
            "DUP-REF",
            "UNMATCHED-REF",
            "MATCH-REF",
        ):
            receipt = self.client.post(
                "/transactions/verify",
                headers=headers,
                json={"bank": "cbe", "reference": reference},
            )
            self.assertEqual(receipt.status_code, 201, receipt.text)
            self.assertEqual(receipt.json()["verification_status"], "verified")

        mismatch = self.client.post(
            "/reconciliation/expected",
            headers=headers,
            json={
                "provider": "CBE",
                "expected_amount": 100,
                "reference": "DIFF-REF",
                "description": "Invoice A",
            },
        )
        self.assertEqual(mismatch.status_code, 201, mismatch.text)

        duplicate = self.client.post(
            "/reconciliation/expected",
            headers=headers,
            json={
                "provider": "cbe",
                "expected_amount": 250,
                "reference": "DUP-REF",
                "description": "Invoice B",
            },
        )
        self.assertEqual(duplicate.status_code, 201, duplicate.text)

        matched = self.client.post(
            "/reconciliation/expected",
            headers=headers,
            json={
                "provider": "cbe",
                "expected_amount": 500,
                "reference": "MATCH-REF",
                "description": "Invoice C",
            },
        )
        self.assertEqual(matched.status_code, 201, matched.text)

        missing = self.client.post(
            "/reconciliation/expected",
            headers=headers,
            json={
                "provider": "cbe",
                "expected_amount": 900,
                "reference": "NOT-RECEIVED",
                "description": "Invoice D",
            },
        )
        self.assertEqual(missing.status_code, 201, missing.text)

        reconciliation = self.client.get("/reconciliation", headers=headers)
        self.assertEqual(reconciliation.status_code, 200, reconciliation.text)
        expected = {
            item["description"]: item
            for item in reconciliation.json()["expected_payments"]
        }
        self.assertEqual(expected["Invoice A"]["status"], "amount_mismatch")
        self.assertEqual(expected["Invoice A"]["actual_transactions"][0]["amount"], 110)
        self.assertEqual(expected["Invoice B"]["status"], "duplicate")
        self.assertEqual(len(expected["Invoice B"]["actual_transactions"]), 2)
        self.assertEqual(expected["Invoice C"]["status"], "matched")
        self.assertEqual(expected["Invoice D"]["status"], "missing")
        self.assertEqual(
            [item["reference"] for item in reconciliation.json()["unmatched_received"]],
            ["UNMATCHED-REF"],
        )

        other_reconciliation = self.client.get(
            "/reconciliation",
            headers={"Authorization": f"Bearer {other_user_token}"},
        )
        self.assertEqual(other_reconciliation.status_code, 200)
        self.assertEqual(other_reconciliation.json()["expected_payments"], [])
        self.assertEqual(other_reconciliation.json()["unmatched_received"], [])

        hidden = self.client.delete(
            f"/reconciliation/expected/{mismatch.json()['id']}",
            headers={"Authorization": f"Bearer {other_user_token}"},
        )
        self.assertEqual(hidden.status_code, 404)

        removed = self.client.delete(
            f"/reconciliation/expected/{mismatch.json()['id']}",
            headers=headers,
        )
        self.assertEqual(removed.status_code, 204)

    def test_admin_can_publish_text_and_image_education_posts(self) -> None:
        import base64

        with patch(
            "app.main.settings",
            SimpleNamespace(admin_emails=frozenset({"education-editor@example.com"})),
        ):
            admin_token = self.register("education-editor@example.com")
        user_token = self.register("education-reader@example.com")
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        user_headers = {"Authorization": f"Bearer {user_token}"}

        forbidden = self.client.post(
            "/admin/education/posts",
            headers=user_headers,
            data={
                "post_type": "text",
                "title": "Payment safety",
                "description": "Never share your payment PIN.",
            },
        )
        self.assertEqual(forbidden.status_code, 403)

        text_post = self.client.post(
            "/admin/education/posts",
            headers=admin_headers,
            data={
                "post_type": "text",
                "title": "Payment safety",
                "description": "Never share your payment PIN.",
                "category": "security",
            },
        )
        self.assertEqual(text_post.status_code, 201, text_post.text)
        self.assertEqual(text_post.json()["post_type"], "text")
        self.assertEqual(text_post.json()["description"], "Never share your payment PIN.")
        self.assertIsNone(text_post.json()["image_url"])

        missing_image = self.client.post(
            "/admin/education/posts",
            headers=admin_headers,
            data={
                "post_type": "image",
                "title": "Check the official app",
                "description": "Do not trust screenshots alone.",
            },
        )
        self.assertEqual(missing_image.status_code, 422)

        invalid_image = self.client.post(
            "/admin/education/posts",
            headers=admin_headers,
            data={
                "post_type": "image",
                "title": "Invalid upload",
                "description": "",
            },
            files={"image_file": ("fake.png", b"not an image", "image/png")},
        )
        self.assertEqual(invalid_image.status_code, 415)

        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jXioAAAAASUVORK5CYII="
        )
        image_post = self.client.post(
            "/admin/education/posts",
            headers=admin_headers,
            data={
                "post_type": "image",
                "title": "Check the official app",
                "description": "A payment screenshot alone is not proof.",
                "category": "general",
            },
            files={"image_file": ("safety.png", png, "image/png")},
        )
        self.assertEqual(image_post.status_code, 201, image_post.text)
        self.assertEqual(image_post.json()["post_type"], "image")
        image_url = image_post.json()["image_url"]
        self.assertTrue(image_url.startswith("/uploads/education/"))
        self.assertEqual(self.client.get(image_url).status_code, 200)

        public_posts = self.client.get("/education")
        self.assertEqual(public_posts.status_code, 200)
        post_types = {post["post_type"] for post in public_posts.json()}
        self.assertEqual(post_types, {"text", "image"})

        forbidden_update = self.client.patch(
            f"/admin/education/{text_post.json()['id']}",
            headers=user_headers,
            json={
                "title": "Changed by user",
                "description": "This update should not be allowed.",
                "category": "security",
            },
        )
        self.assertEqual(forbidden_update.status_code, 403)
        forbidden_delete = self.client.delete(
            f"/admin/education/{text_post.json()['id']}",
            headers=user_headers,
        )
        self.assertEqual(forbidden_delete.status_code, 403)

        updated_text_post = self.client.patch(
            f"/admin/education/{text_post.json()['id']}",
            headers=admin_headers,
            json={
                "title": "Updated payment safety",
                "description": "Never share a payment PIN with anyone.",
                "category": "security",
            },
        )
        self.assertEqual(updated_text_post.status_code, 200, updated_text_post.text)
        self.assertEqual(updated_text_post.json()["title"], "Updated payment safety")
        self.assertEqual(
            updated_text_post.json()["description"],
            "Never share a payment PIN with anyone.",
        )

        from app.main import IMAGE_UPLOAD_DIR

        image_path = Path(IMAGE_UPLOAD_DIR) / image_url.rsplit("/", 1)[-1]
        self.assertTrue(image_path.is_file())
        for post in (text_post.json(), image_post.json()):
            deleted = self.client.delete(
                f"/admin/education/{post['id']}",
                headers=admin_headers,
            )
            self.assertEqual(deleted.status_code, 204)
        self.assertFalse(image_path.exists())

    def test_login_rejects_wrong_password(self) -> None:
        self.register("login@example.com")
        response = self.client.post(
            "/auth/login",
            json={"email": "login@example.com", "password": "incorrect-password"},
        )
        self.assertEqual(response.status_code, 401)

    def test_password_reset_uses_one_time_code_and_revokes_old_sessions(self) -> None:
        old_token = self.register("reset@example.com")
        self.register("reset-mail-failure@example.com")
        smtp_settings = SimpleNamespace(
            admin_emails=frozenset({"admin@example.com"}),
            jwt_secret="test-only-secret-with-more-than-32-characters",
            smtp_host="smtp.example.test",
            smtp_port=587,
            smtp_username=None,
            smtp_password=None,
            smtp_from_email="noreply@example.test",
            smtp_starttls=True,
        )
        with (
            patch("app.main.settings", smtp_settings),
            patch("app.main._send_password_reset_code") as send_email,
        ):
            request = self.client.post(
                "/auth/forgot-password",
                json={"email": "reset@example.com"},
            )
            self.assertEqual(request.status_code, 202, request.text)
            code = send_email.call_args.args[1]
            self.assertRegex(code, r"^\d{8}$")

            resend = self.client.post(
                "/auth/forgot-password",
                json={"email": "reset@example.com"},
            )
            self.assertEqual(resend.status_code, 202)
            self.assertEqual(resend.json(), request.json())
            send_email.assert_called_once()

            unknown = self.client.post(
                "/auth/forgot-password",
                json={"email": "unknown-reset@example.com"},
            )
            self.assertEqual(unknown.status_code, 202)
            self.assertEqual(unknown.json(), request.json())
            send_email.assert_called_once()

            with (
                patch(
                    "app.main._send_password_reset_code",
                    side_effect=smtplib.SMTPException("simulated mail failure"),
                ),
                self.assertLogs("app.main", level="ERROR"),
            ):
                failed_delivery = self.client.post(
                    "/auth/forgot-password",
                    json={"email": "reset-mail-failure@example.com"},
                )
            self.assertEqual(failed_delivery.status_code, 202)
            self.assertEqual(failed_delivery.json(), request.json())

            incorrect_code = "00000000" if code != "00000000" else "11111111"
            incorrect = self.client.post(
                "/auth/reset-password",
                json={
                    "email": "reset@example.com",
                    "code": incorrect_code,
                    "new_password": "updated-password-123",
                },
            )
            self.assertEqual(incorrect.status_code, 400)

            reset = self.client.post(
                "/auth/reset-password",
                json={
                    "email": "reset@example.com",
                    "code": code,
                    "new_password": "updated-password-123",
                },
            )
            self.assertEqual(reset.status_code, 200, reset.text)

            old_session = self.client.get(
                "/auth/me",
                headers={"Authorization": f"Bearer {old_token}"},
            )
            self.assertEqual(old_session.status_code, 401)

            old_password = self.client.post(
                "/auth/login",
                json={"email": "reset@example.com", "password": "safe-password-123"},
            )
            self.assertEqual(old_password.status_code, 401)

            new_login = self.client.post(
                "/auth/login",
                json={
                    "email": "reset@example.com",
                    "password": "updated-password-123",
                },
            )
            self.assertEqual(new_login.status_code, 200, new_login.text)

            reused_code = self.client.post(
                "/auth/reset-password",
                json={
                    "email": "reset@example.com",
                    "code": code,
                    "new_password": "another-password-456",
                },
            )
            self.assertEqual(reused_code.status_code, 400)

    def test_password_reset_requires_smtp_configuration(self) -> None:
        smtp_settings = SimpleNamespace(
            smtp_host=None,
            smtp_port=587,
            smtp_username=None,
            smtp_password=None,
            smtp_from_email=None,
            smtp_starttls=False,
        )
        with patch("app.main.settings", smtp_settings):
            response = self.client.post(
                "/auth/forgot-password",
                json={"email": "anyone@example.com"},
            )
        self.assertEqual(response.status_code, 503)


if __name__ == "__main__":
    unittest.main()
