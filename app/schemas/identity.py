"""Accounts (multi-user identity, PR 1): a person, how they sign in, their platform roles, profiles and preferences.

These records stand beside the learning data and are linked to none of it: requests are still authenticated and
authorized by the `Principal` alone (app/api/auth.py). A user is found by (issuer, subject) only, never by a name or an
email address, and holds a role only through a stored grant, never through a profile or a preference."""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import Field

from app.schemas.common import Schema

# An issuer and a subject are compared exactly as given. Printable ASCII without spaces, as OpenID Connect has them.
_TOKEN = r"^[!-~]+$"


class UserStatus(str, Enum):
    ACTIVE = "active"
    DISABLED = "disabled"


class PlatformRole(str, Enum):
    """What a user is on the whole platform. A role within one school is a different thing (a later PR)."""

    STUDENT = "student"
    TEACHER = "teacher"
    AUTHOR = "author"
    PLATFORM_ADMIN = "platform_admin"


class ProfileKind(str, Enum):
    TEACHER = "teacher"
    STUDENT = "student"


class User(Schema):
    user_id: str
    status: UserStatus = UserStatus.ACTIVE
    display_name: str | None = None
    created_at: datetime
    updated_at: datetime
    version: int = 1


class UserIdentity(Schema):
    identity_id: str
    user_id: str
    issuer: str
    subject: str
    created_at: datetime


class NewUser(Schema):
    """A new account and the sign-in it is found by."""

    issuer: str = Field(min_length=1, max_length=512, pattern=_TOKEN)
    subject: str = Field(min_length=1, max_length=255, pattern=_TOKEN)
    display_name: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")


class RoleGrant(Schema):
    user_id: str
    role: PlatformRole
    granted_by: str | None = None
    granted_at: datetime


class PreferencesInput(Schema):
    """What a user sets. The interface's language only: the language a learner is taught in is the learner's. The
    time zone has the form of an IANA name; whether the zone exists is not checked."""

    interface_language: str | None = Field(default=None, max_length=35, pattern=r"^[A-Za-z]{2,8}(-[A-Za-z0-9]{1,8})*$")
    timezone: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*$")


class UserPreferences(PreferencesInput):
    user_id: str
    updated_at: datetime
    version: int = 1


class UnknownUser(Exception):
    """No account has this user id."""

    def __init__(self) -> None:
        super().__init__("no such user")


class PreferencesConflict(Exception):
    """The preferences changed since they were read."""

    def __init__(self) -> None:
        super().__init__("the preferences changed since they were read; read them again")
