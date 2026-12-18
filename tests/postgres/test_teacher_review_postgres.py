"""Teacher review on PostgreSQL (Important item 2). Opt-in like the other PostgreSQL tests: skipped unless
TA_TEST_POSTGRES_URL names a database the test may write to.

SQLite serializes writers, so it cannot show what happens when they really race. Here: racing decisions on one
lesson release (approve against reject, from many threads) leave exactly one winner and a final status that is that
winner's; racing requests for one lesson task store one release; racing overrides of one attempt store one override.
Every run uses fresh ids, so the database can be reused."""

from __future__ import annotations

import os
import threading

import pytest
from sqlalchemy import text

from app.schemas.common import new_id, utcnow
from app.schemas.review import GradeOverride, LessonRelease, ReleaseStatus
from app.storage.db import create_db, dispose
from app.storage.repositories import SqlClassRepository, SqlGradeOverrideRepository, SqlLessonReleaseRepository

URL = os.environ.get("TA_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set TA_TEST_POSTGRES_URL to run the PostgreSQL review tests")
THREADS = 8


@pytest.fixture
def sessions():
    factory = create_db(URL)
    yield factory
    dispose(factory)


def race(n: int, fn) -> tuple[list, list]:
    results, errors = [], []
    start = threading.Barrier(n)

    def run(i: int) -> None:
        try:
            start.wait()
            results.append(fn(i))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results, errors


def enroll(sessions, class_id: str, learner_id: str) -> None:
    """An approving class with the learner on its roster: a release is only stored for a member (issue #59)."""
    with sessions.begin() as s:
        s.execute(text("INSERT INTO classes (class_id, teacher_id, tenant_id, name, join_code_hash, created_at, "
                       "lesson_approval) VALUES (:c, 't', NULL, 'A', :h, now(), true)"),
                  {"c": class_id, "h": class_id})
        s.execute(text("INSERT INTO class_members (class_id, learner_id, joined_at) VALUES (:c, :l, now())"),
                  {"c": class_id, "l": learner_id})


def pending(sessions, task_id: str) -> LessonRelease:
    release = LessonRelease(task_id=task_id, learner_id=new_id("l"), class_id=new_id("cls"),
                            status=ReleaseStatus.PENDING, requested_at=utcnow())
    enroll(sessions, release.class_id, release.learner_id)
    return release


def test_racing_decisions_leave_exactly_one_winner(sessions) -> None:
    repo = SqlLessonReleaseRepository(sessions)
    for _ in range(5):
        task_id = new_id("task")
        repo.request(pending(sessions, task_id))
        wanted = {i: (ReleaseStatus.APPROVED if i % 2 else ReleaseStatus.REJECTED) for i in range(THREADS)}
        results, errors = race(THREADS, lambda i: (i, repo.decide(task_id, wanted[i], at=utcnow(), by=f"t{i}",
                                                                   note=None)))
        assert errors == []
        winners = [i for i, won in results if won]
        assert len(winners) == 1
        stored = repo.get(task_id)
        assert stored.status == wanted[winners[0]] and stored.decided_by == f"t{winners[0]}"


def test_racing_requests_store_one_release(sessions) -> None:
    repo = SqlLessonReleaseRepository(sessions)
    task_id = new_id("task")
    first = pending(sessions, task_id)
    others = {i: new_id(f"cls{i}") for i in range(1, THREADS)}
    for class_id in others.values():
        enroll(sessions, class_id, first.learner_id)
    results, errors = race(THREADS, lambda i: repo.request(first if i == 0 else first.model_copy(
        update={"class_id": others[i]})))
    assert errors == []
    assert len({r.class_id for r in results}) == 1  # every caller got the one stored release
    assert repo.get(task_id).class_id == results[0].class_id


def test_racing_overrides_store_one(sessions) -> None:
    repo = SqlGradeOverrideRepository(sessions)
    attempt_id = new_id("att")

    def override(i: int):
        return repo.save(GradeOverride(attempt_id=attempt_id, learner_id="l", class_id="c", teacher_id=f"t{i}",
                                       outcome="CORRECT" if i % 2 else "INCORRECT", evidence_id="ev",
                                       created_at=utcnow()))

    results, errors = race(THREADS, override)
    assert errors == []
    assert sum(created for _, created in results) == 1
    assert len({stored.teacher_id for stored, _ in results}) == 1


def test_a_departure_racing_decisions_leaves_exactly_one_transition(sessions) -> None:
    """Issue #59: the learner's departure (which withdraws the PENDING release in its own transaction) races teachers'
    approve and reject. Exactly one of them moves the release; a decision never lands on a withdrawn release, and a
    departure never rewrites a decision."""
    repo, classes = SqlLessonReleaseRepository(sessions), SqlClassRepository(sessions)
    for _ in range(10):
        class_id, learner_id, task_id = new_id("cls"), new_id("l"), new_id("task")
        enroll(sessions, class_id, learner_id)
        repo.request(LessonRelease(task_id=task_id, learner_id=learner_id, class_id=class_id,
                                   status=ReleaseStatus.PENDING, requested_at=utcnow()))

        def act(i: int):
            if i == 0:
                return "left", classes.remove(class_id, learner_id, utcnow())
            status = ReleaseStatus.APPROVED if i % 2 else ReleaseStatus.REJECTED
            return status, repo.decide(task_id, status, at=utcnow(), by=f"t{i}", note=None)

        results, errors = race(THREADS, act)
        assert errors == []
        withdrew = [r for kind, r in results if kind == "left"][0]
        decided = [kind for kind, won in results if kind != "left" and won]
        stored = repo.get(task_id).status
        assert classes.member(class_id, learner_id) is None  # the departure itself always succeeds
        if withdrew == [task_id]:
            assert decided == [] and stored == ReleaseStatus.WITHDRAWN
        else:
            assert withdrew == [] and len(decided) == 1 and stored == decided[0]
