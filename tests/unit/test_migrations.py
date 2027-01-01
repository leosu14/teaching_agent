"""Schema migrations (MVP item 8): the Alembic baseline is the ORM's schema, `upgrade` adopts a database that
`create_all` made earlier, and `migrations` mode refuses a database that is not at the newest revision."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, inspect, text

from app.storage.db import create_db, dispose
from app.storage.migrate import (
    BASELINE,
    AdoptionRefused,
    SchemaNotCurrent,
    StepBackRefused,
    check,
    current_revision,
    head_revision,
    schema_differences,
    step_back,
    upgrade,
)
from app.storage.orm import Base
from tests.identity_fixtures import NEW_TABLES, NOW, T, add_existing_people, contents


def url(tmp_path, name="db") -> str:
    return f"sqlite:///{tmp_path / f'{name}.sqlite'}"


def revision(u: str) -> str | None:
    engine = create_engine(u)
    try:
        with engine.connect() as conn:
            return current_revision(conn)
    finally:
        engine.dispose()


def diffs(u: str) -> list:
    engine = create_engine(u)
    try:
        with engine.connect() as conn:
            return schema_differences(conn)
    finally:
        engine.dispose()


HEAD = "0010_learner_records"  # the newest revision: the school of each learner record
BEFORE_ACCOUNTS = "0008_spend_idempotency_index"


def test_one_head_on_top_of_the_baseline() -> None:
    assert head_revision() == HEAD


def test_upgrade_of_an_empty_database_is_exactly_the_orm_schema(tmp_path) -> None:
    u = url(tmp_path)
    report = upgrade(u)
    assert (report.before, report.after, report.adopted) == (None, HEAD, False)
    assert revision(u) == HEAD
    # A model change without a revision fails here: the migrated schema must equal the ORM's, table by table.
    assert diffs(u) == []
    engine = create_engine(u)
    assert set(inspect(engine).get_table_names()) == set(Base.metadata.tables) | {"alembic_version"}
    engine.dispose()


def test_upgrade_again_changes_nothing(tmp_path) -> None:
    u = url(tmp_path)
    upgrade(u)
    report = upgrade(u)
    assert report.describe() == f"already at {HEAD}" and not report.adopted


def test_a_create_all_database_is_adopted_with_its_missing_columns(tmp_path) -> None:
    u = url(tmp_path)
    dispose(create_db(u))  # the "create" mode of every earlier version
    engine = create_engine(u)
    with engine.begin() as conn:  # a database from before MVP item 2: no versioned learner or curriculum
        conn.execute(text("ALTER TABLE learners DROP COLUMN version"))
        conn.execute(text("ALTER TABLE curricula DROP COLUMN version"))
        conn.execute(text("INSERT INTO learners (learner_id, updated_at, body) "
                          "VALUES ('kept', '2026-01-01', '{}')"))
    engine.dispose()
    report = upgrade(u)
    assert report.adopted and report.after == HEAD
    assert f"adopted an existing database at {BASELINE}, then upgraded to {HEAD}" == report.describe()
    assert diffs(u) == [] and revision(u) == HEAD
    engine = create_engine(u)
    with engine.connect() as conn:  # the data is kept, the new column has its default
        assert conn.execute(text("SELECT version FROM learners WHERE learner_id = 'kept'")).scalar() == 1
    engine.dispose()


def test_a_create_all_database_from_before_the_spend_key_index_is_adopted(tmp_path) -> None:
    u = url(tmp_path)
    dispose(create_db(u))
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_spend_entries_idempotency_key"))
    engine.dispose()
    assert upgrade(u).adopted and diffs(u) == [] and revision(u) == HEAD


def test_adoption_refuses_a_database_that_differs_otherwise_and_leaves_it_unstamped(tmp_path) -> None:
    u = url(tmp_path)
    dispose(create_db(u))
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_tasks_status"))
        conn.execute(text("ALTER TABLE tasks ADD COLUMN surprise INTEGER"))
    engine.dispose()
    with pytest.raises(AdoptionRefused) as refused:
        upgrade(u)
    assert "ix_tasks_status" in str(refused.value) and "surprise" in str(refused.value)
    assert revision(u) is None


def test_migrations_mode_refuses_a_database_not_at_the_newest_revision(tmp_path) -> None:
    created = url(tmp_path, "created")
    dispose(create_db(created))
    with pytest.raises(SchemaNotCurrent, match="not under schema migrations.*migrate upgrade"):
        create_db(created, "migrations")
    empty = url(tmp_path, "empty")
    with pytest.raises(SchemaNotCurrent):
        create_db(empty, "migrations")
    engine = create_engine(empty)
    assert inspect(engine).get_table_names() == []  # migrations mode never creates anything
    engine.dispose()


def test_migrations_mode_runs_on_a_migrated_database(tmp_path) -> None:
    u = url(tmp_path)
    upgrade(u)
    sessions = create_db(u, "migrations")
    try:
        engine = sessions.kw["bind"]
        assert check(engine) == HEAD
    finally:
        dispose(sessions)


def test_a_database_at_the_baseline_is_upgraded_to_the_object_tables(tmp_path) -> None:
    u = url(tmp_path)
    from alembic import command

    from app.storage.migrate import alembic_config
    command.upgrade(alembic_config(u), BASELINE)
    assert revision(u) == BASELINE
    report = upgrade(u)
    assert (report.before, report.after) == (BASELINE, HEAD) and diffs(u) == []
    engine = create_engine(u)
    assert {"object_holds", "object_deletions"} <= set(inspect(engine).get_table_names())
    engine.dispose()


def test_a_stamped_but_older_revision_is_refused(tmp_path) -> None:
    u = url(tmp_path)
    upgrade(u)
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = '0000_older'"))
    with pytest.raises(SchemaNotCurrent, match="revision 0000_older"):
        check(engine)
    engine.dispose()


def _database_from_before_teacher_review(u: str) -> None:
    """A database an earlier version made: classes without `lesson_approval`, no release or override tables."""
    dispose(create_db(u))
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE lesson_releases"))
        conn.execute(text("DROP TABLE grade_overrides"))
        conn.execute(text("ALTER TABLE classes DROP COLUMN lesson_approval"))
        conn.execute(text("INSERT INTO classes (class_id, teacher_id, tenant_id, name, join_code_hash, created_at) "
                          "VALUES ('cls_old', 't1', NULL, 'Old class', 'h1', '2026-01-01 00:00:00')"))
    engine.dispose()


def test_create_mode_adds_lesson_approval_to_an_earlier_database(tmp_path) -> None:
    """Review finding F1 of PR #57: without the column, every lesson request failed in `create` mode."""
    from app.storage.repositories import SqlClassRepository

    u = url(tmp_path)
    _database_from_before_teacher_review(u)
    sessions = create_db(u)
    try:
        repo = SqlClassRepository(sessions)
        assert repo.get("cls_old").lesson_approval is False
        assert repo.approving_class("anyone") is None
    finally:
        dispose(sessions)


