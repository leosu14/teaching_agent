"""The account tables (revision 0009) and their service: on a database `create_all` made and on a migrated one."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import insert, inspect, select
from sqlalchemy.exc import IntegrityError

from app.schemas.common import utcnow
from app.schemas.identity import (
    NewUser,
    PlatformRole,
    PreferencesConflict,
    PreferencesInput,
    ProfileKind,
    UnknownUser,
    UserStatus,
)
from app.services.identity import IdentityService
from app.storage.db import create_db, dispose
from app.storage.identity import SqlIdentityRepository
from app.storage.migrate import upgrade
from app.storage.orm import Base
from tests.auth import client_for
from tests.identity_fixtures import ACCOUNT_TABLES, NOW, T

ISSUER = "https://idp.example"


@pytest.fixture(params=["create", "migrations"])
def sessions(request, tmp_path):
    url = f"sqlite:///{tmp_path / 'db.sqlite'}"
    if request.param == "migrations":
        upgrade(url)
    factory = create_db(url, request.param)
    yield factory
    dispose(factory)


@pytest.fixture
def service(sessions) -> IdentityService:
    return IdentityService(SqlIdentityRepository(sessions))


def new(service: IdentityService, subject: str = "s1", issuer: str = ISSUER, name: str | None = None):
    return service.create_user(NewUser(issuer=issuer, subject=subject, display_name=name))


def test_a_user_is_made_once_per_sign_in(service) -> None:
    user, created = new(service, name="Ana")
    again, second = new(service, name="Someone else")
    assert created and not second and again == user and user.display_name == "Ana"
    assert user.user_id.startswith("usr_") and user.status == UserStatus.ACTIVE
    assert service.get(user.user_id) == service.find(ISSUER, "s1") == user
    assert [(i.issuer, i.subject) for i in service.identities(user.user_id)] == [(ISSUER, "s1")]
    assert service.roles(user.user_id) == frozenset() and service.profiles(user.user_id) == set()


def test_a_subject_belongs_to_its_issuer_and_is_compared_exactly(service) -> None:
    ids = {new(service, subject, issuer)[0].user_id
           for subject, issuer in (("s1", ISSUER), ("s1", "https://other.example"), ("S1", ISSUER),
                                   ("s1", ISSUER + "/"))}
    assert len(ids) == 4
    assert service.find(ISSUER, "unknown") is None


def test_an_account_never_takes_over_an_existing_id(service) -> None:
    """A sign-in whose subject equals a stored learner or teacher id gets a new id, not that one."""
    user, _ = new(service, subject="demo-learner")
    assert user.user_id != "demo-learner" and service.get("demo-learner") is None


@pytest.mark.parametrize("field,value", [("issuer", ""), ("issuer", "has space"), ("subject", ""), ("subject", "é"),
                                         ("subject", "x\n"), ("subject", "x" * 256), ("issuer", "x" * 513),
                                         ("display_name", "x" * 201), ("display_name", "a\x00b")])
def test_an_unusable_sign_in_is_refused(field, value) -> None:
    with pytest.raises(ValidationError):
        NewUser(**{"issuer": ISSUER, "subject": "s", field: value})


def test_disabling_keeps_the_account_and_is_idempotent(service) -> None:
    user, _ = new(service)
    disabled = service.disable(user.user_id)
    assert disabled.status == UserStatus.DISABLED and disabled.version == 2
    assert service.disable(user.user_id) == disabled == service.find(ISSUER, "s1")
    assert new(service) == (disabled, False)  # signing in again does not enable it
    assert service.enable(user.user_id).status == UserStatus.ACTIVE


def test_roles_are_granted_and_revoked_and_several_can_be_held(service) -> None:
    user, _ = new(service)
    grant, created = service.grant_role(user.user_id, PlatformRole.TEACHER, granted_by="admin")
    assert created and service.grant_role(user.user_id, PlatformRole.TEACHER, granted_by="x") == (grant, False)
    service.grant_role(user.user_id, PlatformRole.STUDENT)
    assert service.roles(user.user_id) == {PlatformRole.TEACHER, PlatformRole.STUDENT}
    assert service.revoke_role(user.user_id, PlatformRole.TEACHER)
    assert not service.revoke_role(user.user_id, PlatformRole.TEACHER)
    assert service.roles(user.user_id) == {PlatformRole.STUDENT}


def test_a_profile_or_a_preference_grants_no_role(service) -> None:
    user, _ = new(service)
    assert service.add_profile(user.user_id, ProfileKind.TEACHER)
    assert not service.add_profile(user.user_id, ProfileKind.TEACHER)
    assert service.add_profile(user.user_id, ProfileKind.STUDENT)
    service.save_preferences(user.user_id, PreferencesInput(interface_language="es"), expected_version=0)
    assert service.profiles(user.user_id) == {ProfileKind.TEACHER, ProfileKind.STUDENT}
    assert service.roles(user.user_id) == frozenset()


def test_an_unknown_stored_role_is_an_error_and_never_a_role(service, sessions) -> None:
    user, _ = new(service)
    with sessions.begin() as s:
        s.execute(insert(T["user_roles"]).values(user_id=user.user_id, role="root", granted_at=NOW))
    with pytest.raises(ValueError):
        service.roles(user.user_id)


def test_preferences_are_replaced_only_at_the_version_read(service) -> None:
    user, _ = new(service)
    assert service.preferences(user.user_id) is None
    first = service.save_preferences(user.user_id, PreferencesInput(interface_language="es",
                                                                    timezone="Europe/Madrid"), expected_version=0)
    assert first.version == 1 and service.preferences(user.user_id) == first
    second = service.save_preferences(user.user_id, PreferencesInput(interface_language="zh"), expected_version=1)
    assert (second.version, second.timezone) == (2, None)
    for stale in (0, 1):
        with pytest.raises(PreferencesConflict):
            service.save_preferences(user.user_id, PreferencesInput(), expected_version=stale)
    assert service.preferences(user.user_id) == second
    for wrong in ({"interface_language": "<b>"}, {"timezone": "../etc"}):
        with pytest.raises(ValidationError):
            PreferencesInput(**wrong)
    for zone in ("EST5EDT", "NZ-CHAT", "GB-Eire", "GMT+0", "America/Argentina/Buenos_Aires", "Etc/GMT-14"):
        assert PreferencesInput(timezone=zone).timezone == zone


def test_nothing_is_stored_for_an_unknown_user(service) -> None:
    for call in (lambda: service.disable("nobody"), lambda: service.grant_role("nobody", PlatformRole.TEACHER),
                 lambda: service.revoke_role("nobody", PlatformRole.TEACHER),
                 lambda: service.add_profile("nobody", ProfileKind.STUDENT),
                 lambda: service.save_preferences("nobody", PreferencesInput(), expected_version=0),
                 lambda: service.save_preferences("nobody", PreferencesInput(), expected_version=1)):
        with pytest.raises(UnknownUser):
            call()


# --- the tables' own rules ------------------------------------------------------------------------------------------


def child(table: str, user_id: str, **over) -> dict:
    values = {"user_identities": {"identity_id": "i1", "issuer": ISSUER, "subject": "s", "created_at": NOW},
              "user_roles": {"role": "teacher", "granted_at": NOW},
              "teacher_profiles": {"created_at": NOW}, "student_profiles": {"created_at": NOW},
              "user_preferences": {"updated_at": NOW}}[table]
    return {**values, "user_id": user_id, **over}


def refused(sessions, statement) -> None:
    with pytest.raises(IntegrityError), sessions.begin() as s:
        s.execute(statement)


@pytest.mark.parametrize("table", [t for t in ACCOUNT_TABLES if t != "users"])
def test_every_child_row_needs_its_user_and_is_unique(sessions, table) -> None:
    refused(sessions, insert(T[table]).values(child(table, "nobody")))
    with sessions.begin() as s:
        for user in ("u1", "u2"):
            s.execute(insert(T["users"]).values(user_id=user, status="active", created_at=NOW, updated_at=NOW))
        s.execute(insert(T[table]).values(child(table, "u1")))
    refused(sessions, insert(T[table]).values(child(table, "u1")))  # the same row again
    refused(sessions, T["users"].delete().where(T["users"].c.user_id == "u1"))  # no cascade: never silently lost


def test_one_sign_in_cannot_name_two_users_but_a_user_can_have_two(sessions) -> None:
    with sessions.begin() as s:
        for user in ("u1", "u2"):
            s.execute(insert(T["users"]).values(user_id=user, status="active", created_at=NOW, updated_at=NOW))
        s.execute(insert(T["user_identities"]).values(child("user_identities", "u1")))
        s.execute(insert(T["user_identities"]).values(child("user_identities", "u1", identity_id="i2",
                                                            issuer="https://school.example")))
    refused(sessions, insert(T["user_identities"]).values(child("user_identities", "u2", identity_id="i3")))
    repo = SqlIdentityRepository(sessions)
    assert repo.by_identity("https://school.example", "s").user_id == "u1" and len(repo.identities("u1")) == 2


def test_the_account_tables_point_only_at_users_and_no_learning_table_points_at_them(sessions) -> None:
    found = inspect(sessions.kw["bind"])
    for name in Base.metadata.tables:
        targets = {fk["referred_table"] for fk in found.get_foreign_keys(name)}
        if name in ACCOUNT_TABLES:
            assert targets == (set() if name == "users" else {"users"}), name
            assert "learner_id" not in {c["name"] for c in found.get_columns(name)}
        else:
            # only what belongs to an account itself (its plan and usage), never a learning table
            assert not targets & set(ACCOUNT_TABLES) or name in ("subscriptions", "subscription_changes",
                                                                  "usage_events"), name


# --- PR 1 changes nothing for requests ------------------------------------------------------------------------------


def test_accounts_change_no_request_and_requests_make_no_account(container) -> None:
    user, _ = container.identity.create_user(NewUser(issuer=ISSUER, subject="ana"))
    container.identity.grant_role(user.user_id, PlatformRole.TEACHER)
    container.identity.disable(user.user_id)
    with client_for(container, "ana", user_id=user.user_id) as c:  # the principal decides: no role, not disabled
        assert c.get("/me").json() == {"user_id": user.user_id, "learner_ids": ["ana"], "roles": []}
        assert c.post("/classes", json={"name": "x"}).status_code == 403
        assert c.put("/learners/ana", json={"display_name": "Ana", "preferences": {}}).status_code == 200
        assert c.delete("/learners/ana").status_code == 200  # learning data only: the account stays
    with container._sessions() as s:
        assert len(s.execute(select(T["users"])).all()) == 1
    assert container.identity.get(user.user_id).updated_at <= utcnow() + timedelta(seconds=1)
