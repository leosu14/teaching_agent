"""Issue #59: leaving a class never unlocks a lesson that is not approved.

After a learner leaves (or is removed from) the class that holds their lessons for its teacher's approval:
- an APPROVED lesson (or one with no release) stays readable on every learner route;
- a REJECTED lesson stays refused (409) on every learner route, whatever the roster;
- a lesson still PENDING is WITHDRAWN in the same transaction as the roster change: refused (409) for good, never
  decided by any teacher, never reused, and not a failure of the learner's (its learning cycle is CANCELLED, so a new
  cycle can start at once and asks for a fresh lesson).

Every check here goes through the HTTP API, as the learner or the teacher would, on mock providers; the ids in the
test names refer to the acceptance criteria and test matrix of the #59 implementation plan.
"""

from __future__ import annotations

import asyncio
import threading

import pytest
from sqlalchemy import event, update

from app.api.auth import AUTHOR
from app.schemas.learning_cycle import LearnerPrompt
from app.schemas.common import utcnow
from app.schemas.job import JobStatus
from app.schemas.review import LessonRelease, ReleaseStatus
from app.schemas.task import TaskStatus
from app.storage.orm import LessonReleaseRow
from tests.auth import client_for, drain
from tests.e2e import test_security_api, test_teacher_review_api
from tests.e2e.test_security_api import INTRUDER, NOT_FOUND, TEACHER_ID
from tests.e2e.test_teacher_review_api import drive_to_block, teacher
from tests.learning_cycle_fixtures import CONCEPT, LEARNER, ScriptedLearner

world = test_security_api.world
approval_world = test_teacher_review_api.approval_world

HELD = "this lesson is waiting for your teacher to release it"
REJECTED = "your teacher did not release this lesson"
WITHDRAWN = "this lesson was waiting for a class you have left: start again for a new lesson"
WITHDRAWN_REASON = "lesson withdrawn: the learner left the class before it was approved"


def learner_client(env, auth):
    return client_for(env.container, LEARNER, roles=(AUTHOR,), auth=auth)


def lesson_routes(a, ids: dict, item_id: str, session_id: str | None = None) -> list:
    """Every learner route that serves or acts on the lesson's content."""
    responses = [
        a.get(f"/lessons/{ids['lesson']}/reading"),
        a.get(f"/lessons/{ids['task']}/reading"),
        a.post(f"/lessons/{ids['lesson']}/teaching-session", json={"idempotency_key": f"probe-{item_id}"}),
        a.post(f"/tasks/{ids['task']}/evaluation"),
        a.post(f"/assessment-items/{item_id}/attempts", json={"learner_id": LEARNER, "answer": "hablaba"}),
        a.get(f"/artifacts/{ids['lesson']}/content"),
    ]
    if session_id is not None:
        responses += [
            a.get(f"/teaching-sessions/{session_id}"),
            a.post(f"/teaching-sessions/{session_id}/answers", json={"answer": "hablaba", "client_turn_id": item_id}),
            a.post(f"/teaching-sessions/{session_id}/pause"),
            a.post(f"/teaching-sessions/{session_id}/resume"),
            a.post(f"/teaching-sessions/{session_id}/cancel"),
        ]
    return responses


def add_item(a, ids: dict, item_id: str) -> str:
    item = {"item": {"assessment_item_id": item_id, "lesson_id": ids["task"], "concept_id": CONCEPT,
                     "prompt": "Ayer yo ___ (hablar).", "expected_answer": "hablé", "response_type": "SHORT_TEXT",
                     "language": "es"}}
    r = a.post("/assessment-items", json=item)
    assert r.status_code == 201, r.text
    return item_id


def assert_refused(responses: list, message: str) -> None:
    for r in responses:
        assert r.status_code == 409, (r.request.method, r.request.url, r.status_code, r.text)
        assert r.json() == {"error": "LessonHeld", "detail": message}, (r.request.url, r.text)


def leave(a, ids: dict, auth, how: str) -> None:
    headers = teacher(auth) if how == "removed" else {}
    r = a.delete(f"/classes/{ids['class']}/learners/{LEARNER}", headers=headers)
    assert r.status_code == 204, r.text


def rejoin(a, ids: dict, auth) -> None:
    code = a.post(f"/classes/{ids['class']}/join-code", headers=teacher(auth)).json()["join_code"]
    assert a.post(f"/learners/{LEARNER}/classes", json={"join_code": code}).status_code == 201


def release(env, task_id: str):
    return env.container.lesson_releases.repository.get(task_id)


def decide(a, ids: dict, auth, decision: str, class_id: str | None = None):
    return a.post(f"/classes/{class_id or ids['class']}/lessons/{ids['task']}/{decision}", headers=teacher(auth))


# --- the three states after departure (P1, P2, R1, R2, A1, AC8) ------------------------------------------------------


@pytest.mark.parametrize("how", ["left", "removed"])
def test_a_pending_lesson_is_withdrawn_and_refused_on_every_learner_route_after_departure(approval_world, how) -> None:
    env, ids, auth, _ = approval_world
    with learner_client(env, auth) as a:
        item = add_item(a, ids, "pending-item")
        leave(a, ids, auth, how)
        assert release(env, ids["task"]).status == ReleaseStatus.WITHDRAWN
        assert a.get(f"/tasks/{ids['task']}").json()["release"] == "WITHDRAWN"
        assert_refused(lesson_routes(a, ids, item), WITHDRAWN)
        assert env.container.assessment_service.repository.attempts(item, LEARNER) == []


@pytest.mark.parametrize("how", ["left", "removed"])
def test_a_rejected_lesson_is_refused_on_every_learner_route_after_departure(approval_world, how) -> None:
    env, ids, auth, _ = approval_world
    with learner_client(env, auth) as a:
        item = add_item(a, ids, "rejected-item")
        assert decide(a, ids, auth, "reject").status_code == 200
        leave(a, ids, auth, how)
        assert release(env, ids["task"]).status == ReleaseStatus.REJECTED  # a decision is never rewritten
        assert a.get(f"/tasks/{ids['task']}").json()["release"] == "REJECTED"
        assert_refused(lesson_routes(a, ids, item), REJECTED)


