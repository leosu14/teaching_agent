"""Learner records and the operator's command that assigns existing learners to schools."""

from __future__ import annotations

import pytest
from sqlalchemy import insert, inspect

from app.schemas.learner_record import PERSONAL, RecordUnavailable, derived_record_id
from app.services.learner_schools import LearnerRecordService, main
from app.storage.db import create_db, dispose
from app.storage.inventory import read_only
from app.storage.learner_records import SqlLearnerRecordRepository
from app.storage.migrate import step_back, upgrade
from tests.identity_fixtures import NOW, T, add_existing_people, contents


@pytest.fixture
def url(tmp_path) -> str:
    return f"sqlite:///{tmp_path / 'db.sqlite'}"


@pytest.fixture
def sessions(url):
    factory = create_db(url)
    yield factory
    dispose(factory)


@pytest.fixture
def service(sessions) -> LearnerRecordService:
    return LearnerRecordService(SqlLearnerRecordRepository(sessions))


def test_a_record_has_one_school_for_good(service) -> None:
    in_a, in_b = derived_record_id("ana", "a"), derived_record_id("ana", "b")
    assert service.resolve(["ana"], "a") == {in_a: "ana"} and service.resolve(["ana"], None) == {"ana": "ana"}
    for _ in range(2):
        service.claim(in_a, "ana", "a")
    assert service.resolve(["ana"], "b") == {in_b: "ana"}
    service.claim(in_b, "ana", "b")
    service.claim("ana", "ana", None)
    for learner_id, external_id, tenant in (("ana", "ana", "b"), (in_a, "ana", None), (in_b, "ana", "a"),
                                            (in_b, in_b, "c"), (derived_record_id("x", "c"), "ana", "c"),
                                            ("somebody", "ana", "c"), ("new", "new", "c")):
        with pytest.raises(RecordUnavailable):
            service.claim(learner_id, external_id, tenant)


def run(monkeypatch, capsys, url, *args) -> tuple[int, str]:
    monkeypatch.setenv("TA_DATABASE_URL", url)
    code = main(list(args))
    return code, capsys.readouterr().out


def test_the_command_counts_and_writes_only_with_apply(url, sessions, service, monkeypatch, capsys) -> None:
    with sessions.begin() as s:
        add_existing_people(s.connection())
    with sessions() as s:
        before = contents(s.connection())
    code, out = run(monkeypatch, capsys, url, "--one-school")
    assert code == 0 and "nothing written" in out and "Secret" not in out and "ghost" not in out
    assert "no class names them: 2" in out and "one school: 1" in out and "classes only: 1" in out
    assert "several schools, or a school and an independent teacher: 2" in out
    with sessions() as s:
        assert contents(s.connection()) == before
    assert "mix: (independent), school-a" in run(monkeypatch, capsys, url, "--list")[1]
    assert run(monkeypatch, capsys, url, "--one-school", "--apply")[0] == 0
    code, out = run(monkeypatch, capsys, url, "--no-class", "school-a", "--learner", "mix=school-a", "--learner",
                    "both=", "--apply")
    assert code == 0 and "assigned: 4" in out and "independent teacher: 0" in out
    with sessions() as s:
        after = contents(s.connection())
        found = {i: t for i, _, t, _ in after.pop("learner_records")}
    before.pop("learner_records")
    assert after == before  # no existing row changed
    assert found == {"one": "school-a", "ind": PERSONAL, "alone": "school-a", "ghost": "school-a", "mix": "school-a",
                     "both": PERSONAL}


def test_an_assignment_is_final_and_all_or_none(url, sessions, service, monkeypatch, capsys) -> None:
    with sessions.begin() as s:
        add_existing_people(s.connection())
    service.assign(one_school=True, apply=True)
    for wrong in ("one=school-b", "nobody=school-a"):
        code, out = run(monkeypatch, capsys, url, "--no-class", "school-a", "--learner", wrong, "--apply")
        assert code == 2 and "nothing was written" in out
    assert service.resolve(["one"], "school-a") == {"one": "one"} and service.resolve(["alone"], "school-a") == {}


def test_a_class_left_long_ago_still_counts(sessions, service) -> None:
    """A learner only on school B's roster now, with a lesson review of school A: not one school's."""
    with sessions.begin() as s:
        conn = s.connection()
        add_existing_people(conn)
        conn.execute(insert(T["lesson_releases"]).values(task_id="t9", learner_id="one", class_id="b",
                                                         status="APPROVED", requested_at=NOW))
        conn.execute(insert(T["lesson_releases"]).values(task_id="t8", learner_id="ind", class_id="b",
                                                         status="APPROVED", requested_at=NOW))
    service.assign(one_school=True, apply=True)
    found = {u.learner_id: u.schools for u in service.unassigned()}
    assert found["one"] == ["school-a", "school-b"] and found["ind"] == [PERSONAL, "school-b"]
    assert service.resolve(["ind"], None) == {}


