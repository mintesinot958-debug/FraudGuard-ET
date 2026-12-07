import hashlib
import hmac
import base64
import asyncio
import json
import logging
import os
import secrets
import smtplib
import shutil
import re
import time
from contextlib import asynccontextmanager
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

import httpx

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    UploadFile,
    File,
    Form,
    Header,
    Query,
    Request,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.encoders import jsonable_encoder
from fastapi.staticfiles import StaticFiles
from fastapi.responses import Response
from sqlalchemy import case, delete, func, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel

from .cheki import ChekiError, ChekiResult, get_banks, get_health, verify_with_cheki
from .config import settings
from .database import Base, SessionLocal, engine, get_db
from .fraud import (
    RiskAssessment,
    assess_comprehensive,
    feedback_features,
    fraud_scorer,
)
from .receipt_analysis import analyze_receipt_image
from .rule_engine import (
    classify as classify_rules,
    payment_rules,
    qr_destination_rules,
    recipient_rules,
    receipt_rules,
    sms_rules,
)
from .provider_connector import (
    decrypt_secret,
    encrypt_secret,
    test_connection as test_provider_connection,
    validate_provider_urls,
    verify_transaction as verify_provider_transaction,
)
from .models import (
    CommunityReport,
    FraudFeedbackTrainingSample,
    FraudIntelligenceIndicator,
    FraudIntelligencePartner,
    UserDataRequest,
    IncidentEscalation,
    TransactionFeedback,
    SecurityAuditLog,
    SharedFraudIntelligenceIndicator,
    UserNotification,
    UserPrivacySettings,
    EvidenceRecord,
    EvidenceCustodyEvent,
    MerchantVerificationProfile,
    UserSession,
    ExpectedPayment,
    Transaction,
    User,
    EducationContent,
    PasswordResetToken,
    APIProvider,
    BankProviderConfig,
    BankProviderConfigurationHistory,
    ProviderCredential,
    ProviderHealthCheck,
    APIVerificationHistory,
    BankBrand,
)
from .schemas import (
    AuthResponse,
    CommunityReportResponse,
    CommunityReportStatusUpdate,
    CommunityReportSubmission,
    FraudIntelligenceIndicatorCreate,
    FraudIntelligenceIndicatorResponse,
    FraudIntelligenceIndicatorUpdate,
    FraudIntelligencePartnerCreate,
    FraudIntelligencePartnerResponse,
    FraudIntelligencePartnerUpdate,
    FederatedFraudIndicator,
    FederatedFraudIndicatorBatch,
    FederatedFraudIndicatorImportResult,
    SharedFraudIntelligenceIndicatorResponse,
    SecurityAuditLogResponse,
    UserSessionResponse,
    MerchantVerificationProfileCreate,
    MerchantVerificationProfileResponse,
    MerchantVerificationProfileUpdate,
    IncidentEscalationCreate,
    IncidentEscalationResponse,
    IncidentEscalationUpdate,
    TransactionFeedbackCreate,
    TransactionFeedbackResponse,
    TransactionFeedbackReview,
    UserNotificationResponse,
    UserPrivacySettingsResponse,
    UserPrivacySettingsUpdate,
    UserDataDeletionRequestCreate,
    UserDataRequestResponse,
    AdminUserDataRequestUpdate,
    FraudModelEvaluationResponse,
    FraudModelMonitoringResponse,
    FraudModelWindowMetrics,
    FraudModelReviewedPerformance,
    DataRetentionPolicyResponse,
    Credentials,
    ExpectedPaymentResult,
    ExpectedPaymentSubmission,
    ReceiptSubmission,
    ReconciliationResponse,
    ReconciliationTransaction,
    ReviewUpdate,
    TransactionResponse,
    TransferSubmission,
    UserResponse,
    EducationResponse,
    EducationUpdate,
    PasswordResetComplete,
    PasswordResetRequest,
    SmsSubmission,
    APIProviderSubmission,
    APIProviderResponse,
    APIProviderAvailable,
    ProviderConnectionTest,
    ProviderHealthCheckResponse,
    EvidenceCustodyEventResponse,
    EvidenceCustodyResponse,
    ProviderVerificationHistoryResponse,
    BankProviderConfigurationResponse,
    BankProviderConfigurationHistoryResponse,
    BankProviderConfigurationUpdate,
    BankProviderConfigurationCreate,
    BankBrandCreate,
    BankBrandUpdate,
    BankBrandResponse,
    BankProviderChoice,
)
from .security import (
    create_access_token,
    get_current_user,
    hash_password,
    require_admin,
    verify_password,
)

UPLOAD_ROOT = os.getenv("UPLOADS_DIR", "uploads")
UPLOAD_DIR = os.path.join(UPLOAD_ROOT, "videos")
IMAGE_UPLOAD_DIR = os.path.join(UPLOAD_ROOT, "education")
EVIDENCE_UPLOAD_DIR = os.path.join(UPLOAD_ROOT, "evidence")
BANK_LOGO_UPLOAD_DIR = os.path.join(UPLOAD_ROOT, "bank-logos")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(IMAGE_UPLOAD_DIR, exist_ok=True)
os.makedirs(EVIDENCE_UPLOAD_DIR, exist_ok=True)
os.makedirs(BANK_LOGO_UPLOAD_DIR, exist_ok=True)
logger = logging.getLogger(__name__)
DATA_RETENTION_POLICY_DAYS = {
    "evidence": 365,
    "transactions": 365,
    "security_audit_logs": 30,
}
DATA_RETENTION_INTERVAL_SECONDS = 24 * 60 * 60


def _create_user_session(
    db: Session,
    user: User,
    request: Request,
) -> str:
    key = secrets.token_urlsafe(32)
    db.add(
        UserSession(
            user_id=user.id,
            session_key=key,
            device_name=request.headers.get("x-device-name")[:200]
            if request.headers.get("x-device-name")
            else None,
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent")[:500]
            if request.headers.get("user-agent")
            else None,
        )
    )
    db.commit()
    return key


def _audit(
    db: Session,
    action: str,
    *,
    actor: User | None = None,
    resource_type: str | None = None,
    resource_id: str | int | None = None,
    success: bool = True,
    request: Request | None = None,
    metadata: dict[str, object] | None = None,
) -> None:
    db.add(
        SecurityAuditLog(
            actor_id=actor.id if actor else None,
            actor_email=actor.email if actor else None,
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id) if resource_id is not None else None,
            success=success,
            ip_address=request.client.host if request and request.client else None,
            user_agent=request.headers.get("user-agent")[:500] if request and request.headers.get("user-agent") else None,
            metadata_json=metadata,
        )
    )


def require_fraud_intelligence_partner(
    partner_key: str | None = Header(default=None, alias="X-FraudGuard-Partner-Key"),
    db: Session = Depends(get_db),
) -> FraudIntelligencePartner:
    if not partner_key or len(partner_key) < 32:
        raise HTTPException(status_code=401, detail="Invalid partner credentials.")
    digest = hashlib.sha256(partner_key.encode("utf-8")).hexdigest()
    partner = db.scalar(
        select(FraudIntelligencePartner).where(
            FraudIntelligencePartner.api_key_digest == digest,
            FraudIntelligencePartner.active.is_(True),
        )
    )
    if partner is None or not hmac.compare_digest(partner.api_key_digest, digest):
        raise HTTPException(status_code=401, detail="Invalid partner credentials.")
    partner.last_used_at = datetime.now(timezone.utc)
    return partner


def _refresh_feedback_model(db: Session) -> None:
    sample_count, latest_update = db.execute(
        select(
            func.count(FraudFeedbackTrainingSample.id),
            func.max(FraudFeedbackTrainingSample.updated_at),
        )
    ).one()
    version = (
        int(sample_count),
        latest_update.isoformat() if latest_update else None,
    )
    if version == fraud_scorer.feedback_model_version:
        return

    samples = list(
        db.scalars(
            select(FraudFeedbackTrainingSample)
            .order_by(FraudFeedbackTrainingSample.id.desc())
            .limit(5000)
        )
    )
    fraud_scorer.update_feedback_model(
        [sample.features for sample in samples],
        [sample.label for sample in samples],
        version=version,
    )


def _apply_feedback_learning(
    db: Session,
    *,
    score: int,
    amount: float,
    model_score: int,
    kind: str,
    verification_status: str,
) -> tuple[int, int | None]:
    _refresh_feedback_model(db)
    probability = fraud_scorer.feedback_probability(
        feedback_features(
            amount=amount,
            risk_score=score,
            model_score=model_score,
            kind=kind,
            verification_status=verification_status,
        )
    )
    if probability is None:
        return score, None

    learned_score = round(probability * 100)
    adjustment = round(max(-10, min(10, (learned_score - score) * 0.2)))
    return max(0, min(100, score + adjustment)), learned_score


def _risk_level_and_action(score: int, kind: str) -> tuple[str, str]:
    if kind == "transfer":
        level = "low" if score < 30 else "medium" if score < 60 else "high"
        action = (
            "allow"
            if score < 30
            else "step_up"
            if score < 60
            else "hold"
            if score < 80
            else "block"
        )
        return level, action
    level = "low" if score < 20 else "medium" if score < 50 else "high"
    action = "allow" if score < 20 else "step_up" if score < 50 else "hold"
    return level, action


def _record_provider_health(
    db: Session,
    provider: APIProvider,
    *,
    check_type: str,
    status: str,
    response_status: int | None,
    response_time_ms: int | None,
    detail: str | None = None,
) -> None:
    db.add(
        ProviderHealthCheck(
            provider_id=provider.id,
            provider_name=provider.name,
            check_type=check_type,
            status=status,
            response_status=response_status,
            response_time_ms=response_time_ms,
            detail=detail[:500] if detail else None,
        )
    )


def _run_provider_health_checks_once() -> None:
    with SessionLocal() as db:
        providers = list(db.scalars(
            select(APIProvider).where(APIProvider.active.is_(True))
        ))
        for provider in providers:
            started_at = time.perf_counter()
            try:
                if provider.built_in:
                    get_health()
                    status_value, response_status, message = (
                        "reachable", 200, "Built-in provider health endpoint responded."
                    )
                else:
                    status_value, response_status, message = test_provider_connection(
                        provider, provider.credential
                    )
            except ChekiError as exc:
                status_value, response_status, message = (
                    "connection_error", exc.status_code, str(exc)
                )
            except Exception:
                logger.exception("Unexpected provider health check failure for %s", provider.slug)
                status_value, response_status, message = (
                    "connection_error", None, "Unexpected provider health check failure."
                )
            provider.connection_status = (
                "reachable_unverified" if status_value == "reachable" else status_value
            )
            provider.last_tested_at = datetime.now(timezone.utc)
            _record_provider_health(
                db,
                provider,
                check_type="scheduled",
                status=status_value,
                response_status=response_status,
                response_time_ms=round((time.perf_counter() - started_at) * 1000),
                detail=message,
            )
            db.execute(
                update(BankProviderConfig)
                .where(BankProviderConfig.provider_id == provider.id)
                .values(connection_status=provider.connection_status)
            )
        db.commit()


def _refresh_pending_transaction(
    db: Session,
    transaction: Transaction,
    *,
    poll_interval_seconds: int,
) -> bool:
    if transaction.verification_status != "pending" or not transaction.reference:
        return False
    details = transaction.verification_details or {}
    provider_id = details.get("provider_id")
    if not isinstance(provider_id, int) or isinstance(provider_id, bool):
        return False
    provider = db.get(APIProvider, provider_id)
    if provider is None or not provider.active or provider.built_in:
        return False

    latest_check = db.scalar(
        select(APIVerificationHistory.requested_at)
        .where(
            APIVerificationHistory.provider_id == provider.id,
            APIVerificationHistory.transaction_reference == transaction.reference,
            APIVerificationHistory.user_id == transaction.user_id,
        )
        .order_by(APIVerificationHistory.requested_at.desc())
        .limit(1)
    )
    now = datetime.now(timezone.utc)
    if latest_check is not None:
        if latest_check.tzinfo is None:
            latest_check = latest_check.replace(tzinfo=timezone.utc)
        if (now - latest_check).total_seconds() < poll_interval_seconds:
            return False

    recipient_data = details.get("recipient_verification")
    expected_recipient = (
        recipient_data.get("expected_recipient")
        if isinstance(recipient_data, dict)
        else None
    )
    result = verify_provider_transaction(
        provider,
        provider.credential,
        reference=transaction.reference,
        amount=float(transaction.amount),
        recipient_name=(
            expected_recipient if isinstance(expected_recipient, str) else None
        ),
    )
    db.add(
        APIVerificationHistory(
            provider_id=provider.id,
            provider_name=provider.name,
            bank_slug=(
                details.get("bank") if isinstance(details.get("bank"), str) else None
            ),
            transaction_reference=transaction.reference,
            status=result.status,
            response_status=result.response_status,
            error_details=(
                result.message
                if result.status in {"not_verified", "unable_to_verify", "connection_error"}
                else None
            ),
            user_id=transaction.user_id,
            requested_at=now,
        )
    )

    notification_kind = {
        "verified": "verification_verified",
        "not_verified": "verification_not_verified",
        "unable_to_verify": "verification_unable_to_verify",
    }.get(result.status)
    if notification_kind is not None:
        transaction.verification_status = result.status
        updated_details = dict(details)
        updated_details["verification_status"] = result.status
        updated_details["provider_status"] = result.details.get("provider_status")
        updated_details["status_updated_at"] = now.isoformat()
        transaction.verification_details = updated_details
        transaction.reasons = list(transaction.reasons or []) + [result.message]
        db.add(
            UserNotification(
                user_id=transaction.user_id,
                transaction_id=transaction.id,
                kind=notification_kind,
                title="Verification result updated",
                message=result.message,
            )
        )
        _audit(
            db,
            "transaction.verification_status_updated",
            resource_type="transaction",
            resource_id=transaction.id,
            metadata={"from": "pending", "to": result.status},
        )

    db.commit()
    return notification_kind is not None


def _run_pending_verification_checks_once() -> None:
    poll_interval = int(
        os.getenv("PENDING_VERIFICATION_POLL_INTERVAL_SECONDS", "300")
    )
    if poll_interval < 60:
        raise ValueError(
            "PENDING_VERIFICATION_POLL_INTERVAL_SECONDS must be at least 60."
        )
    with SessionLocal() as db:
        pending = list(
            db.scalars(
                select(Transaction)
                .where(
                    Transaction.kind == "receipt",
                    Transaction.verification_status == "pending",
                )
                .order_by(Transaction.created_at.asc())
                .limit(25)
            )
        )
        for transaction in pending:
            try:
                _refresh_pending_transaction(
                    db,
                    transaction,
                    poll_interval_seconds=poll_interval,
                )
            except Exception:
                db.rollback()
                logger.exception(
                    "Pending verification status check failed for transaction %s",
                    transaction.id,
                )