def test_an_earlier_create_all_database_is_adopted_with_lesson_approval(tmp_path) -> None:
    u = url(tmp_path)
    _database_from_before_teacher_review(u)
    report = upgrade(u)
    assert report.adopted and report.after == HEAD
    assert diffs(u) == [] and revision(u) == HEAD
    engine = create_engine(u)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT lesson_approval FROM classes WHERE class_id = 'cls_old'")).scalar() == 0
    engine.dispose()


def _database_from_before_the_teaching_turn_lease(u: str) -> None:
    """A database an earlier version made: teaching sessions without the 0005 lease columns."""
    dispose(create_db(u))
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE teaching_sessions DROP COLUMN turn_lease_token"))
        conn.execute(text("ALTER TABLE teaching_sessions DROP COLUMN turn_lease_expires_ms"))
        conn.execute(text("INSERT INTO teaching_sessions (session_id, learner_id, lesson_id, status, version, body) "
                          "VALUES ('sess_old', 'l1', 'les1', 'ACTIVE', 1, '{}')"))
    engine.dispose()


def test_create_mode_adds_the_teaching_turn_lease_to_an_earlier_database(tmp_path) -> None:
    """Review finding 1 of PR #67: without the columns, every teaching-session query failed in `create` mode."""
    from datetime import timedelta

    from app.storage.repositories import SqlTeachingRepository

    u = url(tmp_path)
    _database_from_before_the_teaching_turn_lease(u)
    sessions = create_db(u)
    try:
        repo = SqlTeachingRepository(sessions)
        assert repo.turn_lease("sess_old") is None
        assert repo.claim_turns("sess_old", timedelta(seconds=60)) is not None
    finally:
        dispose(sessions)


