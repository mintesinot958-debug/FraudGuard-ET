from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Integer, JSON, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    role: Mapped[str] = mapped_column(String(20), default="user")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    transactions: Mapped[list["Transaction"]] = relationship(back_populates="user")


class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    provider: Mapped[str | None] = mapped_column(String(40), nullable=True)
    reference: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    amount: Mapped[float] = mapped_column(Numeric(14, 2))
    verification_status: Mapped[str] = mapped_column(String(20), default="not_applicable")
    risk_score: Mapped[int] = mapped_column(Integer)
    model_score: Mapped[int] = mapped_column(Integer)
    risk_level: Mapped[str] = mapped_column(String(12))
    action: Mapped[str] = mapped_column(String(20))
    reasons: Mapped[list[str]] = mapped_column(JSON)
    verification_details: Mapped[dict[str, object] | None] = mapped_column(
        JSON, nullable=True
    )
    review_status: Mapped[str] = mapped_column(String(24), default="Open", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    user: Mapped[User] = relationship(back_populates="transactions")


class EducationContent(Base):
    __tablename__ = "education_content"

    id: Mapped[int] = mapped_column(primary_key=True)
    post_type: Mapped[str] = mapped_column(
        String(20), default="video", server_default="video"
    )
    title: Mapped[str] = mapped_column(String(200))
    video_url: Mapped[str] = mapped_column(String(500))
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    description: Mapped[str] = mapped_column(String(1000))
    ai_summary: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    category: Mapped[str] = mapped_column(String(50), default="general")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class CommunityReport(Base):
    __tablename__ = "community_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    category: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(1500))
    indicator: Mapped[str | None] = mapped_column(String(200), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, index=True
    )


class ExpectedPayment(Base):
    __tablename__ = "expected_payments"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    provider: Mapped[str] = mapped_column(String(40))
    expected_amount: Mapped[float] = mapped_column(Numeric(14, 2))
    reference: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    description: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, index=True
    )


class APIProvider(Base):
    __tablename__ = "api_providers"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(60), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(100))
    provider_type: Mapped[str] = mapped_column(String(30))
    base_url: Mapped[str] = mapped_column(String(500))
    verification_endpoint: Mapped[str] = mapped_column(String(300))
    token_endpoint: Mapped[str | None] = mapped_column(String(500), nullable=True)
    auth_type: Mapped[str] = mapped_column(String(20), default="none")
    api_key_header: Mapped[str] = mapped_column(String(100), default="X-API-Key")
    request_method: Mapped[str] = mapped_column(String(8), default="POST")
    request_format: Mapped[str] = mapped_column(String(8), default="JSON")
    request_mapping: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)
    response_mapping: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=10)
    active: Mapped[bool] = mapped_column(default=False)
    built_in: Mapped[bool] = mapped_column(default=False, server_default="false")
    connection_status: Mapped[str] = mapped_column(String(30), default="not_tested")
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)
    credential: Mapped["ProviderCredential | None"] = relationship(
        back_populates="provider", cascade="all, delete-orphan", uselist=False
    )


class ProviderCredential(Base):
    __tablename__ = "provider_credentials"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int] = mapped_column(ForeignKey("api_providers.id", ondelete="CASCADE"), unique=True)
    api_key_encrypted: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    api_secret_encrypted: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    provider: Mapped[APIProvider] = relationship(back_populates="credential")


class BankProviderConfig(Base):
    __tablename__ = "bank_provider_configs"

    id: Mapped[int] = mapped_column(primary_key=True)
    bank_slug: Mapped[str] = mapped_column(String(40), unique=True)
    bank_name: Mapped[str] = mapped_column(String(100))
    logo_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    provider_id: Mapped[int] = mapped_column(
        ForeignKey("api_providers.id", ondelete="RESTRICT"), index=True
    )
    enabled: Mapped[bool] = mapped_column(default=True, server_default="true")
    connection_status: Mapped[str] = mapped_column(
        String(30), default="not_tested", server_default="not_tested"
    )
    configuration_status: Mapped[str] = mapped_column(
        String(30), default="configured", server_default="configured"
    )
    last_successful_verification_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    provider: Mapped[APIProvider] = relationship()


class BankBrand(Base):
    __tablename__ = "bank_brands"

    id: Mapped[int] = mapped_column(primary_key=True)
    bank_slug: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    bank_name: Mapped[str] = mapped_column(String(100))
    logo_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class BankProviderConfigurationHistory(Base):
    __tablename__ = "bank_provider_configuration_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    bank_config_id: Mapped[int] = mapped_column(
        ForeignKey("bank_provider_configs.id", ondelete="CASCADE"), index=True
    )
    bank_slug: Mapped[str] = mapped_column(String(40), index=True)
    previous_provider_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_providers.id", ondelete="SET NULL"), nullable=True
    )
    previous_provider_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True
    )
    provider_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_providers.id", ondelete="SET NULL"), nullable=True
    )
    provider_name: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column()
    changed_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, index=True
    )


class APIVerificationHistory(Base):
    __tablename__ = "api_verification_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int | None] = mapped_column(ForeignKey("api_providers.id", ondelete="SET NULL"), nullable=True, index=True)
    provider_name: Mapped[str] = mapped_column(String(100))
    bank_slug: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    transaction_reference: Mapped[str | None] = mapped_column(String(200), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(24), index=True)
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_details: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