def _purge_expired_records(
    db: Session,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    current_time = now or datetime.now(timezone.utc)
    evidence_cutoff = current_time - timedelta(
        days=DATA_RETENTION_POLICY_DAYS["evidence"]
    )
    transaction_cutoff = current_time - timedelta(
        days=DATA_RETENTION_POLICY_DAYS["transactions"]
    )
    audit_cutoff = current_time - timedelta(
        days=DATA_RETENTION_POLICY_DAYS["security_audit_logs"]
    )
    counts = {
        "evidence_files_deleted": 0,
        "evidence_records_deleted": 0,
        "evidence_file_delete_failures": 0,
        "transactions_deleted": 0,
        "feedback_records_deleted": 0,
        "feedback_training_samples_deleted": 0,
        "notifications_deleted": 0,
        "escalations_deleted": 0,
        "provider_verification_records_deleted": 0,
        "expected_payments_deleted": 0,
        "security_audit_logs_deleted": 0,
    }

    last_evidence_id = 0
    while True:
        expired_evidence = list(
            db.scalars(
                select(EvidenceRecord)
                .where(
                    EvidenceRecord.created_at < evidence_cutoff,
                    EvidenceRecord.id > last_evidence_id,
                )
                .order_by(EvidenceRecord.id)
                .limit(500)
            )
        )
        if not expired_evidence:
            break
        last_evidence_id = expired_evidence[-1].id
        removable_ids: list[int] = []
        for record in expired_evidence:
            if os.path.basename(record.filename) != record.filename:
                logger.error(
                    "Expired evidence has an invalid stored filename; retaining record %s",
                    record.id,
                )
                counts["evidence_file_delete_failures"] += 1
                continue
            path = os.path.join(EVIDENCE_UPLOAD_DIR, record.filename)
            if os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    logger.exception(
                        "Could not delete expired evidence file for record %s",
                        record.id,
                    )
                    counts["evidence_file_delete_failures"] += 1
                    continue
                counts["evidence_files_deleted"] += 1
            removable_ids.append(record.id)
        if removable_ids:
            db.execute(
                delete(EvidenceCustodyEvent).where(
                    EvidenceCustodyEvent.evidence_id.in_(removable_ids)
                )
            )
            result = db.execute(
                delete(EvidenceRecord).where(EvidenceRecord.id.in_(removable_ids))
            )
            counts["evidence_records_deleted"] += max(result.rowcount or 0, 0)

    expired_transaction_ids = select(Transaction.id).where(
        Transaction.created_at < transaction_cutoff
    )
    counts["feedback_training_samples_deleted"] = max(
        db.execute(
            delete(FraudFeedbackTrainingSample).where(
                FraudFeedbackTrainingSample.transaction_id.in_(
                    expired_transaction_ids
                )
            )
        ).rowcount
        or 0,
        0,
    )
    counts["feedback_records_deleted"] = max(
        db.execute(
            delete(TransactionFeedback).where(
                TransactionFeedback.transaction_id.in_(expired_transaction_ids)
            )
        ).rowcount
        or 0,
        0,
    )
    counts["notifications_deleted"] = max(
        db.execute(
            delete(UserNotification).where(
                UserNotification.transaction_id.in_(expired_transaction_ids)
            )
        ).rowcount
        or 0,
        0,
    )
    counts["escalations_deleted"] = max(
        db.execute(
            delete(IncidentEscalation).where(
                IncidentEscalation.transaction_id.in_(expired_transaction_ids)
            )
        ).rowcount
        or 0,
        0,
    )
    counts["transactions_deleted"] = max(
        db.execute(
            delete(Transaction).where(Transaction.created_at < transaction_cutoff)
        ).rowcount
        or 0,
        0,
    )
    counts["provider_verification_records_deleted"] = max(
        db.execute(
            delete(APIVerificationHistory).where(
                APIVerificationHistory.requested_at < transaction_cutoff
            )
        ).rowcount
        or 0,
        0,
    )
    counts["expected_payments_deleted"] = max(
        db.execute(
            delete(ExpectedPayment).where(
                ExpectedPayment.created_at < transaction_cutoff
            )
        ).rowcount
        or 0,
        0,
    )
    counts["security_audit_logs_deleted"] = max(
        db.execute(
            delete(SecurityAuditLog).where(
                SecurityAuditLog.created_at < audit_cutoff
            )
        ).rowcount
        or 0,
        0,
    )
    return counts


def _run_data_retention_once() -> dict[str, int]:
    with SessionLocal() as db:
        counts = _purge_expired_records(db)
        db.commit()
        return counts


async def _provider_health_monitor() -> None:
    interval = int(os.getenv("PROVIDER_HEALTH_INTERVAL_SECONDS", "300"))
    if interval < 30:
        raise ValueError("PROVIDER_HEALTH_INTERVAL_SECONDS must be at least 30.")
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(_run_provider_health_checks_once)
        except Exception:
            logger.exception("Scheduled provider health monitoring failed.")


async def _pending_verification_monitor() -> None:
    interval = int(os.getenv("PENDING_VERIFICATION_MONITOR_INTERVAL_SECONDS", "60"))
    if interval < 30:
        raise ValueError(
            "PENDING_VERIFICATION_MONITOR_INTERVAL_SECONDS must be at least 30."
        )
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(_run_pending_verification_checks_once)
        except Exception:
            logger.exception("Scheduled pending verification monitoring failed.")


async def _data_retention_monitor() -> None:
    while True:
        try:
            await asyncio.to_thread(_run_data_retention_once)
        except Exception:
            logger.exception("Scheduled data retention cleanup failed.")
        await asyncio.sleep(DATA_RETENTION_INTERVAL_SECONDS)


@asynccontextmanager
async def _lifespan(_: FastAPI):
    monitor = asyncio.create_task(_provider_health_monitor())
    verification_monitor = asyncio.create_task(_pending_verification_monitor())
    retention_monitor = asyncio.create_task(_data_retention_monitor())
    try:
        yield
    finally:
        monitor.cancel()
        verification_monitor.cancel()
        retention_monitor.cancel()
        try:
            await monitor
        except asyncio.CancelledError:
            pass
        try:
            await verification_monitor
        except asyncio.CancelledError:
            pass
        try:
            await retention_monitor
        except asyncio.CancelledError:
            pass


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _evidence_event_hash(
    *,
    evidence_id: int,
    actor_id: int | None,
    action: str,
    content_sha256: str,
    previous_event_hash: str,
    metadata_json: dict[str, object] | None,
    created_at: datetime,
) -> str:
    payload = {
        "evidence_id": evidence_id,
        "actor_id": actor_id,
        "action": action,
        "content_sha256": content_sha256,
        "previous_event_hash": previous_event_hash,
        "metadata": metadata_json,
        "created_at": _utc_iso(created_at),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _record_evidence_event(
    db: Session,
    record: EvidenceRecord,
    *,
    actor_id: int | None,
    action: str,
    metadata: dict[str, object] | None = None,
) -> EvidenceCustodyEvent:
    previous = db.scalar(
        select(EvidenceCustodyEvent)
        .where(EvidenceCustodyEvent.evidence_id == record.id)
        .order_by(EvidenceCustodyEvent.id.desc())
        .limit(1)
    )
    previous_hash = previous.event_hash if previous else "0" * 64
    created_at = datetime.now(timezone.utc)
    event = EvidenceCustodyEvent(
        evidence_id=record.id,
        actor_id=actor_id,
        action=action,
        content_sha256=record.sha256,
        previous_event_hash=previous_hash,
        event_hash="",
        metadata_json=metadata,
        created_at=created_at,
    )
    event.event_hash = _evidence_event_hash(
        evidence_id=event.evidence_id,
        actor_id=event.actor_id,
        action=event.action,
        content_sha256=event.content_sha256,
        previous_event_hash=event.previous_event_hash,
        metadata_json=event.metadata_json,
        created_at=event.created_at,
    )
    db.add(event)
    return event


def _evidence_chain_is_valid(events: list[EvidenceCustodyEvent]) -> bool:
    previous_hash = "0" * 64
    for event in events:
        expected_hash = _evidence_event_hash(
            evidence_id=event.evidence_id,
            actor_id=event.actor_id,
            action=event.action,
            content_sha256=event.content_sha256,
            previous_event_hash=previous_hash,
            metadata_json=event.metadata_json,
            created_at=event.created_at,
        )
        if event.previous_event_hash != previous_hash or event.event_hash != expected_hash:
            return False
        previous_hash = event.event_hash
    return True


Base.metadata.create_all(bind=engine)
user_columns = {column["name"] for column in inspect(engine).get_columns("users")}
if "token_version" not in user_columns:
    with engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE users "
                "ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"
            )
        )
education_columns = {
    column["name"] for column in inspect(engine).get_columns("education_content")
}
with engine.begin() as connection:
    if "post_type" not in education_columns:
        connection.execute(
            text(
                "ALTER TABLE education_content "
                "ADD COLUMN post_type VARCHAR(20) NOT NULL DEFAULT 'video'"
            )
        )
    if "image_url" not in education_columns:
        connection.execute(
            text("ALTER TABLE education_content ADD COLUMN image_url VARCHAR(500)")
        )
    bank_config_columns = {
        column["name"]
        for column in inspect(engine).get_columns("bank_provider_configs")
    }
    if "logo_url" not in bank_config_columns:
        connection.execute(
            text("ALTER TABLE bank_provider_configs ADD COLUMN logo_url VARCHAR(500)")
        )
    provider_columns = {
        column["name"] for column in inspect(engine).get_columns("api_providers")
    }
    if "built_in" not in provider_columns:
        connection.execute(
            text(
                "ALTER TABLE api_providers "
                "ADD COLUMN built_in BOOLEAN NOT NULL DEFAULT FALSE"
            )
        )
    verification_columns = {
        column["name"]
        for column in inspect(engine).get_columns("api_verification_history")
    }
    if "bank_slug" not in verification_columns:
        connection.execute(
            text("ALTER TABLE api_verification_history ADD COLUMN bank_slug VARCHAR(40)")
        )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS "
            "ix_api_verification_history_bank_slug "
            "ON api_verification_history (bank_slug)"
        )
    )


_SUPPORTED_BANKS = (
    ("cbe", "Commercial Bank of Ethiopia (CBE)"),
    ("awash", "Awash Bank"),
    ("dashen", "Dashen Bank"),
    ("boa", "Bank of Abyssinia (BOA)"),
    ("wegagen", "Wegagen Bank"),
    ("hibret", "Hibret Bank"),
    ("nib", "Nib International Bank"),
    ("zemen", "Zemen Bank"),
)


def _initialize_bank_providers() -> None:
    with SessionLocal() as db:
        cheki = db.scalar(select(APIProvider).where(APIProvider.slug == "cheki"))
        if cheki is None:
            cheki = APIProvider(
                slug="cheki",
                name="Cheki (Temporary Provider)",
                provider_type="bank",
                base_url="https://cheki.et/api",
                verification_endpoint="/verify",
                auth_type="none",
                request_method="POST",
                request_format="JSON",
                request_mapping={"reference": "reference", "amount": "amount"},
                response_mapping={},
                active=True,
                built_in=True,
                connection_status="not_tested",
            )
            db.add(cheki)
            db.flush()
        else:
            cheki.name = "Cheki (Temporary Provider)"
            cheki.base_url = "https://cheki.et/api"
            cheki.verification_endpoint = "/verify"
            cheki.active = True
            cheki.built_in = True
            cheki.connection_status = "not_tested"

        for bank_slug, bank_name in _SUPPORTED_BANKS:
            if db.scalar(
                select(BankProviderConfig.id).where(
                    BankProviderConfig.bank_slug == bank_slug
                )
            ) is None:
                db.add(
                    BankProviderConfig(
                        bank_slug=bank_slug,
                        bank_name=bank_name,
                        provider=cheki,
                        enabled=True,
                        connection_status="not_tested",
                        configuration_status="configured",
                    )
                )
        db.commit()


_initialize_bank_providers()


def _initialize_bank_brands() -> None:
    with SessionLocal() as db:
        brand_slugs = set(db.scalars(select(BankBrand.bank_slug)))
        configs = {
            item.bank_slug: item
            for item in db.scalars(select(BankProviderConfig))
        }
        for bank_slug, default_name in _SUPPORTED_BANKS:
            config = configs.get(bank_slug)
            if bank_slug not in brand_slugs:
                db.add(
                    BankBrand(
                        bank_slug=bank_slug,
                        bank_name=config.bank_name if config else default_name,
                        logo_url=config.logo_url if config else None,
                    )
                )
                brand_slugs.add(bank_slug)
        for bank_slug, config in configs.items():
            if bank_slug not in brand_slugs:
                db.add(
                    BankBrand(
                        bank_slug=bank_slug,
                        bank_name=config.bank_name,
                        logo_url=config.logo_url,
                    )
                )
                brand_slugs.add(bank_slug)
        db.commit()


_initialize_bank_brands()

app = FastAPI(
    title="FraudGuard ET AI API",
    version="1.0.0",
    lifespan=_lifespan,
)
app.mount("/uploads", StaticFiles(directory=UPLOAD_ROOT), name="uploads")


app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)


def _password_reset_email_configured() -> bool:
    smtp_credentials_match = (settings.smtp_username is None) == (
        settings.smtp_password is None
    )
    return bool(
        settings.smtp_host
        and settings.smtp_from_email
        and smtp_credentials_match
        and settings.smtp_starttls
    )


def _password_reset_code_hash(user_id: int, code: str) -> str:
    message = f"password-reset:{user_id}:{code}".encode()
    return hmac.new(settings.jwt_secret.encode(), message, hashlib.sha256).hexdigest()


def _send_password_reset_code(email: str, code: str) -> None:
    message = EmailMessage()
    message["Subject"] = "Your FraudGuard password reset code"
    message["From"] = settings.smtp_from_email
    message["To"] = email
    message.set_content(
        f"Your FraudGuard password reset code is {code}.\n\n"
        "It expires in 15 minutes. If you did not request this code, "
        "you can ignore this email."
    )

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_starttls:
            smtp.starttls()
        if settings.smtp_username is not None:
            smtp.login(settings.smtp_username, settings.smtp_password)
        smtp.send_message(message)


def _deliver_password_reset_code(email: str, code: str) -> None:
    try:
        _send_password_reset_code(email, code)
    except (OSError, ValueError, smtplib.SMTPException):
        logger.exception("Could not send password reset email.")


_RESET_REQUEST_MESSAGE = (
    "If an account exists for that email, a password reset code has been sent."
)
_RESET_CODE_INVALID_MESSAGE = "The reset code is invalid or expired."


@app.post("/auth/forgot-password", status_code=202)
def request_password_reset(
    body: PasswordResetRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    if not _password_reset_email_configured():
        raise HTTPException(
            status_code=503,
            detail="Password reset email is not configured on the server.",
        )

    now = datetime.now(timezone.utc)
    email = str(body.email).strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        return {"message": _RESET_REQUEST_MESSAGE}

    db.execute(
        delete(PasswordResetToken).where(
            PasswordResetToken.expires_at < now - timedelta(days=1)
        )
    )
    recent_minute_count = db.scalar(
        select(func.count()).select_from(PasswordResetToken).where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.created_at >= now - timedelta(minutes=1),
        )
    )
    recent_hour_count = db.scalar(
        select(func.count()).select_from(PasswordResetToken).where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.created_at >= now - timedelta(hours=1),
        )
    )
    if recent_minute_count or recent_hour_count >= 5:
        return {"message": _RESET_REQUEST_MESSAGE}

    db.execute(
        update(PasswordResetToken)
        .where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None),
        )
        .values(used_at=now)
    )
    code = f"{secrets.randbelow(100_000_000):08d}"
    reset_token = PasswordResetToken(
        user_id=user.id,
        token_hash=_password_reset_code_hash(user.id, code),
        created_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    db.add(reset_token)
    db.commit()
    background_tasks.add_task(_deliver_password_reset_code, email, code)
    return {"message": _RESET_REQUEST_MESSAGE}


@app.post("/auth/reset-password")
def complete_password_reset(
    body: PasswordResetComplete,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    email = str(body.email).strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        raise HTTPException(status_code=400, detail=_RESET_CODE_INVALID_MESSAGE)

    now = datetime.now(timezone.utc)
    reset_token = db.scalar(
        select(PasswordResetToken)
        .where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None),
            PasswordResetToken.expires_at > now,
            PasswordResetToken.attempt_count < 5,
        )
        .order_by(PasswordResetToken.created_at.desc())
    )
    if reset_token is None:
        raise HTTPException(status_code=400, detail=_RESET_CODE_INVALID_MESSAGE)

    expected_hash = _password_reset_code_hash(user.id, body.code)
    if not hmac.compare_digest(reset_token.token_hash, expected_hash):
        reset_token.attempt_count += 1
        if reset_token.attempt_count >= 5:
            reset_token.used_at = now
        db.commit()
        raise HTTPException(status_code=400, detail=_RESET_CODE_INVALID_MESSAGE)

    user.password_hash = hash_password(body.new_password)
    user.token_version += 1
    db.execute(
        update(UserSession)
        .where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    reset_token.used_at = now
    db.execute(
        update(PasswordResetToken)
        .where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.id != reset_token.id,
            PasswordResetToken.used_at.is_(None),
        )
        .values(used_at=now)
    )
    db.commit()
    _audit(db, "password_reset.completed", actor=user)
    db.commit()
    return {"message": "Password reset successful. Please sign in again."}


class ChatRequest(BaseModel):
    message: str

async def _ask_groq(prompt: str) -> str:
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {settings.groq_api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": "openai/gpt-oss-20b",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 400,
            },
        )
    if response.status_code >= 400:
        raise RuntimeError(f"Groq HTTP {response.status_code}: {response.text[:200]}")
    message = response.json()["choices"][0]["message"]["content"]
    if isinstance(message, str) and message.strip():
        return message.strip()
    raise RuntimeError("Groq returned an empty response")


async def _get_ai_response(prompt: str) -> str:
    """Generate an AI response using Groq."""
    if not settings.groq_api_key:
        raise HTTPException(
            status_code=503,
            detail="AI is not configured. Set GROQ_API_KEY in backend/.env and restart the backend.",
        )
    try:
        return await _ask_groq(prompt)
    except httpx.TimeoutException as exc:
        raise HTTPException(
            status_code=504,
            detail="Groq did not respond in time. Please try again.",
        ) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to Groq. Check the backend's internet connection.",
        ) from exc
    except Exception as exc:
        print(f"Groq AI provider failed: {exc}")
        raise HTTPException(
            status_code=503,
            detail="Groq AI service is temporarily unavailable. Check the API key and model access, then try again.",
        ) from exc


@app.post("/ai/chat")
async def ai_chat(req: ChatRequest, user: User = Depends(get_current_user)):
    prompt = (f"You are FraudGuard AI, a safety expert for digital payments in Ethiopia. "
              f"A user asks: '{req.message}'. Answer briefly and helpfully in under 35 words.")
    response_text = await _get_ai_response(prompt)
    return {"response": response_text}

@app.post("/admin/education", response_model=EducationResponse, status_code=201)
async def add_education(
    title: str = Form(...),
    description: str = Form(...),
    category: str = Form("general"),
    video_url: str = Form(None),
    video_file: UploadFile = File(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin)
):
    final_url = video_url
    if video_file:
        filename = f"{datetime.now().timestamp()}_{video_file.filename}"
        with open(os.path.join(UPLOAD_DIR, filename), "wb") as buffer:
            shutil.copyfileobj(video_file.file, buffer)
        final_url = f"/uploads/videos/{filename}"

    prompt = f"Write a 1-sentence safety tip for a video titled '{title}' about {category}."
    ai_summary = await _get_ai_response(prompt)
    
    content = EducationContent(
        post_type="video",
        title=title,
        video_url=final_url,
        description=description,
        category=category,
        ai_summary=ai_summary,
    )
    db.add(content); db.commit(); db.refresh(content)
    return content


