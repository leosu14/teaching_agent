"""Plans over HTTP: what the routes answer, whose usage they show, and the refusals (TA_PLANS_ENABLED=true)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.api.auth import TEACHER
from app.services.container import build_container
from tests.auth import client_for, settle
from tests.conftest import LEARNER, add_demo_learner, run_lesson
from tests.e2e.test_get_purity import Writes
from tests.plan_fixtures import Clock, plan_settings

LID = LEARNER["learner_id"]
ASK = {"request": LEARNER["request"], "learner_id": LID}


@pytest.fixture
def make(tmp_path):
    made = []

    def build(**kw):
        made.append(build_container(plan_settings(tmp_path, **kw.pop("limits", {})), **kw))
        add_demo_learner(made[-1])
        return made[-1]

    yield build
    for c in made:
        c.close()


def test_the_plans_and_a_new_persons_plan_are_reads_that_write_nothing(make) -> None:
    c = make(clock=Clock(datetime(2026, 11, 20, 12, tzinfo=timezone.utc)))
    with client_for(c, LID) as client, Writes(c) as writes:
        free, pro, school = client.get("/plans").json()
        assert client.get("/me/plan").json() == {
            "plan": "free", "scope": "own", "student_limits": None, "classes": [],
            "period": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
            "allowances": [{"key": "lessons", "used": 0, "reserved": 0, "limit": 2, "remaining": 2},
                           {"key": "tutoring_actions", "used": 0, "reserved": 0, "limit": 3, "remaining": 3},
                           {"key": "speech_characters", "used": 0, "reserved": 0, "limit": 100000,
                            "remaining": 100000},
                           {"key": "searches", "used": 0, "reserved": 0, "limit": 1000, "remaining": 1000}],
            "features": {"lesson_history": True, "ppt_layouts": False, "ai_images": False}}
        assert client.get("/me/usage/history").json() == []
    assert writes.domain() == []
    assert free == {"plan": "free", "status": "available", "limits": {"lessons": 2, "tutoring_actions": 3,
                                                                     "speech_characters": 100000, "searches": 1000},
                    "student_limits": {},
                    "features": [{"key": "lesson_history", "included": True, "status": "available"},
                                 {"key": "ppt_layouts", "included": False, "status": "available"},
                                 {"key": "ai_images", "included": False, "status": "planned"}]}
    assert pro["limits"]["lessons"] == 10 and pro["features"][2] == {"key": "ai_images", "included": True,
                                                                     "status": "planned"}
    assert (school["status"], school["limits"], school["student_limits"]) == ("planned", {}, {})


def test_a_used_up_allowance_is_429_with_what_a_client_needs(make) -> None:
    c = make(limits={"free": {"lessons": 1}}, clock=Clock(datetime(2026, 12, 20, 12, tzinfo=timezone.utc)))
    with client_for(c, LID) as client:
        assert client.post("/tasks", json=ASK).status_code == 202
        refused = client.post("/tasks", json=ASK)
        assert refused.status_code == 429 and refused.json() == {
            "error": "PlanAllowanceExhausted", "allowance": "lessons", "source": "own", "plan": "free", "limit": 1,
            "detail": "This month's lessons are used up (1 on the Free plan). They reset on 2027-01-01 (UTC).",
            "resets_at": "2027-01-01T00:00:00Z", "upgrade_available": True}


def test_nothing_a_client_sends_changes_or_chooses_the_plan(make) -> None:
    c = make(limits={"free": {"lessons": 0}})
    with client_for(c, LID) as client:
        for extra in ({"plan": "pro"}, {"quota": 99}):
            assert client.post("/tasks", json={**ASK, **extra}).status_code == 422
        for how in ({"params": {"plan": "pro"}}, {"headers": {"X-Auth-Plan": "pro", "X-Plan": "pro"}}):
            assert client.post("/tasks", json=ASK, **how).status_code == 429
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            for path in ("/plans", "/me/plan", "/me/usage/history"):
                assert client.request(method, path, json={"plan": "pro"}).status_code == 405
        assert client.get("/me/plan").json()["plan"] == "free"


async def test_each_person_sees_only_their_own_usage_whoever_teaches_them(make) -> None:
    c = make()
    lesson = await run_lesson(c)  # asked for by u1
    auth = None
    with client_for(c, LID, user_id="u1") as mine:
        auth = mine.test_auth
        [month] = mine.get("/me/usage/history?months=6").json()
        assert month["usage"]["lessons"] == 1 and month["usage"]["speech_characters"] > 0 and month["plan"] == "free"
    for who in (dict(user_id="u2"), dict(user_id="teacher", roles=(TEACHER,))):
        with client_for(c, LID, auth=auth, **who) as other:  # the same learner in scope, another signed-in person
            assert other.get("/me/usage/history").json() == []
            assert other.get("/me/plan?user_id=u1").json()["allowances"][0]["used"] == 0
    # An evaluation is the allowance of the person who asks for it.
    with client_for(c, LID, user_id="u2", auth=auth) as other:
        settle(other, other.post(f"/tasks/{lesson.task_id}/evaluation"))
        assert other.get("/me/plan").json()["allowances"][1]["reserved"] == 1
    with client_for(c, LID, user_id="u1", auth=auth) as mine:
        assert mine.get("/me/plan").json()["allowances"][1]["reserved"] == 0


async def test_someone_elses_plan_is_not_shown_in_a_refusal(make) -> None:
    c = make(limits={"free": {"tutoring_actions": 0}})
    lesson = await run_lesson(c)  # asked for by u1, who pays for the tutoring on it
    with client_for(c, LID, user_id="u2") as other:
        r = other.post(f"/lessons/{lesson.task_id}/teaching-session", json={"idempotency_key": "s"})
        assert r.status_code == 429 and r.json()["allowance"] == "tutoring_actions"
        assert (r.json()["plan"], r.json()["limit"], r.json()["upgrade_available"]) == (None, None, False)
        assert "Free" not in r.text


def test_a_downgrade_keeps_every_lesson_readable(make) -> None:
    c = make()
    c.plans.set_plan("u1", "pro", source="admin")
    with client_for(c, LID, user_id="u1") as client:
        ids = [client.post("/tasks", json=ASK).json()["task_id"] for _ in range(3)]
        c.plans.set_plan("u1", "free", source="admin")
        assert client.post("/tasks", json=ASK).status_code == 429
        assert all(client.get(f"/tasks/{i}").status_code == 200 for i in ids)
        lessons = client.get("/me/plan").json()["allowances"][0]
        assert (lessons["reserved"], lessons["limit"], lessons["remaining"]) == (3, 2, 0)


def test_a_disabled_account_is_403_and_an_invalid_month_count_422(make) -> None:
    c = make()
    with client_for(c, LID, user_id="u1") as client:
        assert client.get("/me/usage/history?months=0").status_code == 422
        c.identity.disable(c.plans.account("u1").user_id)
        for r in (client.post("/tasks", json=ASK), client.get("/me/plan")):
            assert (r.status_code, r.json()["error"]) == (403, "AccountDisabled")