def test_an_earlier_create_all_database_is_adopted_with_the_teaching_turn_lease(tmp_path) -> None:
    u = url(tmp_path)
    _database_from_before_the_teaching_turn_lease(u)
    report = upgrade(u)
    assert report.adopted and report.after == HEAD
    assert diffs(u) == [] and revision(u) == HEAD


def test_withdraws_only_the_pending_lessons_of_learners_who_left_their_class(tmp_path) -> None:
    """Issue #59, revision 0007: a lesson PENDING for a class its learner already left (the old rule released it) is
    WITHDRAWN; every other release is left as it is. Running it again changes nothing."""
    from alembic import command

    from app.storage.migrate import alembic_config

    u = url(tmp_path)
    command.upgrade(alembic_config(u), "0006_shared_state")
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO classes (class_id, teacher_id, tenant_id, name, join_code_hash, created_at, "
                          "lesson_approval) VALUES ('cls_a', 't1', NULL, 'A', 'h1', '2026-01-01 00:00:00', 1)"))
        conn.execute(text("INSERT INTO class_members (class_id, learner_id, joined_at) "
                          "VALUES ('cls_a', 'stayed', '2026-01-01 00:00:00')"))
        rows = [("t_left_pending", "left", "PENDING"), ("t_left_rejected", "left", "REJECTED"),
                ("t_left_approved", "left", "APPROVED"), ("t_stayed_pending", "stayed", "PENDING")]
        for task_id, learner_id, status in rows:
            conn.execute(text("INSERT INTO lesson_releases (task_id, learner_id, class_id, status, requested_at) "
                              "VALUES (:t, :l, 'cls_a', :s, '2026-01-02 00:00:00')"),
                         {"t": task_id, "l": learner_id, "s": status})
    engine.dispose()

    def statuses() -> dict[str, tuple[str, bool]]:
        e = create_engine(u)
        try:
            with e.connect() as conn:
                return {r[0]: (r[1], r[2] is not None) for r in conn.execute(
                    text("SELECT task_id, status, decided_at FROM lesson_releases"))}
        finally:
            e.dispose()

    report = upgrade(u)
    assert (report.before, report.after) == ("0006_shared_state", HEAD) and diffs(u) == []
    after = statuses()
    assert after == {"t_left_pending": ("WITHDRAWN", True), "t_left_rejected": ("REJECTED", False),
                     "t_left_approved": ("APPROVED", False), "t_stayed_pending": ("PENDING", False)}
    command.downgrade(alembic_config(u), "0006_shared_state")  # data only: the downgrade leaves it held
    assert statuses() == after
    upgrade(u)
    assert statuses() == after


# --- revision 0009: the account tables, and stepping back from it ----------------------------------------------------


def _at_0008_with_people(u: str) -> dict:
    from alembic import command

    from app.storage.migrate import alembic_config
    command.upgrade(alembic_config(u), BEFORE_ACCOUNTS)
    engine = create_engine(u)
    with engine.begin() as conn:
        add_existing_people(conn)
        before = contents(conn)
    engine.dispose()
    return before