@app.post(
    "/admin/education/posts",
    response_model=EducationResponse,
    status_code=201,
)
async def add_education_post(
    post_type: str = Form(...),
    title: str = Form(...),
    description: str = Form(""),
    category: str = Form("general"),
    image_file: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    title = title.strip()
    description = description.strip()
    category = category.strip() or "general"
    if post_type not in {"text", "image"}:
        raise HTTPException(
            status_code=422, detail="Post type must be 'text' or 'image'."
        )
    if not title or len(title) > 200:
        raise HTTPException(
            status_code=422, detail="Title must contain 1 to 200 characters."
        )
    if len(description) > 1000:
        raise HTTPException(
            status_code=422, detail="Text content must not exceed 1000 characters."
        )

    image_url = None
    if post_type == "text":
        if not description:
            raise HTTPException(status_code=422, detail="Text content is required.")
        if image_file is not None:
            raise HTTPException(
                status_code=422, detail="Text-only posts cannot include an image."
            )
    else:
        if image_file is None:
            raise HTTPException(status_code=422, detail="An image is required.")
        extensions = {
            "image/jpeg": (".jpg", (b"\xff\xd8\xff",)),
            "image/png": (".png", (b"\x89PNG\r\n\x1a\n",)),
            "image/webp": (".webp", (b"RIFF",)),
        }
        if image_file.content_type not in {
            "application/octet-stream",
            *extensions.keys(),
        }:
            raise HTTPException(
                status_code=415, detail="Use a JPEG, PNG, or WebP image."
            )
        image_bytes = await image_file.read(5 * 1024 * 1024 + 1)
        if len(image_bytes) > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Images must be 5 MB or less.")
        if image_bytes.startswith(b"\xff\xd8\xff"):
            detected_type = "image/jpeg"
        elif image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            detected_type = "image/png"
        elif image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
            detected_type = "image/webp"
        else:
            raise HTTPException(
                status_code=415, detail="The uploaded file is not a valid image."
            )
        if image_file.content_type not in {
            "application/octet-stream",
            detected_type,
        }:
            raise HTTPException(
                status_code=415, detail="Image content does not match its file type."
            )
        extension = extensions[detected_type][0]
        filename = f"{uuid.uuid4().hex}{extension}"
        with open(os.path.join(IMAGE_UPLOAD_DIR, filename), "wb") as target:
            target.write(image_bytes)
        image_url = f"/uploads/education/{filename}"

    content = EducationContent(
        post_type=post_type,
        title=title,
        video_url="",
        image_url=image_url,
        description=description,
        category=category,
    )
    db.add(content)
    try:
        db.commit()
    except Exception:
        db.rollback()
        if image_url is not None:
            image_path = image_url.lstrip("/")
            if os.path.exists(image_path):
                os.remove(image_path)
        raise
    db.refresh(content)
    return content

# standard endpoints
@app.get("/health")
def health() -> dict[str, str]: return {"status": "ok"}


@app.get("/admin/security-audit-logs", response_model=list[SecurityAuditLogResponse])
def admin_security_audit_logs(
    action: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = select(SecurityAuditLog)
    if action:
        query = query.where(SecurityAuditLog.action == action.strip())
    return list(db.scalars(
        query.order_by(SecurityAuditLog.created_at.desc()).limit(500)
    ))


@app.get("/cheki/banks")
def cheki_banks() -> dict[str, Any]:
    try:
        return get_banks()
    except ChekiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

@app.post("/auth/register", response_model=AuthResponse, status_code=201)
def register(body: Credentials, request: Request, db: Session = Depends(get_db)) -> AuthResponse:
    email = str(body.email).lower()
    user = User(email=email, password_hash=hash_password(body.password), role="admin" if email in settings.admin_emails else "user")
    db.add(user)
    try: db.commit()
    except Exception: db.rollback(); raise HTTPException(status_code=409, detail="Email taken.")
    db.refresh(user)
    _audit(db, "auth.register", actor=user, request=request)
    db.commit()
    session_key = _create_user_session(db, user, request)
    return AuthResponse(access_token=create_access_token(user, session_key), user=UserResponse.model_validate(user))

@app.post("/auth/login", response_model=AuthResponse)
def login(body: Credentials, request: Request, db: Session = Depends(get_db)) -> AuthResponse:
    user = db.scalar(select(User).where(User.email == str(body.email).lower()))
    if user is None or not verify_password(body.password, user.password_hash):
        _audit(db, "auth.login_failed", success=False, request=request,
               metadata={"email": str(body.email).lower()})
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid credentials.")
    _audit(db, "auth.login", actor=user, request=request)
    db.commit()
    session_key = _create_user_session(db, user, request)
    return AuthResponse(access_token=create_access_token(user, session_key), user=UserResponse.model_validate(user))

@app.get("/education", response_model=list[EducationResponse])
def list_education(db: Session = Depends(get_db)):
    return list(db.scalars(select(EducationContent).order_by(EducationContent.created_at.desc())))

@app.post(
    "/community/reports",
    response_model=CommunityReportResponse,
    status_code=201,
)
def submit_community_report(
    body: CommunityReportSubmission,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    report = CommunityReport(
        user_id=user.id,
        category=body.category,
        title=body.title.strip(),
        description=body.description.strip(),
        indicator=body.indicator.strip() if body.indicator else None,
        provider=body.provider.strip() if body.provider else None,
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return report


@app.get("/community/reports", response_model=list[CommunityReportResponse])
def list_community_reports(db: Session = Depends(get_db)):
    return list(
        db.scalars(
            select(CommunityReport)
            .where(CommunityReport.status == "published")
            .order_by(CommunityReport.created_at.desc())
            .limit(100)
        )
    )


@app.get(
    "/community/my-reports",
    response_model=list[CommunityReportResponse],
)
def list_my_community_reports(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return list(
        db.scalars(
            select(CommunityReport)
            .where(CommunityReport.user_id == user.id)
            .order_by(CommunityReport.created_at.desc())
            .limit(100)
        )
    )


@app.get(
    "/admin/community/reports",
    response_model=list[CommunityReportResponse],
)
def admin_list_community_reports(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    return list(
        db.scalars(
            select(CommunityReport)
            .order_by(CommunityReport.created_at.desc())
            .limit(200)
        )
    )


@app.get("/admin/community/report-trends")
def community_report_trends(
    days: int = Query(default=30, ge=0, le=365),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    filters = [CommunityReport.status.in_(("published", "rejected"))]
    if days:
        filters.append(
            CommunityReport.created_at
            >= datetime.now(timezone.utc) - timedelta(days=days)
        )

    reviewed = select(CommunityReport).where(*filters).subquery()
    status_counts = db.execute(
        select(reviewed.c.status, func.count()).group_by(reviewed.c.status)
    ).all()
    category_counts = db.execute(
        select(reviewed.c.category, func.count())
        .group_by(reviewed.c.category)
        .order_by(func.count().desc(), reviewed.c.category)
    ).all()
    provider_counts = db.execute(
        select(
            func.coalesce(reviewed.c.provider, "Not specified"),
            func.count(),
        )
        .group_by(reviewed.c.provider)
        .order_by(func.count().desc(), reviewed.c.provider)
    ).all()

    statuses = dict(status_counts)
    return {
        "days": days,
        "total_reviewed": sum(statuses.values()),
        "published": statuses.get("published", 0),
        "rejected": statuses.get("rejected", 0),
        "by_category": [
            {"category": category, "count": count}
            for category, count in category_counts
        ],
        "by_provider": [
            {"provider": provider, "count": count}
            for provider, count in provider_counts
        ],
    }


@app.patch(
    "/admin/community/reports/{report_id}",
    response_model=CommunityReportResponse,
)
def admin_update_community_report(
    report_id: int,
    body: CommunityReportStatusUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    report = db.get(CommunityReport, report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Community report not found.")
    report.status = body.status
    if body.status == "published" and report.indicator:
        indicator_type = (
            "url" if re.match(r"^(https?://|www\.)", report.indicator, re.I)
            else "phone" if re.search(r"(?:\+251|0)[79]\d{8}", report.indicator)
            else "reference"
        )
        existing = db.scalar(
            select(FraudIntelligenceIndicator).where(
                FraudIntelligenceIndicator.indicator_type == indicator_type,
                FraudIntelligenceIndicator.value == report.indicator,
                FraudIntelligenceIndicator.status == "active",
            )
        )
        if existing is None:
            db.add(
                FraudIntelligenceIndicator(
                    indicator_type=indicator_type,
                    value=report.indicator,
                    provider=report.provider,
                    category=report.category,
                    risk_level="high",
                    status="active",
                    source_report_id=report.id,
                    reviewed_by=admin.id,
                )
            )
    _audit(
        db,
        "community_report.status_updated",
        actor=admin,
        resource_type="community_report",
        resource_id=report.id,
        metadata={"status": report.status},
    )
    db.commit()
    db.refresh(report)
    return report


@app.get(
    "/admin/fraud-intelligence",
    response_model=list[FraudIntelligenceIndicatorResponse],
)
def admin_list_fraud_intelligence(
    status_filter: str | None = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = select(FraudIntelligenceIndicator)
    if status_filter:
        if status_filter not in {"active", "expired", "retired"}:
            raise HTTPException(status_code=422, detail="Invalid intelligence status.")
        query = query.where(FraudIntelligenceIndicator.status == status_filter)
    return list(db.scalars(
        query.order_by(FraudIntelligenceIndicator.created_at.desc()).limit(500)
    ))


@app.post(
    "/admin/fraud-intelligence",
    response_model=FraudIntelligenceIndicatorResponse,
    status_code=201,
)
def admin_create_fraud_intelligence(
    body: FraudIntelligenceIndicatorCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    existing = db.scalar(
        select(FraudIntelligenceIndicator).where(
            FraudIntelligenceIndicator.indicator_type == body.indicator_type,
            FraudIntelligenceIndicator.value == body.value,
            FraudIntelligenceIndicator.status == "active",
        )
    )
    if existing:
        raise HTTPException(
            status_code=409,
            detail="This active fraud indicator already exists.",
        )
    item = FraudIntelligenceIndicator(
        indicator_type=body.indicator_type,
        value=body.value,
        provider=body.provider,
        category=body.category,
        risk_level=body.risk_level,
        status="active",
        expires_at=body.expires_at,
        reviewed_by=admin.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@app.patch(
    "/admin/fraud-intelligence/{indicator_id}",
    response_model=FraudIntelligenceIndicatorResponse,
)
def admin_update_fraud_intelligence(
    indicator_id: int,
    body: FraudIntelligenceIndicatorUpdate,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    item = db.get(FraudIntelligenceIndicator, indicator_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Fraud intelligence indicator not found.")
    item.status = body.status
    item.expires_at = body.expires_at
    db.commit()
    db.refresh(item)
    return item


@app.post(
    "/admin/intelligence-partners",
    response_model=FraudIntelligencePartnerResponse,
    status_code=201,
)
def admin_create_intelligence_partner(
    body: FraudIntelligencePartnerCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    partner_name = body.name.strip()
    existing = db.scalar(
        select(FraudIntelligencePartner).where(
            FraudIntelligencePartner.name == partner_name
        )
    )
    if existing is not None:
        raise HTTPException(status_code=409, detail="Partner name already exists.")

    api_key = secrets.token_urlsafe(32)
    partner = FraudIntelligencePartner(
        name=partner_name,
        api_key_digest=hashlib.sha256(api_key.encode("utf-8")).hexdigest(),
        active=True,
        created_by=admin.id,
    )
    db.add(partner)
    db.flush()
    _audit(
        db,
        "fraud_intelligence.partner_created",
        actor=admin,
        resource_type="fraud_intelligence_partner",
        resource_id=partner.id,
        metadata={"name": partner.name},
    )
    db.commit()
    db.refresh(partner)
    return FraudIntelligencePartnerResponse.model_validate(partner).model_copy(
        update={"api_key": api_key}
    )


@app.get(
    "/admin/intelligence-partners",
    response_model=list[FraudIntelligencePartnerResponse],
)
def admin_list_intelligence_partners(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    return list(
        db.scalars(
            select(FraudIntelligencePartner)
            .order_by(FraudIntelligencePartner.created_at.desc())
            .limit(500)
        )
    )


@app.patch(
    "/admin/intelligence-partners/{partner_id}",
    response_model=FraudIntelligencePartnerResponse,
)
def admin_update_intelligence_partner(
    partner_id: int,
    body: FraudIntelligencePartnerUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    partner = db.get(FraudIntelligencePartner, partner_id)
    if partner is None:
        raise HTTPException(status_code=404, detail="Intelligence partner not found.")
    partner.active = body.active
    _audit(
        db,
        "fraud_intelligence.partner_updated",
        actor=admin,
        resource_type="fraud_intelligence_partner",
        resource_id=partner.id,
        metadata={"active": partner.active},
    )
    db.commit()
    db.refresh(partner)
    return partner


@app.post(
    "/admin/intelligence-partners/{partner_id}/rotate-key",
    response_model=FraudIntelligencePartnerResponse,
)
def admin_rotate_intelligence_partner_key(
    partner_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    partner = db.get(FraudIntelligencePartner, partner_id)
    if partner is None:
        raise HTTPException(status_code=404, detail="Intelligence partner not found.")
    api_key = secrets.token_urlsafe(32)
    partner.api_key_digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    _audit(
        db,
        "fraud_intelligence.partner_key_rotated",
        actor=admin,
        resource_type="fraud_intelligence_partner",
        resource_id=partner.id,
    )
    db.commit()
    db.refresh(partner)
    return FraudIntelligencePartnerResponse.model_validate(partner).model_copy(
        update={"api_key": api_key}
    )


@app.get(
    "/federation/fraud-intelligence",
    response_model=list[FederatedFraudIndicator],
)
def export_fraud_intelligence(
    request: Request,
    updated_since: datetime | None = Query(default=None),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=5000),
    db: Session = Depends(get_db),
    partner: FraudIntelligencePartner = Depends(require_fraud_intelligence_partner),
):
    query = select(FraudIntelligenceIndicator).where(
        FraudIntelligenceIndicator.status.in_(("active", "expired", "retired"))
    )
    if updated_since is not None:
        query = query.where(FraudIntelligenceIndicator.updated_at >= updated_since)
    items = list(
        db.scalars(
            query.order_by(
                FraudIntelligenceIndicator.updated_at,
                FraudIntelligenceIndicator.id,
            )
            .offset(offset)
            .limit(limit)
        )
    )
    now = datetime.now(timezone.utc)
    response_items = []
    for item in items:
        status = item.status
        if item.expires_at is not None:
            expires_at = item.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at <= now:
                status = "expired"
        response_items.append(
            FederatedFraudIndicator(
                source_indicator_id=str(item.id),
                indicator_type=item.indicator_type,
                value=item.value,
                provider=item.provider,
                category=item.category,
                risk_level=item.risk_level,
                status=status,
                expires_at=item.expires_at,
                updated_at=_utc_iso(item.updated_at),
            )
        )
    _audit(
        db,
        "fraud_intelligence.exported",
        resource_type="fraud_intelligence_partner",
        resource_id=partner.id,
        request=request,
        metadata={"count": len(response_items)},
    )
    db.commit()
    return response_items


@app.post(
    "/federation/fraud-intelligence",
    response_model=FederatedFraudIndicatorImportResult,
)
def import_fraud_intelligence(
    body: FederatedFraudIndicatorBatch,
    request: Request,
    db: Session = Depends(get_db),
    partner: FraudIntelligencePartner = Depends(require_fraud_intelligence_partner),
):
    created = 0
    updated = 0
    now = datetime.now(timezone.utc)
    for shared in body.indicators:
        item = db.scalar(
            select(SharedFraudIntelligenceIndicator).where(
                SharedFraudIntelligenceIndicator.partner_id == partner.id,
                SharedFraudIntelligenceIndicator.source_indicator_id
                == shared.source_indicator_id,
            )
        )
        status = shared.status
        expires_at = shared.expires_at
        if expires_at is not None:
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at <= now and status == "active":
                status = "expired"
        if item is None:
            db.add(
                SharedFraudIntelligenceIndicator(
                    partner_id=partner.id,
                    source_indicator_id=shared.source_indicator_id,
                    indicator_type=shared.indicator_type,
                    value=shared.value,
                    provider=shared.provider,
                    category=shared.category,
                    risk_level=shared.risk_level,
                    status=status,
                    expires_at=shared.expires_at,
                )
            )
            created += 1
        else:
            item.indicator_type = shared.indicator_type
            item.value = shared.value
            item.provider = shared.provider
            item.category = shared.category
            item.risk_level = shared.risk_level
            item.status = status
            item.expires_at = shared.expires_at
            updated += 1
    _audit(
        db,
        "fraud_intelligence.imported",
        resource_type="fraud_intelligence_partner",
        resource_id=partner.id,
        request=request,
        metadata={
            "received": len(body.indicators),
            "created": created,
            "updated": updated,
        },
    )
    db.commit()
    return FederatedFraudIndicatorImportResult(
        received=len(body.indicators),
        created=created,
        updated=updated,
    )


@app.get(
    "/admin/shared-fraud-intelligence",
    response_model=list[SharedFraudIntelligenceIndicatorResponse],
)
def admin_list_shared_fraud_intelligence(
    status_filter: str | None = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = select(SharedFraudIntelligenceIndicator)
    if status_filter:
        if status_filter not in {"active", "expired", "retired"}:
            raise HTTPException(status_code=422, detail="Invalid intelligence status.")
        query = query.where(SharedFraudIntelligenceIndicator.status == status_filter)
    return list(
        db.scalars(
            query.order_by(SharedFraudIntelligenceIndicator.updated_at.desc()).limit(500)
        )
    )


@app.delete("/admin/community/reports/{report_id}", status_code=204)
def admin_delete_community_report(
    report_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    report = db.get(CommunityReport, report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Community report not found.")
    db.delete(report)
    db.commit()
    return None


@app.post(
    "/reconciliation/expected",
    response_model=ExpectedPaymentResult,
    status_code=201,
)
def add_expected_payment(
    body: ExpectedPaymentSubmission,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    expected = ExpectedPayment(
        user_id=user.id,
        provider=body.provider,
        expected_amount=body.expected_amount,
        reference=body.reference,
        description=body.description or "",
    )
    db.add(expected)
    db.commit()
    db.refresh(expected)
    return {
        "id": expected.id,
        "provider": expected.provider,
        "expected_amount": float(expected.expected_amount),
        "reference": expected.reference,
        "description": expected.description,
        "created_at": expected.created_at,
        "status": "missing",
        "actual_transactions": [],
    }


@app.get("/reconciliation", response_model=ReconciliationResponse)
def reconcile_payments(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    expected_payments = list(
        db.scalars(
            select(ExpectedPayment)
            .where(ExpectedPayment.user_id == user.id)
            .order_by(ExpectedPayment.created_at.desc())
            .limit(200)
        )
    )
    received_payments = list(
        db.scalars(
            select(Transaction)
            .where(
                Transaction.user_id == user.id,
                Transaction.kind == "receipt",
                Transaction.verification_status == "verified",
            )
            .order_by(Transaction.created_at.desc())
        )
    )
    used_transaction_ids: set[int] = set()
    results: list[dict[str, Any]] = []

    for expected in expected_payments:
        expected_provider = expected.provider.strip().casefold()
        expected_reference = (expected.reference or "").strip().casefold()
        candidates = [
            received
            for received in received_payments
            if received.id not in used_transaction_ids
            and (received.provider or "").strip().casefold() == expected_provider
            and (
                (received.reference or "").strip().casefold() == expected_reference
                if expected_reference
                else abs(float(received.amount) - float(expected.expected_amount)) <= 0.01
            )
        ]
        if not candidates:
            status = "missing"
        elif len(candidates) > 1:
            status = "duplicate"
            used_transaction_ids.update(item.id for item in candidates)
        else:
            received = candidates[0]
            used_transaction_ids.add(received.id)
            status = (
                "matched"
                if abs(float(received.amount) - float(expected.expected_amount)) <= 0.01
                else "amount_mismatch"
            )
        results.append(
            {
                "id": expected.id,
                "provider": expected.provider,
                "expected_amount": float(expected.expected_amount),
                "reference": expected.reference,
                "description": expected.description,
                "created_at": expected.created_at,
                "status": status,
                "actual_transactions": [
                    {
                        "id": item.id,
                        "provider": item.provider,
                        "reference": item.reference,
                        "amount": float(item.amount),
                        "created_at": item.created_at,
                    }
                    for item in candidates
                ],
            }
        )

    unmatched = [
        item
        for item in received_payments
        if item.id not in used_transaction_ids
    ]
    return {
        "expected_payments": results,
        "unmatched_received": [
            ReconciliationTransaction(
                id=item.id,
                provider=item.provider,
                reference=item.reference,
                amount=float(item.amount),
                created_at=item.created_at,
            )
            for item in unmatched
        ],
    }


@app.delete("/reconciliation/expected/{expected_id}", status_code=204)
def delete_expected_payment(
    expected_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    expected = db.scalar(
        select(ExpectedPayment).where(
            ExpectedPayment.id == expected_id,
            ExpectedPayment.user_id == user.id,
        )
    )
    if expected is None:
        raise HTTPException(status_code=404, detail="Expected payment not found.")
    db.delete(expected)
    db.commit()
    return None


@app.patch("/admin/education/{content_id}", response_model=EducationResponse)
def update_education(
    content_id: int,
    body: EducationUpdate,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    item = db.get(EducationContent, content_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Educational content not found.")
    item.title = body.title.strip()
    item.description = body.description.strip()
    item.category = body.category.strip()
    if item.post_type == "video" and body.video_url is not None:
        item.video_url = body.video_url.strip()
    db.commit()
    db.refresh(item)
    return item


@app.delete("/admin/education/{content_id}", status_code=204)
def delete_education(content_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    item = db.get(EducationContent, content_id)
    if item:
        for media_url in (item.video_url, item.image_url or ""):
            if media_url.startswith("/uploads/"):
                upload_root = os.path.abspath(UPLOAD_ROOT)
                path = os.path.abspath(
                    os.path.join(UPLOAD_ROOT, media_url.removeprefix("/uploads/"))
                )
                try:
                    is_upload = os.path.commonpath((upload_root, path)) == upload_root
                except ValueError:
                    is_upload = False
                if is_upload and os.path.isfile(path):
                    os.remove(path)
        db.delete(item); db.commit()
    return None

@app.get("/admin/users", response_model=list[UserResponse])
def admin_list_users(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return list(db.scalars(select(User).order_by(User.created_at.desc())))

@app.get("/auth/me", response_model=UserResponse)
def auth_me(user: User = Depends(get_current_user)):
    return user


@app.get("/auth/sessions", response_model=list[UserSessionResponse])
def list_auth_sessions(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return list(db.scalars(
        select(UserSession)
        .where(UserSession.user_id == user.id)
        .order_by(UserSession.created_at.desc())
        .limit(50)
    ))


@app.delete("/auth/sessions/{session_id}", status_code=204)
def revoke_auth_session(
    session_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    session = db.get(UserSession, session_id)
    if session is None or session.user_id != user.id:
        raise HTTPException(status_code=404, detail="Session not found.")
    session.revoked_at = datetime.now(timezone.utc)
    _audit(db, "auth.session_revoked", actor=user,
           resource_type="user_session", resource_id=session.id)
    db.commit()
    return None


@app.post("/auth/logout", status_code=204)
def logout_all_sessions(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    now = datetime.now(timezone.utc)
    db.execute(
        update(UserSession)
        .where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    _audit(db, "auth.logout_all", actor=user)
    db.commit()
    return None


@app.get("/merchants/verified", response_model=list[MerchantVerificationProfileResponse])
def list_verified_merchants(db: Session = Depends(get_db)):
    return list(db.scalars(
        select(MerchantVerificationProfile)
        .where(MerchantVerificationProfile.active == True)
        .order_by(MerchantVerificationProfile.merchant_name)
    ))


@app.post("/admin/merchants", response_model=MerchantVerificationProfileResponse, status_code=201)
def create_merchant_profile(
    body: MerchantVerificationProfileCreate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    existing = db.scalar(
        select(MerchantVerificationProfile).where(
            MerchantVerificationProfile.merchant_slug == body.merchant_slug
        )
    )
    if existing:
        raise HTTPException(status_code=409, detail="A merchant profile with this slug already exists.")
    item = MerchantVerificationProfile(
        merchant_slug=body.merchant_slug,
        merchant_name=body.merchant_name,
        provider=body.provider,
        verified_destination=body.verified_destination,
        active=body.active,
        verified_by=admin.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@app.patch("/admin/merchants/{merchant_slug}", response_model=MerchantVerificationProfileResponse)
def update_merchant_profile(
    merchant_slug: str,
    body: MerchantVerificationProfileUpdate,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    item = db.scalar(
        select(MerchantVerificationProfile).where(
            MerchantVerificationProfile.merchant_slug == merchant_slug
        )
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Merchant profile not found.")
    if body.merchant_name is not None:
        item.merchant_name = body.merchant_name
    if body.provider is not None:
        item.provider = body.provider
    if body.verified_destination is not None:
        item.verified_destination = body.verified_destination
    if body.active is not None:
        item.active = body.active
    db.commit()
    db.refresh(item)
    return item


def _provider_slug(name: str) -> str:
    value = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:32].strip("-")
    return value or f"provider-{hashlib.sha256(name.encode()).hexdigest()[:10]}"


def _provider_response(item: APIProvider) -> APIProviderResponse:
    credential = item.credential
    return APIProviderResponse(
        id=item.id, slug=item.slug, name=item.name, provider_type=item.provider_type,
        base_url=item.base_url, verification_endpoint=item.verification_endpoint,
        token_endpoint=item.token_endpoint, auth_type=item.auth_type,
        api_key_header=item.api_key_header, request_method=item.request_method,
        request_format=item.request_format, request_mapping=item.request_mapping or {},
        response_mapping=item.response_mapping or {}, timeout_seconds=item.timeout_seconds,
        active=item.active, built_in=item.built_in,
        connection_status=item.connection_status,
        last_tested_at=item.last_tested_at,
        has_api_key=bool(credential and credential.api_key_encrypted),
        has_api_secret=bool(credential and credential.api_secret_encrypted),
        created_at=item.created_at, updated_at=item.updated_at,
    )


def _validate_provider_payload(payload: APIProviderSubmission, *, has_key: bool, has_secret: bool) -> None:
    try:
        validate_provider_urls(payload.base_url, payload.verification_endpoint, payload.token_endpoint)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if payload.active and not payload.response_mapping.get("status"):
        raise HTTPException(status_code=422, detail="Active providers must map a response status field.")
    if payload.auth_type in {"api_key", "bearer_token"} and payload.active and not has_key:
        raise HTTPException(status_code=422, detail="Active providers need an API key or bearer token.")
    if payload.auth_type == "oauth2" and payload.active and not (payload.token_endpoint and has_key and has_secret):
        raise HTTPException(status_code=422, detail="Active OAuth2 providers need a token endpoint, client ID, and client secret.")
    allowed_fields = {"reference", "amount", "account_number", "phone_number", "qr_data"}
    if any(key not in allowed_fields or not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value)
           for key, value in payload.request_mapping.items()):
        raise HTTPException(status_code=422, detail="Request mapping must map supported FraudGuard fields to safe API field names.")
    if any(key not in {"status", "reference", "amount", "message"} or not isinstance(value, str)
           or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", value)
           for key, value in payload.response_mapping.items()):
        raise HTTPException(status_code=422, detail="Response mapping supports status, reference, amount, and message paths only.")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", payload.api_key_header):
        raise HTTPException(status_code=422, detail="API key header name is invalid.")


@app.get("/providers/available", response_model=list[APIProviderAvailable])
def available_providers(db: Session = Depends(get_db)):
    assigned_provider_ids = select(BankProviderConfig.provider_id)
    return [
        APIProviderAvailable(
            id=item.slug, name=item.name, provider_type=item.provider_type
        )
        for item in db.scalars(
            select(APIProvider)
            .where(
                APIProvider.active.is_(True),
                APIProvider.built_in.is_(False),
                ~APIProvider.id.in_(assigned_provider_ids),
            )
            .order_by(APIProvider.name)
        )
    ]


def _bank_provider_response(item: BankProviderConfig) -> BankProviderConfigurationResponse:
    provider = item.provider
    return BankProviderConfigurationResponse(
        bank_slug=item.bank_slug,
        bank_name=item.bank_name,
        logo_url=item.logo_url,
        provider_id=provider.id,
        provider_name=provider.name,
        provider_type=(
            "third_party"
            if provider.built_in or provider.provider_type != "bank"
            else "official_bank_api"
        ),
        temporary_provider=provider.built_in,
        enabled=item.enabled,
        connection_status=item.connection_status,
        configuration_status=item.configuration_status,
        last_successful_verification_at=item.last_successful_verification_at,
    )


@app.get("/banks/providers", response_model=list[BankProviderChoice])
def bank_provider_choices(db: Session = Depends(get_db)):
    configs = db.scalars(
        select(BankProviderConfig)
        .join(BankProviderConfig.provider)
        .where(
            BankProviderConfig.enabled.is_(True),
            APIProvider.active.is_(True),
        )
        .order_by(BankProviderConfig.bank_name)
    )
    brand_by_slug = {
        brand.bank_slug: brand
        for brand in db.scalars(select(BankBrand))
    }
    return [
        BankProviderChoice(
            id=item.bank_slug,
            name=brand_by_slug[item.bank_slug].bank_name
            if item.bank_slug in brand_by_slug
            else item.bank_name,
            provider_name=item.provider.name,
            enabled=item.enabled,
            logo_url=brand_by_slug[item.bank_slug].logo_url
            if item.bank_slug in brand_by_slug
            else item.logo_url,
        )
        for item in configs
    ]


def _bank_brand_response(brand: BankBrand) -> BankBrandResponse:
    return BankBrandResponse(
        bank_slug=brand.bank_slug,
        bank_name=brand.bank_name,
        logo_url=brand.logo_url,
    )


@app.get("/banks/brands", response_model=list[BankBrandResponse])
def bank_brands(db: Session = Depends(get_db)):
    return [
        _bank_brand_response(brand)
        for brand in db.scalars(
            select(BankBrand).order_by(BankBrand.bank_name)
        )
    ]


@app.get("/admin/bank-brands", response_model=list[BankBrandResponse])
def admin_list_bank_brands(
    db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    return bank_brands(db)


@app.post(
    "/admin/bank-brands",
    response_model=BankBrandResponse,
    status_code=201,
)
def admin_create_bank_brand(
    body: BankBrandCreate,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    bank_slug = body.bank_slug.strip().lower()
    if db.scalar(
        select(BankBrand.id).where(BankBrand.bank_slug == bank_slug)
    ) is not None:
        raise HTTPException(status_code=409, detail="Bank ID already exists.")
    brand = BankBrand(bank_slug=bank_slug, bank_name=body.bank_name)
    db.add(brand)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bank ID already exists.") from None
    db.refresh(brand)
    return _bank_brand_response(brand)


@app.patch(
    "/admin/bank-brands/{bank_slug}",
    response_model=BankBrandResponse,
)
def admin_update_bank_brand(
    bank_slug: str,
    body: BankBrandUpdate,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    brand = db.scalar(
        select(BankBrand).where(BankBrand.bank_slug == bank_slug)
    )
    if brand is None:
        raise HTTPException(status_code=404, detail="Bank brand not found.")
    brand.bank_name = body.bank_name
    config = db.scalar(
        select(BankProviderConfig).where(BankProviderConfig.bank_slug == bank_slug)
    )
    if config is not None:
        config.bank_name = body.bank_name
    db.commit()
    db.refresh(brand)
    return _bank_brand_response(brand)


@app.post(
    "/admin/bank-brands/{bank_slug}/logo",
    response_model=BankBrandResponse,
)
async def admin_upload_bank_brand_logo(
    bank_slug: str,
    logo_file: UploadFile = File(...),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    brand = db.scalar(
        select(BankBrand).where(BankBrand.bank_slug == bank_slug)
    )
    if brand is None:
        raise HTTPException(status_code=404, detail="Bank brand not found.")
    brand.logo_url = await _save_bank_logo(logo_file)
    config = db.scalar(
        select(BankProviderConfig).where(BankProviderConfig.bank_slug == bank_slug)
    )
    if config is not None:
        config.logo_url = brand.logo_url
    db.commit()
    db.refresh(brand)
    return _bank_brand_response(brand)


@app.get("/admin/api-providers", response_model=list[APIProviderResponse])
def admin_list_api_providers(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return [_provider_response(item) for item in db.scalars(
        select(APIProvider).order_by(APIProvider.built_in, APIProvider.name)
    )]


@app.get(
    "/admin/bank-provider-configs",
    response_model=list[BankProviderConfigurationResponse],
)
def admin_list_bank_provider_configs(
    db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    configs = db.scalars(
        select(BankProviderConfig)
        .join(BankProviderConfig.provider)
        .order_by(BankProviderConfig.bank_name)
    )
    return [_bank_provider_response(item) for item in configs]


@app.post(
    "/admin/bank-provider-configs",
    response_model=BankProviderConfigurationResponse,
    status_code=201,
)
def admin_create_bank_provider_config(
    body: BankProviderConfigurationCreate,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    bank_slug = body.bank_slug.strip().lower()
    if db.scalar(
        select(BankProviderConfig.id).where(
            BankProviderConfig.bank_slug == bank_slug
        )
    ) is not None:
        raise HTTPException(status_code=409, detail="Bank slug already exists.")
    provider = db.get(APIProvider, body.provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="API provider not found.")
    if body.enabled and not provider.active:
        raise HTTPException(
            status_code=422,
            detail="Activate the selected API provider before enabling it for this bank.",
        )

    config = BankProviderConfig(
        bank_slug=bank_slug,
        bank_name=body.bank_name,
        provider=provider,
        enabled=body.enabled,
        connection_status="not_tested",
        configuration_status=(
            "configured"
            if provider.built_in or (provider.response_mapping or {}).get("status")
            else "incomplete"
        ),
    )
    if db.scalar(
        select(BankBrand.id).where(BankBrand.bank_slug == bank_slug)
    ) is None:
        db.add(BankBrand(bank_slug=bank_slug, bank_name=body.bank_name))
    db.add(config)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bank slug already exists.") from None
    db.refresh(config)
    return _bank_provider_response(config)


async def _save_bank_logo(logo_file: UploadFile) -> str:
    extensions = {
        "image/jpeg": (".jpg", b"\xff\xd8\xff"),
        "image/png": (".png", b"\x89PNG\r\n\x1a\n"),
        "image/webp": (".webp", b"RIFF"),
    }
    if logo_file.content_type not in {"application/octet-stream", *extensions}:
        raise HTTPException(status_code=415, detail="Use a JPEG, PNG, or WebP logo.")

    image_bytes = await logo_file.read(2 * 1024 * 1024 + 1)
    if len(image_bytes) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Bank logos must be 2 MB or less.")
    if image_bytes.startswith(b"\xff\xd8\xff"):
        detected_type = "image/jpeg"
    elif image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        detected_type = "image/png"
    elif image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        detected_type = "image/webp"
    else:
        raise HTTPException(
            status_code=415, detail="The uploaded logo is not a valid image."
        )
    if logo_file.content_type not in {"application/octet-stream", detected_type}:
        raise HTTPException(
            status_code=415, detail="Logo content does not match its file type."
        )

    extension = extensions[detected_type][0]
    filename = f"{uuid.uuid4().hex}{extension}"
    with open(os.path.join(BANK_LOGO_UPLOAD_DIR, filename), "wb") as target:
        target.write(image_bytes)
    return f"/uploads/bank-logos/{filename}"


@app.post(
    "/admin/bank-provider-configs/{bank_slug}/logo",
    response_model=BankProviderConfigurationResponse,
)
async def admin_upload_bank_logo(
    bank_slug: str,
    logo_file: UploadFile = File(...),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    config = db.scalar(
        select(BankProviderConfig).where(BankProviderConfig.bank_slug == bank_slug)
    )
    if config is None:
        raise HTTPException(
            status_code=404, detail="Bank provider configuration not found."
        )
    config.logo_url = await _save_bank_logo(logo_file)
    brand = db.scalar(
        select(BankBrand).where(BankBrand.bank_slug == bank_slug)
    )
    if brand is not None:
        brand.logo_url = config.logo_url
    db.commit()
    db.refresh(config)
    return _bank_provider_response(config)


@app.patch(
    "/admin/bank-provider-configs/{bank_slug}",
    response_model=BankProviderConfigurationResponse,
)
def admin_update_bank_provider_config(
    bank_slug: str,
    body: BankProviderConfigurationUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    config = db.scalar(
        select(BankProviderConfig).where(BankProviderConfig.bank_slug == bank_slug)
    )
    if config is None:
        raise HTTPException(status_code=404, detail="Bank provider configuration not found.")
    provider = db.get(APIProvider, body.provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="API provider not found.")
    if body.enabled and not provider.active:
        raise HTTPException(
            status_code=422,
            detail="Activate the selected API provider before enabling it for this bank.",
        )
    previous_provider = config.provider
    previous_provider_id = config.provider_id
    previous_enabled = config.enabled
    if body.bank_name is not None:
        config.bank_name = body.bank_name
        brand = db.scalar(
            select(BankBrand).where(BankBrand.bank_slug == bank_slug)
        )
        if brand is not None:
            brand.bank_name = body.bank_name
    if provider.id != config.provider_id:
        config.connection_status = "not_tested"
        config.last_successful_verification_at = None
    config.provider = provider
    config.enabled = body.enabled
    config.configuration_status = (
        "configured" if provider.built_in or (provider.response_mapping or {}).get("status")
        else "incomplete"
    )
    if previous_provider_id != provider.id or previous_enabled != body.enabled:
        db.add(
            BankProviderConfigurationHistory(
                bank_config_id=config.id,
                bank_slug=config.bank_slug,
                previous_provider_id=previous_provider_id,
                previous_provider_name=previous_provider.name,
                provider_id=provider.id,
                provider_name=provider.name,
                enabled=body.enabled,
                changed_by=admin.id,
            )
        )
    db.commit()
    db.refresh(config)
    return _bank_provider_response(config)


@app.get(
    "/admin/bank-provider-config-history",
    response_model=list[BankProviderConfigurationHistoryResponse],
)
def admin_bank_provider_config_history(
    bank_slug: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = select(BankProviderConfigurationHistory)
    if bank_slug:
        query = query.where(BankProviderConfigurationHistory.bank_slug == bank_slug)
    return list(
        db.scalars(
            query.order_by(BankProviderConfigurationHistory.changed_at.desc()).limit(500)
        )
    )


@app.post("/admin/api-providers", response_model=APIProviderResponse, status_code=201)
def admin_create_api_provider(body: APIProviderSubmission, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    slug = _provider_slug(body.name)
    if db.scalar(select(APIProvider.id).where(APIProvider.slug == slug)) is not None:
        raise HTTPException(status_code=409, detail="A provider with this name already exists.")
    _validate_provider_payload(body, has_key=bool(body.api_key), has_secret=bool(body.api_secret))
    data = body.model_dump(exclude={"api_key", "api_secret"})
    item = APIProvider(slug=slug, **data)
    if body.api_key or body.api_secret:
        item.credential = ProviderCredential(
            api_key_encrypted=encrypt_secret(body.api_key),
            api_secret_encrypted=encrypt_secret(body.api_secret),
        )
    db.add(item); db.commit(); db.refresh(item)
    return _provider_response(item)


@app.patch("/admin/api-providers/{provider_id}", response_model=APIProviderResponse)
def admin_update_api_provider(provider_id: int, body: APIProviderSubmission, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    item = db.get(APIProvider, provider_id)
    if item is None:
        raise HTTPException(status_code=404, detail="API provider not found.")
    if item.built_in:
        raise HTTPException(
            status_code=409,
            detail="Built-in provider settings are managed by FraudGuard.",
        )
    has_key = bool(body.api_key) or bool(item.credential and item.credential.api_key_encrypted)
    has_secret = bool(body.api_secret) or bool(item.credential and item.credential.api_secret_encrypted)
    _validate_provider_payload(body, has_key=has_key, has_secret=has_secret)
    for key, value in body.model_dump(exclude={"api_key", "api_secret"}).items():
        setattr(item, key, value)
    if body.api_key or body.api_secret:
        if item.credential is None:
            item.credential = ProviderCredential()
        if body.api_key:
            item.credential.api_key_encrypted = encrypt_secret(body.api_key)
        if body.api_secret:
            item.credential.api_secret_encrypted = encrypt_secret(body.api_secret)
    db.commit(); db.refresh(item)
    return _provider_response(item)


@app.delete("/admin/api-providers/{provider_id}", status_code=204)
def admin_delete_api_provider(provider_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    item = db.get(APIProvider, provider_id)
    if item is None:
        raise HTTPException(status_code=404, detail="API provider not found.")
    if item.built_in:
        raise HTTPException(
            status_code=409,
            detail="The built-in Cheki provider cannot be deleted.",
        )
    if db.scalar(
        select(BankProviderConfig.id).where(
            BankProviderConfig.provider_id == item.id
        )
    ) is not None:
        raise HTTPException(
            status_code=409,
            detail="Reassign this provider from its banks before deleting it.",
        )
    db.delete(item); db.commit()
    return None


@app.post("/admin/api-providers/{provider_id}/test", response_model=ProviderConnectionTest)
def admin_test_api_provider(provider_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    item = db.get(APIProvider, provider_id)
    if item is None:
        raise HTTPException(status_code=404, detail="API provider not found.")
    started_at = time.perf_counter()
    if item.built_in:
        try:
            get_health()
            status_value, response_status, message = (
                "reachable",
                200,
                "Cheki health endpoint responded. This does not verify a transaction.",
            )
        except ChekiError as exc:
            status_value, response_status, message = (
                "connection_error",
                exc.status_code,
                str(exc),
            )
    else:
        status_value, response_status, message = test_provider_connection(item, item.credential)
    item.connection_status = "reachable_unverified" if status_value == "reachable" else status_value
    item.last_tested_at = datetime.now(timezone.utc)
    _record_provider_health(
        db,
        item,
        check_type="manual",
        status=status_value,
        response_status=response_status,
        response_time_ms=round((time.perf_counter() - started_at) * 1000),
        detail=message,
    )
    db.execute(
        update(BankProviderConfig)
        .where(BankProviderConfig.provider_id == item.id)
        .values(connection_status=item.connection_status)
    )
    db.commit()
    return ProviderConnectionTest(status=status_value, response_status=response_status, message=message)


@app.get("/admin/api-provider-stats")
def admin_api_provider_stats(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    providers = list(db.scalars(select(APIProvider)))
    history = list(db.scalars(select(APIVerificationHistory)))
    health_checks = list(db.scalars(
        select(ProviderHealthCheck)
        .order_by(ProviderHealthCheck.checked_at.desc())
        .limit(10_000)
    ))
    health_by_provider: dict[int | None, list[ProviderHealthCheck]] = {}
    for check in health_checks:
        health_by_provider.setdefault(check.provider_id, []).append(check)
    return {
        "total_providers": len(providers),
        "active_providers": sum(item.active for item in providers),
        "inactive_providers": sum(not item.active for item in providers),
        "successful_verifications": sum(item.status == "verified" for item in history),
        "failed_verifications": sum(item.status in {"not_verified", "unable_to_verify", "connection_error"} for item in history),
        "recent_errors": [
            {"provider_name": item.provider_name, "status": item.status,
             "error_details": item.error_details, "requested_at": item.requested_at.isoformat()}
            for item in sorted((row for row in history if row.error_details), key=lambda row: row.requested_at, reverse=True)[:10]
        ],
        "health": [
            {
                "provider_id": provider.id,
                "provider_name": provider.name,
                "checks_recorded": len(checks),
                "last_status": checks[0].status if checks else "not_monitored",
                "last_checked_at": checks[0].checked_at.isoformat() if checks else None,
                "last_response_time_ms": checks[0].response_time_ms if checks else None,
                "average_response_time_ms": (
                    round(sum(row.response_time_ms for row in checks if row.response_time_ms is not None)
                          / sum(row.response_time_ms is not None for row in checks))
                    if any(row.response_time_ms is not None for row in checks)
                    else None
                ),
                "recent_availability_percent": (
                    round(
                        100 * sum(row.status == "reachable" for row in checks[:20])
                        / min(len(checks), 20)
                    )
                    if checks else None
                ),
            }
            for provider in providers
            for checks in [health_by_provider.get(provider.id, [])]
        ],
    }


@app.get(
    "/admin/api-provider-health",
    response_model=list[ProviderHealthCheckResponse],
)
def admin_api_provider_health(
    provider_id: int | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = select(ProviderHealthCheck)
    if provider_id is not None:
        query = query.where(ProviderHealthCheck.provider_id == provider_id)
    return list(db.scalars(
        query.order_by(ProviderHealthCheck.checked_at.desc()).limit(500)
    ))


@app.get("/admin/api-verifications", response_model=list[ProviderVerificationHistoryResponse])
def admin_api_verification_history(
    provider_id: int | None = None, status_value: str | None = Query(default=None, alias="status"),
    date_from: datetime | None = None, date_to: datetime | None = None,
    db: Session = Depends(get_db), _: User = Depends(require_admin),
):
    query = select(APIVerificationHistory)
    if provider_id is not None:
        query = query.where(APIVerificationHistory.provider_id == provider_id)
    if status_value:
        query = query.where(APIVerificationHistory.status == status_value)
    if date_from:
        query = query.where(APIVerificationHistory.requested_at >= date_from)
    if date_to:
        query = query.where(APIVerificationHistory.requested_at <= date_to)
    return list(db.scalars(query.order_by(APIVerificationHistory.requested_at.desc()).limit(500)))


@app.post("/transactions/evidence", status_code=201)
async def upload_transaction_evidence(
    evidence: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, str]:
    extensions = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
    }
    if evidence.content_type not in {"application/octet-stream", *extensions.keys()}:
        raise HTTPException(status_code=415, detail="Use a JPEG, PNG, or WebP image.")

    evidence_bytes = await evidence.read(5 * 1024 * 1024 + 1)
    if len(evidence_bytes) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Images must be 5 MB or less.")
    if evidence_bytes.startswith(b"\xff\xd8\xff"):
        detected_type = "image/jpeg"
    elif evidence_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        detected_type = "image/png"
    elif evidence_bytes.startswith(b"RIFF") and evidence_bytes[8:12] == b"WEBP":
        detected_type = "image/webp"
    else:
        raise HTTPException(status_code=415, detail="The uploaded file is not a valid image.")
    if evidence.content_type not in {"application/octet-stream", detected_type}:
        raise HTTPException(
            status_code=415,
            detail="Image content does not match its file type.",
        )

    filename = f"{uuid.uuid4().hex}{extensions[detected_type]}.enc"
    encrypted = encrypt_secret(base64.b64encode(evidence_bytes).decode("ascii"))
    if encrypted is None:
        raise HTTPException(status_code=500, detail="Evidence encryption is unavailable.")
    with open(os.path.join(EVIDENCE_UPLOAD_DIR, filename), "wb") as target:
        target.write(encrypted.encode("ascii"))
    evidence_record = EvidenceRecord(
        user_id=user.id,
        filename=filename,
        content_type=detected_type,
        sha256=hashlib.sha256(evidence_bytes).hexdigest(),
        size_bytes=len(evidence_bytes),
    )
    db.add(evidence_record)
    db.flush()
    _record_evidence_event(
        db,
        evidence_record,
        actor_id=user.id,
        action="uploaded",
        metadata={"size_bytes": len(evidence_bytes), "content_type": detected_type},
    )
    db.commit()
    return {"evidence_url": f"/transactions/evidence/{filename}"}


@app.get("/transactions/evidence/{filename}")
def download_transaction_evidence(
    filename: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    record = db.scalar(
        select(EvidenceRecord).where(
            EvidenceRecord.filename == filename,
            EvidenceRecord.user_id == user.id,
        )
    )
    if record is None:
        raise HTTPException(status_code=404, detail="Evidence not found.")
    path = os.path.join(EVIDENCE_UPLOAD_DIR, filename)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Evidence file is unavailable.")
    with open(path, "rb") as evidence_file:
        encrypted = evidence_file.read().decode("ascii")
    try:
        decrypted = decrypt_secret(encrypted)
    except ValueError:
        _record_evidence_event(
            db,
            record,
            actor_id=user.id,
            action="integrity_check_failed",
            metadata={"reason": "Encrypted file authentication failed."},
        )
        db.commit()
        raise HTTPException(status_code=500, detail="Evidence integrity check failed.") from None
    if decrypted is None:
        raise HTTPException(status_code=500, detail="Evidence could not be decrypted.")
    content = base64.b64decode(decrypted)
    actual_sha256 = hashlib.sha256(content).hexdigest()
    if not hmac.compare_digest(actual_sha256, record.sha256):
        _record_evidence_event(
            db,
            record,
            actor_id=user.id,
            action="integrity_check_failed",
            metadata={"actual_sha256": actual_sha256},
        )
        db.commit()
        raise HTTPException(status_code=500, detail="Evidence integrity check failed.")
    _record_evidence_event(
        db,
        record,
        actor_id=user.id,
        action="downloaded",
        metadata={"integrity_verified": True},
    )
    db.commit()
    return Response(
        content=content,
        media_type=record.content_type,
        headers={"Cache-Control": "private, no-store"},
    )


def _evidence_custody_response(
    db: Session,
    record: EvidenceRecord,
) -> dict[str, object]:
    events = list(db.scalars(
        select(EvidenceCustodyEvent)
        .where(EvidenceCustodyEvent.evidence_id == record.id)
        .order_by(EvidenceCustodyEvent.id)
    ))
    return {
        "evidence_id": record.id,
        "content_sha256": record.sha256,
        "chain_valid": _evidence_chain_is_valid(events),
        "events": events,
    }


@app.get(
    "/transactions/evidence/{filename}/custody",
    response_model=EvidenceCustodyResponse,
)
def transaction_evidence_custody(
    filename: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    record = db.scalar(
        select(EvidenceRecord).where(
            EvidenceRecord.filename == filename,
            EvidenceRecord.user_id == user.id,
        )
    )
    if record is None:
        raise HTTPException(status_code=404, detail="Evidence not found.")
    return _evidence_custody_response(db, record)


@app.get(
    "/admin/evidence/{evidence_id}/custody",
    response_model=EvidenceCustodyResponse,
)
def admin_evidence_custody(
    evidence_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    record = db.get(EvidenceRecord, evidence_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Evidence not found.")
    return _evidence_custody_response(db, record)


@app.post("/transactions/verify", response_model=TransactionResponse, status_code=201)
def verify_receipt(body: ReceiptSubmission, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    evidence_record = None
    if body.evidence_url and not body.evidence_url.startswith(("/uploads/evidence/", "/transactions/evidence/")):
        raise HTTPException(status_code=400, detail="Invalid evidence URL.")
    if body.evidence_url and body.evidence_url.startswith("/transactions/evidence/"):
        evidence_filename = os.path.basename(body.evidence_url)
        evidence_record = db.scalar(
            select(EvidenceRecord).where(
                EvidenceRecord.filename == evidence_filename,
                EvidenceRecord.user_id == user.id,
            )
        )
        if evidence_record is None:
            raise HTTPException(status_code=404, detail="Evidence not found or not owned by this user.")
    merchant_profile = (
        db.scalar(
            select(MerchantVerificationProfile).where(
                MerchantVerificationProfile.merchant_slug == body.merchant_slug,
                MerchantVerificationProfile.active == True,
            )
        )
        if body.merchant_slug
        else None
    )
    effective_expected_destination = (
        merchant_profile.verified_destination
        if merchant_profile
        else body.expected_destination
    )
    tx_reference = body.reference
    has_receipt_identifier = bool(body.reference or body.qr_data)
    bank_config = (
        db.scalar(
            select(BankProviderConfig).where(BankProviderConfig.bank_slug == body.bank)
        )
        if body.bank
        else None
    )
    dynamic_provider = (
        bank_config.provider
        if bank_config
        else db.scalar(select(APIProvider).where(APIProvider.slug == body.bank))
        if body.bank
        else None
    )
    provider_display_name = (
        bank_config.bank_slug
        if bank_config
        else dynamic_provider.name
        if dynamic_provider
        else body.bank
    )
    if tx_reference and body.bank and body.amount is not None:
        same_event = db.scalar(select(Transaction).where(
            Transaction.user_id == user.id, Transaction.kind == "receipt",
            Transaction.provider == provider_display_name, Transaction.reference == tx_reference,
            Transaction.amount == body.amount,
        ).order_by(Transaction.created_at.desc()).limit(1))
        if same_event and (not body.evidence_url or (same_event.verification_details or {}).get("evidence_url") == body.evidence_url):
            return same_event
    qr_data_hash = hashlib.sha256(body.qr_data.encode()).hexdigest() if body.qr_data else None
    if qr_data_hash and body.bank and body.amount is not None:
        prior_qr_rows = db.scalars(select(Transaction).where(
            Transaction.user_id == user.id, Transaction.kind == "receipt",
            Transaction.provider == provider_display_name, Transaction.reference.is_(None),
            Transaction.amount == body.amount,
        ))
        same_qr = next((row for row in prior_qr_rows
                        if (row.verification_details or {}).get("qr_data_sha256") == qr_data_hash), None)
        if same_qr and (not body.evidence_url or (same_qr.verification_details or {}).get("evidence_url") == body.evidence_url):
            return same_qr
    provider_history = None
    try:
        if bank_config and not bank_config.enabled:
            unavailable_message = "Verification for this bank is disabled by the administrator."
            result = ChekiResult(
                False, False, False, None,
                {"verification_status": "unable_to_verify"},
                [unavailable_message],
            )
        elif dynamic_provider and not dynamic_provider.active:
            unavailable_message = "This provider is inactive in FraudGuard."
            result = ChekiResult(
                False, False, False, None,
                {"verification_status": "unable_to_verify"},
                [unavailable_message],
            )
        else:
            unavailable_message = None
        if unavailable_message is not None:
            if dynamic_provider:
                result.details.update({
                    "provider_id": dynamic_provider.id,
                    "provider_name": dynamic_provider.name,
                    "bank": body.bank,
                })
                provider_id = dynamic_provider.id
                history_provider_name = dynamic_provider.name
            else:
                provider_id = None
                history_provider_name = provider_display_name or "Unspecified provider"
            provider_history = APIVerificationHistory(
                provider_id=provider_id,
                provider_name=history_provider_name,
                bank_slug=body.bank,
                transaction_reference=tx_reference,
                status="unable_to_verify",
                error_details=unavailable_message,
                user_id=user.id,
            )
        elif dynamic_provider and not dynamic_provider.built_in:
            if not has_receipt_identifier:
                from .provider_connector import ConnectorResult
                connector_result = ConnectorResult(
                    "unable_to_verify", None, None, {},
                    "Enter a transaction reference or QR data for verification.",
                )
            else:
                health_started_at = time.perf_counter()
                connector_result = verify_provider_transaction(
                    dynamic_provider, dynamic_provider.credential, reference=body.reference,
                    amount=body.amount, account_number=body.account_number,
                    phone_number=body.phone_number, qr_data=body.qr_data,
                    recipient_name=body.expected_recipient,
                )
                health_status = (
                    "authentication_failed"
                    if connector_result.response_status in (401, 403)
                    else "reachable"
                    if connector_result.response_status is not None
                    and connector_result.response_status < 500
                    else "unavailable"
                )
                _record_provider_health(
                    db,
                    dynamic_provider,
                    check_type="verification",
                    status=health_status,
                    response_status=connector_result.response_status,
                    response_time_ms=round(
                        (time.perf_counter() - health_started_at) * 1000
                    ),
                    detail=connector_result.message,
                )
            result = ChekiResult(
                connector_result.status == "verified", False,
                connector_result.status == "verified", connector_result.amount,
                {**connector_result.details, "verification_status": connector_result.status,
                 "provider_id": dynamic_provider.id,
                 "provider_name": dynamic_provider.name,
                 "bank": body.bank}, [connector_result.message],
            )
            provider_history = APIVerificationHistory(
                provider_id=dynamic_provider.id, provider_name=dynamic_provider.name,
                bank_slug=body.bank,
                transaction_reference=tx_reference, status=connector_result.status,
                response_status=connector_result.response_status,
                error_details=connector_result.message if connector_result.status in {
                    "not_verified", "unable_to_verify", "connection_error"
                } else None,
                user_id=user.id,
            )
        elif dynamic_provider and dynamic_provider.built_in and body.bank:
            if not has_receipt_identifier:
                result = ChekiResult(
                    False, False, False, None,
                    {"verification_status": "unable_to_verify"},
                    ["Enter a transaction reference or QR data for verification."],
                )
                cheki_status = "unable_to_verify"
                response_status = None
            else:
                result = verify_with_cheki(
                    body.bank,
                    body.reference,
                    account_number=body.account_number,
                    phone_number=body.phone_number,
                    qr_data=body.qr_data,
                )
                cheki_confirmed = (
                    result.verified and not result.decoded_only and not result.parsed
                )
                cheki_status = "verified" if cheki_confirmed else "unable_to_verify"
                response_status = result.response_status
            result.details.update({
                "verification_status": cheki_status,
                "provider_id": dynamic_provider.id,
                "provider_name": dynamic_provider.name,
                "provider_type": "third_party",
                "temporary_provider": True,
                "bank": body.bank,
            })
            provider_history = APIVerificationHistory(
                provider_id=dynamic_provider.id,
                provider_name=dynamic_provider.name,
                bank_slug=body.bank,
                transaction_reference=tx_reference,
                status=cheki_status,
                response_status=response_status,
                error_details=(
                    result.reasons[0][:1000]
                    if cheki_status != "verified" and result.reasons
                    else None
                ),
                user_id=user.id,
            )
        elif body.bank:
            result = verify_with_cheki(
                body.bank,
                body.reference,
                account_number=body.account_number,
                phone_number=body.phone_number,
                qr_data=body.qr_data,
            )
        else:
            result = ChekiResult(False, False, False, None, {}, ["A provider is required to verify this receipt."])
    except ChekiError as exc:
        fallback_status = "connection_error" if exc.status_code == 429 or exc.status_code >= 500 else "unable_to_verify"
        fallback_message = (
            f"No direct API configuration is registered for this provider and the existing verifier could not confirm it: {exc}"
        )
        result = ChekiResult(False, False, False, None,
            {"verification_status": fallback_status}, [fallback_message])
        provider_history = APIVerificationHistory(
            provider_id=dynamic_provider.id if dynamic_provider else None,
            provider_name=dynamic_provider.name if dynamic_provider else provider_display_name or "Unspecified provider",
            bank_slug=body.bank,
            transaction_reference=tx_reference, status=fallback_status,
            response_status=exc.status_code, error_details=fallback_message[:1000], user_id=user.id,
        )

    amount = float(result.amount if result.amount is not None else (body.amount or 0.0))
    verified = bool(result.verified) and not result.decoded_only and not result.parsed
    reasons = list(result.reasons)
    extra_points = 0
    entered_amount_mismatch = False
    entered_recipient_mismatch = False
    if body.amount is not None and result.amount is not None and abs(body.amount - result.amount) > 0.01:
        verified = False
        entered_amount_mismatch = True
        extra_points = 80
        reasons.append(
            f"Amount mismatch: you entered ETB {body.amount:,.2f} but the bank record shows ETB {result.amount:,.2f}."
        )
    elif not verified:
        extra_points = 35
    actual_recipient = result.details.get("recipient_name") or result.details.get("receiverName")
    recipient_status, recipient_findings = recipient_rules(
        expected=body.expected_recipient,
        actual=actual_recipient if isinstance(actual_recipient, str) else None,
    )
    if recipient_status == "mismatch":
        verified = False
        entered_recipient_mismatch = True
        extra_points = max(extra_points, 80)
        reasons.append("Provider recipient does not match the intended recipient.")
    elif recipient_status == "unable_to_verify":
        reasons.append("Provider did not return recipient details; the intended recipient could not be verified.")

    assessment = fraud_scorer.assess(
        amount=amount, hour=datetime.now(timezone.utc).hour,
        account_age_days=365, transactions_24h=0, new_recipient=False, sim_changed=False,
    )
    verification_details = dict(result.details or {})
    if bank_config:
        verification_details["bank_name"] = bank_config.bank_name
    if entered_amount_mismatch and (bank_config or dynamic_provider):
        verification_details["verification_status"] = "not_verified"
        if provider_history:
            provider_history.status = "not_verified"
            provider_history.error_details = (
                "Provider confirmed a transaction, but its amount does not match the submitted amount."
            )
    if entered_recipient_mismatch and (bank_config or dynamic_provider):
        verification_details["verification_status"] = "not_verified"
        if provider_history:
            provider_history.status = "not_verified"
            provider_history.error_details = (
                "Provider confirmed a transaction, but the recipient does not match the intended recipient."
            )
    if body.expected_recipient:
        verification_details["recipient_verification"] = {
            "status": recipient_status,
            "expected_recipient": body.expected_recipient,
            "actual_recipient": actual_recipient if isinstance(actual_recipient, str) else None,
        }
    if bank_config:
        final_status = str(
            verification_details.get("verification_status")
            or ("verified" if verified else "unable_to_verify")
        )
        bank_config.connection_status = (
            "connected" if final_status == "verified" else final_status
        )
        if final_status == "verified":
            bank_config.last_successful_verification_at = datetime.now(timezone.utc)
    if body.evidence_url:
        verification_details["evidence_url"] = body.evidence_url
    if qr_data_hash:
        verification_details["qr_data_sha256"] = qr_data_hash
    window_start = datetime.now(timezone.utc) - timedelta(hours=int(os.getenv("FRAUD_WINDOW_HOURS", "24")))
    recent = list(db.scalars(select(Transaction).where(
        Transaction.user_id == user.id, Transaction.kind.in_(["receipt", "transfer"]),
        Transaction.created_at >= window_start)))
    history = list(db.scalars(select(Transaction).where(Transaction.kind == "receipt")))
    duplicate_ref = bool(tx_reference and any(
        t.provider == provider_display_name and t.reference == tx_reference for t in history))
    image_hash = None
    image_analysis = None
    if body.evidence_url:
        path = os.path.join(EVIDENCE_UPLOAD_DIR, os.path.basename(body.evidence_url))
        if os.path.isfile(path):
            with open(path, "rb") as image_file:
                stored = image_file.read()
            if path.endswith(".enc"):
                decrypted = decrypt_secret(stored.decode("ascii"))
                image_bytes = base64.b64decode(decrypted) if decrypted else b""
            else:
                image_bytes = stored
            image_hash = hashlib.sha256(image_bytes).hexdigest()
            image_analysis = analyze_receipt_image(image_bytes)
    duplicate_hash = bool(image_hash and any((t.verification_details or {}).get("receipt_sha256") == image_hash for t in history))
    if image_analysis is not None:
        verification_details["receipt_manipulation_analysis"] = image_analysis
    findings = payment_rules(provider=body.bank, reference=body.reference or ("QR data supplied" if body.qr_data else None), amount=amount,
        existing_duplicate=duplicate_ref, velocity=len(recent),
        failed_attempts=sum(t.verification_status in {
            "unverified", "not_verified", "unable_to_verify", "connection_error"
        } for t in recent))
    findings += receipt_rules(image_hash=image_hash, duplicate_hash=duplicate_hash,
        entered_amount=body.amount, actual_amount=amount,
        required_missing=(["provider"] if not body.bank else []) + (["transaction reference or QR data"] if not has_receipt_identifier else []) + (["valid transaction amount"] if amount <= 0 else []))
    qr_findings = qr_destination_rules(
        qr_data=body.qr_data,
        expected_destination=effective_expected_destination,
    )
    findings += qr_findings
    findings += recipient_findings
    verification_details["qr_destination_status"] = (
        "suspicious" if qr_findings
        else "verified" if body.qr_data and effective_expected_destination
        else "decoded" if body.qr_data
        else "not_applicable"
    )
    if merchant_profile:
        verification_details["merchant_profile"] = {
            "merchant_slug": merchant_profile.merchant_slug,
            "merchant_name": merchant_profile.merchant_name,
            "verified_destination": merchant_profile.verified_destination,
        }
    unified = assess_comprehensive(
        base_assessment=assessment,
        base_score=max(extra_points, assessment.score if not findings else 0),
        additional_findings=findings,
    )
    score, level, action = unified.score, unified.level, unified.action
    verification_details["triggered_rules"] = unified.triggered_rules
    verification_details["recommended_action"] = action
    if provider_history is None:
        legacy_status = "verified" if verified else "not_verified" if entered_amount_mismatch else "unable_to_verify"
        verification_details["verification_status"] = legacy_status
        provider_history = APIVerificationHistory(
            provider_id=None, provider_name=provider_display_name or "Unspecified provider",
            transaction_reference=tx_reference, status=legacy_status,
            bank_slug=body.bank, response_status=result.response_status,
            error_details=(reasons[0][:1000] if reasons and legacy_status != "verified" else None),
            user_id=user.id,
        )
    checked_at = datetime.now(timezone.utc)
    final_verification_status = str(
        verification_details.get("verification_status")
        or ("verified" if verified else "unable_to_verify")
    )
    original_score = score
    score, learned_score = _apply_feedback_learning(
        db,
        score=score,
        amount=amount,
        model_score=assessment.model_score,
        kind="receipt",
        verification_status=final_verification_status,
    )
    level, action = _risk_level_and_action(score, "receipt")
    verification_details["recommended_action"] = action
    if learned_score is not None:
        verification_details["feedback_learning"] = {
            "estimate": learned_score,
            "adjusted": score != original_score,
        }
        if score != original_score:
            reasons.append(
                f"Reviewed feedback adjusted the risk score from {original_score} to {score} "
                f"(feedback model estimate: {learned_score}/100)."
            )
    explicit_provider_status = verification_details.get("provider_status")
    returned_reference = verification_details.get("provider_reference")
    returned_amount = result.amount
    has_explicit_result = (
        explicit_provider_status is not None
        or result.response_status is not None
        or verified
    )
    evidence_score = None
    evidence_level = "unavailable"
    evidence_basis = "The provider did not return enough information to assess verification evidence."
    if verified:
        evidence_score = (
            95 if returned_reference is not None and returned_amount is not None
            else 80
        )
        evidence_level = "high" if evidence_score >= 90 else "moderate"
        evidence_basis = (
            "Provider confirmed the receipt and returned matching reference and amount."
            if evidence_score >= 90
            else "Provider explicitly confirmed the receipt; independent field matching was limited."
        )
    elif final_verification_status == "not_verified" and has_explicit_result:
        evidence_score = 80
        evidence_level = "moderate"
        evidence_basis = "Provider explicitly rejected or did not match the submitted receipt."
    verification_details["source"] = {
        "provider": (
            dynamic_provider.name if dynamic_provider
            else bank_config.bank_name if bank_config
            else provider_display_name
        ),
        "provider_type": (
            verification_details.get("provider_type")
            or ("provider_api" if dynamic_provider and not dynamic_provider.built_in else "third_party")
        ),
        "response_status": result.response_status,
    }
    verification_details["checked_at"] = checked_at.isoformat()
    verification_details["confidence"] = {
        "score": evidence_score,
        "level": evidence_level,
        "basis": evidence_basis,
        "is_probability": False,
    }
    if image_hash:
        verification_details["receipt_sha256"] = image_hash
    db.add(provider_history)
    standard_status = verification_details.get("verification_status")
    # Preserve the established transaction status contract for legacy Cheki callers;
    # registered connectors expose their richer normalized status directly.
    verification_status = (standard_status if dynamic_provider and not dynamic_provider.built_in and standard_status
                           else "verified" if verified else "unverified")
    item = Transaction(
        user_id=user.id, kind="receipt", provider=provider_display_name, reference=tx_reference,
        amount=amount, verification_status=verification_status,
        risk_score=score, model_score=assessment.model_score, risk_level=level, action=action,
        reasons=reasons + assessment.reasons + [f"{f.rule_id}: {f.explanation}" for f in findings], verification_details=verification_details,
        review_status="Open",
    )
    db.add(item)
    db.flush()
    if evidence_record is not None:
        _record_evidence_event(
            db,
            evidence_record,
            actor_id=user.id,
            action="attached_to_transaction",
            metadata={"transaction_id": item.id},
        )
    db.commit()
    db.refresh(item)
    return item


@app.post("/transactions/score", response_model=TransactionResponse, status_code=201)
def score_transfer(body: TransferSubmission, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    assessment = fraud_scorer.assess(
        amount=body.amount, hour=body.hour, account_age_days=body.account_age_days,
        transactions_24h=body.transactions_24h, new_recipient=body.new_recipient,
        sim_changed=body.sim_changed,
    )
    window_start = datetime.now(timezone.utc) - timedelta(hours=int(os.getenv("FRAUD_WINDOW_HOURS", "24")))
    recent = list(db.scalars(select(Transaction).where(
        Transaction.user_id == user.id, Transaction.kind.in_(["receipt", "transfer"]),
        Transaction.created_at >= window_start)))
    findings = payment_rules(provider="transfer", reference=None, amount=body.amount,
        existing_duplicate=False, velocity=len(recent),
        failed_attempts=sum(t.verification_status == "unverified" for t in recent))
    findings = [f for f in findings if f.rule_id != "R01"]
    unified = assess_comprehensive(
        base_assessment=assessment,
        additional_findings=findings,
    )
    score, level, action = unified.score, unified.level, unified.action
    severe_transfer = (
        body.new_recipient and body.sim_changed and body.amount >= 50_000
    )
    if severe_transfer:
        score = max(score, 85)
        level, action = "high", "hold"
    reasons = assessment.reasons + [
        f"{finding.rule_id}: {finding.explanation}" for finding in findings
    ]
    original_score = score
    score, learned_score = _apply_feedback_learning(
        db,
        score=score,
        amount=body.amount,
        model_score=assessment.model_score,
        kind="transfer",
        verification_status="not_applicable",
    )
    level, action = _risk_level_and_action(score, "transfer")
    if severe_transfer and score >= 60:
        action = "hold"
    if learned_score is not None and score != original_score:
        reasons.append(
            f"Reviewed feedback adjusted the risk score from {original_score} to {score} "
            f"(feedback model estimate: {learned_score}/100)."
        )
    item = Transaction(
        user_id=user.id, kind="transfer", provider=None, reference=None, amount=body.amount,
        verification_status="not_applicable", risk_score=score, model_score=assessment.model_score,
        risk_level=level, action=action, reasons=reasons,
        verification_details={
            "triggered_rules": [f.as_dict() for f in findings],
            "recommended_action": action,
            **(
                {"feedback_learning": {"estimate": learned_score, "adjusted": score != original_score}}
                if learned_score is not None
                else {}
            ),
        },
        review_status="Open",
    )
    db.add(item); db.commit(); db.refresh(item)
    return item


@app.post("/transactions/sms", response_model=TransactionResponse, status_code=201)
def analyze_submitted_sms(body: SmsSubmission, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    event_hash = hashlib.sha256(f"{body.sender or ''}\n{body.received_at.isoformat() if body.received_at else ''}\n{body.body}".encode()).hexdigest()
    previous = db.scalar(select(Transaction).where(Transaction.user_id == user.id, Transaction.kind == "sms", Transaction.reference == event_hash))
    if previous:
        return previous
    assessment = assess_comprehensive(message=body.body, sender=body.sender)
    score, level, action = assessment.score, assessment.level, assessment.action
    original_score = score
    score, learned_score = _apply_feedback_learning(
        db,
        score=score,
        amount=0,
        model_score=assessment.model_score,
        kind="sms",
        verification_status="not_applicable",
    )
    level, action = _risk_level_and_action(score, "sms")
    reasons = list(assessment.reasons)
    if learned_score is not None and score != original_score:
        reasons.append(
            f"Reviewed feedback adjusted the risk score from {original_score} to {score} "
            f"(feedback model estimate: {learned_score}/100)."
        )
    item = Transaction(user_id=user.id, kind="sms", provider=None, reference=event_hash,
        amount=0, verification_status="not_applicable", risk_score=score, model_score=assessment.model_score,
        risk_level=level, action=action, reasons=reasons,
        verification_details={"sender": body.sender, "triggered_rules": assessment.triggered_rules,
            "recommended_action": action,
            **(
                {"feedback_learning": {"estimate": learned_score, "adjusted": score != original_score}}
                if learned_score is not None
                else {}
            ),
            "received_at": body.received_at.isoformat() if body.received_at else None},
        review_status="Open")
    db.add(item); db.commit(); db.refresh(item)
    return item


@app.get("/admin/alerts", response_model=list[TransactionResponse])
def admin_alerts(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return list(db.scalars(
        select(Transaction).where(Transaction.risk_score > 0)
        .order_by(Transaction.created_at.desc()).limit(100)
    ))


@app.patch("/admin/alerts/{transaction_id}", response_model=TransactionResponse)
def admin_update_alert(transaction_id: int, body: ReviewUpdate, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    item = db.get(Transaction, transaction_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Alert not found.")
    item.review_status = body.status
    _audit(db, "alert.review_status_updated", actor=admin,
           resource_type="transaction", resource_id=item.id,
           metadata={"review_status": body.status})
    db.commit(); db.refresh(item)
    return item


@app.post(
    "/transactions/{transaction_id}/escalations",
    response_model=IncidentEscalationResponse,
    status_code=201,
)
def create_incident_escalation(
    transaction_id: int,
    body: IncidentEscalationCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    transaction = db.get(Transaction, transaction_id)
    if transaction is None or transaction.user_id != user.id:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    if transaction.risk_score < 60 and transaction.verification_status not in {
        "unverified", "not_verified", "unable_to_verify", "connection_error", "pending"
    }:
        raise HTTPException(
            status_code=422,
            detail="Only high-risk or unresolved transactions can be escalated.",
        )
    existing = db.scalar(
        select(IncidentEscalation).where(
            IncidentEscalation.transaction_id == transaction.id,
            IncidentEscalation.reporter_id == user.id,
            IncidentEscalation.status.in_(("open", "assigned", "investigating")),
        )
    )
    if existing is not None:
        return existing
    item = IncidentEscalation(
        transaction_id=transaction.id,
        reporter_id=user.id,
        team=body.team,
        reason=body.reason,
        priority="critical" if transaction.risk_score >= 80 else "high",
        status="open",
    )
    db.add(item)
    db.flush()
    _audit(
        db,
        "incident.escalated",
        actor=user,
        resource_type="transaction",
        resource_id=transaction.id,
        metadata={"escalation_id": item.id, "team": item.team, "priority": item.priority},
    )
    db.commit()
    db.refresh(item)
    return item


@app.get(
    "/transactions/escalations",
    response_model=list[IncidentEscalationResponse],
)
def list_my_incident_escalations(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return list(db.scalars(
        select(IncidentEscalation)
        .where(IncidentEscalation.reporter_id == user.id)
        .order_by(IncidentEscalation.created_at.desc())
        .limit(100)
    ))


@app.get(
    "/admin/escalations",
    response_model=list[IncidentEscalationResponse],
)
def admin_list_incident_escalations(
    status_filter: str | None = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = select(IncidentEscalation)
    if status_filter:
        if status_filter not in {"open", "assigned", "investigating", "resolved", "rejected"}:
            raise HTTPException(status_code=422, detail="Invalid escalation status.")
        query = query.where(IncidentEscalation.status == status_filter)
    return list(db.scalars(
        query.order_by(IncidentEscalation.created_at.desc()).limit(200)
    ))


@app.patch(
    "/admin/escalations/{escalation_id}",
    response_model=IncidentEscalationResponse,
)
def admin_update_incident_escalation(
    escalation_id: int,
    body: IncidentEscalationUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    item = db.get(IncidentEscalation, escalation_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Escalation not found.")
    if "assigned_admin_id" in body.model_fields_set:
        if body.assigned_admin_id is not None:
            assigned_admin = db.get(User, body.assigned_admin_id)
            if assigned_admin is None or assigned_admin.role != "admin":
                raise HTTPException(status_code=422, detail="Assigned user must be an administrator.")
        item.assigned_admin_id = body.assigned_admin_id
    elif body.status == "assigned" and item.assigned_admin_id is None:
        item.assigned_admin_id = admin.id
    item.status = body.status
    if "admin_note" in body.model_fields_set:
        item.admin_note = body.admin_note
    _audit(
        db,
        "incident.escalation_updated",
        actor=admin,
        resource_type="incident_escalation",
        resource_id=item.id,
        metadata={"status": item.status, "assigned_admin_id": item.assigned_admin_id},
    )
    db.commit()
    db.refresh(item)
    return item


@app.post(
    "/transactions/{transaction_id}/feedback",
    response_model=TransactionFeedbackResponse,
    status_code=201,
)
def submit_transaction_feedback(
    transaction_id: int,
    body: TransactionFeedbackCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    transaction = db.get(Transaction, transaction_id)
    if transaction is None or transaction.user_id != user.id:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    feedback = db.scalar(
        select(TransactionFeedback).where(
            TransactionFeedback.transaction_id == transaction.id,
            TransactionFeedback.user_id == user.id,
        )
    )
    if feedback is not None:
        training_sample = db.scalar(
            select(FraudFeedbackTrainingSample).where(
                FraudFeedbackTrainingSample.feedback_id == feedback.id
            )
        )
        if training_sample is not None:
            db.delete(training_sample)
    if feedback is None:
        feedback = TransactionFeedback(
            transaction_id=transaction.id,
            user_id=user.id,
            feedback_type=body.feedback_type,
            comment=body.comment,
        )
        db.add(feedback)
    else:
        feedback.feedback_type = body.feedback_type
        feedback.comment = body.comment
        feedback.status = "pending"
        feedback.reviewed_by = None
        feedback.review_note = None
    db.flush()
    _audit(
        db,
        "transaction.feedback_submitted",
        actor=user,
        resource_type="transaction",
        resource_id=transaction.id,
        metadata={"feedback_id": feedback.id, "feedback_type": feedback.feedback_type},
    )
    db.commit()
    db.refresh(feedback)
    return feedback


@app.get(
    "/transactions/feedback",
    response_model=list[TransactionFeedbackResponse],
)
def list_my_transaction_feedback(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return list(db.scalars(
        select(TransactionFeedback)
        .where(TransactionFeedback.user_id == user.id)
        .order_by(TransactionFeedback.created_at.desc())
        .limit(100)
    ))


@app.get(
    "/admin/transaction-feedback",
    response_model=list[TransactionFeedbackResponse],
)
def admin_list_transaction_feedback(
    status_filter: str | None = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = select(TransactionFeedback)
    if status_filter:
        if status_filter not in {"pending", "accepted", "rejected", "needs_info"}:
            raise HTTPException(status_code=422, detail="Invalid feedback review status.")
        query = query.where(TransactionFeedback.status == status_filter)
    return list(db.scalars(
        query.order_by(TransactionFeedback.created_at.desc()).limit(500)
    ))


@app.patch(
    "/admin/transaction-feedback/{feedback_id}",
    response_model=TransactionFeedbackResponse,
)
def admin_review_transaction_feedback(
    feedback_id: int,
    body: TransactionFeedbackReview,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    feedback = db.get(TransactionFeedback, feedback_id)
    if feedback is None:
        raise HTTPException(status_code=404, detail="Transaction feedback not found.")
    feedback.status = body.status
    feedback.reviewed_by = admin.id
    feedback.review_note = body.review_note
    training_sample = db.scalar(
        select(FraudFeedbackTrainingSample).where(
            FraudFeedbackTrainingSample.feedback_id == feedback.id
        )
    )
    privacy_settings = db.get(UserPrivacySettings, feedback.user_id)
    learning_consent = bool(
        privacy_settings and privacy_settings.fraud_model_training_consent
    )
    if body.status == "accepted" and learning_consent:
        transaction = db.get(Transaction, feedback.transaction_id)
        if transaction is None:
            raise HTTPException(status_code=404, detail="Feedback transaction not found.")
        label = (
            0
            if feedback.feedback_type == "false_positive"
            else 1
            if feedback.feedback_type == "missed_fraud"
            else int(transaction.risk_score >= 50)
        )
        feature_values = feedback_features(
            amount=float(transaction.amount),
            risk_score=transaction.risk_score,
            model_score=transaction.model_score,
            kind=transaction.kind,
            verification_status=transaction.verification_status,
        )
        if training_sample is None:
            training_sample = FraudFeedbackTrainingSample(
                feedback_id=feedback.id,
                transaction_id=transaction.id,
                features=feature_values,
                label=label,
                reviewed_by=admin.id,
            )
            db.add(training_sample)
        else:
            training_sample.transaction_id = transaction.id
            training_sample.features = feature_values
            training_sample.label = label
            training_sample.reviewed_by = admin.id
    elif training_sample is not None:
        db.delete(training_sample)
    _audit(
        db,
        "transaction.feedback_reviewed",
        actor=admin,
        resource_type="transaction_feedback",
        resource_id=feedback.id,
        metadata={
            "status": feedback.status,
            "used_for_learning": body.status == "accepted" and learning_consent,
        },
    )
    db.commit()
    db.refresh(feedback)
    return feedback


@app.get("/transactions", response_model=list[TransactionResponse])
def transaction_history(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return list(db.scalars(select(Transaction).where(Transaction.user_id == user.id).order_by(Transaction.created_at.desc()).limit(50)))


@app.get("/notifications", response_model=list[UserNotificationResponse])
def list_user_notifications(
    unread_only: bool = Query(default=False),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = select(UserNotification).where(UserNotification.user_id == user.id)
    if unread_only:
        query = query.where(UserNotification.read_at.is_(None))
    return list(
        db.scalars(
            query.order_by(UserNotification.created_at.desc()).limit(100)
        )
    )


@app.patch(
    "/notifications/{notification_id}/read",
    response_model=UserNotificationResponse,
)
def mark_notification_read(
    notification_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    notification = db.get(UserNotification, notification_id)
    if notification is None or notification.user_id != user.id:
        raise HTTPException(status_code=404, detail="Notification not found.")
    if notification.read_at is None:
        notification.read_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(notification)
    return notification


@app.get("/privacy/settings", response_model=UserPrivacySettingsResponse)
def get_privacy_settings(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    settings_record = db.get(UserPrivacySettings, user.id)
    if settings_record is None:
        return UserPrivacySettingsResponse(
            fraud_model_training_consent=False,
            updated_at=None,
        )
    return settings_record


@app.put("/privacy/settings", response_model=UserPrivacySettingsResponse)
def update_privacy_settings(
    body: UserPrivacySettingsUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    settings_record = db.get(UserPrivacySettings, user.id)
    if settings_record is None:
        settings_record = UserPrivacySettings(
            user_id=user.id,
            fraud_model_training_consent=body.fraud_model_training_consent,
        )
        db.add(settings_record)
    else:
        settings_record.fraud_model_training_consent = (
            body.fraud_model_training_consent
        )
    if not body.fraud_model_training_consent:
        feedback_ids = select(TransactionFeedback.id).where(
            TransactionFeedback.user_id == user.id
        )
        db.execute(
            delete(FraudFeedbackTrainingSample).where(
                FraudFeedbackTrainingSample.feedback_id.in_(feedback_ids)
            )
        )
    _audit(
        db,
        "privacy.settings_updated",
        actor=user,
        resource_type="user_privacy_settings",
        resource_id=user.id,
        metadata={
            "fraud_model_training_consent": body.fraud_model_training_consent
        },
    )
    db.commit()
    db.refresh(settings_record)
    return settings_record


@app.get("/privacy/data-export")
def export_personal_data(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    transactions = list(
        db.scalars(
            select(Transaction)
            .where(Transaction.user_id == user.id)
            .order_by(Transaction.created_at.desc())
        )
    )
    reports = list(
        db.scalars(
            select(CommunityReport)
            .where(CommunityReport.user_id == user.id)
            .order_by(CommunityReport.created_at.desc())
        )
    )
    feedback = list(
        db.scalars(
            select(TransactionFeedback)
            .where(TransactionFeedback.user_id == user.id)
            .order_by(TransactionFeedback.created_at.desc())
        )
    )
    escalations = list(
        db.scalars(
            select(IncidentEscalation)
            .where(IncidentEscalation.reporter_id == user.id)
            .order_by(IncidentEscalation.created_at.desc())
        )
    )
    evidence = list(
        db.scalars(
            select(EvidenceRecord)
            .where(EvidenceRecord.user_id == user.id)
            .order_by(EvidenceRecord.created_at.desc())
        )
    )
    sessions = list(
        db.scalars(
            select(UserSession)
            .where(UserSession.user_id == user.id)
            .order_by(UserSession.created_at.desc())
        )
    )
    notifications = list(
        db.scalars(
            select(UserNotification)
            .where(UserNotification.user_id == user.id)
            .order_by(UserNotification.created_at.desc())
        )
    )
    verification_history = list(
        db.scalars(
            select(APIVerificationHistory)
            .where(APIVerificationHistory.user_id == user.id)
            .order_by(APIVerificationHistory.requested_at.desc())
        )
    )
    data_requests = list(
        db.scalars(
            select(UserDataRequest)
            .where(UserDataRequest.user_id == user.id)
            .order_by(UserDataRequest.created_at.desc())
        )
    )
    expected_payments = list(
        db.scalars(
            select(ExpectedPayment)
            .where(ExpectedPayment.user_id == user.id)
            .order_by(ExpectedPayment.created_at.desc())
        )
    )
    privacy_settings = db.get(UserPrivacySettings, user.id)
    _audit(
        db,
        "privacy.data_exported",
        actor=user,
        resource_type="user",
        resource_id=user.id,
    )
    db.commit()
    return jsonable_encoder(
        {
            "exported_at": datetime.now(timezone.utc),
            "account": {
                "id": user.id,
                "email": user.email,
                "role": user.role,
                "created_at": user.created_at,
            },
            "privacy_settings": (
                UserPrivacySettingsResponse.model_validate(
                    privacy_settings
                ).model_dump(mode="json")
                if privacy_settings
                else {"fraud_model_training_consent": False, "updated_at": None}
            ),
            "transactions": [
                TransactionResponse.model_validate(item).model_dump(mode="json")
                for item in transactions
            ],
            "community_reports": [
                CommunityReportResponse.model_validate(item).model_dump(mode="json")
                for item in reports
            ],
            "feedback": [
                TransactionFeedbackResponse.model_validate(item).model_dump(
                    mode="json"
                )
                for item in feedback
            ],
            "escalations": [
                IncidentEscalationResponse.model_validate(item).model_dump(
                    mode="json"
                )
                for item in escalations
            ],
            "evidence": [
                {
                    "filename": item.filename,
                    "content_type": item.content_type,
                    "sha256": item.sha256,
                    "size_bytes": item.size_bytes,
                    "created_at": item.created_at,
                }
                for item in evidence
            ],
            "sessions": [
                UserSessionResponse.model_validate(item).model_dump(mode="json")
                for item in sessions
            ],
            "notifications": [
                UserNotificationResponse.model_validate(item).model_dump(
                    mode="json"
                )
                for item in notifications
            ],
            "provider_verification_history": [
                ProviderVerificationHistoryResponse.model_validate(item).model_dump(
                    mode="json"
                )
                for item in verification_history
            ],
            "expected_payments": [
                {
                    "id": item.id,
                    "provider": item.provider,
                    "expected_amount": item.expected_amount,
                    "reference": item.reference,
                    "description": item.description,
                    "created_at": item.created_at,
                }
                for item in expected_payments
            ],
            "data_requests": [
                UserDataRequestResponse.model_validate(item).model_dump(
                    mode="json"
                )
                for item in data_requests
            ],
        }
    )


@app.post(
    "/privacy/deletion-requests",
    response_model=UserDataRequestResponse,
    status_code=201,
)
def create_account_deletion_request(
    body: UserDataDeletionRequestCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if user.role == "admin":
        raise HTTPException(
            status_code=403,
            detail="Administrator accounts cannot request self-service deletion.",
        )
    existing = db.scalar(
        select(UserDataRequest).where(
            UserDataRequest.user_id == user.id,
            UserDataRequest.request_type == "account_deletion",
            UserDataRequest.status.in_(("pending", "in_review")),
        )
    )
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail="An account deletion request is already being reviewed.",
        )
    request_item = UserDataRequest(
        user_id=user.id,
        requested_by_email=user.email,
        request_type="account_deletion",
        status="pending",
        reason=body.reason,
    )
    db.add(request_item)
    db.flush()
    _audit(
        db,
        "privacy.deletion_requested",
        actor=user,
        resource_type="user_data_request",
        resource_id=request_item.id,
    )
    db.commit()
    db.refresh(request_item)
    return request_item


@app.get("/privacy/data-requests", response_model=list[UserDataRequestResponse])
def list_my_data_requests(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return list(
        db.scalars(
            select(UserDataRequest)
            .where(UserDataRequest.user_id == user.id)
            .order_by(UserDataRequest.created_at.desc())
            .limit(50)
        )
    )


@app.delete("/privacy/data-requests/{request_id}", status_code=204)
def cancel_data_request(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    request_item = db.get(UserDataRequest, request_id)
    if (
        request_item is None
        or request_item.user_id != user.id
        or request_item.status != "pending"
    ):
        raise HTTPException(status_code=404, detail="Pending data request not found.")
    request_item.status = "cancelled"
    _audit(
        db,
        "privacy.deletion_request_cancelled",
        actor=user,
        resource_type="user_data_request",
        resource_id=request_item.id,
    )
    db.commit()
    return None


@app.get(
    "/admin/privacy/data-requests",
    response_model=list[UserDataRequestResponse],
)
def admin_list_data_requests(
    status_filter: str | None = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    query = select(UserDataRequest)
    if status_filter:
        if status_filter not in {
            "pending",
            "in_review",
            "cancelled",
            "completed",
            "rejected",
        }:
            raise HTTPException(status_code=422, detail="Invalid data request status.")
        query = query.where(UserDataRequest.status == status_filter)
    return list(
        db.scalars(
            query.order_by(UserDataRequest.created_at.desc()).limit(500)
        )
    )


def _delete_user_personal_data(
    db: Session,
    user: User,
    request_item: UserDataRequest,
    admin: User,
) -> None:
    evidence = list(
        db.scalars(select(EvidenceRecord).where(EvidenceRecord.user_id == user.id))
    )
    for record in evidence:
        filename = record.filename
        if os.path.basename(filename) != filename:
            raise HTTPException(
                status_code=500,
                detail="Stored evidence path is invalid; deletion was stopped.",
            )
        path = os.path.join(EVIDENCE_UPLOAD_DIR, filename)
        if os.path.isfile(path):
            try:
                os.remove(path)
            except OSError as exc:
                raise HTTPException(
                    status_code=503,
                    detail="Evidence could not be securely removed; retry the deletion.",
                ) from exc

    evidence_ids = [record.id for record in evidence]
    if evidence_ids:
        db.execute(
            delete(EvidenceCustodyEvent).where(
                EvidenceCustodyEvent.evidence_id.in_(evidence_ids)
            )
        )
        db.execute(
            delete(EvidenceRecord).where(EvidenceRecord.user_id == user.id)
        )

    feedback_ids = select(TransactionFeedback.id).where(
        TransactionFeedback.user_id == user.id
    )
    db.execute(
        delete(FraudFeedbackTrainingSample).where(
            FraudFeedbackTrainingSample.feedback_id.in_(feedback_ids)
        )
    )
    report_ids = select(CommunityReport.id).where(
        CommunityReport.user_id == user.id
    )
    db.execute(
        delete(FraudIntelligenceIndicator).where(
            FraudIntelligenceIndicator.source_report_id.in_(report_ids)
        )
    )
    db.execute(delete(PasswordResetToken).where(PasswordResetToken.user_id == user.id))
    db.execute(delete(UserSession).where(UserSession.user_id == user.id))
    db.execute(
        delete(APIVerificationHistory).where(APIVerificationHistory.user_id == user.id)
    )
    db.execute(delete(ExpectedPayment).where(ExpectedPayment.user_id == user.id))
    db.execute(delete(UserNotification).where(UserNotification.user_id == user.id))
    db.execute(
        delete(IncidentEscalation).where(IncidentEscalation.reporter_id == user.id)
    )
    db.execute(
        delete(TransactionFeedback).where(TransactionFeedback.user_id == user.id)
    )
    db.execute(delete(CommunityReport).where(CommunityReport.user_id == user.id))
    db.execute(delete(Transaction).where(Transaction.user_id == user.id))
    db.execute(delete(UserPrivacySettings).where(UserPrivacySettings.user_id == user.id))
    db.execute(
        update(SecurityAuditLog)
        .where(SecurityAuditLog.actor_id == user.id)
        .values(
            actor_id=None,
            actor_email=None,
            resource_id=None,
            ip_address=None,
            user_agent=None,
            metadata_json=None,
        )
    )
    db.execute(
        update(UserDataRequest)
        .where(UserDataRequest.user_id == user.id)
        .values(user_id=None, requested_by_email=None, reason=None)
    )
    request_item.status = "completed"
    request_item.user_id = None
    request_item.requested_by_email = None
    request_item.reason = None
    request_item.reviewed_by = admin.id
    db.delete(user)
    _audit(
        db,
        "privacy.deletion_completed",
        actor=admin,
        resource_type="user_data_request",
        resource_id=request_item.id,
    )
    db.commit()


@app.patch(
    "/admin/privacy/data-requests/{request_id}",
    response_model=UserDataRequestResponse,
)
def admin_update_data_request(
    request_id: int,
    body: AdminUserDataRequestUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    request_item = db.get(UserDataRequest, request_id)
    if request_item is None:
        raise HTTPException(status_code=404, detail="Data request not found.")
    if request_item.status not in {"pending", "in_review"}:
        raise HTTPException(status_code=409, detail="Data request is already closed.")
    request_item.review_note = body.review_note
    request_item.reviewed_by = admin.id
    if body.status == "completed":
        user = db.get(User, request_item.user_id) if request_item.user_id else None
        if user is None:
            raise HTTPException(status_code=404, detail="Requesting user not found.")
        if user.role == "admin":
            raise HTTPException(
                status_code=409,
                detail="Administrator accounts cannot be deleted by this workflow.",
            )
        _delete_user_personal_data(db, user, request_item, admin)
        db.refresh(request_item)
        return request_item
    request_item.status = body.status
    _audit(
        db,
        "privacy.deletion_request_reviewed",
        actor=admin,
        resource_type="user_data_request",
        resource_id=request_item.id,
        metadata={"status": request_item.status},
    )
    db.commit()
    db.refresh(request_item)
    return request_item


def _fraud_model_window_metrics(
    db: Session,
    *,
    start: datetime,
    end: datetime,
) -> FraudModelWindowMetrics:
    count, mean_model, mean_risk, high_risk_count = db.execute(
        select(
            func.count(Transaction.id),
            func.avg(Transaction.model_score),
            func.avg(Transaction.risk_score),
            func.sum(case((Transaction.risk_score >= 50, 1), else_=0)),
        ).where(
            Transaction.kind.in_(("receipt", "transfer")),
            Transaction.created_at >= start,
            Transaction.created_at < end,
        )
    ).one()
    count_value = int(count or 0)
    high_count = int(high_risk_count or 0)
    return FraudModelWindowMetrics(
        sample_count=count_value,
        mean_model_score=float(mean_model) if mean_model is not None else None,
        mean_risk_score=float(mean_risk) if mean_risk is not None else None,
        high_risk_count=high_count,
        high_risk_rate=high_count / count_value if count_value else None,
    )


def _fraud_model_reviewed_performance(
    db: Session,
    *,
    start: datetime,
    end: datetime,
) -> FraudModelReviewedPerformance:
    rows = db.execute(
        select(Transaction.risk_score, Transaction.review_status).where(
            Transaction.kind.in_(("receipt", "transfer")),
            Transaction.created_at >= start,
            Transaction.created_at < end,
            Transaction.review_status.in_(("Confirmed Fraud", "False Positive")),
        )
    ).all()
    true_positives = false_positives = true_negatives = false_negatives = 0
    for score, review_status in rows:
        predicted_fraud = score >= 50
        confirmed_fraud = review_status == "Confirmed Fraud"
        if predicted_fraud and confirmed_fraud:
            true_positives += 1
        elif predicted_fraud:
            false_positives += 1
        elif confirmed_fraud:
            false_negatives += 1
        else:
            true_negatives += 1

    sample_count = len(rows)
    if not sample_count:
        return FraudModelReviewedPerformance(
            sample_count=0,
            accuracy=None,
            precision=None,
            recall=None,
            f1_score=None,
            true_positives=0,
            false_positives=0,
            true_negatives=0,
            false_negatives=0,
        )
    precision = (
        true_positives / (true_positives + false_positives)
        if true_positives + false_positives
        else None
    )
    recall = (
        true_positives / (true_positives + false_negatives)
        if true_positives + false_negatives
        else None
    )
    f1_score = None
    if precision is not None and recall is not None:
        f1_score = (
            2 * precision * recall / (precision + recall)
            if precision + recall
            else 0.0
        )
    return FraudModelReviewedPerformance(
        sample_count=sample_count,
        accuracy=(true_positives + true_negatives) / sample_count,
        precision=precision,
        recall=recall,
        f1_score=f1_score,
        true_positives=true_positives,
        false_positives=false_positives,
        true_negatives=true_negatives,
        false_negatives=false_negatives,
    )


@app.get(
    "/admin/fraud-model/monitoring",
    response_model=FraudModelMonitoringResponse,
)
def admin_fraud_model_monitoring(
    window_days: int = Query(default=7, ge=1, le=90),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> FraudModelMonitoringResponse:
    now = datetime.now(timezone.utc)
    current_start = now - timedelta(days=window_days)
    previous_start = now - timedelta(days=window_days * 2)
    current = _fraud_model_window_metrics(
        db, start=current_start, end=now
    )
    previous = _fraud_model_window_metrics(
        db, start=previous_start, end=current_start
    )
    reviewed = _fraud_model_reviewed_performance(
        db, start=current_start, end=now
    )
    prediction_drift_evaluated = (
        current.sample_count >= 20 and previous.sample_count >= 20
    )
    mean_change = (
        current.mean_model_score - previous.mean_model_score
        if current.mean_model_score is not None
        and previous.mean_model_score is not None
        else None
    )
    rate_change = (
        current.high_risk_rate - previous.high_risk_rate
        if current.high_risk_rate is not None
        and previous.high_risk_rate is not None
        else None
    )
    drift_detected = (
        abs(mean_change) >= 15 or abs(rate_change) >= 0.2
        if prediction_drift_evaluated
        and mean_change is not None
        and rate_change is not None
        else None
    )
    performance_evaluated = reviewed.sample_count >= 20
    performance_degradation = (
        reviewed.accuracy is not None and reviewed.accuracy < 0.7
        if performance_evaluated
        else None
    )
    _audit(
        db,
        "fraud_model.monitoring_viewed",
        actor=admin,
        resource_type="fraud_model",
        metadata={
            "window_days": window_days,
            "current_samples": current.sample_count,
            "reviewed_samples": reviewed.sample_count,
        },
    )
    db.commit()
    return FraudModelMonitoringResponse(
        generated_at=now,
        window_days=window_days,
        current=current,
        previous=previous,
        mean_model_score_change=mean_change,
        high_risk_rate_change=rate_change,
        prediction_drift_evaluated=prediction_drift_evaluated,
        prediction_drift_detected=drift_detected,
        reviewed_performance=reviewed,
        performance_alert_evaluated=performance_evaluated,
        possible_performance_degradation=performance_degradation,
    )


@app.get(
    "/admin/fraud-model/evaluation",
    response_model=FraudModelEvaluationResponse,
)
def admin_fraud_model_evaluation(
    window_days: int = Query(default=365, ge=1, le=3650),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> FraudModelEvaluationResponse:
    now = datetime.now(timezone.utc)
    performance = _fraud_model_reviewed_performance(
        db,
        start=now - timedelta(days=window_days),
        end=now,
    )
    evaluation_status = (
        "preliminary" if performance.sample_count >= 20 else "insufficient_data"
    )
    _audit(
        db,
        "fraud_model.evaluation_viewed",
        actor=admin,
        resource_type="fraud_model",
        metadata={
            "window_days": window_days,
            "reviewed_samples": performance.sample_count,
            "evaluation_status": evaluation_status,
        },
    )
    db.commit()
    return FraudModelEvaluationResponse(
        generated_at=now,
        window_days=window_days,
        evaluation_status=evaluation_status,
        prediction_threshold=50,
        data_source="admin_reviewed_transaction_outcomes",
        independent_test_set=False,
        performance=performance,
        limitations=[
            "This is not an independent holdout test set.",
            "Admin-reviewed cases may be affected by which transactions were selected for review.",
            "A preliminary evaluation requires at least 20 reviewed labels.",
        ],
    )


@app.get(
    "/admin/data-retention",
    response_model=DataRetentionPolicyResponse,
)
def admin_data_retention_policy(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> DataRetentionPolicyResponse:
    _audit(
        db,
        "data_retention.policy_viewed",
        actor=admin,
        resource_type="data_retention_policy",
    )
    db.commit()
    return DataRetentionPolicyResponse(
        evidence_retention_days=DATA_RETENTION_POLICY_DAYS["evidence"],
        transaction_retention_days=DATA_RETENTION_POLICY_DAYS["transactions"],
        security_audit_retention_days=DATA_RETENTION_POLICY_DAYS[
            "security_audit_logs"
        ],
        cleanup_interval_hours=DATA_RETENTION_INTERVAL_SECONDS // 3600,
    )
