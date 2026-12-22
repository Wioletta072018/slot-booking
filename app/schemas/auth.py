from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, EmailStr, Field, model_validator

from app.core.passwords import MAX_LENGTH, MIN_LENGTH, password_problem
from app.schemas.common import ORMModel


def _lower(value: str) -> str:
    return value.strip().lower()


NormalizedEmail = Annotated[EmailStr, AfterValidator(_lower)]


Password = Annotated[str, Field(min_length=MIN_LENGTH, max_length=MAX_LENGTH)]


class UserCreate(BaseModel):
    email: NormalizedEmail
    password: Password

    @model_validator(mode="after")
    def _password_strength(self) -> Self:
        problem = password_problem(self.password, self.email)
        if problem:
            raise ValueError(problem)
        return self


class UserRead(ORMModel):
    id: int
    email: str
    is_admin: bool
    mfa_enabled: bool = False
    email_verified: bool = False


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str = Field(description="Opaque, single-use; rotated on every refresh")
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    expires_in: int = Field(description="Access token lifetime, seconds")


class MfaChallenge(BaseModel):
    """Password was correct; complete the login at ``POST /auth/login/mfa``."""

    mfa_required: Literal[True] = True
    mfa_token: str
    expires_in: int


class MfaVerify(BaseModel):
    mfa_token: str = Field(max_length=2048)
    code: str = Field(pattern=r"^\d{6}$")


class MfaCode(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")


class MfaSetup(BaseModel):
    secret: str = Field(description="Base32 secret; shown once")
    otpauth_uri: str = Field(description="Render as a QR code for an authenticator app")


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=10, max_length=128)


class PasswordForgot(BaseModel):
    email: NormalizedEmail


class PasswordReset(BaseModel):
    token: str = Field(min_length=10, max_length=128)
    new_password: Password


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=MAX_LENGTH)
    new_password: Password


class EmailVerify(BaseModel):
    token: str = Field(min_length=10, max_length=128)


class PasswordConfirm(BaseModel):
    password: str = Field(max_length=MAX_LENGTH)


class Accepted(BaseModel):
    detail: str
