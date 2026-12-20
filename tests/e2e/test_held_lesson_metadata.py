"""Issue #97: a held lesson's metadata stays hidden from its learner.

A lesson is held while its release is PENDING, REJECTED or WITHDRAWN (app/services/releases.py). Its content routes
already refuse it (409); these tests cover the three learner routes that list its metadata:
- `GET /tasks/{id}` keeps the task's status, job, release, errors and cost, with `result: null` and `artifact_ids: []`;
- `GET /tasks/{id}/artifacts` lists nothing;
- `GET /learning-cycles/{id}/artifacts` leaves out every artifact that belongs to the lesson (stored by its task, or
  derived from one of its artifacts) and keeps the cycle's own.
An APPROVED lesson, and a lesson with no release, are listed in full, and a teacher reading a learner of their class
(and previewing the lesson) sees what they saw before.
"""

from __future__ import annotations

import json

import pytest

from app.api.auth import AUTHOR
from app.observability.scope import ExecutionScope, UsageLedger
from app.schemas.artifact import ArtifactType
from app.schemas.review import ReleaseStatus
from tests.auth import client_for
from tests.e2e import test_security_api, test_teacher_review_api
from tests.e2e.test_teacher_review_api import drive_to_block, teacher
from tests.learning_cycle_fixtures import LEARNER

world = test_security_api.world
approval_world = test_teacher_review_api.approval_world

KEPT = ("task_id", "learner_id", "request", "status", "current_step", "waiting", "errors", "cost", "job", "created_at",
        "updated_at")


def learner_client(env, auth=None):
    return client_for(env.container, LEARNER, roles=(AUTHOR,), auth=auth)


def derived_cycle_artifact(env, ids: dict) -> str:
    """A LEARNING_CYCLE artifact of the cycle that derives from the lesson (as the cycle's outcome does): it belongs to
    the lesson too. Stored directly, since a cycle only records its outcome once its lesson is released."""
    stored = env.container.artifacts.store(
        task_id=ids["cycle"], name="learning_cycle_outcome", type=ArtifactType.LEARNING_CYCLE,
        media_type="application/json", content=json.dumps({"cycle_id": ids["cycle"]}).encode(),
        provider="teaching-agent", parent_ids=[ids["lesson"]],
        metadata={"cycle_id": ids["cycle"], "action": "LEARN"},
        scope=ExecutionScope(events=env.container.events, usage=UsageLedger(), task_id=ids["cycle"],
                             node_id="learning_cycle"))
    return stored.artifact_id


def hold(env, ids: dict, auth, state: str) -> None:
    """Move the approval world's PENDING release to `state`, as the teacher or the learner would."""
    with learner_client(env, auth) as a:
        if state == "REJECTED":
            r = a.post(f"/classes/{ids['class']}/lessons/{ids['task']}/reject", headers=teacher(auth))
            assert r.status_code == 200, r.text
        elif state == "WITHDRAWN":
            r = a.delete(f"/classes/{ids['class']}/learners/{LEARNER}")
            assert r.status_code == 204, r.text
        elif state == "APPROVED":
            r = a.post(f"/classes/{ids['class']}/lessons/{ids['task']}/approve", headers=teacher(auth))
            assert r.status_code == 200, r.text
    assert env.container.lesson_releases.repository.get(ids["task"]).status == ReleaseStatus(state)


def full_task(env, task_id: str) -> dict:
    """The task as the service holds it, through the same view: what the routes served before #97."""
    from app.schemas.task import TaskView

    c = env.container
    return TaskView.of(c.task_service.get(task_id), c.task_service.job(task_id)).model_dump(mode="json")