@pytest.mark.parametrize("how", ["left", "removed"])
def test_an_approved_lesson_stays_available_on_every_learner_route_after_departure(approval_world, how) -> None:
    env, ids, auth, _ = approval_world
    with learner_client(env, auth) as a:
        item = add_item(a, ids, "approved-item")
        assert decide(a, ids, auth, "approve").status_code == 200
        leave(a, ids, auth, how)
        assert a.get(f"/tasks/{ids['task']}").json()["release"] == "APPROVED"
        reading, by_task, session, evaluation, attempt, content = lesson_routes(a, ids, item)
        assert reading.status_code == 200 and by_task.status_code == 200
        assert session.status_code == 201, session.text
        assert evaluation.status_code == 202, evaluation.text
        assert attempt.status_code == 201, attempt.text
        assert content.status_code == 404  # a LESSON's bytes are never served, held or not: not a hold (409)
        sid = session.json()["session_id"]
        assert a.get(f"/teaching-sessions/{sid}").status_code == 200
        assert a.post(f"/teaching-sessions/{sid}/pause").status_code == 200
        assert a.post(f"/teaching-sessions/{sid}/resume").status_code == 200


def test_another_learner_gets_the_uniform_404_never_the_hold(approval_world) -> None:
    """X1: a 409 is only ever the lesson's own learner's answer."""
    env, ids, auth, _ = approval_world
    with learner_client(env, auth) as a:
        leave(a, ids, auth, "left")
        other = auth.headers(INTRUDER)
        paths = (f"/lessons/{ids['lesson']}/reading", f"/tasks/{ids['task']}", f"/artifacts/{ids['lesson']}/content")
        for path in paths:
            r = a.get(path, headers=other)
            assert (r.status_code, r.json()) == (404, NOT_FOUND), (path, r.text)


# --- rejoining restores nothing (P3, R3, T2, T5, N2, AC3) -------------------------------------------------------------


def test_rejoining_does_not_revive_a_withdrawn_lesson_and_no_teacher_can_decide_it(approval_world) -> None:
    env, ids, auth, _ = approval_world
    with learner_client(env, auth) as a:
        item = add_item(a, ids, "rejoin-item")
        leave(a, ids, auth, "left")
        rejoin(a, ids, auth)
        assert_refused(lesson_routes(a, ids, item), WITHDRAWN)
        for status in (None, "PENDING", "APPROVED", "REJECTED", "WITHDRAWN"):
            query = f"?status={status}" if status else ""
            listed = a.get(f"/classes/{ids['class']}/lessons{query}", headers=teacher(auth))
            assert listed.status_code == 200 and listed.json() == [], (status, listed.text)
        for decision in ("approve", "reject"):
            r = decide(a, ids, auth, decision)
            assert (r.status_code, r.json()) == (404, NOT_FOUND), r.text
        assert a.get(f"/classes/{ids['class']}/lessons/{ids['task']}", headers=teacher(auth)).status_code == 404
        assert a.get(f"/classes/{ids['class']}/lessons/{ids['task']}/preview", headers=teacher(auth)).status_code \
            == 404
        assert release(env, ids["task"]).status == ReleaseStatus.WITHDRAWN


def test_rejoining_does_not_revive_a_rejected_lesson_and_it_cannot_be_approved(approval_world) -> None:
    env, ids, auth, _ = approval_world
    with learner_client(env, auth) as a:
        item = add_item(a, ids, "rejoin-rejected-item")
        assert decide(a, ids, auth, "reject").status_code == 200
        leave(a, ids, auth, "left")
        rejoin(a, ids, auth)
        assert_refused(lesson_routes(a, ids, item), REJECTED)
        assert decide(a, ids, auth, "approve").status_code == 409
        assert release(env, ids["task"]).status == ReleaseStatus.REJECTED


def test_after_departure_the_former_teacher_cannot_decide_a_pending_lesson(approval_world) -> None:
    """T1: the teacher's access ended with the roster; the lesson stays withdrawn and refused."""
    env, ids, auth, _ = approval_world
    with learner_client(env, auth) as a:
        leave(a, ids, auth, "left")
        for decision in ("approve", "reject"):
            r = decide(a, ids, auth, decision)
            assert (r.status_code, r.json()) == (404, NOT_FOUND), r.text
        assert release(env, ids["task"]).status == ReleaseStatus.WITHDRAWN
        assert a.get(f"/lessons/{ids['lesson']}/reading").status_code == 409


# --- concurrency: one transition wins (T3, T3b, AC2) ----------------------------------------------------------------


def test_a_departure_that_commits_inside_a_teachers_approval_wins_and_nothing_is_released(approval_world) -> None:
    """T3: the approval passed its roster check, then the learner left, then its compare-and-set ran."""
    env, ids, auth, _ = approval_world
    c = env.container
    repo = c.lesson_releases.repository
    real_decide = repo.decide

    def departure_first(task_id, status, **kw):
        c.classes.remove(ids["class"], LEARNER)  # the departure commits between the check and the write
        return real_decide(task_id, status, **kw)

    repo.decide = departure_first
    try:
        with learner_client(env, auth) as a:
            r = decide(a, ids, auth, "approve")
            assert (r.status_code, r.json()) == (404, NOT_FOUND), r.text  # the approval did not land
            assert release(env, ids["task"]).status == ReleaseStatus.WITHDRAWN
            assert a.get(f"/lessons/{ids['lesson']}/reading").status_code == 409
    finally:
        repo.decide = real_decide


