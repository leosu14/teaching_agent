"""Accounts (multi-user identity, PR 1): the service later PRs build sign-in, registration and roles on.

Nothing calls it for a request yet: the API still takes its caller from the `Principal`, and no account is made for
anyone who already has data. User ids are made here, so an account can never be created under a stored teacher, user or
learner id and inherit what is stored under it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from app.schemas.common import new_id, utcnow
from app.schemas.identity import (
    NewUser,
    PlatformRole,
    PreferencesInput,
    ProfileKind,
    RoleGrant,
    User,
    UserIdentity,
    UserPreferences,
    UserStatus,
)
from app.storage.identity import SqlIdentityRepository


class IdentityService:
    def __init__(self, repository: SqlIdentityRepository, clock: Callable[[], datetime] = utcnow) -> None:
        self._repo = repository
        self._clock = clock

    def create_user(self, data: NewUser) -> tuple[User, bool]:
        """The user of this sign-in, made with it when there is none (then True). An existing user is returned as
        stored, whatever `data` says and also when disabled: check `status`. A new user has no role."""
        now = self._clock()
        user = User(user_id=new_id("usr"), display_name=data.display_name, created_at=now, updated_at=now)
        return self._repo.create(user, UserIdentity(identity_id=new_id("uid"), user_id=user.user_id,
                                                    issuer=data.issuer, subject=data.subject, created_at=now))

    def get(self, user_id: str) -> User | None:
        return self._repo.get(user_id)

    def find(self, issuer: str, subject: str) -> User | None:
        """The user of a sign-in, by the exact issuer and subject. A disabled user is found too: check `status`."""
        return self._repo.by_identity(issuer, subject)

    def identities(self, user_id: str) -> list[UserIdentity]:
        return self._repo.identities(user_id)

    def disable(self, user_id: str) -> User:
        return self._repo.set_status(user_id, UserStatus.DISABLED, self._clock())

    def enable(self, user_id: str) -> User:
        return self._repo.set_status(user_id, UserStatus.ACTIVE, self._clock())

    def grant_role(self, user_id: str, role: PlatformRole, *, granted_by: str | None = None) -> tuple[RoleGrant, bool]:
        return self._repo.grant(RoleGrant(user_id=user_id, role=role, granted_by=granted_by,
                                          granted_at=self._clock()))

    def revoke_role(self, user_id: str, role: PlatformRole) -> bool:
        return self._repo.revoke(user_id, role)

    def roles(self, user_id: str) -> frozenset[PlatformRole]:
        """The roles granted to the user. Never derived from a profile."""
        return frozenset(g.role for g in self._repo.roles(user_id))

    def add_profile(self, user_id: str, kind: ProfileKind) -> bool:
        """Make the user's teacher or student profile (False when they have it). It grants nothing."""
        return self._repo.add_profile(user_id, kind, self._clock())

    def profiles(self, user_id: str) -> set[ProfileKind]:
        return self._repo.profiles(user_id)

    def preferences(self, user_id: str) -> UserPreferences | None:
        return self._repo.preferences(user_id)

    def save_preferences(self, user_id: str, data: PreferencesInput, *, expected_version: int) -> UserPreferences:
        return self._repo.save_preferences(user_id, data, self._clock(), expected_version=expected_version)
