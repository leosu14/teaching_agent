"""The account tables, their migration and the inventory on PostgreSQL: opt-in like the other PostgreSQL tests
(TA_TEST_POSTGRES_URL). What SQLite cannot show: concurrent creations and grants really race, foreign keys and lengths
are the database's, the drop's lock, and a transaction the server itself keeps read-only."""

from __future__ import annotations

import os
import threading
import time

import pytest
from alembic import command
from sqlalchemy import create_engine, insert, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.schemas.identity import NewUser, PlatformRole, PreferencesConflict, PreferencesInput, ProfileKind
from app.services.identity import IdentityService
from app.storage.db import create_db, dispose
from app.storage.identity import SqlIdentityRepository
from app.storage.inventory import read_only, take_inventory
from app.storage.migrate import StepBackRefused, alembic_config, current_revision, step_back, upgrade
from tests.identity_fixtures import ACCOUNT_TABLES, NOW, T, add_existing_people, contents

pytestmark = pytest.mark.skipif(not os.environ.get("TA_TEST_POSTGRES_URL"),
                                reason="set TA_TEST_POSTGRES_URL to run the PostgreSQL identity tests")
BEFORE_ACCOUNTS = "0008_spend_idempotency_index"
CALLERS = 8


@pytest.fixture
def sessions(fresh_db):
    upgrade(fresh_db)
    factory = create_db(fresh_db, "migrations")
    yield factory
    dispose(factory)


@pytest.fixture
def service(sessions) -> IdentityService:
    return IdentityService(SqlIdentityRepository(sessions))


