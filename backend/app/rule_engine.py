"""Configurable rule checks shared by payment, receipt, and SMS submissions."""
from dataclasses import dataclass
import os
import re
import ipaddress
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
_MULTILINGUAL_SUSPICIOUS_TERMS = (
    "አሸንፈዋል",
    "ሽልማት",
    "ሎተሪ",
    "አካውንትዎ ታግዷል",
    "በአስቸኳይ",
    "ገንዘብ መልሱ",
    "በስህተት",
    "injifatteetta",
    "badhaasa",
    "cufameera",
    "ariifachiisaa",
    "maallaqa deebisi",
    "ሕሳብካ ተዓጽዩ",
    "ቀልጢፍካ",
)
_TRUSTED_SENDERS = frozenset(x.strip().lower() for x in os.getenv("FRAUD_TRUSTED_SENDERS", "").split(",") if x.strip())
_SHORTENERS = {"bit.ly", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "buff.ly", "cutt.ly"}
_TRUSTED_DOMAINS = frozenset(
    x.strip().lower().rstrip(".")
    for x in os.getenv("FRAUD_TRUSTED_DOMAINS", "").split(",")
    if x.strip()
)
_SUSPICIOUS_DOMAINS = frozenset(x.strip().lower().lstrip(".") for x in os.getenv(
    "FRAUD_SUSPICIOUS_DOMAINS", "fraudguard-login.example,verify-wallet.example,secure-payment.example"
).split(",") if x.strip())
_SENSITIVE = re.compile(r"\b(pin|password|passcode|otp|one[- ]time\s+(?:password|code)|verification code|security code)\b", re.I)
_MULTILINGUAL_SENSITIVE = re.compile(
    r"(ፒን|ኦቲፒ|የይለፍ\s*ቃል|ሚስጥራዊ\s*ቁጽሪ|icciitii)",
    re.I,
)
_MULTILINGUAL_REQUEST = re.compile(
    r"(ላክ|ስጥ|አስገባ|አረጋግጥ|ላኩ|ስጡ|kenni|galchi)",
    re.I,
)
_URL_CANDIDATE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+", re.I)
_TRAILING_URL_PUNCTUATION = ".,;:!?)]}>'\""


def url_rules(text: str) -> list[Finding]:
    found: list[Finding] = []
    seen: set[str] = set()
    risky: list[tuple[str, str, str]] = []
    for candidate in _URL_CANDIDATE.findall(text):
        raw = candidate.rstrip(_TRAILING_URL_PUNCTUATION)
        try:
            parsed = urlparse(raw if "://" in raw else "http://" + raw)
            host = (parsed.hostname or "").lower().rstrip(".")
        except ValueError:
            risky.append((raw[:200], "URL has an invalid or deceptive structure.", "high"))
            continue
        if not host or host in seen:
            continue
        seen.add(host)

        if parsed.username is not None or parsed.password is not None:
            risky.append((host, "URL credentials hide the actual destination.", "high"))
        if host in _SHORTENERS:
            risky.append((host, "URL uses a link-shortening service.", "high"))
        if any(host == domain or host.endswith("." + domain) for domain in _SUSPICIOUS_DOMAINS):
            risky.append((host, "URL matches a configured suspicious domain.", "high"))
        try:
            ipaddress.ip_address(host)
            risky.append((host, "URL points directly to an IP address.", "high"))
        except ValueError:
            try:
                ascii_host = host.encode("idna").decode("ascii")
            except UnicodeError:
                ascii_host = host
            if "xn--" in ascii_host:
                risky.append((host, "URL contains an internationalized domain that may imitate another site.", "high"))
        if host.endswith((".zip", ".mov", ".click", ".top", ".xyz")):
            risky.append((host, "URL uses a high-risk top-level domain.", "medium"))
        if parsed.scheme == "http":
            risky.append((host, "URL does not use HTTPS.", "medium"))

        for trusted in _TRUSTED_DOMAINS:
            trusted_host = urlparse(
                trusted if "://" in trusted else "https://" + trusted
            ).hostname
            if not trusted_host:
                continue
            trusted_host = trusted_host.lower().rstrip(".")
            if (
                trusted_host in host
                and host != trusted_host
                and not host.endswith("." + trusted_host)
            ):
                risky.append((
                    host,
                    f"URL imitates configured trusted domain {trusted_host}.",
                    "high",
                ))
                break

    if risky:
        severity = "high" if any(item[2] == "high" for item in risky) else "medium"
        evidence = "; ".join(
            f"{host}: {reason}" for host, reason, _ in risky[:5]
        )
        found.append(_finding(
            "R10",
            "Suspicious or Phishing URL",
            severity,
            evidence,
        ))
    return found