def test_an_approval_that_commits_inside_a_departure_wins_and_the_departure_withdraws_nothing(approval_world) -> None:
    """T3b: the departure passed its roster read, then the teacher approved, then the departure committed."""
    env, ids, auth, _ = approval_world
    c = env.container
    roster = c.classes.repository
    real_remove = roster.remove

    def approval_first(class_id, learner_id, at):
        assert c.lesson_releases.repository.decide(ids["task"], ReleaseStatus.APPROVED, at=at, by=TEACHER_ID,
                                                   note=None)
        return real_remove(class_id, learner_id, at)

    roster.remove = approval_first
    try:
        with learner_client(env, auth) as a:
            leave(a, ids, auth, "left")
            assert release(env, ids["task"]).status == ReleaseStatus.APPROVED
            assert a.get(f"/lessons/{ids['lesson']}/reading").status_code == 200
    finally:
        roster.remove = real_remove


def test_departure_and_withdrawal_are_one_transaction(approval_world) -> None:
    """U2 (AC1): when the withdrawal cannot be written, the learner stays on the roster too."""
    env, ids, auth, _ = approval_world
    c = env.container
    engine = c.classes.repository._sessions.kw["bind"]

    def refuse(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE LESSON_RELEASES"):
            raise RuntimeError("the withdrawal failed")

    event.listen(engine, "before_cursor_execute", refuse)
    try:
        with pytest.raises(RuntimeError):
            c.classes.remove(ids["class"], LEARNER)
    finally:
        event.remove(engine, "before_cursor_execute", refuse)
    assert c.classes.member(ids["class"], LEARNER) is not None
    assert release(env, ids["task"]).status == ReleaseStatus.PENDING


# --- the learner's next cycle (P4, R4, F1, N1, T6, AC4, AC5) ----------------------------------------------------------


def test_departure_cancels_the_cycle_on_a_withdrawn_lesson_and_a_fresh_cycle_works(approval_world) -> None:
    env, ids, auth, view = approval_world
    c = env.container
    assert view["status"] == "BLOCKED"
    with learner_client(env, auth) as a:
        leave(a, ids, auth, "left")
        cancelled = a.get(f"/learning-cycles/{ids['cycle']}").json()
        assert cancelled["status"] == "CANCELLED", cancelled  # not FAILED: no failure of the learner's
        events = c.learning_cycle_service.events(ids["cycle"])
        assert [e.data.get("reason") for e in events if e.type == "learning_cycle.cancelled"] == [WITHDRAWN_REASON]
        assert not [e for e in events if e.type == "learning_cycle.failed" and not e.data.get("retryable")]
        assert release(env, ids["task"]).status == ReleaseStatus.WITHDRAWN  # not counted as a rejection
        # a new cycle starts at once and asks for a fresh lesson; nothing holds it (the learner is in no approving
        # class any more), so it reaches the session
        fresh = a.post(f"/learners/{LEARNER}/learning-cycles", json={"idempotency_key": "after-leaving"})
        assert fresh.status_code == 201, fresh.text
        view2 = drive_to_block(a, fresh.json())
        if view2["status"] == "RUNNING":
            view2 = drive_to_block(a, a.post(f"/learning-cycles/{view2['cycle_id']}/resume").json())
        lesson2 = {s["kind"]: s["child_id"] for s in view2["steps"]}["LESSON"]
        assert lesson2 != ids["task"]
        assert view2["status"] == "WAITING" and view2["prompt"]["kind"] == "SESSION_QUESTION", view2
        assert a.get(f"/tasks/{lesson2}").json()["release"] is None
        assert_refused([a.get(f"/lessons/{ids['lesson']}/reading")], WITHDRAWN)  # the old one stays withdrawn


def test_a_withdrawn_lesson_is_not_a_failure_on_the_dashboard_or_in_assessment(approval_world) -> None:
    """N1: the learner is also in a second class (no approval): its teacher sees a cancelled cycle, not a failed one,
    and the learner's progress (mastery, evidence, grades) is exactly what it was before leaving."""
    env, ids, auth, _ = approval_world
    second = teacher(auth, user_id="second-teacher")
    with learner_client(env, auth) as a:
        other = a.post("/classes", json={"name": "Conversation"}, headers=second).json()
        assert a.post(f"/learners/{LEARNER}/classes", json={"join_code": other["join_code"]}).status_code == 201
        progress_before = a.get(f"/learners/{LEARNER}/progress").json()
        leave(a, ids, auth, "left")
        board = a.get(f"/classes/{other['class_id']}/dashboard", headers=second).json()
        [me] = [row for row in board["learners"] if row["learner_id"] == LEARNER]
        assert me["last_cycle_status"] == "CANCELLED" and me["current_cycle_status"] is None, me
        assert a.get(f"/learners/{LEARNER}/progress").json() == progress_before
        assert a.get(f"/classes/{other['class_id']}/uncertain-grades", headers=second).json() == []
        types = {e["type"] for e in a.get(f"/tasks/{ids['task']}/events").json()}
        assert not any(t.startswith(("assessment.", "evaluation.")) for t in types), types


def test_a_rejected_lesson_after_departure_fails_its_cycle_and_is_never_reused(approval_world) -> None:
    """R4: a teacher's rejection stays a rejection (FAILED, not CANCELLED); the next cycle asks for a fresh lesson."""
    env, ids, auth, _ = approval_world
    c = env.container
    with learner_client(env, auth) as a:
        assert decide(a, ids, auth, "reject").status_code == 200
        leave(a, ids, auth, "left")
        failed = a.post(f"/learning-cycles/{ids['cycle']}/resume").json()
        assert failed["status"] == "FAILED" and failed["failure"]["message"] == REJECTED, failed
        goal = c.curriculum_service.goals(LEARNER)[0].goal_id
        assert c.curriculum_service.lesson_for(LEARNER, goal, CONCEPT) is None


def test_with_two_approving_classes_the_next_lesson_is_held_by_the_remaining_one(approval_world) -> None:
    """T6: the learner is in approving classes A (first) and B. Leaving A withdraws A's pending lesson; the fresh
    lesson is held for B's teacher, who approves it; only the fresh lesson becomes readable."""
    env, ids, auth, _ = approval_world
    with learner_client(env, auth) as a:
        b_teacher = teacher(auth, user_id="teacher-b")
        b = a.post("/classes", json={"name": "Class B"}, headers=b_teacher).json()
        assert a.patch(f"/classes/{b['class_id']}", json={"lesson_approval": True}, headers=b_teacher).status_code \
            == 200
        assert a.post(f"/learners/{LEARNER}/classes", json={"join_code": b["join_code"]}).status_code == 201
        assert a.get(f"/classes/{b['class_id']}/lessons", headers=b_teacher).json() == []  # A holds it, not B
        leave(a, ids, auth, "left")
        assert release(env, ids["task"]).status == ReleaseStatus.WITHDRAWN
        fresh = drive_to_block(a, a.post(f"/learners/{LEARNER}/learning-cycles",
                                         json={"idempotency_key": "in-b"}).json())
        if fresh["status"] == "RUNNING":
            fresh = drive_to_block(a, a.post(f"/learning-cycles/{fresh['cycle_id']}/resume").json())
        assert fresh["status"] == "BLOCKED" and fresh["failure"]["kind"] == "APPROVAL", fresh
        lesson2 = {s["kind"]: s["child_id"] for s in fresh["steps"]}["LESSON"]
        [entry] = a.get(f"/classes/{b['class_id']}/lessons?status=PENDING", headers=b_teacher).json()
        assert entry["task_id"] == lesson2
        assert a.post(f"/classes/{b['class_id']}/lessons/{lesson2}/approve", headers=b_teacher).status_code == 200
        assert a.get(f"/lessons/{lesson2}/reading").status_code == 200
        assert a.get(f"/lessons/{ids['task']}/reading").status_code == 409


# --- approved history stays readable (A2 to A5, T4, AC9) -----------------------------------------------------------


def test_an_approved_lesson_stays_readable_after_rejoining_and_after_joining_another_approving_class(
        approval_world) -> None:
    env, ids, auth, _ = approval_world
    with learner_client(env, auth) as a:
        assert decide(a, ids, auth, "approve").status_code == 200
        leave(a, ids, auth, "left")
        rejoin(a, ids, auth)
        assert a.get(f"/lessons/{ids['lesson']}/reading").status_code == 200
        b_teacher = teacher(auth, user_id="teacher-b")
        b = a.post("/classes", json={"name": "Class B"}, headers=b_teacher).json()
        a.patch(f"/classes/{b['class_id']}", json={"lesson_approval": True}, headers=b_teacher)
        assert a.post(f"/learners/{LEARNER}/classes", json={"join_code": b["join_code"]}).status_code == 201
        assert a.get(f"/lessons/{ids['lesson']}/reading").status_code == 200
        assert a.get(f"/classes/{b['class_id']}/lessons", headers=b_teacher).json() == []


def test_a_session_on_an_approved_lesson_carries_on_after_departure(approval_world) -> None:
    """A4: approve, reach the session question, leave, answer: graded as before."""
    env, ids, auth, _ = approval_world
    with learner_client(env, auth) as a:
        assert decide(a, ids, auth, "approve").status_code == 200
        view = a.post(f"/learning-cycles/{ids['cycle']}/resume").json()
        assert view["status"] == "WAITING" and view["prompt"]["kind"] == "SESSION_QUESTION", view
        leave(a, ids, auth, "left")
        response = ScriptedLearner(prefix="a4").respond(LearnerPrompt.model_validate(view["prompt"]))
        r = a.post(f"/learning-cycles/{ids['cycle']}/responses", json=response.model_dump(mode="json",
                                                                                           exclude_none=True))
        assert r.status_code == 200, r.text
        assert r.json()["status"] in ("WAITING", "RUNNING", "COMPLETED"), r.json()


def test_a_lesson_requested_before_approval_applied_stays_readable_after_departure(world) -> None:
    """A5: no release row: released, in or out of the class."""
    env, ids, auth = world
    with client_for(env.container, LEARNER, auth=auth) as a:
        a.patch(f"/classes/{ids['class']}", json={"lesson_approval": True}, headers=teacher(auth))
        assert a.delete(f"/classes/{ids['class']}/learners/{LEARNER}").status_code == 204
        assert a.get(f"/tasks/{ids['task']}").json()["release"] is None
        assert a.get(f"/lessons/{ids['lesson']}/reading").status_code == 200


# --- a session started before its lesson was held (legacy data) -----------------------------------------------------


def test_a_session_whose_lesson_is_held_serves_and_accepts_nothing(approval_world) -> None:
    """A session started under the old rule (left while PENDING, read and started a session, rejoined, rejected) has a
    REJECTED lesson: its reads, answers, pause, resume and cancel are all refused, and no answer is graded."""
    env, ids, auth, _ = approval_world
    c = env.container
    with learner_client(env, auth) as a:
        assert decide(a, ids, auth, "approve").status_code == 200
        started = a.post(f"/lessons/{ids['lesson']}/teaching-session", json={"idempotency_key": "legacy"})
        assert started.status_code == 201, started.text
        sid = started.json()["session_id"]
        engine = c.classes.repository._sessions.kw["bind"]
        with engine.begin() as conn:  # what the old rule could leave behind
            conn.execute(update(LessonReleaseRow).where(LessonReleaseRow.task_id == ids["task"])
                         .values(status=ReleaseStatus.REJECTED.value))
        turns = len(c.teaching_service.turns(sid))
        item = add_item(a, ids, "legacy-item")
        assert_refused(lesson_routes(a, ids, item, session_id=sid), REJECTED)
        assert len(c.teaching_service.turns(sid)) == turns  # nothing was answered or graded


# --- spend (S1, S2, AC6) -------------------------------------------------------------------------------------------


def test_withdrawal_keeps_the_ledger_and_the_fresh_lesson_is_charged_on_its_own(approval_world) -> None:
    """S1: withdrawal neither refunds nor rewrites what the withdrawn lesson cost; the fresh lesson's calls are charged
    on its own task, whose counters hold exactly what its entries charged, and both costs show on their tasks."""
    env, ids, auth, _ = approval_world
    c = env.container
    old = [e.model_dump(mode="json") for e in c.spend.entries(task_id=ids["task"])]
    assert old and sum(e["charged"].get("cost_microusd", 0) for e in old) > 0, "the withdrawn lesson cost something"
    old_scope = f"task:{ids['task']}"
    old_counters = c.spend.totals([old_scope])
    with learner_client(env, auth) as a:
        old_cost = a.get(f"/tasks/{ids['task']}").json()["cost"]
        leave(a, ids, auth, "left")
        assert [e.model_dump(mode="json") for e in c.spend.entries(task_id=ids["task"])] == old
        assert c.spend.totals([old_scope]) == old_counters
        assert a.get(f"/tasks/{ids['task']}").json()["cost"] == old_cost
        fresh = drive_to_block(a, a.post(f"/learners/{LEARNER}/learning-cycles",
                                         json={"idempotency_key": "spend"}).json())
        lesson2 = {s["kind"]: s["child_id"] for s in fresh["steps"]}["LESSON"]
        assert lesson2 != ids["task"]
        new_cost = a.get(f"/tasks/{lesson2}").json()["cost"]
    new = c.spend.entries(task_id=lesson2)
    assert new and all(e.learner_id == LEARNER and e.state.value == "settled" for e in new), new
    assert new_cost["actual_cost_usd"] > 0
    scope = f"task:{lesson2}"
    for metric, totals in c.spend.totals([scope])[scope].items():
        charged = sum(e.charged.get(metric, 0) for e in new if scope in e.scope_keys)
        assert totals.settled == charged and totals.reserved == 0, (metric, totals, charged)
    assert c.spend.totals([old_scope]) == old_counters  # the fresh lesson charged nothing to the withdrawn one


def test_a_lesson_still_being_generated_when_withdrawn_is_stopped_and_costs_nothing_more(approval_world) -> None:
    env, ids, auth, _ = approval_world
    c = env.container
    with learner_client(env, auth) as a:
        queued = a.post("/tasks", json={"request": "Teach me the preterite", "learner_id": LEARNER})
        assert queued.status_code == 202, queued.text
        task_id = queued.json()["task_id"]
        assert release(env, task_id).status == ReleaseStatus.PENDING
        leave(a, ids, auth, "left")
        assert release(env, task_id).status == ReleaseStatus.WITHDRAWN
        drain(c)  # the worker would run it now
        assert a.get(f"/tasks/{task_id}").json()["status"] == "CANCELLED"
        assert c.spend.entries(task_id=task_id) == []


def test_a_lesson_requested_while_its_learner_leaves_is_never_left_pending_for_nobody(approval_world) -> None:
    """The request read the approving class, then the learner left, then it wrote the release: it looks again and,
    with no approving class left, the lesson is not held (it was never owed to the class the learner left)."""
    env, ids, auth, _ = approval_world
    c = env.container
    roster = c.classes.repository
    real_approving = roster.approving_class

    def departure_after_the_read(learner_id):
        found = real_approving(learner_id)
        if found == ids["class"] and roster.member(ids["class"], learner_id) is not None:
            assert roster.remove(ids["class"], learner_id, utcnow()) is not None
        return found

    roster.approving_class = departure_after_the_read
    try:
        with learner_client(env, auth) as a:
            queued = a.post("/tasks", json={"request": "Teach me the preterite", "learner_id": LEARNER})
            assert queued.status_code == 202, queued.text
            task_id = queued.json()["task_id"]
    finally:
        roster.approving_class = real_approving
    assert c.classes.member(ids["class"], LEARNER) is None
    assert release(env, task_id) is None  # no PENDING release that no teacher could ever see or decide
    assert release(env, ids["task"]).status == ReleaseStatus.WITHDRAWN  # the departure withdrew the earlier one


def test_a_release_whose_task_was_never_written_does_not_stop_the_departure(approval_world) -> None:
    env, ids, auth, _ = approval_world
    c = env.container
    orphan = "a-task-never-written"  # sorts before every real task id
    c.lesson_releases.repository.request(LessonRelease(task_id=orphan, learner_id=LEARNER, class_id=ids["class"],
                                                       status=ReleaseStatus.PENDING, requested_at=utcnow()))
    with learner_client(env, auth) as a:
        queued = a.post("/tasks", json={"request": "Teach me the preterite", "learner_id": LEARNER})
        task_id = queued.json()["task_id"]
        leave(a, ids, auth, "left")
        assert {release(env, t).status for t in (orphan, task_id, ids["task"])} == {ReleaseStatus.WITHDRAWN}
        assert a.get(f"/tasks/{task_id}").json()["status"] == "CANCELLED"  # the loop went on past the orphan
        assert a.get(f"/learning-cycles/{ids['cycle']}").json()["status"] == "CANCELLED"


def test_a_lesson_whose_learner_leaves_before_its_task_is_written_never_runs(approval_world) -> None:
    """The release was stored, then the departure withdrew it (no task to stop yet), then the task was written: the
    task is cancelled before it runs, so the withdrawn lesson spends nothing."""
    env, ids, auth, _ = approval_world
    c = env.container
    releases = c.lesson_releases
    real_request = releases.request

    def departure_after_the_release(task_id, learner_id):
        stored = real_request(task_id, learner_id)
        assert c.classes.repository.remove(ids["class"], learner_id, utcnow()) is not None
        return stored

    releases.request = departure_after_the_release
    try:
        with learner_client(env, auth) as a:
            queued = a.post("/tasks", json={"request": "Teach me the preterite", "learner_id": LEARNER})
            assert queued.status_code == 202, queued.text
            task_id = queued.json()["task_id"]
    finally:
        releases.request = real_request
    assert release(env, task_id).status == ReleaseStatus.WITHDRAWN
    drain(c)  # the worker would run it now
    with learner_client(env, auth) as a:
        assert a.get(f"/tasks/{task_id}").json()["status"] == "CANCELLED"
    assert c.spend.entries(task_id=task_id) == []


def test_a_cycle_whose_learner_leaves_while_it_creates_its_lesson_is_cancelled_as_withdrawn(approval_world) -> None:
    """The cycle path of the same race: the departure lands between the lesson's release and its task; the lesson
    task is created cancelled, and the fresh cycle ends CANCELLED with the withdrawal as its reason."""
    env, ids, auth, _ = approval_world
    c = env.container
    releases = c.lesson_releases
    real_request = releases.request
    left = []

    def departure_after_the_release(task_id, learner_id):
        stored = real_request(task_id, learner_id)
        if stored is not None and not left:
            left.append(task_id)
            assert c.classes.repository.remove(stored.class_id, learner_id, utcnow()) is not None
        return stored

    with learner_client(env, auth) as a:
        a.post(f"/learning-cycles/{ids['cycle']}/cancel")  # the fixture's own cycle is out of the way
        releases.request = departure_after_the_release
        try:
            started = a.post(f"/learners/{LEARNER}/learning-cycles", json={"idempotency_key": "racing-departure"})
            assert started.status_code == 201, started.text
            view = drive_to_block(a, started.json())
        finally:
            releases.request = real_request
        assert left, view
        assert view["status"] == "CANCELLED", view
        assert a.get(f"/tasks/{left[0]}").json()["status"] == "CANCELLED"
        events = c.learning_cycle_service.events(view["cycle_id"])
        assert [e.data.get("reason") for e in events if e.type == "learning_cycle.cancelled"] == [WITHDRAWN_REASON]
        assert c.spend.entries(task_id=left[0]) == []


# --- a withdrawn lesson is stopped before its job is queued (issue #99) ----------------------------------------------

LESSON = {"request": "Create a B1 lesson about preterite.", "learner_id": LEARNER}
KEYED = {"Idempotency-Key": "lesson-99"}


class Polling:
    """A worker that claims and runs jobs without a pause on its own thread. `settled()` returns once a whole poll that
    started after the call is over: whatever was claimable at the call has then been claimed and run to a stop."""

    LIMIT = 60.0  # a failsafe only: nothing waits this long unless the worker is broken

    def __init__(self, container) -> None:
        self._worker = container.task_worker
        self._polls = 0
        self._changed = threading.Condition()
        self._stop = False
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=lambda: asyncio.run(self._loop()), name="polling-worker")

    async def _loop(self) -> None:
        try:
            while not self._stop:
                await self._worker.run_once()
                with self._changed:
                    self._polls += 1
                    self._changed.notify_all()
        except BaseException as exc:  # reported by `settled` in the test's thread
            with self._changed:
                self._error = exc
                self._changed.notify_all()

    def settled(self) -> None:
        with self._changed:
            after = self._polls + 2  # the poll under way may have looked before the call: the next one did not
            assert self._changed.wait_for(lambda: self._error is not None or self._polls >= after, self.LIMIT)
        assert self._error is None, self._error

    def __enter__(self) -> Polling:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop = True
        self._thread.join()


