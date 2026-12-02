"""Configurable rule checks shared by payment, receipt, and SMS submissions."""
from dataclasses import dataclass
import os
import re
from urllib.parse import urlparse


@dataclass(frozen=True)
class Finding:
    rule_id: str
    name: str
    severity: str
    explanation: str

    @property
    def points(self) -> int:
        return {"low": 5, "medium": 15, "high": 30}[self.severity]

    def as_dict(self) -> dict[str, str | int]:
        return {"rule_id": self.rule_id, "name": self.name, "severity": self.severity,
                "points": self.points, "explanation": self.explanation}


def classify(findings: list[Finding], base_score: int = 0) -> tuple[int, str, str]:
    score = min(100, max(base_score, sum(item.points for item in findings)))
    level = "low" if score < 20 else "medium" if score < 50 else "high"
    action = "allow" if score < 20 else "step_up" if score < 50 else "hold"
    return score, level, action


def _finding(rule_id: str, name: str, severity: str, explanation: str) -> Finding:
    return Finding(rule_id, name, severity, explanation)


def payment_rules(*, provider: str | None, reference: str | None, amount: float,
                  existing_duplicate: bool, velocity: int, failed_attempts: int,
                  min_amount: float | None = None, max_amount: float | None = None) -> list[Finding]:
    found: list[Finding] = []
    min_amount = float(os.getenv("FRAUD_MIN_PAYMENT_AMOUNT", "0.01")) if min_amount is None else min_amount
    max_amount = float(os.getenv("FRAUD_MAX_PAYMENT_AMOUNT", "100000000")) if max_amount is None else max_amount
    if not (provider and provider.strip() and reference and reference.strip()):
        found.append(_finding("R01", "Missing Payment Information", "medium",
                              "A provider and transaction reference are required."))
    if amount < min_amount or amount > max_amount:
        found.append(_finding("R02", "Invalid Payment Amount", "high",
                              f"Amount must be between {min_amount:g} and {max_amount:g}."))
    if existing_duplicate:
        found.append(_finding("R04", "Duplicate Transaction", "high",
                              "This transaction reference already exists in the transaction history."))
    if velocity >= int(os.getenv("FRAUD_VELOCITY_LIMIT", "10")):
        found.append(_finding("R07", "Suspicious Transaction Frequency", "medium",
                              f"{velocity} transactions were submitted within the configured time window."))
    if failed_attempts >= int(os.getenv("FRAUD_FAILED_LIMIT", "3")):
        found.append(_finding("R20", "Multiple Failed Payments", "high",
                              f"{failed_attempts} failed payment attempts were recorded within the configured time window."))
    return found


_SUSPICIOUS_TERMS = tuple(x.strip().lower() for x in os.getenv(
    "FRAUD_SUSPICIOUS_KEYWORDS",
    "you won,prize,lottery,account blocked,verify your account,urgent,send back,wrong transfer",
).split(",") if x.strip())
_TRUSTED_SENDERS = frozenset(x.strip().lower() for x in os.getenv("FRAUD_TRUSTED_SENDERS", "").split(",") if x.strip())
_SHORTENERS = {"bit.ly", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "buff.ly", "cutt.ly"}
_SUSPICIOUS_DOMAINS = frozenset(x.strip().lower().lstrip(".") for x in os.getenv(
    "FRAUD_SUSPICIOUS_DOMAINS", "fraudguard-login.example,verify-wallet.example,secure-payment.example"
).split(",") if x.strip())
_SENSITIVE = re.compile(r"\b(pin|password|passcode|otp|one[- ]time\s+(?:password|code)|verification code|security code)\b", re.I)


def sms_rules(*, text: str, sender: str | None) -> list[Finding]:
    found: list[Finding] = []
    lower = text.lower()
    hits = [term for term in _SUSPICIOUS_TERMS if term in lower]
    if hits:
        found.append(_finding("R09", "Suspicious SMS Keywords", "medium",
                              "Contains configured suspicious keyword(s): " + ", ".join(hits[:5]) + "."))
    urls = re.findall(r"(?:https?://|www\.)[^\s<>\"']+", text, flags=re.I)
    suspicious = []
    for raw in urls:
        parsed = urlparse(raw if "://" in raw else "http://" + raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (host in _SHORTENERS or host.endswith((".zip", ".mov", ".click", ".top", ".xyz"))
                or re.match(r"\d+\.\d+\.\d+\.\d+", host) or "xn--" in host
                or any(host == domain or host.endswith("." + domain) for domain in _SUSPICIOUS_DOMAINS)):
            suspicious.append(host or raw)
        # A trusted brand embedded in a different domain is a misleading link.
        if any(name in host and host != name and not host.endswith("." + name) for name in _TRUSTED_SENDERS):
            suspicious.append(host)
    if suspicious:
        found.append(_finding("R10", "Suspicious URLs", "high",
                              "Contains shortened, risky, IP-based, or misleading URL(s): " + ", ".join(dict.fromkeys(suspicious)) + "."))
    # Unknown senders are intentionally not treated as fraudulent. This rule flags a spoofed
    # trusted name carried in a different sender value when trusted values are configured.
    if sender and _TRUSTED_SENDERS and sender.strip().lower() not in _TRUSTED_SENDERS:
        normalized = re.sub(r"[^a-z0-9]", "", sender.lower())
        if any(re.sub(r"[^a-z0-9]", "", trusted) in normalized or normalized in re.sub(r"[^a-z0-9]", "", trusted)
               for trusted in _TRUSTED_SENDERS if len(normalized) >= 4):
            found.append(_finding("R11", "Unverified Sender", "medium",
                                  "Sender resembles a configured trusted sender but does not match it exactly."))
    if _SENSITIVE.search(text) and re.search(r"\b(send|share|reply|provide|enter|tell|give|confirm|submit)\b", lower):
        found.append(_finding("R12", "PIN/OTP Requests", "high",
                              "Message asks the recipient to provide a PIN, password, OTP, or security code."))
    return found


def receipt_rules(*, image_hash: str | None, duplicate_hash: bool,
                  entered_amount: float | None, actual_amount: float,
                  required_missing: list[str]) -> list[Finding]:
    found: list[Finding] = []
    if image_hash and duplicate_hash:
        found.append(_finding("R15", "Duplicate Receipt", "high",
                              "The uploaded receipt image has the same SHA-256 hash as a previously submitted receipt."))
    if entered_amount is not None and abs(entered_amount - actual_amount) > 0.01:
        found.append(_finding("R16", "Receipt Amount Mismatch", "high",
                              f"Receipt amount {entered_amount:.2f} differs from transaction amount {actual_amount:.2f}."))
    if required_missing:
        found.append(_finding("R17", "Invalid Receipt Information", "medium",
                              "Receipt is missing required valid field(s): " + ", ".join(required_missing) + "."))
    return found
