from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.core import totp
from app.core.config import Settings
from app.core.crypto import SecretBox
from app.core.errors import (
    AccountDisabledError,
    AccountLockedError,
    AppError,
    InvalidCredentialsError,
    InvalidOtpError,
    InvalidTokenError,
    MfaAlreadyEnabledError,
    MfaEnrollmentRequiredError,
)
from app.core.passwords import hash_password_async, verify_password_async
from app.core.ratelimit import LoginGuard
from app.core.tokens import TokenCodec, hash_refresh_token, new_refresh_token, new_session_id
from app.models import AuditAction, User
from app.repositories.unit_of_work import TransactionRunner, UnitOfWork
from app.schemas.auth import MfaChallenge, MfaSetup, TokenPair, UserCreate

PASSWORD = "pwd"  # noqa: S105 - an "amr" value (RFC 8176), not a secret
OTP = "otp"

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller of one request."""

    user_id: int
    email: str
    is_admin: bool
    session_id: str
    mfa: bool
    email_verified: bool = False


@dataclass(frozen=True, slots=True)
class PanelSession:
    user_id: int
    session_id: str


@dataclass(frozen=True, slots=True)
class WebSession:
    """A signed-in browser of the web pages: a session row without tokens."""

    user_id: int
    session_id: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ClientInfo:
    ip: str | None = None
    user_agent: str | None = None


OnRegistered = Callable[["UnitOfWork", int, str], Awaitable[None]]


def normalize_email(email: str) -> str:
    return email.strip().lower()[:320]


class AuthService:
    def __init__(
        self,
        *,
        tx: TransactionRunner,
        reads: TransactionRunner,
        codec: TokenCodec,
        guard: LoginGuard,
        box: SecretBox,
        settings: Settings,
        on_registered: OnRegistered | None = None,
    ) -> None:
        self._on_registered = on_registered
        self._tx = tx
        self._reads = reads  # primary, read-only: auth must not see replica lag
        self._codec = codec
        self._guard = guard
        self._box = box
        self._settings = settings

    async def register(self, data: UserCreate, client: ClientInfo) -> User:
        hashed = await hash_password_async(data.password)

        async def work(uow: UnitOfWork) -> User:
            user = await uow.users.add(data.email, hashed)
            uow.audit.record(
                AuditAction.USER_REGISTERED,
                actor_id=user.id,
                target_type="user",
                target_id=user.id,
                ip=client.ip,
            )
            if self._on_registered is not None:
                await self._on_registered(uow, user.id, user.email)
            return user

        return await self._tx(work)

    async def get_user(self, user_id: int) -> User:
        user = await self._reads(lambda uow: uow.users.get(user_id))
        if user is None:
            raise InvalidTokenError("User no longer exists")
        return user

    async def login(
        self, email: str, password: str, client: ClientInfo
    ) -> TokenPair | MfaChallenge:
        user = await self._check_password(email, password, client)
        if user.mfa_enabled:
            return self._mfa_challenge(user.id)
        return await self._tx(lambda uow: self._open_session(uow, user.id, (PASSWORD,), client))

    async def login_web(
        self, email: str, password: str, client: ClientInfo
    ) -> WebSession | MfaChallenge:
        """Sign-in for the web pages: the same checks, but the session has no tokens;
        the browser keeps its id in a signed cookie."""
        user = await self._check_password(email, password, client)
        if user.mfa_enabled:
            return self._mfa_challenge(user.id)
        return await self._tx(lambda uow: self._open_web_session(uow, user.id, (PASSWORD,), client))

    def _mfa_challenge(self, user_id: int) -> MfaChallenge:
        challenge = self._codec.issue_mfa(user_id)
        return MfaChallenge(
            mfa_token=challenge.token, expires_in=self._settings.mfa_token_ttl_seconds
        )

    async def _check_password(self, email: str, password: str, client: ClientInfo) -> User:
        email = normalize_email(email)
        try:
            await self._guard.ensure_not_locked(email)
        except AccountLockedError:
            await self._audit_failure(AuditAction.LOGIN_LOCKED, client, email=email)
            raise

        user = await self._reads(lambda uow: uow.users.get_by_email(email))
        valid = await verify_password_async(password, user.hashed_password if user else None)
        if user is None or not valid:
            await self._guard.register_failure(email)
            await self._audit_failure(AuditAction.LOGIN_FAILED, client, email=email)
            raise InvalidCredentialsError()
        if not user.is_active:  # checked after the password, so it reveals nothing
            raise AccountDisabledError()
        await self._guard.reset(email)
        return user

    async def complete_mfa(self, mfa_token: str, code: str, client: ClientInfo) -> TokenPair:
        return await self._complete_mfa(mfa_token, code, client, self._open_session)

    async def complete_mfa_web(self, mfa_token: str, code: str, client: ClientInfo) -> WebSession:
        return await self._complete_mfa(mfa_token, code, client, self._open_web_session)

    async def _complete_mfa[T](
        self,
        mfa_token: str,
        code: str,
        client: ClientInfo,
        open_session: Callable[[UnitOfWork, int, tuple[str, ...], ClientInfo], Awaitable[T]],
    ) -> T:
        user_id = self._codec.verify_mfa(mfa_token)
        attempts_key = f"mfa:{user_id}"
        await self._guard.ensure_not_locked(attempts_key)

        user = await self._reads(lambda uow: uow.users.get(user_id))
        if user is None or not user.is_active or not user.mfa_enabled or not user.totp_secret_enc:
            raise InvalidTokenError()
        step = totp.matching_step(self._decrypt_totp(user.id, user.totp_secret_enc), code)

        async def work(uow: UnitOfWork) -> T | None:
            if step is None or not await uow.users.claim_totp_step(user_id, step):
                return None
            return await open_session(uow, user_id, (PASSWORD, OTP), client)

        opened = await self._tx(work)
        if opened is None:
            await self._guard.register_failure(attempts_key)
            await self._audit_failure(AuditAction.MFA_FAILED, client, actor_id=user_id)
            raise InvalidOtpError()
        await self._guard.reset(attempts_key)
        return opened

    async def _open_session(
        self, uow: UnitOfWork, user_id: int, amr: tuple[str, ...], client: ClientInfo
    ) -> TokenPair:
        now = datetime.now(UTC)
        session_expires = now + timedelta(days=self._settings.session_max_age_days)
        session_id = await self._create_session(uow, user_id, amr, client, session_expires)
        refresh, refresh_hash = new_refresh_token()
        await uow.sessions.add_token(
            refresh_hash, session_id, self._refresh_expiry(now, session_expires)
        )
        return self._pair(user_id, session_id, amr, refresh)

    async def _open_web_session(
        self, uow: UnitOfWork, user_id: int, amr: tuple[str, ...], client: ClientInfo
    ) -> WebSession:
        expires = datetime.now(UTC) + timedelta(days=self._settings.session_max_age_days)
        session_id = await self._create_session(uow, user_id, amr, client, expires)
        return WebSession(user_id, session_id, expires)

    async def _create_session(
        self,
        uow: UnitOfWork,
        user_id: int,
        amr: tuple[str, ...],
        client: ClientInfo,
        expires_at: datetime,
        *,
        audit: AuditAction = AuditAction.LOGIN_SUCCEEDED,
    ) -> str:
        session_id = new_session_id()
        await uow.sessions.create(
            session_id=session_id,
            user_id=user_id,
            amr=list(amr),
            expires_at=expires_at,
            ip=client.ip,
            user_agent=client.user_agent,
        )
        await uow.users.touch_login(user_id, datetime.now(UTC))
        uow.audit.record(
            audit,
            actor_id=user_id,
            target_type="user",
            target_id=user_id,
            ip=client.ip,
            details={"amr": list(amr)},
        )
        return session_id

    async def refresh(self, refresh_token: str, client: ClientInfo) -> TokenPair:
        """Exchanges a refresh token for a new pair. A token that was already
        exchanged has been copied, so the whole session is revoked."""
        token_hash = hash_refresh_token(refresh_token)

        async def work(uow: UnitOfWork) -> TokenPair | AppError:
            found = await uow.sessions.lock_token(token_hash)
            if found is None:
                return InvalidTokenError()
            token, session = found
            now = datetime.now(UTC)
            if token.rotated_at is not None:
                await uow.sessions.revoke(session.id, "token_reuse")
                uow.audit.record(
                    AuditAction.TOKEN_REUSE_DETECTED,
                    actor_id=session.user_id,
                    target_type="session",
                    target_id=session.id,
                    ip=client.ip,
                )
                return InvalidTokenError("Refresh token reuse detected, please log in again")
            if session.revoked_at is not None or min(session.expires_at, token.expires_at) <= now:
                return InvalidTokenError("Session has ended")
            principal = await uow.sessions.principal(session.user_id, session.id)
            if principal is None or not principal.is_active:
                await uow.sessions.revoke(session.id, "user_inactive")
                return InvalidTokenError("User is not active")

            await uow.sessions.mark_rotated(token_hash, now)
            refresh, new_hash = new_refresh_token()
            await uow.sessions.add_token(
                new_hash, session.id, self._refresh_expiry(now, session.expires_at)
            )
            await uow.sessions.touch(session.id, now)
            return self._pair(session.user_id, session.id, tuple(session.amr), refresh)

        # Errors are returned rather than raised so that a revocation still commits.
        return _raise_or_return(await self._tx(work))

    async def logout(self, refresh_token: str) -> None:
        """Ends the session; unknown tokens are ignored, so the call reveals nothing."""
        token_hash = hash_refresh_token(refresh_token)

        async def work(uow: UnitOfWork) -> None:
            session_id = await uow.sessions.find_by_token(token_hash)
            if session_id is not None:
                await uow.sessions.revoke(session_id, "logout")

        await self._tx(work)

    async def logout_all(self, principal: Principal, client: ClientInfo) -> None:
        async def work(uow: UnitOfWork) -> None:
            await uow.sessions.revoke_all(principal.user_id, "logout_all")
            uow.audit.record(
                AuditAction.LOGOUT_ALL,
                actor_id=principal.user_id,
                target_type="user",
                target_id=principal.user_id,
                ip=client.ip,
            )

        await self._tx(work)

    async def authenticate(self, access_token: str) -> Principal:
        claims = self._codec.verify_access(access_token)
        row = await self._reads(
            lambda uow: uow.sessions.principal(claims.user_id, claims.session_id)
        )
        if row is None:
            raise InvalidTokenError("User no longer exists")
        if not row.is_active:
            raise InvalidTokenError("User is disabled")
        if not row.session_active:
            raise InvalidTokenError("Session has ended")
        return Principal(
            row.user_id,
            row.email,
            row.is_admin,
            claims.session_id,
            claims.mfa,
            row.email_verified,
        )

    async def start_mfa_setup(self, principal: Principal) -> MfaSetup:
        user = await self.get_user(principal.user_id)
        if user.mfa_enabled:
            raise MfaAlreadyEnabledError()
        secret = totp.new_secret()
        encrypted = self._box.encrypt(secret, context=totp_context(user.id))
        await self._tx(lambda uow: uow.users.set_pending_totp(user.id, encrypted))
        uri = totp.provisioning_uri(secret, account=user.email, issuer=self._settings.app_name)
        return MfaSetup(secret=secret, otpauth_uri=uri)

    async def enable_mfa(self, principal: Principal, code: str, client: ClientInfo) -> None:
        user = await self.get_user(principal.user_id)
        if user.mfa_enabled:
            raise MfaAlreadyEnabledError()
        if user.totp_secret_enc is None:
            raise InvalidOtpError("Start the setup first")
        step = totp.matching_step(self._decrypt_totp(user.id, user.totp_secret_enc), code)

        async def work(uow: UnitOfWork) -> bool:
            if step is None or not await uow.users.claim_totp_step(user.id, step):
                return False
            await uow.users.enable_totp(user.id)
            await uow.sessions.revoke_all(user.id, "mfa_enabled", keep=principal.session_id)
            uow.audit.record(
                AuditAction.MFA_ENABLED,
                actor_id=user.id,
                target_type="user",
                target_id=user.id,
                ip=client.ip,
            )
            return True

        if not await self._tx(work):
            raise InvalidOtpError()

    async def login_panel(
        self, email: str, password: str, otp: str, client: ClientInfo
    ) -> PanelSession:
        """Login for the admin panel: the API's checks plus a TOTP code."""
        email = normalize_email(email)
        await self._guard.ensure_not_locked(email)
        user = await self._reads(lambda uow: uow.users.get_by_email(email))
        valid = await verify_password_async(password, user.hashed_password if user else None)
        if user is None or not valid or not user.is_admin or not user.is_active:
            await self._guard.register_failure(email)
            await self._audit_failure(AuditAction.ADMIN_LOGIN_FAILED, client, email=email)
            raise InvalidCredentialsError()

        require_otp = self._settings.admin_mfa_required
        if require_otp and (not user.mfa_enabled or user.totp_secret_enc is None):
            raise MfaEnrollmentRequiredError()
        step = (
            totp.matching_step(self._decrypt_totp(user.id, user.totp_secret_enc), otp)
            if require_otp and user.totp_secret_enc
            else None
        )
        amr = (PASSWORD, OTP) if require_otp else (PASSWORD,)
        expires = datetime.now(UTC) + timedelta(
            seconds=self._settings.admin_session_max_age_seconds
        )

        async def work(uow: UnitOfWork) -> str | None:
            if require_otp and (step is None or not await uow.users.claim_totp_step(user.id, step)):
                return None
            return await self._create_session(
                uow, user.id, amr, client, expires, audit=AuditAction.ADMIN_LOGIN
            )

        session_id = await self._tx(work)
        if session_id is None:
            await self._guard.register_failure(email)
            await self._audit_failure(AuditAction.ADMIN_LOGIN_FAILED, client, email=email)
            raise InvalidOtpError()
        await self._guard.reset(email)
        return PanelSession(user.id, session_id)

    async def panel_principal(self, user_id: int, session_id: str) -> Principal | None:
        row = await self._reads(lambda uow: uow.sessions.principal(user_id, session_id))
        if row is None or not (row.is_active and row.is_admin and row.session_active):
            return None
        return Principal(
            row.user_id, row.email, row.is_admin, session_id, mfa=True, email_verified=True
        )

    async def web_principal(self, user_id: int, session_id: str) -> Principal | None:
        """The signed-in user of a web page, or None once the session has ended. The
        pages do nothing an administrator's second factor is needed for, so ``mfa``
        stays False."""
        row = await self._reads(lambda uow: uow.sessions.principal(user_id, session_id))
        if row is None or not (row.is_active and row.session_active):
            return None
        return Principal(
            row.user_id,
            row.email,
            row.is_admin,
            session_id,
            mfa=False,
            email_verified=row.email_verified,
        )

    async def end_session(self, session_id: str, reason: str = "logout") -> None:
        await self._tx(lambda uow: uow.sessions.revoke(session_id, reason))

    async def ensure_admin(self, email: str, password: str, totp_secret: str | None) -> None:
        """Applies FIRST_ADMIN_*: the account gets this password, admin rights and,
        if given, this TOTP secret. If the e-mail belonged to a regular account
        (registered by someone else, say), its sessions and 2FA are dropped. Safe to
        run from several processes at once."""
        hashed = await hash_password_async(password)
        email = normalize_email(email)

        async def work(uow: UnitOfWork) -> None:
            created = await uow.users.insert_if_absent(email, hashed) is not None
            user = await uow.users.lock_by_email(email)
            if user is None:  # pragma: no cover - deleted between the two statements
                raise RuntimeError("bootstrap admin disappeared")
            if not created and not user.is_admin:
                logger.warning("FIRST_ADMIN_EMAIL belonged to a regular account; taking it over")
                await uow.sessions.revoke_all(user.id, "bootstrap_admin")
                user.totp_secret_enc = user.totp_enabled_at = user.totp_last_step = None
            user.is_admin = True
            user.hashed_password = hashed
            user.email_verified_at = user.email_verified_at or datetime.now(UTC)
            if totp_secret and not self._has_totp(user.id, user.totp_secret_enc, totp_secret):
                user.totp_secret_enc = self._box.encrypt(totp_secret, context=totp_context(user.id))
                user.totp_enabled_at = datetime.now(UTC)
                user.totp_last_step = None

        await self._tx(work)

    def _has_totp(self, user_id: int, secret_enc: str | None, secret: str) -> bool:
        return secret_enc is not None and self._decrypt_totp(user_id, secret_enc) == secret

    def _pair(self, user_id: int, session_id: str, amr: tuple[str, ...], refresh: str) -> TokenPair:
        access = self._codec.issue_access(user_id, session_id, amr)
        return TokenPair(
            access_token=access.token,
            refresh_token=refresh,
            expires_in=self._settings.access_token_ttl_minutes * 60,
        )

    def _refresh_expiry(self, now: datetime, session_expires: datetime) -> datetime:
        return min(now + timedelta(days=self._settings.refresh_token_ttl_days), session_expires)

    def _decrypt_totp(self, user_id: int, secret_enc: str) -> str:
        return self._box.decrypt(secret_enc, context=totp_context(user_id))

    async def _audit_failure(
        self,
        action: AuditAction,
        client: ClientInfo,
        *,
        email: str | None = None,
        actor_id: int | None = None,
    ) -> None:
        async def work(uow: UnitOfWork) -> None:
            uow.audit.record(
                action,
                actor_id=actor_id,
                ip=client.ip,
                details={"email": email} if email else None,
            )

        await self._tx(work)


def totp_context(user_id: int) -> str:
    return f"user:{user_id}:totp"


def _raise_or_return[T](result: T | AppError) -> T:
    if isinstance(result, AppError):
        raise result
    return result