def leave_before_the_task_is_written(monkeypatch, env, ids) -> None:
    """The next lesson's release is stored, then its learner leaves: there is no task yet for the departure to stop."""
    releases = env.container.lesson_releases
    real = releases.request

    def request(task_id, learner_id):
        stored = real(task_id, learner_id)
        if env.container.classes.member(ids["class"], learner_id) is not None:
            assert env.container.classes.repository.remove(ids["class"], learner_id, utcnow()) is not None
        return stored

    monkeypatch.setattr(releases, "request", request)


def leave_before_the_enqueue(monkeypatch, env, a, ids, auth) -> None:
    """The learner leaves (the whole route) once the request has checked the release and is about to store the job."""
    service = env.container.task_service
    real = service._enqueue

    def enqueue(*args):
        if env.container.classes.member(ids["class"], LEARNER) is not None:
            leave(a, ids, auth, "left")
        return real(*args)

    monkeypatch.setattr(service, "_enqueue", enqueue)


def count_model_calls(monkeypatch, env) -> list:
    """Every call that reaches the model provider from now on."""
    calls: list = []
    real = env.llm.generate

    async def generate(request):
        calls.append(request)
        return await real(request)

    monkeypatch.setattr(env.llm, "generate", generate)
    return calls


def assert_nothing_ran(env, task_id: str, calls: list) -> None:
    c = env.container
    assert release(env, task_id).status == ReleaseStatus.WITHDRAWN
    assert calls == []
    assert c.spend.entries(task_id=task_id) == []
    assert {"task.planned", "task.started", "node.started"}.isdisjoint(e.type for e in c.task_service.events(task_id))
    assert c.task_service.artifacts(task_id) == []


