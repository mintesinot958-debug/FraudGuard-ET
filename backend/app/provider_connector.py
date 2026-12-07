"""Secure, configurable connector for administrator registered payment APIs."""
from dataclasses import dataclass
import base64
import hashlib
import ipaddress
import json
import logging
import socket
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

import httpx
from cryptography.fernet import Fernet, InvalidToken

from .config import settings
from .models import APIProvider, ProviderCredential

logger = logging.getLogger(__name__)


def _fernet() -> Fernet:
    configured = __import__("os").getenv("PROVIDER_ENCRYPTION_KEY")
    if configured:
        return Fernet(configured.encode())
    # Keep the default stable across restarts; production deployments should set
    # PROVIDER_ENCRYPTION_KEY independently and back it up with JWT_SECRET.
    key = hashlib.sha256((settings.jwt_secret + ":fraudguard-provider-secrets").encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_secret(value: str | None) -> str | None:
    if not value:
        return None
    return _fernet().encrypt(value.encode()).decode()


def decrypt_secret(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return _fernet().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError):
        logger.exception("Provider credential could not be decrypted; check encryption key configuration.")
        raise ValueError("Provider credentials cannot be decrypted with the configured key.") from None


def _validate_public_https(url: str) -> str:
    parsed = urlparse(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.fragment or parsed.query or len(url) > 500):
        raise ValueError("Provider URLs must be valid HTTPS URLs without embedded credentials or fragments.")
    host = parsed.hostname.rstrip(".").lower()
    if host in {"localhost", "metadata.google.internal"} or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("Private and local network endpoints are not allowed.")
    try:
        literal_ip = ipaddress.ip_address(host)
        addresses = [literal_ip]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)]
        except OSError:
            # During registration, syntax is still validated; connectivity is checked on test/use.
            addresses = []
    if any(not address.is_global for address in addresses):
        raise ValueError("Provider URLs cannot resolve to private, loopback, or reserved IP addresses.")
    return url


def endpoint_url(provider: APIProvider, path: str | None = None) -> str:
    base = _validate_public_https(provider.base_url)
    target = urljoin(base.rstrip("/") + "/", (path or provider.verification_endpoint).lstrip("/"))
    _validate_public_https(target)
    return target


def validate_provider_urls(base_url: str, verification_endpoint: str, token_endpoint: str | None = None) -> None:
    parsed_endpoint = urlparse(verification_endpoint)
    if (parsed_endpoint.scheme or parsed_endpoint.netloc or parsed_endpoint.query
            or parsed_endpoint.fragment or "\\" in verification_endpoint
            or any(part == ".." for part in parsed_endpoint.path.split("/"))):
        raise ValueError("Verification endpoint must be a relative path without traversal or query parameters.")
    class Config:
        pass
    candidate = Config()
    candidate.base_url = base_url
    candidate.verification_endpoint = verification_endpoint
    endpoint_url(candidate)
    if token_endpoint:
        _validate_public_https(token_endpoint)


def _xml_value(element: ET.Element):
    children = list(element)
    if not children:
        return element.text or ""
    result = {}
    for child in children:
        value = _xml_value(child)
        if child.tag in result:
            result[child.tag] = result[child.tag] + [value] if isinstance(result[child.tag], list) else [result[child.tag], value]
        else:
            result[child.tag] = value
    return result


def parse_response(response: httpx.Response, response_format: str) -> dict:
    try:
        if response_format == "XML":
            return _xml_value(ET.fromstring(response.content))
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("The API response must be a JSON object.")
        return data
    except (ValueError, ET.ParseError) as exc:
        raise ValueError("The provider returned an unsupported or invalid response format.") from exc


def _path_value(data: dict, path: str | None):
    if not path:
        return None
    value = data
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        else:
            return None
    return value


