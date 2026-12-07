import base64
import os
import smtplib
import tempfile
import unittest
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_test_directory = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_test_directory.name, 'test.db').as_posix()}"
os.environ["UPLOADS_DIR"] = str(Path(_test_directory.name, "uploads"))
os.environ["JWT_SECRET"] = "test-only-secret-with-more-than-32-characters"
os.environ["ADMIN_EMAILS"] = "admin@example.com"

from fastapi.testclient import TestClient

from sqlalchemy import select

from app.database import SessionLocal, engine
from app.main import app
from app.models import (
    APIProvider,
    APIVerificationHistory,
    ExpectedPayment,
    EvidenceCustodyEvent,
    EvidenceRecord,
    FraudFeedbackTrainingSample,
    SecurityAuditLog,
    Transaction,
    TransactionFeedback,
    User,
    UserDataRequest,
)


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
        with patch(
            "app.main.test_provider_connection",
            return_value=("reachable", 200, "Scheduled endpoint check responded."),
        ):
            from app.main import _run_provider_health_checks_once
            _run_provider_health_checks_once()
        history = self.client.get("/admin/api-verifications?provider_id=" + str(provider["id"]), headers=admin_headers)
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(history.json()[0]["status"], "verified")
        health = self.client.get(
            f"/admin/api-provider-health?provider_id={provider['id']}",
            headers=admin_headers,
        )
        self.assertEqual(health.status_code, 200, health.text)
        self.assertEqual(len(health.json()), 3)
        self.assertTrue(all(item["response_time_ms"] is not None for item in health.json()))
        self.assertIn("scheduled", {item["check_type"] for item in health.json()})
        health_stats = self.client.get(
            "/admin/api-provider-stats",
            headers=admin_headers,
        ).json()["health"]
        provider_health = next(
            item for item in health_stats if item["provider_id"] == provider["id"]
        )
        self.assertEqual(provider_health["checks_recorded"], 3)
        self.assertIsNotNone(provider_health["average_response_time_ms"])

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

    def test_verified_merchant_profiles_control_qr_destinations(self) -> None:
        with patch("app.main.settings", SimpleNamespace(admin_emails=frozenset({"merchant-admin@example.com"}))):
            admin_token = self.register("merchant-admin@example.com")
        created = self.client.post(
            "/admin/merchants",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={
                "merchant_slug": "verified-market",
                "merchant_name": "Verified Market",
                "provider": "CBE",
                "verified_destination": "https://pay.verified-market.example",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        public = self.client.get("/merchants/verified")
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.json()[0]["merchant_slug"], "verified-market")

        updated = self.client.patch(
            "/admin/merchants/verified-market",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"active": False},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["active"], False)
        public_after_disable = self.client.get("/merchants/verified")
        self.assertEqual(public_after_disable.json(), [])

    def test_evidence_is_encrypted_owned_and_downloadable(self) -> None:
        token = self.register("evidence-user@example.com")
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4nGNgYAAAAAMAASsJTYQAAAAASUVORK5CYII="
        )
        uploaded = self.client.post(
            "/transactions/evidence",
            headers={"Authorization": f"Bearer {token}"},
            files={"evidence": ("evidence.png", png, "image/png")},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        evidence_url = uploaded.json()["evidence_url"]
        filename = evidence_url.rsplit("/", 1)[1]
        stored_path = Path(os.environ["UPLOADS_DIR"], "evidence", filename)
        self.assertTrue(stored_path.exists())
        self.assertFalse(stored_path.read_bytes().startswith(b"\x89PNG"))
        downloaded = self.client.get(
            evidence_url,
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.content, png)
        custody = self.client.get(
            evidence_url + "/custody",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(custody.status_code, 200, custody.text)
        self.assertTrue(custody.json()["chain_valid"])
        self.assertEqual(
            [event["action"] for event in custody.json()["events"]],
            ["uploaded", "downloaded"],
        )

        stored_path.write_bytes(stored_path.read_bytes() + b"tampered")
        failed_download = self.client.get(
            evidence_url,
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(failed_download.status_code, 500)
        failed_custody = self.client.get(
            evidence_url + "/custody",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(
            failed_custody.json()["events"][-1]["action"],
            "integrity_check_failed",
        )

        other_token = self.register("other-evidence-user@example.com")
        forbidden = self.client.get(
            evidence_url,
            headers={"Authorization": f"Bearer {other_token}"},
        )
        self.assertEqual(forbidden.status_code, 404)

    @patch("app.main.verify_with_cheki")
    def test_receipt_verification_reports_local_manipulation_signals(self, verify) -> None:
        from app.cheki import ChekiResult

        verify.return_value = ChekiResult(
            True, False, False, 500, {"provider_status": "paid"}, ["Confirmed."]
        )
        token = self.register("receipt-analysis@example.com")
        headers = {"Authorization": f"Bearer {token}"}
        metadata = b"Exif\x00\x00Software\x00Adobe Photoshop"
        image = (
            b"\xff\xd8\xff\xe1"
            + len(metadata + b"\x00\x00").to_bytes(2, "big")
            + metadata
            + b"\xff\xda\x00\x02\x00\xff\xd9"
            + b"extra"
        )
        uploaded = self.client.post(
            "/transactions/evidence",
            headers=headers,
            files={"evidence": ("receipt.jpg", image, "image/jpeg")},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)

        verified = self.client.post(
            "/transactions/verify",
            headers=headers,
            json={
                "bank": "cbe",
                "reference": "EDITED-RECEIPT-1",
                "amount": 500,
                "evidence_url": uploaded.json()["evidence_url"],
            },
        )

        self.assertEqual(verified.status_code, 201, verified.text)
        analysis = verified.json()["verification_details"][
            "receipt_manipulation_analysis"
        ]
        self.assertEqual(analysis["status"], "review_recommended")
        self.assertEqual(
            analysis["signals"],
            ["editing_software_metadata", "data_after_image_end"],
        )

    @patch("app.main.verify_with_cheki")
    def test_recipient_verification_compares_provider_returned_name(self, verify) -> None:
        from app.cheki import ChekiResult

        verify.side_effect = [
            ChekiResult(True, False, False, 500, {"receiverName": "ABEBE Trading PLC"}, ["Confirmed."], 200),
            ChekiResult(True, False, False, 500, {"receiverName": "Other Shop"}, ["Confirmed."], 200),
            ChekiResult(True, False, False, 500, {}, ["Confirmed."], 200),
        ]
        token = self.register("recipient-check@example.com")
        headers = {"Authorization": f"Bearer {token}"}
        matched = self.client.post(
            "/transactions/verify",
            headers=headers,
            json={
                "bank": "cbe",
                "reference": "RECIPIENT-MATCH",
                "expected_recipient": "Abebe Trading PLC",
            },
        )
        mismatch = self.client.post(
            "/transactions/verify",
            headers=headers,
            json={
                "bank": "cbe",
                "reference": "RECIPIENT-MISMATCH",
                "expected_recipient": "Abebe Trading PLC",
            },
        )
        unavailable = self.client.post(
            "/transactions/verify",
            headers=headers,
            json={
                "bank": "cbe",
                "reference": "RECIPIENT-UNKNOWN",
                "expected_recipient": "Abebe Trading PLC",
            },
        )
        self.assertEqual(matched.json()["verification_details"]["recipient_verification"]["status"], "matched")
        self.assertEqual(mismatch.json()["verification_details"]["recipient_verification"]["status"], "mismatch")
        self.assertEqual(mismatch.json()["verification_details"]["verification_status"], "not_verified")
        self.assertEqual(unavailable.json()["verification_details"]["recipient_verification"]["status"], "unable_to_verify")

    def test_transaction_feedback_is_owned_deduplicated_and_reviewed(self) -> None:
        with patch(
            "app.main.settings",
            SimpleNamespace(admin_emails=frozenset({"feedback-admin@example.com"})),
        ):
            admin_token = self.register("feedback-admin@example.com")
        user_token = self.register("feedback-user@example.com")
        other_token = self.register("feedback-other@example.com")
        user_headers = {"Authorization": f"Bearer {user_token}"}
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        other_headers = {"Authorization": f"Bearer {other_token}"}
        transaction = self.client.post(
            "/transactions/score",
            headers=user_headers,
            json={
                "amount": 500,
                "hour": 12,
                "account_age_days": 300,
                "transactions_24h": 1,
            },
        )
        self.assertEqual(transaction.status_code, 201, transaction.text)
        transaction_id = transaction.json()["id"]
        feedback = self.client.post(
            f"/transactions/{transaction_id}/feedback",
            headers=user_headers,
            json={"feedback_type": "false_positive", "comment": "This was a normal transfer."},
        )
        self.assertEqual(feedback.status_code, 201, feedback.text)
        feedback_id = feedback.json()["id"]
        forbidden = self.client.get(
            "/admin/transaction-feedback",
            headers=user_headers,
        )
        self.assertEqual(forbidden.status_code, 403)
        cross_user = self.client.post(
            f"/transactions/{transaction_id}/feedback",
            headers=other_headers,
            json={"feedback_type": "missed_fraud"},
        )
        self.assertEqual(cross_user.status_code, 404)

        updated = self.client.post(
            f"/transactions/{transaction_id}/feedback",
            headers=user_headers,
            json={"feedback_type": "correct_result", "comment": "Reviewed again."},
        )
        self.assertEqual(updated.json()["id"], feedback_id)
        self.assertEqual(updated.json()["feedback_type"], "correct_result")
        pending = self.client.get(
            "/admin/transaction-feedback?status=pending",
            headers=admin_headers,
        )
        self.assertEqual(len(pending.json()), 1)
        consent = self.client.put(
            "/privacy/settings",
            headers=user_headers,
            json={"fraud_model_training_consent": True},
        )
        self.assertEqual(consent.status_code, 200, consent.text)
        reviewed = self.client.patch(
            f"/admin/transaction-feedback/{feedback_id}",
            headers=admin_headers,
            json={"status": "accepted", "review_note": "Feedback reviewed."},
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["reviewed_by"], self.client.get(
            "/auth/me", headers=admin_headers
        ).json()["id"])
        with SessionLocal() as db:
            samples = list(db.scalars(select(FraudFeedbackTrainingSample)))
        self.assertEqual(len(samples), 1)
        self.assertEqual(
            samples[0].label,
            int(transaction.json()["risk_score"] >= 50),
        )
        revoked_consent = self.client.put(
            "/privacy/settings",
            headers=user_headers,
            json={"fraud_model_training_consent": False},
        )
        self.assertEqual(revoked_consent.status_code, 200, revoked_consent.text)
        with SessionLocal() as db:
            samples = list(db.scalars(select(FraudFeedbackTrainingSample)))
        self.assertEqual(samples, [])
        accepted_without_consent = self.client.patch(
            f"/admin/transaction-feedback/{feedback_id}",
            headers=admin_headers,
            json={"status": "accepted"},
        )
        self.assertEqual(accepted_without_consent.status_code, 200)
        with SessionLocal() as db:
            samples = list(db.scalars(select(FraudFeedbackTrainingSample)))
        self.assertEqual(samples, [])
        resubmitted = self.client.post(
            f"/transactions/{transaction_id}/feedback",
            headers=user_headers,
            json={"feedback_type": "false_positive"},
        )
        self.assertEqual(resubmitted.status_code, 201, resubmitted.text)
        with SessionLocal() as db:
            samples = list(db.scalars(select(FraudFeedbackTrainingSample)))
        self.assertEqual(samples, [])

    def test_pending_verification_updates_create_private_notifications(self) -> None:
        from app.main import _refresh_pending_transaction
        from app.provider_connector import ConnectorResult

        user_token = self.register("notification-user@example.com")
        other_token = self.register("notification-other@example.com")
        user_id = self.client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {user_token}"},
        ).json()["id"]
        with SessionLocal() as db:
            provider = APIProvider(
                slug="notification-provider",
                name="Notification Provider",
                provider_type="bank",
                base_url="https://provider.example.invalid",
                verification_endpoint="/verify",
                active=True,
                built_in=False,
            )
            db.add(provider)
            db.flush()
            transaction = Transaction(
                user_id=user_id,
                kind="receipt",
                provider=provider.name,
                reference="NOTIFY-123",
                amount=100,
                verification_status="pending",
                risk_score=20,
                model_score=10,
                risk_level="medium",
                action="step_up",
                reasons=["The provider reports that verification is pending."],
                verification_details={"provider_id": provider.id, "bank": "notify"},
                review_status="Open",
            )
            db.add(transaction)
            db.commit()
            transaction_id = transaction.id

        with (
            patch(
                "app.main.verify_provider_transaction",
                return_value=ConnectorResult(
                    "verified",
                    200,
                    100,
                    {"provider_status": "completed"},
                    "Provider confirmed the transaction.",
                ),
            ),
            SessionLocal() as db,
        ):
            transaction = db.get(Transaction, transaction_id)
            self.assertIsNotNone(transaction)
            changed = _refresh_pending_transaction(
                db,
                transaction,
                poll_interval_seconds=0,
            )
        self.assertTrue(changed)

        user_headers = {"Authorization": f"Bearer {user_token}"}
        notifications = self.client.get("/notifications?unread_only=true", headers=user_headers)
        self.assertEqual(notifications.status_code, 200, notifications.text)
        self.assertEqual(len(notifications.json()), 1)
        notification = notifications.json()[0]
        self.assertEqual(notification["kind"], "verification_verified")
        forbidden = self.client.patch(
            f"/notifications/{notification['id']}/read",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        self.assertEqual(forbidden.status_code, 404)
        read = self.client.patch(
            f"/notifications/{notification['id']}/read",
            headers=user_headers,
        )
        self.assertEqual(read.status_code, 200, read.text)
        self.assertIsNotNone(read.json()["read_at"])
        self.assertEqual(
            self.client.get("/notifications?unread_only=true", headers=user_headers).json(),
            [],
        )

    def test_privacy_export_consent_and_reviewed_account_deletion(self) -> None:
        from app.main import EVIDENCE_UPLOAD_DIR

        with patch(
            "app.main.settings",
            SimpleNamespace(admin_emails=frozenset({"privacy-admin@example.com"})),
        ):
            admin_token = self.register("privacy-admin@example.com")
        user_token = self.register("privacy-user@example.com")
        other_token = self.register("privacy-other@example.com")
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        user_headers = {"Authorization": f"Bearer {user_token}"}
        other_headers = {"Authorization": f"Bearer {other_token}"}
        user_id = self.client.get("/auth/me", headers=user_headers).json()["id"]
        transaction = self.client.post(
            "/transactions/score",
            headers=user_headers,
            json={
                "amount": 250,
                "hour": 13,
                "account_age_days": 400,
                "transactions_24h": 1,
            },
        )
        self.assertEqual(transaction.status_code, 201, transaction.text)
        evidence_path = Path(EVIDENCE_UPLOAD_DIR, "privacy-test-evidence.enc")
        evidence_path.write_bytes(b"encrypted-test-evidence")
        with SessionLocal() as db:
            evidence = EvidenceRecord(
                user_id=user_id,
                filename=evidence_path.name,
                content_type="application/octet-stream",
                sha256="a" * 64,
                size_bytes=evidence_path.stat().st_size,
            )
            db.add(evidence)
            db.flush()
            db.add(
                EvidenceCustodyEvent(
                    evidence_id=evidence.id,
                    actor_id=user_id,
                    action="uploaded",
                    content_sha256=evidence.sha256,
                    previous_event_hash="0" * 64,
                    event_hash="b" * 64,
                )
            )
            evidence_id = evidence.id
            db.commit()

        privacy = self.client.get("/privacy/settings", headers=user_headers)
        self.assertEqual(privacy.status_code, 200, privacy.text)
        self.assertFalse(privacy.json()["fraud_model_training_consent"])
        export = self.client.get("/privacy/data-export", headers=user_headers)
        self.assertEqual(export.status_code, 200, export.text)
        self.assertEqual(export.json()["account"]["email"], "privacy-user@example.com")
        self.assertEqual(len(export.json()["transactions"]), 1)
        self.assertNotIn("password_hash", export.text)

        deletion = self.client.post(
            "/privacy/deletion-requests",
            headers=user_headers,
            json={"reason": "Please delete my account and personal data."},
        )
        self.assertEqual(deletion.status_code, 201, deletion.text)
        request_id = deletion.json()["id"]
        duplicate = self.client.post(
            "/privacy/deletion-requests",
            headers=user_headers,
            json={},
        )
        self.assertEqual(duplicate.status_code, 409)
        forbidden = self.client.patch(
            f"/admin/privacy/data-requests/{request_id}",
            headers=other_headers,
            json={"status": "completed"},
        )
        self.assertEqual(forbidden.status_code, 403)
        reviewing = self.client.patch(
            f"/admin/privacy/data-requests/{request_id}",
            headers=admin_headers,
            json={"status": "in_review", "review_note": "Identity confirmed."},
        )
        self.assertEqual(reviewing.status_code, 200, reviewing.text)
        completed = self.client.patch(
            f"/admin/privacy/data-requests/{request_id}",
            headers=admin_headers,
            json={"status": "completed", "review_note": "Data deleted."},
        )
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["status"], "completed")
        self.assertIsNone(completed.json()["requested_by_email"])
        self.assertEqual(
            self.client.get("/auth/me", headers=user_headers).status_code,
            401,
        )
        with SessionLocal() as db:
            self.assertIsNone(db.get(User, user_id))
            self.assertIsNone(db.get(Transaction, transaction.json()["id"]))
            request_record = db.get(UserDataRequest, request_id)
        self.assertIsNotNone(request_record)
        self.assertEqual(request_record.status, "completed")
        self.assertIsNone(request_record.user_id)
        self.assertFalse(evidence_path.exists())
        with SessionLocal() as db:
            self.assertIsNone(db.get(EvidenceRecord, evidence_id))

    def test_incident_escalations_route_cases_to_admin_review(self) -> None:
        with patch(
            "app.main.settings",
            SimpleNamespace(admin_emails=frozenset({"escalation-admin@example.com"})),
        ):
            admin_token = self.register("escalation-admin@example.com")
        admin_id = self.client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {admin_token}"},
        ).json()["id"]
        user_token = self.register("escalation-user@example.com")
        other_token = self.register("escalation-other@example.com")
        user_headers = {"Authorization": f"Bearer {user_token}"}
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        transaction = self.client.post(
            "/transactions/score",
            headers=user_headers,
            json={
                "amount": 95000,
                "hour": 2,
                "account_age_days": 3,
                "transactions_24h": 1,
                "new_recipient": True,
                "sim_changed": True,
            },
        )
        self.assertEqual(transaction.status_code, 201, transaction.text)
        transaction_id = transaction.json()["id"]
        escalation = self.client.post(
            f"/transactions/{transaction_id}/escalations",
            headers=user_headers,
            json={
                "team": "fraud_review",
                "reason": "The transfer looks unusual and requires manual review.",
            },
        )
        self.assertEqual(escalation.status_code, 201, escalation.text)
        self.assertEqual(escalation.json()["priority"], "critical")
        self.assertEqual(escalation.json()["status"], "open")

        other_escalations = self.client.get(
            "/transactions/escalations",
            headers={"Authorization": f"Bearer {other_token}"},
        )
        self.assertEqual(other_escalations.json(), [])
        forbidden = self.client.get("/admin/escalations", headers=user_headers)
        self.assertEqual(forbidden.status_code, 403)

        updated = self.client.patch(
            f"/admin/escalations/{escalation.json()['id']}",
            headers=admin_headers,
            json={"status": "assigned", "admin_note": "Assigned for investigation."},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["assigned_admin_id"], admin_id)
        assigned = self.client.get(
            "/admin/escalations?status=assigned",
            headers=admin_headers,
        )
        self.assertEqual(len(assigned.json()), 1)

    def test_account_sessions_can_be_listed_and_revoked(self) -> None:
        token = self.register("session-user@example.com")
        sessions = self.client.get(
            "/auth/sessions",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(sessions.status_code, 200, sessions.text)
        self.assertEqual(len(sessions.json()), 1)
        session_id = sessions.json()[0]["id"]
        revoked = self.client.delete(
            f"/auth/sessions/{session_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(revoked.status_code, 204)
        self.assertEqual(
            self.client.get(
                "/auth/me",
                headers={"Authorization": f"Bearer {token}"},
            ).status_code,
            401,
        )

    def test_security_audit_logs_record_auth_and_admin_actions(self) -> None:
        with patch("app.main.settings", SimpleNamespace(admin_emails=frozenset({"audit-admin@example.com"}))):
            admin_token = self.register("audit-admin@example.com")
        bad_login = self.client.post(
            "/auth/login",
            json={"email": "audit-admin@example.com", "password": "wrong-password"},
        )
        self.assertEqual(bad_login.status_code, 401)
        logs = self.client.get(
            "/admin/security-audit-logs",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(logs.status_code, 200, logs.text)
        actions = {item["action"] for item in logs.json()}
        self.assertIn("auth.register", actions)
        self.assertIn("auth.login_failed", actions)

    def test_reviewed_fraud_intelligence_is_persistent_and_managed(self) -> None:
        with patch("app.main.settings", SimpleNamespace(admin_emails=frozenset({"intel-admin@example.com"}))):
            admin_token = self.register("intel-admin@example.com")
        user_token = self.register("intel-user@example.com")
        submitted = self.client.post(
            "/community/reports",
            headers={"Authorization": f"Bearer {user_token}"},
            json={
                "category": "phishing",
                "title": "Suspicious payment support URL",
                "description": "This reported link impersonated a bank payment service.",
                "indicator": "https://example.invalid/payment",
                "provider": "Example Bank",
            },
        )
        self.assertEqual(submitted.status_code, 201, submitted.text)
        publish = self.client.patch(
            f"/community/reports/{submitted.json()['id']}",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"status": "published"},
        )
        self.assertEqual(publish.status_code, 404)

        publish = self.client.patch(
            f"/admin/community/reports/{submitted.json()['id']}",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"status": "published"},
        )
        self.assertEqual(publish.status_code, 200, publish.text)
        intelligence = self.client.get(
            "/admin/fraud-intelligence",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(intelligence.status_code, 200, intelligence.text)
        indicator = next(
            item
            for item in intelligence.json()
            if item["value"] == "https://example.invalid/payment"
        )
        self.assertEqual(indicator["indicator_type"], "url")
        self.assertEqual(indicator["value"], "https://example.invalid/payment")
        self.assertEqual(indicator["status"], "active")

        retired = self.client.patch(
            f"/admin/fraud-intelligence/{indicator['id']}",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"status": "retired"},
        )
        self.assertEqual(retired.status_code, 200, retired.text)
        self.assertEqual(retired.json()["status"], "retired")
        active = self.client.get(
            "/admin/fraud-intelligence?status=active",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(active.status_code, 200, active.text)
        self.assertNotIn(
            "https://example.invalid/payment",
            {item["value"] for item in active.json()},
        )

    def test_fraud_intelligence_federation_authenticates_and_deduplicates(self) -> None:
        with patch(
            "app.main.settings",
            SimpleNamespace(admin_emails=frozenset({"federation-admin@example.com"})),
        ):
            admin_token = self.register("federation-admin@example.com")
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        created_partner = self.client.post(
            "/admin/intelligence-partners",
            headers=admin_headers,
            json={"name": "Trusted Wallet Network"},
        )
        self.assertEqual(created_partner.status_code, 201, created_partner.text)
        partner_id = created_partner.json()["id"]
        partner_key = created_partner.json()["api_key"]
        self.assertTrue(partner_key)
        self.assertNotIn(
            partner_key,
            str(
                self.client.get(
                    "/admin/intelligence-partners",
                    headers=admin_headers,
                ).json()
            ),
        )

        local_indicator = self.client.post(
            "/admin/fraud-intelligence",
            headers=admin_headers,
            json={
                "indicator_type": "url",
                "value": "https://federation.example.invalid/fraud",
                "provider": "Example Wallet",
                "category": "phishing",
                "risk_level": "high",
            },
        )
        self.assertEqual(local_indicator.status_code, 201, local_indicator.text)
        unauthenticated = self.client.get("/federation/fraud-intelligence")
        self.assertEqual(unauthenticated.status_code, 401)
        partner_headers = {"X-FraudGuard-Partner-Key": partner_key}
        exported = self.client.get(
            "/federation/fraud-intelligence",
            headers=partner_headers,
        )
        self.assertEqual(exported.status_code, 200, exported.text)
        exported_indicator = next(
            item
            for item in exported.json()
            if item["value"] == "https://federation.example.invalid/fraud"
        )
        self.assertEqual(
            set(exported_indicator),
            {
                "source_indicator_id",
                "indicator_type",
                "value",
                "provider",
                "category",
                "risk_level",
                "status",
                "expires_at",
                "updated_at",
            },
        )

        incoming = {
            "source_indicator_id": "remote-123",
            "indicator_type": "phone",
            "value": "+251911000000",
            "provider": "Remote Bank",
            "category": "impersonation",
            "risk_level": "high",
            "status": "active",
            "expires_at": None,
            "updated_at": "2026-12-07T10:00:00Z",
        }
        imported = self.client.post(
            "/federation/fraud-intelligence",
            headers=partner_headers,
            json={"indicators": [incoming]},
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json(), {"received": 1, "created": 1, "updated": 0})
        incoming["status"] = "retired"
        incoming["value"] = "+251911000001"
        updated = self.client.post(
            "/federation/fraud-intelligence",
            headers=partner_headers,
            json={"indicators": [incoming]},
        )
        self.assertEqual(updated.json(), {"received": 1, "created": 0, "updated": 1})
        shared = self.client.get(
            "/admin/shared-fraud-intelligence?status=retired",
            headers=admin_headers,
        )
        self.assertEqual(shared.status_code, 200, shared.text)
        self.assertTrue(
            any(item["source_indicator_id"] == "remote-123" for item in shared.json())
        )

        revoked = self.client.patch(
            f"/admin/intelligence-partners/{partner_id}",
            headers=admin_headers,
            json={"active": False},
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        rejected = self.client.get(
            "/federation/fraud-intelligence",
            headers=partner_headers,
        )
        self.assertEqual(rejected.status_code, 401)

    @patch("app.main.verify_with_cheki")
    def test_verification_result_exposes_source_time_and_evidence_confidence(self, verify) -> None:
        from app.cheki import ChekiResult

        verify.return_value = ChekiResult(
            True,
            False,
            False,
            500,
            {"provider_status": "paid", "provider_reference": "CONF-1"},
            ["Provider confirmed."],
            response_status=200,
        )
        token = self.register("verification-source@example.com")
        response = self.client.post(
            "/transactions/verify",
            headers={"Authorization": f"Bearer {token}"},
            json={"bank": "cbe", "reference": "CONF-1", "amount": 500},
        )
        self.assertEqual(response.status_code, 201, response.text)
        details = response.json()["verification_details"]
        self.assertTrue(details["source"]["provider"])
        self.assertEqual(details["source"]["response_status"], 200)
        self.assertTrue(details["checked_at"])
        self.assertEqual(details["confidence"]["score"], 95)
        self.assertFalse(details["confidence"]["is_probability"])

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

    def test_fraud_model_monitoring_reports_window_and_review_metrics(self) -> None:
        user_token = self.register("model-monitor-user@example.com")
        with patch(
            "app.main.settings",
            SimpleNamespace(
                admin_emails=frozenset({"model-monitor-admin@example.com"})
            ),
        ):
            admin_token = self.register("model-monitor-admin@example.com")

        forbidden = self.client.get(
            "/admin/fraud-model/monitoring",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        self.assertEqual(forbidden.status_code, 403)
        evaluation_forbidden = self.client.get(
            "/admin/fraud-model/evaluation",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        self.assertEqual(evaluation_forbidden.status_code, 403)

        now = datetime.now(timezone.utc)
        with SessionLocal() as db:
            admin_user = db.scalar(
                select(User).where(User.email == "model-monitor-admin@example.com")
            )
            self.assertIsNotNone(admin_user)
            for index in range(20):
                is_fraud = index < 10
                db.add(
                    Transaction(
                        user_id=admin_user.id,
                        kind="transfer",
                        amount=100,
                        verification_status="not_applicable",
                        risk_score=80 if is_fraud else 10,
                        model_score=90 if is_fraud else 10,
                        risk_level="high" if is_fraud else "low",
                        action="hold" if is_fraud else "allow",
                        reasons=[],
                        review_status="Confirmed Fraud"
                        if is_fraud
                        else "False Positive",
                        created_at=now - timedelta(minutes=index + 1),
                    )
                )
            for index in range(20):
                db.add(
                    Transaction(
                        user_id=admin_user.id,
                        kind="transfer",
                        amount=100,
                        verification_status="not_applicable",
                        risk_score=10,
                        model_score=10,
                        risk_level="low",
                        action="allow",
                        reasons=[],
                        review_status="Open",
                        created_at=now
                        - timedelta(days=7, minutes=index + 1),
                    )
                )
            db.commit()

        response = self.client.get(
            "/admin/fraud-model/monitoring?window_days=7",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertGreaterEqual(report["current"]["sample_count"], 20)
        self.assertGreaterEqual(report["previous"]["sample_count"], 20)
        self.assertTrue(report["prediction_drift_evaluated"])
        performance = report["reviewed_performance"]
        self.assertGreaterEqual(performance["sample_count"], 20)
        self.assertEqual(
            performance["sample_count"],
            performance["true_positives"]
            + performance["false_positives"]
            + performance["true_negatives"]
            + performance["false_negatives"],
        )
        self.assertTrue(report["performance_alert_evaluated"])

        evaluation = self.client.get(
            "/admin/fraud-model/evaluation?window_days=7",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(evaluation.status_code, 200, evaluation.text)
        evaluation_report = evaluation.json()
        self.assertEqual(evaluation_report["evaluation_status"], "preliminary")
        self.assertEqual(
            evaluation_report["data_source"],
            "admin_reviewed_transaction_outcomes",
        )
        self.assertFalse(evaluation_report["independent_test_set"])
        self.assertGreaterEqual(
            evaluation_report["performance"]["sample_count"], 20
        )

    def test_retention_policy_and_expired_record_cleanup(self) -> None:
        user_token = self.register("retention-user@example.com")
        with patch(
            "app.main.settings",
            SimpleNamespace(
                admin_emails=frozenset({"retention-admin@example.com"})
            ),
        ):
            admin_token = self.register("retention-admin@example.com")

        forbidden = self.client.get(
            "/admin/data-retention",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        self.assertEqual(forbidden.status_code, 403)
        policy = self.client.get(
            "/admin/data-retention",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(policy.status_code, 200, policy.text)
        self.assertEqual(
            policy.json(),
            {
                "evidence_retention_days": 365,
                "transaction_retention_days": 365,
                "security_audit_retention_days": 30,
                "cleanup_interval_hours": 24,
            },
        )

        now = datetime.now(timezone.utc)
        evidence_filename = "expired-retention-test.enc"
        evidence_path = Path(
            os.environ["UPLOADS_DIR"], "evidence", evidence_filename
        )
        evidence_path.write_bytes(b"encrypted evidence")
        with SessionLocal() as db:
            user = db.scalar(
                select(User).where(User.email == "retention-user@example.com")
            )
            self.assertIsNotNone(user)
            expired_transaction = Transaction(
                user_id=user.id,
                kind="receipt",
                amount=100,
                verification_status="verified",
                risk_score=5,
                model_score=5,
                risk_level="low",
                action="allow",
                reasons=[],
                created_at=now - timedelta(days=366),
            )
            recent_transaction = Transaction(
                user_id=user.id,
                kind="receipt",
                amount=100,
                verification_status="verified",
                risk_score=5,
                model_score=5,
                risk_level="low",
                action="allow",
                reasons=[],
                created_at=now - timedelta(days=364),
            )
            db.add_all([expired_transaction, recent_transaction])
            db.flush()
            feedback = TransactionFeedback(
                transaction_id=expired_transaction.id,
                user_id=user.id,
                feedback_type="correct_result",
            )
            evidence = EvidenceRecord(
                user_id=user.id,
                filename=evidence_filename,
                content_type="image/png",
                sha256="a" * 64,
                size_bytes=18,
                created_at=now - timedelta(days=366),
            )
            db.add_all([feedback, evidence])
            db.flush()
            training_sample = FraudFeedbackTrainingSample(
                feedback_id=feedback.id,
                transaction_id=expired_transaction.id,
                features=[0.0, 0.1],
                label=0,
                reviewed_by=user.id,
            )
            custody_event = EvidenceCustodyEvent(
                evidence_id=evidence.id,
                actor_id=user.id,
                action="uploaded",
                content_sha256=evidence.sha256,
                previous_event_hash="0" * 64,
                event_hash="b" * 64,
            )
            old_audit = SecurityAuditLog(
                actor_id=user.id,
                actor_email=user.email,
                action="retention.test",
                created_at=now - timedelta(days=31),
            )
            old_provider_verification = APIVerificationHistory(
                provider_name="CBE",
                bank_slug="cbe",
                transaction_reference="expired-verification",
                status="verified",
                user_id=user.id,
                requested_at=now - timedelta(days=366),
            )
            old_expected_payment = ExpectedPayment(
                user_id=user.id,
                provider="cbe",
                expected_amount=100,
                reference="expired-payment",
                description="Expired test payment",
                created_at=now - timedelta(days=366),
            )
            db.add_all(
                [
                    training_sample,
                    custody_event,
                    old_audit,
                    old_provider_verification,
                    old_expected_payment,
                ]
            )
            db.commit()
            expired_transaction_id = expired_transaction.id
            recent_transaction_id = recent_transaction.id
            evidence_id = evidence.id
            feedback_id = feedback.id
            training_sample_id = training_sample.id
            audit_id = old_audit.id
            provider_verification_id = old_provider_verification.id
            expected_payment_id = old_expected_payment.id

        from app.main import _run_data_retention_once

        deleted = _run_data_retention_once()
        self.assertGreaterEqual(deleted["transactions_deleted"], 1)
        self.assertGreaterEqual(deleted["evidence_records_deleted"], 1)
        self.assertGreaterEqual(deleted["security_audit_logs_deleted"], 1)
        self.assertGreaterEqual(
            deleted["provider_verification_records_deleted"], 1
        )
        self.assertGreaterEqual(deleted["expected_payments_deleted"], 1)
        self.assertFalse(evidence_path.exists())
        with SessionLocal() as db:
            self.assertIsNone(db.get(Transaction, expired_transaction_id))
            self.assertIsNotNone(db.get(Transaction, recent_transaction_id))
            self.assertIsNone(db.get(EvidenceRecord, evidence_id))
            self.assertIsNone(db.get(TransactionFeedback, feedback_id))
            self.assertIsNone(db.get(FraudFeedbackTrainingSample, training_sample_id))
            self.assertIsNone(db.get(SecurityAuditLog, audit_id))
            self.assertIsNone(
                db.get(APIVerificationHistory, provider_verification_id)
            )
            self.assertIsNone(db.get(ExpectedPayment, expected_payment_id))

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