def test_a_lesson_withdrawn_before_its_enqueue_is_never_queued_under_a_polling_worker(approval_world,
                                                                                      monkeypatch) -> None:
    """#99, test 1: a worker polls all the time and gets a whole poll right after any job is stored. The lesson was
    withdrawn before that, so there is no job for it to claim."""
    env, ids, auth, _ = approval_world
    c = env.container
    calls = count_model_calls(monkeypatch, env)
    leave_before_the_task_is_written(monkeypatch, env, ids)
    with learner_client(env, auth) as a, Polling(c) as polling:
        real = c.task_service._enqueue

        def enqueue(*args):
            job = real(*args)
            polling.settled()
            return job

        monkeypatch.setattr(c.task_service, "_enqueue", enqueue)
        queued = a.post("/tasks", json=LESSON)
        polling.settled()
        assert queued.status_code == 202, queued.text
        task_id = queued.json()["task_id"]
        assert_nothing_ran(env, task_id, calls)
        assert c.task_service.jobs(task_id) == []
        assert (queued.json()["status"], queued.json()["job"]) == ("CANCELLED", None)
        assert (a.get(f"/tasks/{task_id}").json()["status"], a.get(f"/tasks/{task_id}").json()["job"]) \
            == ("CANCELLED", None)


@pytest.mark.parametrize("failure", [RuntimeError("the database is down"), KeyboardInterrupt()],
                         ids=["check-raises", "process-exits"])
