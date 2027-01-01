"""Learner records and the operator's command that assigns existing learners to schools."""

from __future__ import annotations

import pytest
from sqlalchemy import insert

from app.schemas.learner_record import PERSONAL, RecordUnavailable, derived_record_id
from app.services.learner_schools import LearnerRecordService, main
from app.storage.db import create_db, dispose
from app.storage.learner_records import SqlLearnerRecordRepository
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
    service.claim("ana", "ana", "a")
    service.claim("ana", "ana", "a")
    assert service.resolve(["ana"], "a") == {"ana": "ana"}
    other = derived_record_id("ana", "b")
    assert service.resolve(["ana"], "b") == {other: "ana"}
    service.claim(other, "ana", "b")
    for learner_id, external_id, tenant in (("ana", "ana", "b"), ("ana", "ana", None), (other, "ana", "a"),
                                            (other, other, "c"), (derived_record_id("x", "c"), "ana", "c"),
                                            ("somebody", "ana", "c")):
        with pytest.raises(RecordUnavailable):
            service.claim(learner_id, external_id, tenant)


def test_no_school_is_not_any_school(service) -> None:
    service.claim("ana", "ana", None)
    assert service.resolve(["ana"], None) == {"ana": "ana"}
    assert service.resolve(["ana"], "a") == {derived_record_id("ana", "a"): "ana"}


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