def _contents(u: str) -> dict:
    engine = create_engine(u)
    with engine.connect() as conn:
        found = contents(conn)
    engine.dispose()
    return found


def _add_account(u: str) -> None:
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(T["users"].insert().values(user_id="usr_1", status="active", created_at=NOW, updated_at=NOW))
    engine.dispose()


def test_0009_adds_empty_tables_and_changes_no_existing_row(tmp_path) -> None:
    u = url(tmp_path)
    before = _at_0008_with_people(u)
    assert not set(NEW_TABLES) & set(before)
    assert upgrade(u).after == HEAD and diffs(u) == []
    after = _contents(u)
    assert {t: after.pop(t) for t in NEW_TABLES} == dict.fromkeys(NEW_TABLES, [])  # no account is made
    assert after == before


def test_stepping_back_lets_the_previous_version_start_and_keeps_the_accounts(tmp_path, monkeypatch) -> None:
    u = url(tmp_path)
    before = _at_0008_with_people(u)
    upgrade(u)
    _add_account(u)
    with monkeypatch.context() as previous:  # the version before: its newest revision is 0008
        previous.setattr("app.storage.migrate.head_revision", lambda: BEFORE_ACCOUNTS)
        with pytest.raises(SchemaNotCurrent):
            create_db(u, "migrations")
        assert step_back(u, BEFORE_ACCOUNTS) == HEAD
        dispose(create_db(u, "migrations"))
    assert revision(u) == BEFORE_ACCOUNTS
    after = _contents(u)
    assert len(after["users"]) == 1 and {t: rows for t, rows in after.items() if t not in NEW_TABLES} == before
    assert upgrade(u).after == HEAD and diffs(u) == [] and _contents(u) == after


def test_dropping_the_account_tables_is_refused_while_one_holds_a_row(tmp_path) -> None:
    u = url(tmp_path)
    before = _at_0008_with_people(u)
    upgrade(u)
    _add_account(u)
    with pytest.raises(StepBackRefused, match="hold data .users."):
        step_back(u, BEFORE_ACCOUNTS, drop_empty_tables=True)
    assert revision(u) == HEAD and len(_contents(u)["users"]) == 1
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(T["users"].delete())
    engine.dispose()
    step_back(u, BEFORE_ACCOUNTS, drop_empty_tables=True)
    assert revision(u) == BEFORE_ACCOUNTS and _contents(u) == before
    assert upgrade(u).after == HEAD and diffs(u) == []


def test_a_drop_that_fails_half_way_changes_nothing_and_no_one_writes_meanwhile(tmp_path, monkeypatch) -> None:
    import sqlite3

    from alembic import op

    u = url(tmp_path)
    upgrade(u)
    real, dropped = op.drop_table, []

    def failing(table, **kw):
        if len(dropped) == 3:
            other = sqlite3.connect(tmp_path / u.rsplit("/", 1)[1], timeout=0)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("INSERT INTO users VALUES ('u', 'active', NULL, '', '', 1)")
            other.close()
            raise RuntimeError("the disk failed")
        dropped.append(table)
        real(table, **kw)

    monkeypatch.setattr("alembic.op.drop_table", failing)
    with pytest.raises(StepBackRefused, match="disk failed"):
        step_back(u, BEFORE_ACCOUNTS, drop_empty_tables=True)
    assert len(dropped) == 3 and revision(u) == HEAD and diffs(u) == []


def test_0009_refuses_a_table_of_another_application(tmp_path) -> None:
    u = url(tmp_path)
    _at_0008_with_people(u)
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER, email TEXT)"))
    with pytest.raises(RuntimeError, match="already has a table 'users'"):
        upgrade(u)
    assert revision(u) == BEFORE_ACCOUNTS
    assert not {"user_roles", "user_identities"} & set(inspect(engine).get_table_names())
    engine.dispose()