def _provider_auth(provider: APIProvider, credential: ProviderCredential | None) -> dict[str, str]:
    headers = {"Accept": "application/json" if provider.request_format == "JSON" else "application/xml"}
    key = decrypt_secret(credential.api_key_encrypted if credential else None)
    secret = decrypt_secret(credential.api_secret_encrypted if credential else None)
    if provider.auth_type == "api_key" and key:
        if not provider.api_key_header.replace("-", "").isalnum():
            raise ValueError("API key header name is invalid.")
        headers[provider.api_key_header] = key
    elif provider.auth_type == "bearer_token" and key:
        headers["Authorization"] = f"Bearer {key}"
    elif provider.auth_type == "oauth2":
        if not provider.token_endpoint or not key or not secret:
            raise ValueError("OAuth2 requires a token endpoint, client ID, and client secret.")
        token_url = _validate_public_https(provider.token_endpoint)
        with httpx.Client(timeout=provider.timeout_seconds, follow_redirects=False, trust_env=False) as client:
            token_response = client.post(token_url, data={
                "grant_type": "client_credentials", "client_id": key, "client_secret": secret,
            })
        if token_response.status_code in (401, 403):
            raise PermissionError("The provider rejected its OAuth2 credentials.")
        if token_response.status_code >= 400:
            raise ConnectionError(f"OAuth2 token endpoint returned HTTP {token_response.status_code}.")
        try:
            token = token_response.json().get("access_token")
        except (ValueError, AttributeError):
            token = None
        if not isinstance(token, str) or not token:
            raise ValueError("The OAuth2 endpoint did not return an access token.")
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _request_body(provider: APIProvider, reference: str | None, amount: float | None, account_number: str | None, phone_number: str | None, qr_data: str | None, recipient_name: str | None = None) -> dict[str, object]:
    standard = {"reference": reference, "amount": amount, "account_number": account_number, "phone_number": phone_number, "qr_data": qr_data, "recipient_name": recipient_name}
    mapping = provider.request_mapping or {"reference": "reference", "amount": "amount"}
    output = {}
    for standard_name, api_name in mapping.items():
        if standard_name in standard and standard[standard_name] is not None:
            output[api_name] = standard[standard_name]
    return output


def _send(provider: APIProvider, credential: ProviderCredential | None, reference: str | None, amount: float | None, account_number: str | None, phone_number: str | None, qr_data: str | None, recipient_name: str | None = None) -> httpx.Response:
    url = endpoint_url(provider)
    headers = _provider_auth(provider, credential)
    body = _request_body(provider, reference, amount, account_number, phone_number, qr_data, recipient_name)
    if provider.request_format == "JSON":
        headers["Content-Type"] = "application/json"
        content = json.dumps(body)
    else:
        root = ET.Element("request")
        for key, value in body.items():
            ET.SubElement(root, str(key)).text = str(value)
        headers["Content-Type"] = "application/xml"
        content = ET.tostring(root, encoding="unicode")
    with httpx.Client(timeout=provider.timeout_seconds, follow_redirects=False, trust_env=False) as client:
        if provider.request_method == "GET":
            response = client.get(url, params=body, headers=headers)
        else:
            response = client.post(url, content=content, headers=headers)
    return response


@dataclass(frozen=True)
class ConnectorResult:
    status: str
    response_status: int | None
    amount: float | None
    details: dict[str, object]
    message: str


