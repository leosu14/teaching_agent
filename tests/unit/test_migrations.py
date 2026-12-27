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
    check,
    current_revision,
    head_revision,
    schema_differences,
    upgrade,
)
from app.storage.orm import Base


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


HEAD = "0008_spend_idempotency_index"  # the newest revision: finding a clip's earlier submissions (#96)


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