def test_0009_keeps_an_account_table_with_a_column_of_a_later_version(tmp_path) -> None:
    u = url(tmp_path)
    upgrade(u)
    _add_account(u)
    step_back(u, BEFORE_ACCOUNTS)
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE users ADD COLUMN later TEXT"))
    engine.dispose()
    assert upgrade(u).after == HEAD and len(_contents(u)["users"]) == 1


@pytest.mark.parametrize("to", ["0007_withdraw_orphaned_releases", HEAD, "0010_later", "base"])
def test_stepping_back_is_refused_past_a_revision_that_is_not_additive_or_to_an_unknown_one(tmp_path, to) -> None:
    u = url(tmp_path)
    upgrade(u)
    with pytest.raises(StepBackRefused):
        step_back(u, to)
    assert revision(u) == HEAD


def test_stepping_back_needs_a_database_this_version_knows(tmp_path) -> None:
    u = url(tmp_path)
    dispose(create_db(u))
    with pytest.raises(StepBackRefused, match="no revision"):
        step_back(u, BEFORE_ACCOUNTS)


def test_the_step_back_command(tmp_path, monkeypatch, capsys) -> None:
    from app.storage.migrate import main

    u = url(tmp_path)
    upgrade(u)
    monkeypatch.setenv("TA_DATABASE_URL", u)
    for wrong in (["step-back"], ["upgrade", "--to", BEFORE_ACCOUNTS], ["check", "--drop-empty-tables"]):
        with pytest.raises(SystemExit):
            main(wrong)
    assert main(["step-back", "--to", BEFORE_ACCOUNTS]) == 0
    assert f"stepped back from {HEAD} to {BEFORE_ACCOUNTS}" in capsys.readouterr().out
    assert main(["step-back", "--to", BEFORE_ACCOUNTS]) == 1 and revision(u) == BEFORE_ACCOUNTS


# --- revision 0010: the school of each learner record ----------------------------------------------------------------


def _records(u: str, *schools: str) -> None:
    engine = create_engine(u)
    with engine.begin() as conn:
        for i, school in enumerate(schools):
            conn.execute(T["learner_records"].insert().values(learner_id=f"l{i}", external_id=f"l{i}", tenant_id=school,
                                                              created_at=NOW))
    engine.dispose()


def test_0010_cannot_be_undone_once_two_schools_have_learners(tmp_path) -> None:
    """The version before would let a teacher of one school read a shared learner's work in the other."""
    u = url(tmp_path)
    upgrade(u)
    _records(u, "school-a", "school-a")
    step_back(u, "0009_identity_foundation")
    upgrade(u)
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(text("UPDATE learner_records SET tenant_id = '' WHERE learner_id = 'l1'"))
    engine.dispose()
    for to in ("0009_identity_foundation", BEFORE_ACCOUNTS):
        with pytest.raises(StepBackRefused, match="more than one school"):
            step_back(u, to)
    assert revision(u) == HEAD and len(_contents(u)["learner_records"]) == 2


def test_0010_cannot_be_undone_once_a_record_has_an_id_of_its_own(tmp_path) -> None:
    """The version before would sign its learner in to an empty account."""
    u = url(tmp_path)
    upgrade(u)
    _records(u, "school-a")
    engine = create_engine(u)
    with engine.begin() as conn:
        conn.execute(text("UPDATE learner_records SET external_id = 'ana'"))
    engine.dispose()
    with pytest.raises(StepBackRefused, match="cannot find"):
        step_back(u, "0009_identity_foundation")
    assert revision(u) == HEAD


def test_0010_is_dropped_only_while_empty(tmp_path) -> None:
    u = url(tmp_path)
    upgrade(u)
    _records(u, "school-a")
    with pytest.raises(StepBackRefused, match="holds data"):
        step_back(u, "0009_identity_foundation", drop_empty_tables=True)
    assert len(_contents(u)["learner_records"]) == 1