def verify_transaction(provider: APIProvider, credential: ProviderCredential | None, *, reference: str | None, amount: float | None = None, account_number: str | None = None, phone_number: str | None = None, qr_data: str | None = None, recipient_name: str | None = None) -> ConnectorResult:
    try:
        response = _send(provider, credential, reference, amount, account_number, phone_number, qr_data, recipient_name)
    except httpx.TimeoutException:
        return ConnectorResult("connection_error", None, None, {}, "The provider API timed out.")
    except (httpx.HTTPError, OSError, ConnectionError, PermissionError, ValueError) as exc:
        status = "connection_error"
        if isinstance(exc, PermissionError):
            return ConnectorResult(status, 401, None, {}, str(exc))
        logger.warning("Provider %s request failed: %s", provider.slug, type(exc).__name__)
        return ConnectorResult(status, None, None, {}, str(exc)[:300])
    if response.status_code in (401, 403):
        return ConnectorResult("connection_error", response.status_code, None, {}, "Provider authentication failed; check stored credentials.")
    if response.is_redirect:
        return ConnectorResult("connection_error", response.status_code, None, {}, "Provider redirected the request; redirects are disabled for security.")
    if response.status_code >= 500:
        return ConnectorResult("connection_error", response.status_code, None, {}, "Provider service returned a server error.")
    try:
        data = parse_response(response, provider.request_format)
    except ValueError as exc:
        return ConnectorResult("unable_to_verify", response.status_code, None, {}, str(exc))
    mapping = provider.response_mapping or {}
    raw_status = _path_value(data, mapping.get("status"))
    normalized = str(raw_status).strip().casefold() if raw_status is not None else ""
    external_reference = _path_value(data, mapping.get("reference"))
    external_amount = _path_value(data, mapping.get("amount"))
    external_recipient = _path_value(
        data,
        mapping.get("recipient_name") or mapping.get("receiver_name") or mapping.get("recipient"),
    )
    message = _path_value(data, mapping.get("message"))
    parsed_amount = None
    if external_amount is not None:
        try:
            parsed_amount = float(external_amount)
        except (TypeError, ValueError):
            return ConnectorResult("unable_to_verify", response.status_code, None, {}, "Provider returned an invalid transaction amount.")
    details: dict[str, object] = {"provider_status": str(raw_status)[:100] if raw_status is not None else None}
    if isinstance(external_reference, (str, int)):
        details["provider_reference"] = str(external_reference)[:200]
    if isinstance(external_recipient, str):
        details["recipient_name"] = external_recipient[:200]
    if message is not None:
        details["provider_message"] = str(message)[:300]
    if response.status_code >= 400:
        return ConnectorResult("unable_to_verify", response.status_code, parsed_amount, details, "Provider rejected the verification request.")
    if normalized in {"pending", "processing", "in_progress"}:
        return ConnectorResult("pending", response.status_code, parsed_amount, details, "Provider reports that this transaction is pending.")
    if normalized in {"false", "0", "not_found", "not found", "failed", "rejected", "declined", "not_verified", "invalid"}:
        return ConnectorResult("not_verified", response.status_code, parsed_amount, details, "Provider did not confirm this transaction.")
    if normalized in {"verified", "success", "successful", "completed", "paid", "approved", "true"}:
        if reference and isinstance(external_reference, (str, int)) and str(external_reference).strip() != reference.strip():
            return ConnectorResult("not_verified", response.status_code, parsed_amount, details, "Provider transaction reference does not match the submitted receipt.")
        if amount is not None and parsed_amount is not None and abs(amount - parsed_amount) > 0.01:
            return ConnectorResult("not_verified", response.status_code, parsed_amount, details, "Provider transaction amount does not match the submitted receipt.")
        return ConnectorResult("verified", response.status_code, parsed_amount, details, "Provider confirmed the transaction.")
    return ConnectorResult("unable_to_verify", response.status_code, parsed_amount, details, "Provider response did not contain a recognized verification status.")


def test_connection(provider: APIProvider, credential: ProviderCredential | None) -> tuple[str, int | None, str]:
    # A deliberately invalid reference tests the configured endpoint and auth only.
    # This result is never used as transaction verification.
    try:
        response = _send(provider, credential, "FRAUDGUARD-CONNECTION-TEST", None, None, None, None)
        if response.status_code in (401, 403):
            return "authentication_failed", response.status_code, "The endpoint was reached but rejected authentication."
        if response.is_redirect:
            return "unsupported_response", response.status_code, "Endpoint redirected; redirects are blocked for security."
        if response.status_code >= 500:
            return "connection_error", response.status_code, "Provider endpoint returned a server error."
        if response.status_code >= 400:
            return "unsupported_response", response.status_code, "The endpoint responded but rejected the configured method or test request."
        try:
            parse_response(response, provider.request_format)
        except ValueError:
            return "unsupported_response", response.status_code, "Endpoint replied, but its response format is not supported."
        return "reachable", response.status_code, "Endpoint and authentication responded. This does not verify a transaction."
    except httpx.TimeoutException:
        return "timeout", None, "The provider endpoint timed out."
    except PermissionError as exc:
        return "authentication_failed", 401, str(exc)
    except (httpx.HTTPError, OSError, ConnectionError, ValueError) as exc:
        logger.warning("Provider connection test failed: %s", type(exc).__name__)
        return "connection_error", None, str(exc)[:300]
