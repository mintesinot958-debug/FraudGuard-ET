import unittest
from unittest.mock import patch

from app.rule_engine import payment_rules, receipt_rules, sms_rules, classify


class RuleEngineTests(unittest.TestCase):
    def ids(self, findings):
        return {item.rule_id for item in findings}

    def test_payment_rules_legitimate_and_triggers(self):
        clean = payment_rules(provider="cbe", reference="REF-1", amount=500,
                              existing_duplicate=False, velocity=1, failed_attempts=0)
        self.assertEqual(clean, [])
        flagged = payment_rules(provider=None, reference=None, amount=0,
                                existing_duplicate=True, velocity=10, failed_attempts=3)
        self.assertEqual(self.ids(flagged), {"R01", "R02", "R04", "R07", "R20"})

    def test_sms_rules_normal_keywords_links_sender_and_sensitive_requests(self):
        self.assertEqual(sms_rules(text="Payment received ETB 500", sender="Bank"), [])
        findings = sms_rules(
            text="Urgent! Your account blocked. Share your OTP at https://bit.ly/pay",
            sender="CBE-Support",
        )
        self.assertTrue({"R09", "R10", "R12"}.issubset(self.ids(findings)))
        with patch("app.rule_engine._TRUSTED_SENDERS", frozenset({"cbe"})):
            spoof = sms_rules(text="Please review", sender="CBE-support")
        self.assertIn("R11", self.ids(spoof))
        # An unknown sender alone is not considered fraudulent.
        self.assertEqual(sms_rules(text="Payment received", sender="Unlisted Bank"), [])

    def test_receipt_rules_hash_amount_and_required_fields(self):
        self.assertEqual(receipt_rules(image_hash="abc", duplicate_hash=False,
                                       entered_amount=500, actual_amount=500,
                                       required_missing=[]), [])
        findings = receipt_rules(image_hash="abc", duplicate_hash=True,
                                 entered_amount=450, actual_amount=500,
                                 required_missing=["transaction reference"])
        self.assertEqual(self.ids(findings), {"R15", "R16", "R17"})

    def test_severity_points_and_classification(self):
        findings = payment_rules(provider=None, reference=None, amount=0,
                                  existing_duplicate=False, velocity=0, failed_attempts=0)
        self.assertEqual([item.points for item in findings], [15, 30])
        self.assertEqual(classify(findings)[:2], (45, "medium"))


if __name__ == "__main__":
    unittest.main()
