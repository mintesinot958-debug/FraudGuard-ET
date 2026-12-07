from dataclasses import dataclass
from typing import Sequence

import numpy as np
from sklearn.ensemble import IsolationForest
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline, make_pipeline
from sklearn.preprocessing import StandardScaler
from .rule_engine import Finding, qr_destination_rules, sms_rules

FEEDBACK_MINIMUM_PER_CLASS = 5


def feedback_features(
    *,
    amount: float,
    risk_score: int,
    model_score: int,
    kind: str,
    verification_status: str,
) -> list[float]:
    return [
        float(np.log1p(max(amount, 0.0))),
        risk_score / 100.0,
        model_score / 100.0,
        float(kind == "receipt"),
        float(kind == "transfer"),
        float(kind == "sms"),
        float(verification_status == "verified"),
        float(
            verification_status
            in {
                "unverified",
                "not_verified",
                "unable_to_verify",
                "connection_error",
            }
        ),
    ]


@dataclass(frozen=True)
class RiskAssessment:
    score: int
    model_score: int
    level: str
    action: str
    reasons: list[str]


@dataclass(frozen=True)
class ComprehensiveAssessment:
    score: int
    model_score: int
    level: str
    action: str
    reasons: list[str]
    triggered_rules: list[dict[str, str | int]]


class FraudScorer:
    """Real AI Mode: Uses Isolation Forest for anomaly detection."""

    def __init__(self) -> None:
        # Generate synthetic 'normal' training data
        rng = np.random.default_rng(2026)
        samples = np.column_stack(
            (
                np.log1p(rng.lognormal(mean=7.2, sigma=1.15, size=1000)),
                rng.integers(0, 3650, size=1000),
                rng.poisson(lam=2.5, size=1000),
                rng.integers(0, 24, size=1000),
                rng.binomial(1, 0.02, size=1000),
                rng.binomial(1, 0.15, size=1000),
            )
        )
        self.model = IsolationForest(
            n_estimators=100,
            contamination=0.03,
            random_state=2026,
        ).fit(samples)
        
        scores = self.model.score_samples(samples)
        self.lower_bound = float(np.quantile(scores, 0.01))
        self.upper_bound = float(np.quantile(scores, 0.99))
        self.feedback_model: Pipeline | None = None
        self.feedback_model_version: tuple[int, str | None] | None = None
        self.feedback_training_sample_count = 0

    def update_feedback_model(
        self,
        features: Sequence[Sequence[float]],
        labels: Sequence[int],
        *,
        version: tuple[int, str | None],
    ) -> bool:
        if len(features) != len(labels):
            raise ValueError("Feedback feature and label counts must match.")
        if any(label not in (0, 1) for label in labels):
            raise ValueError("Feedback labels must be binary.")

        self.feedback_model_version = version
        self.feedback_training_sample_count = len(labels)
        class_counts = {label: labels.count(label) for label in (0, 1)}
        if min(class_counts.values()) < FEEDBACK_MINIMUM_PER_CLASS:
            self.feedback_model = None
            return False

        model = make_pipeline(
            StandardScaler(),
            LogisticRegression(class_weight="balanced", max_iter=500, random_state=2026),
        )
        model.fit(np.asarray(features, dtype=float), np.asarray(labels, dtype=int))
        self.feedback_model = model
        return True

    def feedback_probability(self, features: Sequence[float]) -> float | None:
        if self.feedback_model is None:
            return None
        probability = self.feedback_model.predict_proba(
            np.asarray([features], dtype=float)
        )[0, 1]
        return float(probability)

    def assess(
        self,
        amount: float,
        hour: int,
        account_age_days: int,
        transactions_24h: int,
        new_recipient: bool,
        sim_changed: bool,
    ) -> RiskAssessment:
        rule_score = 0
        reasons: list[str] = []

        def add(points: int, reason: str) -> None:
            nonlocal rule_score
            rule_score += points
            reasons.append(reason)

        # Base Rules
        if amount >= 50_000: add(25, "High amount (>= ETB 50,000)")
        if account_age_days < 7 and amount >= 10_000: add(25, "New account with large transfer")
        if hour < 5 or hour >= 23: add(10, "Night-time activity")
        if transactions_24h >= 10: add(20, "High velocity: 10+ transfers in 24h")
        if sim_changed and amount >= 5_000: add(30, "Recent SIM change + sizeable transfer")

        # AI Anomaly Detection
        features = np.array([[
            np.log1p(amount), account_age_days, transactions_24h, hour,
            int(sim_changed), int(new_recipient)
        ]])
        raw_score = float(self.model.score_samples(features)[0])
        span = max(self.upper_bound - self.lower_bound, 1e-6)
        model_score = round(100 * np.clip((self.upper_bound - raw_score) / span, 0, 1))
        
        # Combine AI and Rules
        score = min(100, max(rule_score, round(model_score * 0.7)))
        if model_score >= 70:
            reasons.append(f"AI Detection: Unusual transaction pattern ({model_score}/100)")

        level = "low" if score < 30 else "medium" if score < 60 else "high"
        action = "allow" if score < 30 else "step_up" if score < 60 else "hold" if score < 80 else "block"
        return RiskAssessment(score, model_score, level, action, reasons)


