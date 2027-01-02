"""Learner records on PostgreSQL, where claims, joins and roster reads of several schools really run at once. Opt-in
like the other PostgreSQL tests (TA_TEST_POSTGRES_URL)."""

from __future__ import annotations

import os
import threading

import pytest
from sqlalchemy import delete, text
from sqlalchemy.exc import DBAPIError

from app.schemas.classroom import Classroom
from app.schemas.common import new_id, utcnow
from app.schemas.learner import LearnerProfile
from app.schemas.learner_record import RecordUnavailable
from app.storage.db import create_db, dispose
from app.storage.inventory import read_only_sessions
from app.storage.learner_records import SqlLearnerRecordRepository, deletion_lock_key
from app.storage.migrate import upgrade
from app.storage.orm import LearnerRecordRow, LearnerRow
from app.storage.repositories import SqlClassRepository, SqlLearnerDataRepository, SqlLearnerRepository

pytestmark = pytest.mark.skipif(not os.environ.get("TA_TEST_POSTGRES_URL"),
                                reason="set TA_TEST_POSTGRES_URL to run the PostgreSQL school isolation tests")
SCHOOLS = [None, "a", "b", "c", "d", "e"]


@pytest.fixture
def sessions(fresh_db):
    upgrade(fresh_db)
    factory = create_db(fresh_db, "migrations")
    yield factory
    dispose(factory)


def together(calls) -> list:
    barrier, out = threading.Barrier(len(calls)), [None] * len(calls)

    def run(i, call) -> None:
        barrier.wait()
        try:
            out[i] = call()
        except Exception as exc:  # noqa: BLE001 - the test looks at it
            out[i] = exc

    threads = [threading.Thread(target=run, args=x) for x in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def test_every_school_gets_a_record_of_its_own(sessions) -> None:
    """Claims of one new sign-in id by all schools at once, and by the personal sign-in."""
    records = SqlLearnerRecordRepository(sessions)
    for round_ in range(15):
        learner = f"l{round_}"
        ids = [next(iter(records.resolve([learner], t))) for t in SCHOOLS]
        got = together([lambda t=t, i=i: records.claim(i, learner, t) for t, i in zip(SCHOOLS, ids) for _ in range(2)])
        assert got == [None] * len(got)
        assert len(set(ids)) == len(SCHOOLS) and ids[0] == learner
        assert [records.resolve([learner], t) for t in SCHOOLS] == [{i: learner} for i in ids]
        for t, own in zip(SCHOOLS, ids):
            for i in set(ids) - {own}:
                with pytest.raises(RecordUnavailable):
                    records.claim(i, learner, t)


def test_an_operators_assignment_racing_with_a_personal_change(sessions) -> None:
    records = SqlLearnerRecordRepository(sessions)
    for round_ in range(15):
        learner = f"l{round_}"
        got = together([lambda: records.claim(learner, learner, None), lambda: records.assign({learner: "a"})])
        assert sum(isinstance(x, RecordUnavailable) for x in got) == 1, got
        personal = isinstance(got[1], RecordUnavailable)
        assert records.resolve([learner], None if personal else "a") == {learner: learner}
        assert learner not in records.resolve([learner], "a" if personal else None)


def test_a_deletion_never_frees_a_schools_id(sessions) -> None:
    records, data = SqlLearnerRecordRepository(sessions), SqlLearnerDataRepository(sessions)
    for round_ in range(10):
        learner = f"l{round_}"
        records.assign({learner: "a"})
        got = together([lambda: data._erase(learner), lambda: records.claim(learner, learner, None),
                        lambda: records.claim(learner, learner, "b"), lambda: records.claim(learner, learner, "a")])
        assert [isinstance(x, RecordUnavailable) for x in got] == [False, True, True, False], got
        assert records.school(learner) == "a"


def test_joins_racing_with_claims_never_cross_schools(sessions) -> None:
    records, classes = SqlLearnerRecordRepository(sessions), SqlClassRepository(sessions)
    for t in SCHOOLS:
        classes.create(Classroom(class_id=f"cls-{t}", name="x", teacher_id="t", tenant_id=t, created_at=utcnow()),
                       f"code-{t}")
    for _ in range(15):
        person = new_id("l")
        ids = {t: next(iter(records.resolve([person], t))) for t in SCHOOLS}

        def enter(t, record, person=person):
            try:
                records.claim(record, person, t)
            finally:
                classes.join(f"code-{t}", record, utcnow(), t)

        # each school's sign-in with its own record, and with the next school's
        together([lambda t=t, i=i: enter(t, i) for n, t in enumerate(SCHOOLS)
                  for i in (ids[t], ids[SCHOOLS[n - 1]])])
        for t in SCHOOLS:
            assert [s for s in SCHOOLS if classes.member(f"cls-{s}", ids[t]) is not None] == [t]
            assert [s for s in SCHOOLS if classes.teaches("t", s, ids[t])] == [t]


def test_counting_cannot_write(fresh_db) -> None:
    upgrade(fresh_db)
    with read_only_sessions(fresh_db, "learner_records") as readers:
        assert SqlLearnerRecordRepository(readers).counts() == (0, 0, 0)
        with pytest.raises(DBAPIError, match="read-only"):
            SqlLearnerRecordRepository(readers).assign({"x": "a"})


def test_a_save_racing_with_a_deletion_leaves_data_and_record_together(sessions) -> None:
    records, data, learners = SqlLearnerRecordRepository(sessions), SqlLearnerDataRepository(sessions), \
        SqlLearnerRepository(sessions)
    for round_ in range(25):
        learner = f"l{round_}"

        def save(learner=learner):
            records.claim(learner, learner, None)
            learners.save(LearnerProfile(learner_id=learner, display_name="x"))
            records.confirm(learner, learner, None)

        assert together([save, lambda: data._erase(learner)])[0] is None
        with sessions() as s:
            assert (s.get(LearnerRow, learner) is None) == (s.get(LearnerRecordRow, learner) is None)


def test_confirm_waits_for_a_deletion_that_has_started(sessions) -> None:
    """The row is still visible while the deletion runs; confirm must not trust it."""
    records, learners = SqlLearnerRecordRepository(sessions), SqlLearnerRepository(sessions)
    records.claim("ana", "ana", None)
    done = threading.Event()

    def confirm() -> None:
        records.confirm("ana", "ana", None)
        done.set()

    with sessions.begin() as s:  # a deletion before its commit; the profile is saved after it has looked
        s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": deletion_lock_key("ana")})
        s.execute(delete(LearnerRecordRow))
        learners.save(LearnerProfile(learner_id="ana", display_name="x"))
        thread = threading.Thread(target=confirm)
        thread.start()
        assert not done.wait(0.5)
    thread.join(10)
    with sessions() as s:
        assert done.is_set() and s.get(LearnerRecordRow, "ana") is not None