def test_counting_creates_and_changes_nothing(tmp_path, monkeypatch, capsys) -> None:
    missing = tmp_path / "typo.sqlite"
    assert run(monkeypatch, capsys, f"sqlite:///{missing}")[0] == 3 and not missing.exists()
    url = f"sqlite:///{tmp_path / 'older.sqlite'}"
    upgrade(url)
    step_back(url, "0009_identity_foundation", drop_empty_tables=True)
    for options in ((), ("--one-school", "--apply")):
        code, out = run(monkeypatch, capsys, url, *options)
        assert code == 2 and "learner_records" in out and "migrate" in out
    with read_only(url) as conn:
        assert "learner_records" not in inspect(conn).get_table_names()


def test_bad_options_are_refused_before_anything_is_read(url, sessions, monkeypatch, capsys) -> None:
    for options in (("--learner", "a=x", "--learner", "a=y"), ("--learner", "a=" + "s" * 129), ("--no-class", " a")):
        with pytest.raises(SystemExit) as refused:
            run(monkeypatch, capsys, url, *options, "--apply")
        assert refused.value.code == 2


def test_a_learner_with_a_record_in_the_school_is_not_given_another(url, sessions, service, monkeypatch, capsys) -> None:
    with sessions.begin() as s:
        add_existing_people(s.connection())
        s.execute(insert(T["learner_records"]).values(learner_id=derived_record_id("alone", "school-a"),
                                                      external_id="alone", tenant_id="school-a", created_at=NOW))
    assert service.assign(no_class="school-a", apply=True).assigned_now == 1  # the other one
    assert "alone" in {u.learner_id for u in service.unassigned()}
    assert run(monkeypatch, capsys, url, "--learner", "alone=school-a", "--apply")[0] == 2


def test_a_personal_record_cannot_be_claimed_over_a_schools_class(sessions, service) -> None:
    with sessions.begin() as s:
        add_existing_people(s.connection())
    with pytest.raises(RecordUnavailable):
        service.claim("one", "one", None)
    service.claim("ind", "ind", None)


def test_a_computed_id_without_its_row_belongs_to_nobody(sessions, service) -> None:
    record = derived_record_id("ana", "a")
    with sessions.begin() as s:
        add_existing_people(s.connection())
        s.execute(T["class_members"].update().where(T["class_members"].c.learner_id == "one").values(learner_id=record))
    repo = SqlLearnerRecordRepository(sessions)
    assert repo.school(record) == record and repo.school("nobody") == PERSONAL
    assert record not in {u.learner_id for u in service.unassigned()}


def test_apply_on_an_older_schema_says_what_to_do(tmp_path, monkeypatch, capsys) -> None:
    url = f"sqlite:///{tmp_path / 'db.sqlite'}"
    upgrade(url)
    step_back(url, "0009_identity_foundation")  # the table is there, the revision is not
    monkeypatch.setenv("TA_DATABASE_SCHEMA", "migrations")
    code, out = run(monkeypatch, capsys, url, "--apply")
    assert code == 2 and "UNREACHABLE" not in out and "PROBLEM" in out


def _store_before(monkeypatch, statement: int, store) -> None:
    """Call `store` once, just before the n-th look at who holds the plain id."""
    look, seen = SqlLearnerRecordRepository._holder, []

    def holder(s, external_id):
        seen.append(external_id)
        if len(seen) == statement:
            store()
        return look(s, external_id)

    monkeypatch.setattr(SqlLearnerRecordRepository, "_holder", staticmethod(holder))


def test_a_personal_record_stored_while_it_is_looked_up_is_found(sessions, service, monkeypatch) -> None:
    _store_before(monkeypatch, 1, lambda: service.claim("ana", "ana", None))
    assert service.resolve(["ana"], None) == {"ana": "ana"}


def test_a_personal_record_stored_meanwhile_does_not_shut_out_a_school(sessions, service, monkeypatch) -> None:
    from app.storage import learner_records

    has_data = learner_records._has_data

    def stored_first(s, learner_id):
        monkeypatch.setattr(learner_records, "_has_data", has_data)
        service.claim("ana", "ana", None)
        with sessions.begin() as other:
            other.execute(insert(T["learners"]).values(learner_id="ana", version=1, updated_at=NOW, body="{}"))
        return True  # what the look at the data sees now

    monkeypatch.setattr(learner_records, "_has_data", stored_first)
    assert service.resolve(["ana"], "a") == {derived_record_id("ana", "a"): "ana"}