def assess_comprehensive(
    *,
    base_assessment: RiskAssessment | None = None,
    base_score: int = 0,
    amount: float | None = None,
    hour: int | None = None,
    account_age_days: int | None = None,
    transactions_24h: int | None = None,
    new_recipient: bool = False,
    sim_changed: bool = False,
    message: str | None = None,
    sender: str | None = None,
    qr_data: str | None = None,
    expected_destination: str | None = None,
    additional_findings: list[Finding] | None = None,
) -> ComprehensiveAssessment:
    findings = list(additional_findings or [])
    reasons: list[str] = []
    model_score = base_assessment.model_score if base_assessment else 0
    score_floor = max(base_score, base_assessment.score if base_assessment else 0)

    transaction_values = (
        amount,
        hour,
        account_age_days,
        transactions_24h,
    )
    if any(value is not None for value in transaction_values):
        if (
            amount is None
            or hour is None
            or account_age_days is None
            or transactions_24h is None
        ):
            raise ValueError("Transaction model inputs must be supplied together.")
        transaction_assessment = fraud_scorer.assess(
            amount=amount,
            hour=hour,
            account_age_days=account_age_days,
            transactions_24h=transactions_24h,
            new_recipient=new_recipient,
            sim_changed=sim_changed,
        )
        model_score = transaction_assessment.model_score
        score_floor = max(score_floor, transaction_assessment.score)
        reasons.extend(transaction_assessment.reasons)

    if base_assessment:
        reasons.extend(base_assessment.reasons)

    if message:
        findings.extend(sms_rules(text=message, sender=sender))
    if qr_data:
        findings.extend(qr_destination_rules(
            qr_data=qr_data,
            expected_destination=expected_destination,
        ))

    rule_score = min(100, sum(finding.points for finding in findings))
    score = min(100, max(rule_score, score_floor, round(model_score * 0.7)))
    if model_score >= 70 and not any("AI Detection:" in reason for reason in reasons):
        reasons.append(f"AI Detection: Unusual transaction pattern ({model_score}/100)")
    reasons.extend(f"{finding.rule_id}: {finding.explanation}" for finding in findings)
    level = "low" if score < 20 else "medium" if score < 50 else "high"
    action = "allow" if score < 20 else "step_up" if score < 50 else "hold"
    return ComprehensiveAssessment(
        score=score,
        model_score=model_score,
        level=level,
        action=action,
        reasons=reasons,
        triggered_rules=[finding.as_dict() for finding in findings],
    )


fraud_scorer = FraudScorer()
