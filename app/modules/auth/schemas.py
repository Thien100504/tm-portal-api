import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


def check_password_strength(v: str) -> str:
    """Shared password rules: at least one uppercase letter and one digit."""
    if not re.search(r"[A-Z]", v):
        raise ValueError("password.requires_uppercase")
    if not re.search(r"\d", v):
        raise ValueError("password.requires_number")
    return v


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8)
    full_name: str = Field(..., min_length=2, max_length=100)

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        return check_password_strength(v)


class UserUpdate(BaseModel):
    """Fields a user may change on their own profile (activation is admin-only)."""

    full_name: str | None = Field(None, min_length=2, max_length=100)
    password: str | None = Field(None, min_length=8)
    # needed to change the password of an account that has one
    current_password: str | None = Field(None, max_length=128)
    avatar_url: str | None = None
    telegram_chat_id: str | None = None

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str | None) -> str | None:
        # Only runs when the field is sent; an explicit null is not a valid password
        if v is None:
            raise ValueError("password.required")
        return check_password_strength(v)

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: str | None) -> str | None:
        if v is None:
            raise ValueError("user.full_name_required")
        return v


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class GoogleCredential(BaseModel):
    # the ID token (JWT) Google Identity Services gives the browser
    credential: str = Field(..., min_length=20, max_length=8192)


class GoogleLoginRequest(GoogleCredential):
    # signin: only an account already registered/linked with Google;
    # signup: create a new account (refused when the email is taken)
    mode: Literal["signin", "signup"] = "signin"


class AuthProvidersResponse(BaseModel):
    # None when Google sign-in is off on this server
    google_client_id: str | None = None
    # whether "forgot password" can email a link (PUBLIC_APP_URL and SMTP set)
    password_reset: bool = False


class ForgotPasswordRequest(BaseModel):
    email: EmailStr
    lang: Literal["vi", "en"] = "vi"


class ResetPasswordRequest(BaseModel):
    token: str = Field(..., min_length=20, max_length=200)
    password: str = Field(..., min_length=8)

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        return check_password_strength(v)


class RefreshTokenRequest(BaseModel):
    # optional: the web app's token comes from the HttpOnly cookie
    refresh_token: str | None = None


class LogoutRequest(BaseModel):
    refresh_token: str | None = None


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class UserResponse(BaseModel):
    id: UUID
    email: EmailStr
    full_name: str
    system_role: str
    avatar_url: str | None = None
    telegram_chat_id: str | None = None
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class UserSearchResult(BaseModel):
    """What anyone may see of a teammate: no role, status or Telegram id."""

    id: UUID
    email: EmailStr
    full_name: str
    avatar_url: str | None = None

    model_config = ConfigDict(from_attributes=True)


class MeResponse(UserResponse):
    """The signed-in user's own profile, with how they can sign in."""

    # False for an account made through Google that has not set a password yet
    has_password: bool
    google_linked: bool
