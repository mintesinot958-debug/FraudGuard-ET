import unittest

from app.fraud import FraudScorer, assess_comprehensive, fraud_scorer


class ComprehensiveFraudTests(unittest.TestCase):
    def test_combines_transaction_message_and_qr_signals(self):
        baseline = fraud_scorer.assess(
            amount=500,
            hour=14,
            account_age_days=400,
            transactions_24h=1,
            new_recipient=False,
            sim_changed=False,
        )
        result = assess_comprehensive(
            base_assessment=baseline,
            message="Urgent: share your OTP at http://192.0.2.10/login",
            sender="Bank Support",
            qr_data="http://192.0.2.10/pay",
            expected_destination="official.example",
        )

        assert result.score >= 60
        assert result.model_score == baseline.model_score
        assert {"R09", "R10", "R12", "R18", "R19", "R21"}.issubset(
            {rule["rule_id"] for rule in result.triggered_rules}
        )

    def test_requires_complete_transaction_model_inputs(self):
        with self.assertRaises(ValueError):
            assess_comprehensive(amount=100)

    def test_feedback_model_waits_for_reviewed_examples_from_both_classes(self):
        scorer = FraudScorer()
        features = [
            [2.0 + index / 10, 0.1, 0.1, 0, 1, 0, 0, 0]
            for index in range(5)
        ] + [
            [10.0 + index / 10, 0.9, 0.8, 0, 1, 0, 0, 0]
            for index in range(5)
        ]
        labels = [0] * 5 + [1] * 5

        self.assertFalse(
            scorer.update_feedback_model(
                features[:9],
                labels[:9],
                version=(9, "first"),
            )
        )
        self.assertIsNone(scorer.feedback_probability(features[-1]))
        self.assertTrue(
            scorer.update_feedback_model(
                features,
                labels,
                version=(10, "ready"),
            )
        )
        self.assertLess(
            scorer.feedback_probability(features[0]),
            scorer.feedback_probability(features[-1]),
        )


if __name__ == "__main__":
    unittest.main()
