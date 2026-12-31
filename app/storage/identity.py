"""Accounts in the database (the six tables of revision 0009): persistence only. Reads and writes no learning table."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.schemas.identity import (
    PlatformRole,
    PreferencesConflict,
    PreferencesInput,
    ProfileKind,
    RoleGrant,
    UnknownUser,
    User,
    UserIdentity,
    UserPreferences,
    UserStatus,
)
from app.storage.orm import (
    StudentProfileRow,
    TeacherProfileRow,
    UserIdentityRow,
    UserPreferencesRow,
    UserRoleRow,
    UserRow,
)

_PROFILES = {ProfileKind.TEACHER: TeacherProfileRow, ProfileKind.STUDENT: StudentProfileRow}


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)  # SQLite drops the time zone


class SqlIdentityRepository:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    # --- users and their sign-ins -----------------------------------------------------------------------------------

    def create(self, user: User, identity: UserIdentity) -> tuple[User, bool]:
        """Store the user with their first sign-in, both or neither. When the sign-in already has a user (also when a
        concurrent call won), that user is returned as stored, and False."""
        try:
            with self._sessions.begin() as s:
                s.add(UserRow(user_id=user.user_id, status=user.status.value, display_name=user.display_name,
                              created_at=user.created_at, updated_at=user.updated_at, version=user.version))
                s.flush()  # the identity's foreign key needs the row
                s.add(UserIdentityRow(identity_id=identity.identity_id, user_id=user.user_id, issuer=identity.issuer,
                                      subject=identity.subject, created_at=identity.created_at))
            return user, True
        except IntegrityError:
            existing = self.by_identity(identity.issuer, identity.subject)
            if existing is None:  # another constraint
                raise
            return existing, False

    def get(self, user_id: str) -> User | None:
        with self._sessions() as s:
            row = s.get(UserRow, user_id)
            return self._user(row) if row is not None else None

    def by_identity(self, issuer: str, subject: str) -> User | None:
        with self._sessions() as s:
            row = s.scalars(select(UserRow).join(UserIdentityRow, UserIdentityRow.user_id == UserRow.user_id)
                            .where(UserIdentityRow.issuer == issuer, UserIdentityRow.subject == subject)).first()
            return self._user(row) if row is not None else None

    def identities(self, user_id: str) -> list[UserIdentity]:
        with self._sessions() as s:
            rows = s.scalars(select(UserIdentityRow).where(UserIdentityRow.user_id == user_id)
                             .order_by(UserIdentityRow.created_at, UserIdentityRow.identity_id))
            return [UserIdentity(identity_id=r.identity_id, user_id=r.user_id, issuer=r.issuer, subject=r.subject,
                                 created_at=_aware(r.created_at)) for r in rows]

    def set_status(self, user_id: str, status: UserStatus, at: datetime) -> User:
        """The user with this status; setting the one they have changes nothing."""
        with self._sessions.begin() as s:
            s.execute(update(UserRow).where(UserRow.user_id == user_id, UserRow.status != status.value)
                      .values(status=status.value, updated_at=at, version=UserRow.version + 1))
            return self._user(self._require(s, user_id))

    # --- roles and profiles -----------------------------------------------------------------------------------------

    def grant(self, grant: RoleGrant) -> tuple[RoleGrant, bool]:
        """Give the role. A role they already have keeps its first grant (False)."""
        key = (grant.user_id, grant.role.value)
        for last_try in (False, False, True):
            try:
                with self._sessions.begin() as s:
                    self._require(s, grant.user_id)
                    if (row := s.get(UserRoleRow, key)) is not None:
                        return self._grant(row), False
                    s.add(UserRoleRow(user_id=grant.user_id, role=grant.role.value, granted_by=grant.granted_by,
                                      granted_at=grant.granted_at))
                return grant, True
            except IntegrityError:  # a concurrent grant committed first: read it, or grant again if it was revoked
                if last_try:
                    raise
        raise AssertionError("unreachable")

    def revoke(self, user_id: str, role: PlatformRole) -> bool:
        with self._sessions.begin() as s:
            self._require(s, user_id)
            done = s.execute(delete(UserRoleRow).where(UserRoleRow.user_id == user_id, UserRoleRow.role == role.value))
            return done.rowcount == 1

    def roles(self, user_id: str) -> list[RoleGrant]:
        with self._sessions() as s:
            rows = s.scalars(select(UserRoleRow).where(UserRoleRow.user_id == user_id).order_by(UserRoleRow.role))
            return [self._grant(r) for r in rows]

    def add_profile(self, user_id: str, kind: ProfileKind, at: datetime) -> bool:
        """Whether this call made the profile (a user has at most one of each kind)."""
        row_type = _PROFILES[kind]
        try:
            with self._sessions.begin() as s:
                self._require(s, user_id)
                if s.get(row_type, user_id) is not None:
                    return False
                s.add(row_type(user_id=user_id, created_at=at))
            return True
        except IntegrityError:  # made concurrently
            with self._sessions() as s:
                if s.get(row_type, user_id) is None:
                    raise
            return False

    def profiles(self, user_id: str) -> set[ProfileKind]:
        with self._sessions() as s:
            return {kind for kind, row_type in _PROFILES.items() if s.get(row_type, user_id) is not None}

    # --- preferences ------------------------------------------------------------------------------------------------

    def preferences(self, user_id: str) -> UserPreferences | None:
        with self._sessions() as s:
            row = s.get(UserPreferencesRow, user_id)
            return self._preferences(row) if row is not None else None

    def save_preferences(self, user_id: str, data: PreferencesInput, at: datetime, *,
                         expected_version: int) -> UserPreferences:
        """Replace the preferences read at `expected_version` (0: none were stored); PreferencesConflict when they
        changed since."""
        values = {"interface_language": data.interface_language, "timezone": data.timezone, "updated_at": at}
        try:
            with self._sessions.begin() as s:
                self._require(s, user_id)
                if expected_version == 0:
                    s.add(UserPreferencesRow(user_id=user_id, version=1, **values))
                else:
                    done = s.execute(update(UserPreferencesRow)
                                     .where(UserPreferencesRow.user_id == user_id,
                                            UserPreferencesRow.version == expected_version)
                                     .values(version=expected_version + 1, **values))
                    if done.rowcount != 1:
                        raise PreferencesConflict()
        except IntegrityError:  # the first preferences were stored meanwhile
            raise PreferencesConflict() from None
        return UserPreferences(user_id=user_id, interface_language=data.interface_language, timezone=data.timezone,
                               updated_at=at, version=expected_version + 1)

    # --- rows -------------------------------------------------------------------------------------------------------

    @staticmethod
    def _require(s: Session, user_id: str) -> UserRow:
        row = s.get(UserRow, user_id)
        if row is None:
            raise UnknownUser()
        return row

    @staticmethod
    def _user(row: UserRow) -> User:
        return User(user_id=row.user_id, status=UserStatus(row.status), display_name=row.display_name,
                    created_at=_aware(row.created_at), updated_at=_aware(row.updated_at), version=row.version)

    @staticmethod
    def _grant(row: UserRoleRow) -> RoleGrant:
        return RoleGrant(user_id=row.user_id, role=PlatformRole(row.role), granted_by=row.granted_by,
                         granted_at=_aware(row.granted_at))

    @staticmethod
    def _preferences(row: UserPreferencesRow) -> UserPreferences:
        return UserPreferences(user_id=row.user_id, interface_language=row.interface_language, timezone=row.timezone,
                               updated_at=_aware(row.updated_at), version=row.version)