def test_a_request_that_ends_at_the_release_check_leaves_nothing_to_run(approval_world, monkeypatch, failure) -> None:
    """#99, test 2: the request ends at its first look at the withdrawn release (the check raises; or the process
    exits there: a BaseException, so no handler of the request runs). Nothing was queued, so no worker can run the
    lesson; a retry under the same key then cancels it."""
    env, ids, auth, _ = approval_world
    c = env.container
    calls = count_model_calls(monkeypatch, env)
    leave_before_the_task_is_written(monkeypatch, env, ids)
    args = {"request": LESSON["request"], "learner_id": LEARNER, "user_id": LEARNER, "idempotency_key": "lesson-99"}
    before = {t.task_id for t in c.task_service.list_for_learner(LEARNER)}

    def held(task_id):
        raise failure

    with monkeypatch.context() as broken:
        broken.setattr(c.lesson_releases, "held", held)
        with pytest.raises(type(failure)):
            c.task_service.enqueue_task(**args)
    [task_id] = {t.task_id for t in c.task_service.list_for_learner(LEARNER)} - before
    drain(c)
    assert_nothing_ran(env, task_id, calls)
    assert c.task_service.jobs(task_id) == []

    task, job = c.task_service.enqueue_task(**args)
    drain(c)
    assert (task.task_id, task.status, job) == (task_id, TaskStatus.CANCELLED, None)
    assert_nothing_ran(env, task_id, calls)