# --- held: PENDING, REJECTED, WITHDRAWN -------------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["PENDING", "REJECTED", "WITHDRAWN"])
def test_get_task_hides_result_and_artifact_ids_of_a_held_lesson(approval_world, state) -> None:
    env, ids, auth, _ = approval_world
    hold(env, ids, auth, state)
    full = full_task(env, ids["task"])
    assert full["result"] is not None and full["artifact_ids"]  # there is something to hide
    with learner_client(env, auth) as a:
        r = a.get(f"/tasks/{ids['task']}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["result"] is None and body["artifact_ids"] == []
    assert body["release"] == state
    assert body["status"] == "COMPLETED"
    for key in KEPT:  # status, job, errors, cost and the rest are what they were
        assert body[key] == full[key], key
    assert set(body) == set(full) | {"release"}


@pytest.mark.parametrize("state", ["PENDING", "REJECTED", "WITHDRAWN"])
def test_task_artifacts_lists_nothing_of_a_held_lesson(approval_world, state) -> None:
    env, ids, auth, _ = approval_world
    hold(env, ids, auth, state)
    assert env.container.task_service.artifacts(ids["task"])  # there is something to hide
    with learner_client(env, auth) as a:
        r = a.get(f"/tasks/{ids['task']}/artifacts")
    assert (r.status_code, r.json()) == (200, []), r.text


@pytest.mark.parametrize("state", ["PENDING", "REJECTED", "WITHDRAWN"])
def test_cycle_artifacts_leave_out_what_belongs_to_a_held_lesson(approval_world, state) -> None:
    env, ids, auth, view = approval_world
    derived = derived_cycle_artifact(env, ids)
    hold(env, ids, auth, state)
    lesson_ids = {a.artifact_id for a in env.container.task_service.artifacts(ids["task"])}
    with learner_client(env, auth) as a:
        r = a.get(f"/learning-cycles/{ids['cycle']}/artifacts")
    assert r.status_code == 200, r.text
    listed = r.json()
    assert derived not in {x["artifact_id"] for x in listed}
    for x in listed:
        assert x["task_id"] != ids["task"] and not set(x["parent_ids"]) & lesson_ids, x
    # the cycle's own record, which derives from the curriculum and not from the lesson, is still listed
    assert view["artifact_ids"]["cycle"] in {x["artifact_id"] for x in listed}


# --- released: APPROVED, no release, and the teacher ------------------------------------------------------------------


def test_an_approved_lesson_is_listed_in_full_on_all_three_routes(approval_world) -> None:
    env, ids, auth, view = approval_world
    derived = derived_cycle_artifact(env, ids)
    hold(env, ids, auth, "APPROVED")
    full = full_task(env, ids["task"])
    stored = [a.artifact_id for a in env.container.task_service.artifacts(ids["task"])]
    with learner_client(env, auth) as a:
        task = a.get(f"/tasks/{ids['task']}").json()
        assert task == full | {"release": "APPROVED"}
        assert task["result"] is not None and task["artifact_ids"]
        listed = a.get(f"/tasks/{ids['task']}/artifacts").json()
        assert [x["artifact_id"] for x in listed] == stored
        lesson = next(x for x in listed if x["artifact_id"] == ids["lesson"])
        assert lesson["metadata"].get("title")
        cycle = {x["artifact_id"] for x in a.get(f"/learning-cycles/{ids['cycle']}/artifacts").json()}
        assert {view["artifact_ids"]["cycle"], derived} <= cycle


@pytest.fixture
def unreleased_world(cycle_env_at):
    """Learner A in no class: the lesson their learning cycle generates has no release."""
    env = cycle_env_at("base")
    with learner_client(env) as a:
        view = a.post(f"/learners/{LEARNER}/learning-cycles", json={"idempotency_key": "free"}).json()
        view = drive_to_block(a, view)
    assert view["status"] == "WAITING" and view["prompt"]["kind"] == "SESSION_QUESTION", view
    task = {s["kind"]: s["child_id"] for s in view["steps"]}["LESSON"]
    assert env.container.lesson_releases.repository.get(task) is None
    ids = {"cycle": view["cycle_id"], "task": task, "lesson": env.container.artifacts.find(task, "lesson").artifact_id}
    yield env, ids


def test_a_lesson_without_a_release_is_unchanged_on_all_three_routes(unreleased_world) -> None:
    env, ids = unreleased_world
    c = env.container
    derived = derived_cycle_artifact(env, ids)
    with learner_client(env) as a:
        task = a.get(f"/tasks/{ids['task']}").json()
        assert task == full_task(env, ids["task"]) | {"release": None}
        assert task["result"] is not None and task["artifact_ids"]
        listed = a.get(f"/tasks/{ids['task']}/artifacts").json()
        assert [x["artifact_id"] for x in listed] == [x.artifact_id for x in c.task_service.artifacts(ids["task"])]
        cycle = [x["artifact_id"] for x in a.get(f"/learning-cycles/{ids['cycle']}/artifacts").json()]
        assert cycle == [x.artifact_id for x in c.learning_cycle_service.artifacts(ids["cycle"])]
        assert derived in cycle


def test_the_teacher_still_sees_a_pending_lesson_and_its_preview(approval_world) -> None:
    env, ids, auth, _ = approval_world
    derived = derived_cycle_artifact(env, ids)
    full = full_task(env, ids["task"])
    with client_for(env.container, LEARNER, auth=auth) as a:
        h = teacher(auth)
        task = a.get(f"/tasks/{ids['task']}", headers=h)
        assert task.status_code == 200 and task.json() == full | {"release": "PENDING"}, task.text
        listed = a.get(f"/tasks/{ids['task']}/artifacts", headers=h).json()
        assert [x["artifact_id"] for x in listed] == [x.artifact_id for x in env.container.task_service.artifacts(
            ids["task"])]
        cycle = {x["artifact_id"] for x in a.get(f"/learning-cycles/{ids['cycle']}/artifacts", headers=h).json()}
        assert derived in cycle
        preview = a.get(f"/classes/{ids['class']}/lessons/{ids['task']}/preview", headers=h)
        assert preview.status_code == 200 and preview.json()["sections"], preview.text
