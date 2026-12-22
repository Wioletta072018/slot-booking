from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import BigInteger, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedAtMixin


class UserSession(CreatedAtMixin, Base):
    """One login. Access tokens carry its id (``sid``), which is checked on every
    request, so revoking the session ends its access tokens too."""

    __tablename__ = "user_sessions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    amr: Mapped[list[str]] = mapped_column(ARRAY(String(16)))
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    revoke_reason: Mapped[str | None] = mapped_column(String(32))
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(256))
    last_used_at: Mapped[datetime | None]


class SessionToken(CreatedAtMixin, Base):
    """Refresh tokens of a session, stored as SHA-256. Each is used once; a second
    use of a rotated token revokes the session."""

    __tablename__ = "session_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("user_sessions.id", ondelete="CASCADE"), index=True
    )
    expires_at: Mapped[datetime]
    rotated_at: Mapped[datetime | None]


class AuditAction(StrEnum):
    USER_REGISTERED = "user.registered"
    LOGIN_SUCCEEDED = "auth.login_succeeded"
    LOGIN_FAILED = "auth.login_failed"
    LOGIN_LOCKED = "auth.login_locked"
    MFA_FAILED = "auth.mfa_failed"
    MFA_ENABLED = "auth.mfa_enabled"
    TOKEN_REUSE_DETECTED = "auth.refresh_token_reuse"  # noqa: S105
    LOGOUT_ALL = "auth.logout_all"
    ADMIN_LOGIN = "admin.login"
    ADMIN_LOGIN_FAILED = "admin.login_failed"
    USER_BANNED = "admin.user_banned"
    USER_UNBANNED = "admin.user_unbanned"
    USER_DELETED = "admin.user_deleted"
    BOOKING_CANCELLED_BY_ADMIN = "admin.booking_cancelled"
    ADMIN_PANEL_CHANGE = "admin.panel_change"
    PASSWORD_RESET_REQUESTED = "auth.password_reset_requested"  # noqa: S105
    PASSWORD_RESET = "auth.password_reset"  # noqa: S105
    PASSWORD_CHANGED = "auth.password_changed"  # noqa: S105
    EMAIL_VERIFIED = "auth.email_verified"
    ACCOUNT_DELETED = "user.account_deleted"
    EMAIL_VERIFIED_BY_ADMIN = "admin.email_verified"
    MFA_RESET_BY_ADMIN = "admin.mfa_reset"


class AuditLog(CreatedAtMixin, Base):
    """Append-only, enforced by a trigger and by privileges. ``actor_id`` has no
    foreign key so that entries survive the deletion of the user."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    actor_id: Mapped[int | None]
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str | None] = mapped_column(String(32))
    target_id: Mapped[str | None] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    __table_args__ = (
        Index("ix_audit_log_created_at", "created_at"),
        Index("ix_audit_log_action_created_at", "action", "created_at"),
        Index("ix_audit_log_actor_id", "actor_id"),
    )


class IdempotencyKey(CreatedAtMixin, Base):
    """Stored result of a successful request per (user, Idempotency-Key)."""

    __tablename__ = "idempotency_keys"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    key: Mapped[str] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int | None]
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    __table_args__ = (
        UniqueConstraint("user_id", "key", name="uq_idempotency_keys_user_key"),
        Index("ix_idempotency_keys_created_at", "created_at"),
    )