def test_replaying_a_stopped_request_returns_the_same_cancelled_task_and_queues_nothing(approval_world,
                                                                                        monkeypatch) -> None:
    """#99, test 3."""
    env, ids, auth, _ = approval_world
    c = env.container
    calls = count_model_calls(monkeypatch, env)
    leave_before_the_task_is_written(monkeypatch, env, ids)
    with learner_client(env, auth) as a:
        first = a.post("/tasks", json=LESSON, headers=KEYED)
        again = a.post("/tasks", json=LESSON, headers=KEYED)
        assert (first.status_code, again.status_code) == (202, 202), again.text
        assert again.json() == first.json()
        assert (again.json()["status"], again.json()["job"]) == ("CANCELLED", None)
        other = a.post("/tasks", json=LESSON | {"request": "Create a B1 lesson about the future."}, headers=KEYED)
        assert other.status_code == 409, other.text  # the key still belongs to the first request
    task_id = first.json()["task_id"]
    drain(c)
    assert c.task_service.jobs(task_id) == []
    assert_nothing_ran(env, task_id, calls)


@pytest.mark.parametrize("cleanup_fails", [False, True], ids=["settled", "cleanup-fails"])
def test_a_departure_between_the_check_and_the_enqueue_still_cancels_the_lesson(approval_world, monkeypatch,
                                                                              cleanup_fails) -> None:
    """#99, test 4: the check found the lesson PENDING, then the learner left, then the job was stored. The departure
    cancels the task; when that fails (it is only logged) the check after the enqueue does, with its queued job."""
    env, ids, auth, _ = approval_world
    c = env.container
    calls = count_model_calls(monkeypatch, env)
    settled = []

    async def broken(learner_id, task_ids):
        settled.append(task_ids)
        raise RuntimeError("the database is down")

    if cleanup_fails:
        monkeypatch.setattr(c.learning_cycle_service, "settle_withdrawn", broken)
    with learner_client(env, auth) as a:
        leave_before_the_enqueue(monkeypatch, env, a, ids, auth)
        queued = a.post("/tasks", json=LESSON)
        assert queued.status_code == 202, queued.text
        task_id = queued.json()["task_id"]
        assert queued.json()["status"] == "CANCELLED"
        assert c.task_service.get(task_id).status == TaskStatus.CANCELLED  # before any worker looked
        assert bool(settled) == cleanup_fails
        drain(c)
        assert a.get(f"/tasks/{task_id}").json()["status"] == "CANCELLED"
    assert [j.status for j in c.task_service.jobs(task_id)] == [JobStatus.CANCELLED]
    assert_nothing_ran(env, task_id, calls)


@pytest.mark.parametrize("approval", [True, False], ids=["pending", "no-release"])
def test_a_lesson_that_is_not_withdrawn_is_queued_once_per_key_and_runs(approval_world, monkeypatch, approval) -> None:
    """#99, test 5: nothing changes for a lesson waiting for its teacher, or one with no release."""
    env, ids, auth, _ = approval_world
    c = env.container
    calls = count_model_calls(monkeypatch, env)
    with learner_client(env, auth) as a:
        if not approval:
            leave(a, ids, auth, "left")
        first = a.post("/tasks", json=LESSON, headers=KEYED).json()
        again = a.post("/tasks", json=LESSON, headers=KEYED).json()
        task_id = first["task_id"]
        assert (first["status"], first["job"]["status"]) == ("CREATED", "QUEUED")
        assert (again["task_id"], again["job"]) == (task_id, first["job"])
        found = release(env, task_id)
        assert (found.status if found is not None else None) == (ReleaseStatus.PENDING if approval else None)
        drain(c)
        ran = a.get(f"/tasks/{task_id}").json()
        assert (ran["status"], ran["job"]["status"]) == ("COMPLETED", "DONE")
        replayed = a.post("/tasks", json=LESSON, headers=KEYED).json()
        assert (replayed["task_id"], replayed["job"]) == (task_id, ran["job"])
    assert [j.job_id for j in c.task_service.jobs(task_id)] == [first["job"]["job_id"]]
    assert calls and c.spend.entries(task_id=task_id)


# --- a withdrawn lesson is never resumed (issue #96) ------------------------------------------------------------------

STOPPED = ["created", "paused", "failed", "mid-run"]


