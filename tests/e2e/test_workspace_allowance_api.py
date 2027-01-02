"""A teacher's workspace allowance over HTTP (TA_PLANS_ENABLED=true): a real class, its assignment and its students'
learning cycles. What is assigned is paid by the class's teacher, once per lesson and once per student action; no one
can name another payer, and a student sees nothing of the teacher's plan."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.api.auth import TEACHER
from app.runtime.workflows.lesson_generation import FOCUS_KEY, GOAL_KEY
from app.schemas.common import utcnow
from app.schemas.learner import LearnerProfileInput
from app.schemas.learning_cycle import LearnerPrompt
from app.schemas.lesson import LessonRequest
from app.schemas.plans import UsageState
from app.services.curriculum import LESSON_CAPABILITIES
from app.services.plans import Charge
from app.storage.orm import SpendCounterRow
from tests.auth import TestAuth, client_for, settle
from tests.e2e.test_class_assignments_api import assignment_body
from tests.e2e.test_get_purity import Writes
from tests.learning_cycle_fixtures import ScriptedLearner
from tests.plan_fixtures import plans_file

ANA, BEN = "ana", "ben"


class World:
    def __init__(self, container) -> None:
        self.c, self.auth = container, TestAuth()

    def teacher(self, user_id: str = "tom", **kw) -> dict:
        return self.auth.headers(user_id=user_id, roles=(TEACHER,), **kw)

    def student(self, who: str, **kw):
        return client_for(self.c, who, user_id=who, auth=self.auth, **kw)

    def a_class(self, a, *students: str, teacher: str = "tom", assign: bool = True) -> str:
        made = a.post("/classes", json={"name": f"{teacher}'s class"}, headers=self.teacher(teacher)).json()
        for s in students:
            assert a.post(f"/learners/{s}/classes", json={"join_code": made["join_code"]},
                          headers=self.auth.headers(s, user_id=s)).status_code == 201
        if assign:
            assert a.post(f"/classes/{made['class_id']}/assignments", headers=self.teacher(teacher),
                          json=assignment_body(utcnow() + timedelta(days=7))).status_code == 201
        return made["class_id"]

    def pool(self, a, teacher: str = "tom") -> dict[str, int]:
        plan = a.get("/me/plan", headers=self.teacher(teacher)).json()
        return {x["key"]: x["used"] + x["reserved"] for x in plan["allowances"]}


@pytest.fixture
def world(cycle_env_at, tmp_path):
    def build(**limits) -> World:
        env = cycle_env_at("base", plans_enabled=True, plans_file=plans_file(tmp_path, **limits))
        for who in (ANA, BEN):
            env.container.learner_service.upsert(who, LearnerProfileInput(display_name=who.title()))
        return World(env.container)

    return build


def start(client, who: str, key: str = "c1"):
    return client.post(f"/learners/{who}/learning-cycles", json={"idempotency_key": key})


def go_on(client, view: dict, learner: ScriptedLearner, *, until: str | None = None, steps: int = 40) -> dict:
    for _ in range(steps):
        if view["status"] != "WAITING" or view["prompt"]["kind"] == until:
            return view
        answer = learner.respond(LearnerPrompt.model_validate(view["prompt"]))
        r = client.post(f"/learning-cycles/{view['cycle_id']}/responses", json=answer.model_dump(mode="json"))
        assert r.status_code == 200, r.text
        view = r.json()
    return view


def test_two_students_share_one_lesson_and_each_action_counts_for_the_teacher(world) -> None:
    w = world(free={"lessons": 1, "tutoring_actions": 4})
    with w.student(ANA) as ana, w.student(BEN) as ben:
        room = w.a_class(ana, ANA, BEN)
        made = [go_on(x, start(x, who).json(), ScriptedLearner(prefix=who), until="SESSION_QUESTION")
                for x, who in ((ana, ANA), (ben, BEN))]
        assert [v["prompt"]["kind"] for v in made] == ["SESSION_QUESTION"] * 2
        pool = w.pool(ana)
        assert (pool["lessons"], pool["tutoring_actions"]) == (1, 2)  # two sessions started on one lesson
        # Ben's version of the lesson spoke and searched too, and is recorded apart from the teacher's allowance.
        [spent] = w.c.spend.totals(_scopes(w, "copies")).values()
        assert spent["tts_characters"].settled > 0 and spent["search_requests"].settled > 0
        assert pool["speech_characters"] > 0 and len(_scopes(w, "account")) == 1

        view = go_on(ana, made[0], ScriptedLearner(prefix="a"), steps=1)  # Ana's second action: her whole share
        view = go_on(ana, view, ScriptedLearner(prefix="b"), steps=1)
        assert view["status"] == "BLOCKED" and view["failure"]["source"] == "student_limit"
        assert view["failure"]["category"] == "PlanAllowanceExhausted" and "plan" not in view["failure"]["message"]
        view = go_on(ben, made[1], ScriptedLearner(prefix="a"), steps=1)
        view = go_on(ben, view, ScriptedLearner(prefix="b"), steps=1)
        assert view["status"] == "BLOCKED" and view["failure"]["source"] == "workspace"  # the class's is used up

        mine = ana.get("/me/plan").json()
        assert mine["scope"] == "own" and mine["student_limits"] is None
        assert all(x["used"] == x["reserved"] == 0 for x in mine["allowances"])  # Ana's own month is untouched
        assert mine["classes"] == [{"class_id": room, "name": "tom's class", "learner_id": ANA, "available": False,
                                    "allowances": [{"key": "tutoring_actions", "used": 2, "reserved": 0, "limit": 2,
                                                    "remaining": 0},
                                                   {"key": "lessons", "used": 1, "reserved": 0, "limit": 1,
                                                    "remaining": 0}]}]
        plan = ana.get("/me/plan", headers=w.teacher()).json()
        assert plan["scope"] == "workspace" and plan["student_limits"] == {"tutoring_actions": 2, "lessons": 1}
        usage = ana.get("/me/workspace/usage", headers=w.teacher()).json()
        assert [(s["display_name"], s["allowances"][0]["used"]) for s in usage["students"]] == [("Ana", 2), ("Ben", 2)]
        assert usage["teacher_tutoring_actions"] == usage["other_students_tutoring_actions"] == 0
        # Independent practice goes on, on Ana's own allowance.
        r = ana.post("/tasks", json={"request": "I want to learn the Spanish preterite tense.", "learner_id": ANA})
        assert r.status_code == 202 and w.pool(ana)["lessons"] == 1
        assert ana.get("/me/plan").json()["allowances"][0]["reserved"] == 1


def _scopes(w: World, kind: str) -> list[str]:
    with w.c._sessions() as s:
        return sorted(set(s.scalars(select(SpendCounterRow.scope_key).where(SpendCounterRow.scope_key.like(f"{kind}:%")))))


def test_a_used_up_class_refuses_a_student_without_saying_anything_of_the_teachers_plan(world) -> None:
    w = world(free={"lessons": 0})
    with w.student(ANA) as ana:
        w.a_class(ana, ANA)
        refused = start(ana, ANA)
        assert refused.status_code == 429
        body = refused.json()
        assert (body["source"], body["plan"], body["limit"], body["upgrade_available"]) == ("workspace", None, None, False)
        assert body["detail"] == "This month's allowance of your class is used up."
        w.c.plans.set_plan("tom", "pro", source="admin")  # the teacher's plan decides, not the student's
        assert start(ana, ANA).status_code == 201
        [seen] = ana.get("/me/plan").json()["classes"]
        assert set(seen) == {"class_id", "name", "learner_id", "available", "allowances"}
        assert {x["key"] for x in seen["allowances"]} == {"tutoring_actions", "lessons"}
        # Which plan has which fair-use limit is for teachers: a student could tell the teacher's plan from their own.
        assert all(p["student_limits"] == {} for p in ana.get("/plans").json())
        assert ana.get("/plans", headers=w.teacher()).json()[0]["student_limits"] == {"tutoring_actions": 2,
                                                                                     "lessons": 1}


def test_no_request_can_name_another_payer(world) -> None:
    w = world()
    with w.student(ANA) as ana:
        w.a_class(ana, ANA)
        w.a_class(ana, BEN, teacher="eva")
        for extra in ({"payer": "eva"}, {"teacher_id": "eva"}, {"workspace": "eva"}, {"assignment_id": "x"},
                      {"metadata": {"learning_goal_id": "x"}}):
            body = {"request": "Teach me the preterite.", "learner_id": ANA, **extra}
            assert ana.post("/tasks", json=body).status_code == 422
            assert ana.post(f"/learners/{ANA}/learning-cycles",
                            json={"idempotency_key": "x", **extra}).status_code == 422
        # `user_id` is accepted for old clients, and ignored: the work is Ana's own.
        assert ana.post("/tasks", json={"request": "Teach me the preterite.", "learner_id": ANA,
                                        "user_id": "eva"}).status_code == 202
        [goal] = [g for g in ana.get(f"/learners/{BEN}/goals", headers=w.auth.headers(BEN, user_id=BEN)).json()]
        assert start(ana, BEN).status_code == 404
        assert ana.post(f"/goals/{goal['goal_id']}/curriculum").status_code == 404
        # A goal that merely says it is assigned is Ana's own.
        assigned = w.c.assignments.repository.for_learner(ANA)[0][0]
        fake = ana.post(f"/learners/{ANA}/goals", json={"title": "x", "domain": "spanish", "description": "past",
                                                     "target_concepts": ["es.preterite"],
                                                     "metadata": {"assignment_id": assigned.assignment_id,
                                                                  "class_id": assigned.class_id}}).json()
        assert w.c.plans.charge(ANA, ANA, fake["goal_id"], "es.preterite") == Charge(ANA)
        assert w.c.plans.charge(ANA, ANA, goal["goal_id"], "es.preterite") == Charge(ANA)  # nor is Ben's hers
        assert w.pool(ana, "eva") == w.pool(ana, "tom") == {k: 0 for k in w.pool(ana)}


def test_who_may_read_a_workspaces_usage(world) -> None:
    w = world()
    with w.student(ANA) as ana:
        w.a_class(ana, ANA, assign=False)
        assert ana.get("/me/workspace/usage").status_code == 404  # a student
        with Writes(w.c) as writes:
            assert ana.get("/me/workspace/usage", headers=w.teacher("eva")).json()["students"] == []
            [row] = ana.get("/me/workspace/usage", headers=w.teacher()).json()["students"]
            # The same teacher signed in at a school does not see the learners of their classes outside it.
            assert ana.get("/me/workspace/usage", headers=w.teacher(tenant_id="north")).json()["students"] == []
            assert ana.get("/me/plan").json()["classes"][0]["available"] is True
            elsewhere = ana.get("/me/plan", headers=w.auth.headers(ANA, user_id=ANA, tenant_id="north"))
            assert elsewhere.json()["classes"] == []
        assert writes.domain() == []
        assert (row["learner_id"], row["display_name"]) == (ANA, "Ana")


def test_a_student_who_left_goes_on_with_their_own_allowance(world) -> None:
    w = world()
    with w.student(ANA) as ana:
        room = w.a_class(ana, ANA)
        view = go_on(ana, start(ana, ANA).json(), ScriptedLearner(prefix="d"), until="SESSION_QUESTION")
        before = w.pool(ana)
        assert before["tutoring_actions"] == 1
        assert ana.delete(f"/classes/{room}/learners/{ANA}").status_code == 204
        go_on(ana, view, ScriptedLearner(prefix="a"), steps=1)
        assert w.pool(ana) == before
        assert {x["key"]: x["used"] for x in ana.get("/me/plan").json()["allowances"]}["tutoring_actions"] == 1
        usage = ana.get("/me/workspace/usage", headers=w.teacher()).json()
        assert usage["students"] == [] and usage["other_students_tutoring_actions"] == 1


def test_a_goal_changed_after_leaving_is_no_longer_the_teachers_on_rejoining(world) -> None:
    w = world()
    with w.student(ANA) as ana:
        made = ana.post("/classes", json={"name": "c"}, headers=w.teacher()).json()
        join = lambda: ana.post(f"/learners/{ANA}/classes", json={"join_code": made["join_code"]}).status_code  # noqa: E731
        assert join() == 201
        for target in ({}, {"topics": [], "target_level": "A2", "framework_id": "cefr"}):  # topics, and a level
            assert ana.post(f"/classes/{made['class_id']}/assignments", headers=w.teacher(),
                            json=assignment_body(utcnow() + timedelta(days=7), **target)).status_code == 201
        goals = ana.get(f"/learners/{ANA}/goals").json()
        assert len(goals) == 2
        assert all(w.c.plans.charge(ANA, ANA, g["goal_id"]) == Charge("tom", ANA) for g in goals)
        assert ana.delete(f"/classes/{made['class_id']}/learners/{ANA}").status_code == 204
        for g in goals:
            assert ana.patch(f"/goals/{g['goal_id']}", json={"target_concepts": ["es.subjunctive"]}).status_code == 200
        assert join() in (200, 201)
        assert all(w.c.plans.charge(ANA, ANA, g["goal_id"]) == Charge(ANA) for g in goals)
        assert start(ana, ANA).status_code == 201
        assert w.pool(ana) == {k: 0 for k in w.pool(ana)}


def test_queued_work_keeps_the_payer_it_was_counted_under(world) -> None:
    w = world(free={"tutoring_actions": 30}, student={})
    with w.student(ANA) as ana:
        room = w.a_class(ana, ANA)
        view = go_on(ana, start(ana, ANA).json(), ScriptedLearner(prefix="d"), until="SESSION_QUESTION")
        lesson = next(s["child_id"] for s in view["steps"] if s["kind"] == "LESSON")
        queued = ana.post(f"/tasks/{lesson}/evaluation")
        assert queued.status_code == 202
        before = w.pool(ana)
        assert ana.delete(f"/classes/{room}/learners/{ANA}").status_code == 204
        settle(ana, queued)
        assert w.pool(ana) == before
        assert all(x["used"] == x["reserved"] == 0 for x in ana.get("/me/plan").json()["allowances"])


def test_a_lesson_that_was_the_students_own_stays_theirs_when_it_is_resumed(world) -> None:
    w = world()
    with w.student(ANA) as ana:
        made = ana.post("/classes", json={"name": "c"}, headers=w.teacher()).json()
        join = lambda: ana.post(f"/learners/{ANA}/classes", json={"join_code": made["join_code"]}).status_code  # noqa: E731
        assert join() == 201
        assert ana.post(f"/classes/{made['class_id']}/assignments", headers=w.teacher(),
                        json=assignment_body(utcnow() + timedelta(days=7))).status_code == 201
        [goal] = ana.get(f"/learners/{ANA}/goals").json()
        assert ana.delete(f"/classes/{made['class_id']}/learners/{ANA}").status_code == 204
        targets = lambda *t: ana.patch(f"/goals/{goal['goal_id']}", json={"target_concepts": list(t)})  # noqa: E731
        assert targets("es.subjunctive").status_code == 200
        lesson = w.c.task_service.create_lesson(
            lesson_request=LessonRequest(raw_request="x", subject="spanish", topic="subjunctive", framework_id="cefr",
                                         capabilities=LESSON_CAPABILITIES),
            learner_id=ANA, user_id=ANA,
            metadata={GOAL_KEY: goal["goal_id"], FOCUS_KEY: {"concept_id": "es.subjunctive"}})
        plans = w.c.plans
        plans._repo.finish(UsageState.RELEASED, plans._repo.event_of(lesson.task_id).event_id)  # as when it failed
        assert targets(*goal["target_concepts"]).status_code == 200
        assert join() in (200, 201)
        assert plans.charge(ANA, ANA, goal["goal_id"]) == Charge("tom", ANA)  # new work is the class's again
        settle(ana, ana.post(f"/tasks/{lesson.task_id}/resume"))
        assert w.pool(ana) == {k: 0 for k in w.pool(ana)}
        own = {x["key"]: x["used"] + x["reserved"] for x in ana.get("/me/plan").json()["allowances"]}
        assert own["lessons"] == 1