def together(call) -> list:
    """`call(i)` from several threads at once: each result, or the exception it raised."""
    barrier, out = threading.Barrier(CALLERS), [None] * CALLERS

    def run(i: int) -> None:
        barrier.wait()
        try:
            out[i] = call(i)
        except Exception as exc:  # noqa: BLE001 - the test looks at it
            out[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(CALLERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def read(url: str) -> tuple[str | None, dict]:
    engine = create_engine(url)
    with engine.connect() as conn:
        found = current_revision(conn), contents(conn)
    engine.dispose()
    return found


def test_simultaneous_first_sign_ins_make_one_user(service, sessions) -> None:
    for round_ in range(5):
        found = together(lambda i, r=round_: service.create_user(NewUser(issuer="https://idp", subject=f"s{r}",
                                                                         display_name=f"n{i}")))
        assert sum(created for _, created in found) == 1 and len({u.user_id for u, _ in found}) == 1
    with sessions() as s:  # the losers left no user without a sign-in behind
        assert s.execute(text("SELECT count(*) FROM users")).scalar() == 5


def test_simultaneous_grants_profiles_and_preferences(service) -> None:
    user_id = service.create_user(NewUser(issuer="https://idp", subject="s"))[0].user_id
    grants = together(lambda i: service.grant_role(user_id, PlatformRole.TEACHER, granted_by=f"a{i}"))
    assert sum(created for _, created in grants) == 1 and len({g.granted_by for g, _ in grants}) == 1
    assert sum(together(lambda i: service.add_profile(user_id, ProfileKind.TEACHER))) == 1
    for expected in (0, 1):
        saved = together(lambda i, e=expected: service.save_preferences(user_id, PreferencesInput(),
                                                                        expected_version=e))
        assert sum(isinstance(x, PreferencesConflict) for x in saved) == CALLERS - 1
        assert service.preferences(user_id).version == expected + 1


def test_the_constraints(service, sessions) -> None:
    user_id = service.create_user(NewUser(issuer="https://idp", subject="s"))[0].user_id
    service.create_user(NewUser(issuer="https://" + "i" * 504, subject="s" * 255))  # the longest fit the unique index
    for statement in (
            insert(T["user_identities"]).values(identity_id="i", user_id=user_id, issuer="https://idp", subject="s",
                                                created_at=NOW),
            insert(T["user_roles"]).values(user_id="nobody", role="teacher", granted_at=NOW),
            insert(T["teacher_profiles"]).values(user_id="nobody", created_at=NOW),
            insert(T["student_profiles"]).values(user_id="nobody", created_at=NOW),
            insert(T["user_preferences"]).values(user_id="nobody", updated_at=NOW),
            T["users"].delete().where(T["users"].c.user_id == user_id)):
        with pytest.raises(IntegrityError), sessions.begin() as s:
            s.execute(statement)


def test_upgrade_step_back_and_drop_leave_the_existing_rows_as_they_were(fresh_db) -> None:
    command.upgrade(alembic_config(fresh_db), BEFORE_ACCOUNTS)
    engine = create_engine(fresh_db)
    with engine.begin() as conn:
        add_existing_people(conn)
        before = contents(conn)
    upgrade(fresh_db)
    after = read(fresh_db)[1]
    new = ACCOUNT_TABLES + ("subscriptions", "subscription_changes", "usage_events")
    assert {t: after.pop(t) for t in new} == dict.fromkeys(new, []) and after == before
    with engine.begin() as conn:
        conn.execute(insert(T["users"]).values(user_id="usr_1", status="active", created_at=NOW, updated_at=NOW))
    step_back(fresh_db, BEFORE_ACCOUNTS)
    revision, found = read(fresh_db)
    assert revision == BEFORE_ACCOUNTS and len(found["users"]) == 1
    upgrade(fresh_db)
    with pytest.raises(StepBackRefused, match="hold data"):
        step_back(fresh_db, BEFORE_ACCOUNTS, drop_empty_tables=True)
    assert read(fresh_db)[1]["users"] == found["users"]
    with engine.begin() as conn:
        conn.execute(T["users"].delete())
    engine.dispose()
    step_back(fresh_db, BEFORE_ACCOUNTS, drop_empty_tables=True)
    assert read(fresh_db) == (BEFORE_ACCOUNTS, before)


def test_the_drop_waits_for_an_account_being_stored_and_then_refuses(fresh_db) -> None:
    upgrade(fresh_db)
    engine = create_engine(fresh_db)
    out: list = []

    def drop() -> None:
        try:
            out.append(step_back(fresh_db, BEFORE_ACCOUNTS, drop_empty_tables=True))
        except Exception as exc:  # noqa: BLE001 - the test looks at it
            out.append(exc)

    with engine.begin() as conn:
        conn.execute(insert(T["users"]).values(user_id="usr_1", status="active", created_at=NOW, updated_at=NOW))
        thread = threading.Thread(target=drop)
        thread.start()
        deadline = time.monotonic() + 10
        with engine.connect() as other:
            while not other.execute(text("SELECT count(*) FROM pg_locks WHERE NOT granted")).scalar():
                assert time.monotonic() < deadline and thread.is_alive()
                time.sleep(0.02)
    thread.join(timeout=10)
    engine.dispose()
    assert isinstance(out[0], StepBackRefused) and len(read(fresh_db)[1]["users"]) == 1


def test_grants_and_revocations_at_once_never_fail(service) -> None:
    user_id = service.create_user(NewUser(issuer="https://idp", subject="s"))[0].user_id
    for _ in range(10):
        found = together(lambda i: service.grant_role(user_id, PlatformRole.TEACHER) if i % 2
                         else service.revoke_role(user_id, PlatformRole.TEACHER))
        assert not [x for x in found if isinstance(x, Exception)]


def test_the_inventory_reads_in_a_transaction_the_server_keeps_read_only(fresh_db) -> None:
    command.upgrade(alembic_config(fresh_db), BEFORE_ACCOUNTS)
    engine = create_engine(fresh_db)
    with engine.begin() as conn:
        add_existing_people(conn)
    engine.dispose()
    before = read(fresh_db)
    inv = take_inventory(fresh_db, show_ids=True)
    assert (inv.dialect, inv.learners.total, inv.learners.several_tenants, inv.distinct_users) == ("postgresql", 6, 1,
                                                                                                 8)
    assert read(fresh_db) == before
    with read_only(fresh_db) as conn:
        assert conn.execute(text("SHOW transaction_isolation")).scalar() == "repeatable read"
        with pytest.raises(DBAPIError, match="read-only transaction"):
            conn.execute(text("DELETE FROM learners"))