def stopped_lesson(monkeypatch, env, a, state: str) -> str:
    """A new lesson of the learner in a state `POST /tasks/{id}/resume` continues, with no active job: its request
    ended before the enqueue, it was paused, its model call failed, or the process running it was killed."""
    c = env.container
    before = {t.task_id for t in c.task_service.list_for_learner(LEARNER)}
    args = {"request": LESSON["request"], "learner_id": LEARNER, "user_id": LEARNER}
    with monkeypatch.context() as broken:
        if state == "created":
            def held(task_id):
                raise RuntimeError("the database is down")

            broken.setattr(c.lesson_releases, "held", held)
            with pytest.raises(RuntimeError):
                c.task_service.enqueue_task(**args)
        elif state == "paused":
            queued = a.post("/tasks", json=LESSON).json()
            assert a.post(f"/tasks/{queued['task_id']}/pause").json()["status"] == "PAUSED"
            drain(c)
        else:
            async def generate(request):
                raise asyncio.CancelledError() if state == "mid-run" else RuntimeError("the model is down")

            broken.setattr(env.llm, "generate", generate)
            if state == "failed":
                a.post("/tasks", json=LESSON)
                drain(c)
            else:
                with pytest.raises(asyncio.CancelledError):
                    asyncio.run(c.task_service.create_and_run(**args))
    [task_id] = {t.task_id for t in c.task_service.list_for_learner(LEARNER)} - before
    expected = {"created": TaskStatus.CREATED, "paused": TaskStatus.PAUSED, "failed": TaskStatus.FAILED,
                "mid-run": TaskStatus.PLANNING}
    assert c.task_service.get(task_id).status == expected[state]
    assert all(j.status not in (JobStatus.QUEUED, JobStatus.RUNNING) for j in c.task_service.jobs(task_id))
    return task_id


def break_the_cleanup(monkeypatch, env) -> None:
    """The departure commits, but stopping its lessons fails (that is only logged)."""
    async def broken(learner_id, task_ids):
        raise RuntimeError("the database is down")

    monkeypatch.setattr(env.container.learning_cycle_service, "settle_withdrawn", broken)


def record(env, task_id: str) -> tuple:
    """Everything a run of the task would add to."""
    c = env.container
    return (c.task_service.get(task_id), c.task_service.jobs(task_id), c.spend.entries(task_id=task_id),
            c.task_service.events(task_id), c.task_service.artifacts(task_id))


@pytest.mark.parametrize("state", STOPPED)
def test_a_withdrawn_lesson_is_never_resumed(approval_world, monkeypatch, state) -> None:
    """The regression found in the review of PR #100: the lesson was withdrawn but its task was left resumable, and
    `POST /tasks/{id}/resume` queued it and generated the whole lesson. Refused now, before a job exists. In
    "mid-run" the departure's cleanup works: it can only ask a task that looks like it is running to stop, and a
    resume used to clear that request."""
    env, ids, auth, _ = approval_world
    c = env.container
    with learner_client(env, auth) as a:
        task_id = stopped_lesson(monkeypatch, env, a, state)
        if state != "mid-run":
            break_the_cleanup(monkeypatch, env)
        leave(a, ids, auth, "left")
        assert release(env, task_id).status == ReleaseStatus.WITHDRAWN
        calls = count_model_calls(monkeypatch, env)
        before = record(env, task_id)
        assert_refused([a.post(f"/tasks/{task_id}/resume"), a.post(f"/tasks/{task_id}/resume")], WITHDRAWN)
        rejoin(a, ids, auth)  # does not revive it
        assert_refused([a.post(f"/tasks/{task_id}/resume")], WITHDRAWN)
        drain(c)
    assert calls == []
    assert record(env, task_id) == before


@pytest.mark.parametrize("cleanup_fails", [False, True], ids=["settled", "cleanup-fails"])
def test_a_departure_between_the_resume_check_and_its_enqueue_stops_the_lesson(approval_world, monkeypatch,
                                                                             cleanup_fails) -> None:
    """The check found the lesson PENDING, then the learner left, then the job was stored: the check after the enqueue
    cancels the job (and the task, when the departure's cleanup did not) and refuses the resume."""
    env, ids, auth, _ = approval_world
    c = env.container
    with learner_client(env, auth) as a:
        task_id = stopped_lesson(monkeypatch, env, a, "created")
        calls = count_model_calls(monkeypatch, env)
        if cleanup_fails:
            break_the_cleanup(monkeypatch, env)
        leave_before_the_enqueue(monkeypatch, env, a, ids, auth)
        assert_refused([a.post(f"/tasks/{task_id}/resume")], WITHDRAWN)
    assert c.task_service.get(task_id).status == TaskStatus.CANCELLED  # before any worker looked
    assert [j.status for j in c.task_service.jobs(task_id)] == [JobStatus.CANCELLED]
    drain(c)
    assert_nothing_ran(env, task_id, calls)


@pytest.mark.parametrize("approval", [True, False], ids=["pending", "no-release"])
@pytest.mark.parametrize("state", STOPPED)
def test_a_lesson_that_is_not_withdrawn_resumes_once_and_completes(approval_world, monkeypatch, state,
                                                                  approval) -> None:
    """Nothing changes for a lesson waiting for its teacher, or one with no release: one RESUME job, however often it
    is asked for while queued, and the lesson is generated."""
    env, ids, auth, _ = approval_world
    c = env.container
    with learner_client(env, auth) as a:
        if not approval:
            leave(a, ids, auth, "left")
        task_id = stopped_lesson(monkeypatch, env, a, state)
        found = release(env, task_id)
        assert (found.status if found is not None else None) == (ReleaseStatus.PENDING if approval else None)
        earlier = {j.job_id for j in c.task_service.jobs(task_id)}
        first, again = a.post(f"/tasks/{task_id}/resume"), a.post(f"/tasks/{task_id}/resume")
        assert (first.status_code, again.status_code) == (202, 202), again.text
        assert (first.json()["job"]["kind"], first.json()["job"]["status"]) == ("RESUME", "QUEUED")
        assert again.json()["job"] == first.json()["job"]
        drain(c)
        ran = a.get(f"/tasks/{task_id}").json()
        assert (ran["status"], ran["job"]["status"]) == ("COMPLETED", "DONE")
        assert a.post(f"/tasks/{task_id}/resume").json()["error"] == "InvalidTransition"  # as before
    assert {j.job_id for j in c.task_service.jobs(task_id)} - earlier == {first.json()["job"]["job_id"]}
    assert c.spend.entries(task_id=task_id)