def sms_rules(*, text: str, sender: str | None) -> list[Finding]:
    found: list[Finding] = []
    lower = text.lower()
    hits = [term for term in (*_SUSPICIOUS_TERMS, *_MULTILINGUAL_SUSPICIOUS_TERMS) if term in lower]
    if hits:
        found.append(_finding("R09", "Suspicious SMS Keywords", "medium",
                              "Contains configured suspicious keyword(s): " + ", ".join(hits[:5]) + "."))
    found.extend(url_rules(text))
    # Unknown senders are intentionally not treated as fraudulent. This rule flags a spoofed
    # trusted name carried in a different sender value when trusted values are configured.
    if sender and _TRUSTED_SENDERS and sender.strip().lower() not in _TRUSTED_SENDERS:
        normalized = re.sub(r"[^a-z0-9]", "", sender.lower())
        if any(re.sub(r"[^a-z0-9]", "", trusted) in normalized or normalized in re.sub(r"[^a-z0-9]", "", trusted)
               for trusted in _TRUSTED_SENDERS if len(normalized) >= 4):
            found.append(_finding("R11", "Unverified Sender", "medium",
                                  "Sender resembles a configured trusted sender but does not match it exactly."))
    sensitive_request = (
        _SENSITIVE.search(text)
        and re.search(r"\b(send|share|reply|provide|enter|tell|give|confirm|submit)\b", lower)
    ) or (
        _MULTILINGUAL_SENSITIVE.search(text)
        and _MULTILINGUAL_REQUEST.search(text)
    )
    if sensitive_request:
        found.append(_finding("R12", "PIN/OTP Requests", "high",
                              "Message asks the recipient to provide a PIN, password, OTP, or security code."))
    return found


def qr_destination_rules(*, qr_data: str | None, expected_destination: str | None = None) -> list[Finding]:
    if not qr_data:
        return []

    value = qr_data.strip()
    lower = value.lower()
    found: list[Finding] = []
    url = urlparse(value if "://" in value else "http://" + value)
    host = (url.hostname or "").lower().rstrip(".")

    if re.match(r"^https?://", lower):
        if not lower.startswith("https://"):
            found.append(_finding(
                "R18", "Insecure QR Destination",
                "high",
                "The QR code uses HTTP instead of HTTPS.",
            ))
    elif re.match(r"^(tel:|sms:|upi:|ethereum:|bitcoin:|bank:)", lower):
        if not re.match(r"^upi://pay", lower):
            found.append(_finding(
                "R18", "Non-Web QR Destination",
                "medium",
                "The QR code uses a custom destination scheme that should be checked in the official app.",
            ))
    else:
        found.append(_finding(
            "R18", "Unrecognized QR Destination",
            "medium",
            "The QR code does not contain a recognized web or payment destination.",
        ))

    if host:
        if re.match(r"\d+\.\d+\.\d+\.\d+", host) or "xn--" in host:
            found.append(_finding(
                "R19", "Suspicious QR Host",
                "high",
                "The QR destination uses an IP address or internationalized domain.",
            ))
        if host in _SHORTENERS:
            found.append(_finding(
                "R19", "Shortened QR Destination",
                "high",
                "The QR code redirects through a URL-shortening service.",
            ))

    if expected_destination:
        expected = urlparse(
            expected_destination if "://" in expected_destination
            else "https://" + expected_destination
        )
        expected_host = (expected.hostname or "").lower().rstrip(".")
        if not host or not expected_host or (
            host != expected_host and not host.endswith("." + expected_host)
        ):
            found.append(_finding(
                "R21", "QR Destination Mismatch",
                "high",
                "The QR destination does not match the expected payment destination.",
            ))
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


def recipient_rules(*, expected: str | None, actual: str | None) -> tuple[str, list[Finding]]:
    if not expected or not expected.strip():
        return "not_requested", []
    if not actual or not actual.strip():
        return "unable_to_verify", [
            _finding(
                "R22",
                "Recipient Could Not Be Verified",
                "medium",
                "The provider did not return recipient details to compare with the intended recipient.",
            )
        ]
    normalize = lambda value: re.sub(r"[\W_]+", "", value.casefold())
    if normalize(expected) != normalize(actual):
        return "mismatch", [
            _finding(
                "R22",
                "Recipient Mismatch",
                "high",
                "The provider recipient does not match the intended recipient.",
            )
        ]
    return "matched", []
