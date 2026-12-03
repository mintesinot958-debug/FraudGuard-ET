import hashlib
import hmac
import logging
import os
import secrets
import smtplib
import shutil
import re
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
    Query,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel

from .cheki import ChekiError, ChekiResult, get_banks, get_health, verify_with_cheki
from .config import settings
from .database import Base, SessionLocal, engine, get_db
from .fraud import RiskAssessment, fraud_scorer
from .rule_engine import classify as classify_rules, payment_rules, receipt_rules, sms_rules
from .provider_connector import (
    encrypt_secret,
    test_connection as test_provider_connection,
    validate_provider_urls,
    verify_transaction as verify_provider_transaction,
)
from .models import (
    CommunityReport,
    ExpectedPayment,
    Transaction,
    User,
    EducationContent,
    PasswordResetToken,
    APIProvider,
    BankProviderConfig,
    BankProviderConfigurationHistory,
    ProviderCredential,
    APIVerificationHistory,
    BankBrand,
)
from .schemas import (
    AuthResponse,
    CommunityReportResponse,
    CommunityReportStatusUpdate,
    CommunityReportSubmission,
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

app = FastAPI(title="FraudGuard ET AI API", version="1.0.0")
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

@app.get("/cheki/banks")
def cheki_banks() -> dict[str, Any]:
    try:
        return get_banks()
    except ChekiError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

@app.post("/auth/register", response_model=AuthResponse, status_code=201)
def register(body: Credentials, db: Session = Depends(get_db)) -> AuthResponse:
    email = str(body.email).lower()
    user = User(email=email, password_hash=hash_password(body.password), role="admin" if email in settings.admin_emails else "user")
    db.add(user)
    try: db.commit()
    except Exception: db.rollback(); raise HTTPException(status_code=409, detail="Email taken.")
    db.refresh(user)
    return AuthResponse(access_token=create_access_token(user), user=UserResponse.model_validate(user))

@app.post("/auth/login", response_model=AuthResponse)
def login(body: Credentials, db: Session = Depends(get_db)) -> AuthResponse:
    user = db.scalar(select(User).where(User.email == str(body.email).lower()))
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid credentials.")
    return AuthResponse(access_token=create_access_token(user), user=UserResponse.model_validate(user))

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
    _: User = Depends(require_admin),
):
    report = db.get(CommunityReport, report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Community report not found.")
    report.status = body.status
    db.commit()
    db.refresh(report)
    return report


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
    }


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
    _: User = Depends(get_current_user),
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

    filename = f"{uuid.uuid4().hex}{extensions[detected_type]}"
    with open(os.path.join(EVIDENCE_UPLOAD_DIR, filename), "wb") as target:
        target.write(evidence_bytes)
    return {"evidence_url": f"/uploads/evidence/{filename}"}


@app.post("/transactions/verify", response_model=TransactionResponse, status_code=201)
def verify_receipt(body: ReceiptSubmission, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if body.evidence_url and not body.evidence_url.startswith("/uploads/evidence/"):
        raise HTTPException(status_code=400, detail="Invalid evidence URL.")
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
                connector_result = verify_provider_transaction(
                    dynamic_provider, dynamic_provider.credential, reference=body.reference,
                    amount=body.amount, account_number=body.account_number,
                    phone_number=body.phone_number, qr_data=body.qr_data,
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
    if body.amount is not None and result.amount is not None and abs(body.amount - result.amount) > 0.01:
        verified = False
        entered_amount_mismatch = True
        extra_points = 80
        reasons.append(
            f"Amount mismatch: you entered ETB {body.amount:,.2f} but the bank record shows ETB {result.amount:,.2f}."
        )
    elif not verified:
        extra_points = 35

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
    if body.evidence_url:
        path = os.path.join(EVIDENCE_UPLOAD_DIR, os.path.basename(body.evidence_url))
        if os.path.isfile(path):
            with open(path, "rb") as image_file:
                image_hash = hashlib.sha256(image_file.read()).hexdigest()
    duplicate_hash = bool(image_hash and any((t.verification_details or {}).get("receipt_sha256") == image_hash for t in history))
    findings = payment_rules(provider=body.bank, reference=body.reference or ("QR data supplied" if body.qr_data else None), amount=amount,
        existing_duplicate=duplicate_ref, velocity=len(recent),
        failed_attempts=sum(t.verification_status in {
            "unverified", "not_verified", "unable_to_verify", "connection_error"
        } for t in recent))
    findings += receipt_rules(image_hash=image_hash, duplicate_hash=duplicate_hash,
        entered_amount=body.amount, actual_amount=amount,
        required_missing=(["provider"] if not body.bank else []) + (["transaction reference or QR data"] if not has_receipt_identifier else []) + (["valid transaction amount"] if amount <= 0 else []))
    score, level, action = classify_rules(findings, max(extra_points, assessment.score if not findings else 0))
    verification_details["triggered_rules"] = [f.as_dict() for f in findings]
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
    db.add(item); db.commit(); db.refresh(item)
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
    score, level, action = classify_rules(findings, assessment.score)
    if body.new_recipient and body.sim_changed and body.amount >= 50_000:
        score = max(score, 85)
        level, action = "high", "hold"
    item = Transaction(
        user_id=user.id, kind="transfer", provider=None, reference=None, amount=body.amount,
        verification_status="not_applicable", risk_score=score, model_score=assessment.model_score,
        risk_level=level, action=action, reasons=assessment.reasons + [f"{f.rule_id}: {f.explanation}" for f in findings],
        verification_details={"triggered_rules": [f.as_dict() for f in findings], "recommended_action": action},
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
    findings = sms_rules(text=body.body, sender=body.sender)
    score, level, action = classify_rules(findings)
    item = Transaction(user_id=user.id, kind="sms", provider=None, reference=event_hash,
        amount=0, verification_status="not_applicable", risk_score=score, model_score=0,
        risk_level=level, action=action, reasons=[f"{f.rule_id}: {f.explanation}" for f in findings],
        verification_details={"sender": body.sender, "triggered_rules": [f.as_dict() for f in findings],
            "recommended_action": action, "received_at": body.received_at.isoformat() if body.received_at else None},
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
def admin_update_alert(transaction_id: int, body: ReviewUpdate, db: Session = Depends(get_db), _: User = Depends(require_admin)):
    item = db.get(Transaction, transaction_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Alert not found.")
    item.review_status = body.status
    db.commit(); db.refresh(item)
    return item


@app.get("/transactions", response_model=list[TransactionResponse])
def transaction_history(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return list(db.scalars(select(Transaction).where(Transaction.user_id == user.id).order_by(Transaction.created_at.desc()).limit(50)))
