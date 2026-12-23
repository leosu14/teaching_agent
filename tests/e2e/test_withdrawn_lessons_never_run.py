"""Issue #96, items 1 and 2: background work never runs a lesson whose release is WITHDRAWN.

- The sweeper cancels a withdrawn lesson that a killed process left mid-run, instead of queueing its recovery.
- The worker cancels a withdrawn lesson whose job was already queued, whatever kind of job it is, also when the learner
  leaves at the moment of the pickup.

Neither depends on the departure's own cleanup (`settle_withdrawn`), which can fail and is then only logged. Mock
providers; what is checked is what reached the model provider and what was stored. The races are ordered by hooks at the
exact point, or by events between two threads, never by a sleep.
"""

from __future__ import annotations

import asyncio
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from app.schemas.job import JobKind, JobStatus
from app.schemas.review import ReleaseStatus
from app.schemas.task import TaskStatus
from app.services.sweeper import STRANDED, TaskSweeper
from tests.auth import drain
from tests.conftest import LEARNER as DEMO
from tests.conftest import add_demo_learner, answers_for
from tests.e2e import test_teacher_review_api
from tests.e2e.test_class_departure_holds import (
    LESSON,
    assert_nothing_ran,
    break_the_cleanup,
    count_model_calls,
    learner_client,
    leave,
    release,
    stopped_lesson,
)
from tests.integration.test_task_concurrency import open_container
from tests.learning_cycle_fixtures import LEARNER

approval_world = test_teacher_review_api.approval_world

WAIT = 60.0  # a failsafe only: nothing waits this long unless the code is broken
CLEANUP = pytest.mark.parametrize("cleanup_fails", [False, True], ids=["settled", "cleanup-fails"])
# The jobs of a learner who needs no diagnostic; queued answers have their own test at the end.
KINDS = pytest.mark.parametrize("kind", [JobKind.RUN, JobKind.RESUME, JobKind.RECOVER], ids=lambda k: k.value)
NOT_WITHDRAWN = pytest.mark.parametrize("approval", [True, False], ids=["pending", "no-release"])


def sweep(env):
    """One pass that takes a task without a lease as abandoned at once (no waiting for the idle time)."""
    service = env.container.task_service
    return TaskSweeper(service._tasks, service._jobs, service, idle=timedelta(0)).sweep()


def interrupted_lesson(monkeypatch, env, status: TaskStatus) -> str:
    """A new lesson whose process was killed inside a model call: while planning it (nothing planned yet), or in a step
    of its workflow (RUNNING)."""
    if status == TaskStatus.PLANNING:
        return stopped_lesson(monkeypatch, env, None, "mid-run")
    c = env.container
    before = {t.task_id for t in c.task_service.list_for_learner(LEARNER)}
    real, seen = env.llm.generate, []

    async def generate(request):
        seen.append(request)
        if len(seen) > 1:  # the first call plans the lesson
            raise asyncio.CancelledError()
        return await real(request)

    with monkeypatch.context() as killed:
        killed.setattr(env.llm, "generate", generate)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(c.task_service.create_and_run(request=LESSON["request"], learner_id=LEARNER, user_id=LEARNER))
    [task_id] = {t.task_id for t in c.task_service.list_for_learner(LEARNER)} - before
    assert c.task_service.get(task_id).status == status
    return task_id


def ran(env, task_id: str) -> tuple:
    """What running any of the task would add to."""
    c = env.container
    events = Counter(e.type for e in c.task_service.events(task_id))
    return (c.spend.entries(task_id=task_id), c.task_service.artifacts(task_id),
            {t: n for t, n in events.items() if t.startswith("node.") or t in (
                "task.resumed", "task.planned", "task.started", "task.completed")})


def cancelled_events(env, task_id: str) -> int:
    return [e.type for e in env.container.task_service.events(task_id)].count("task.cancelled")


def queued_job(monkeypatch, env, a, kind: JobKind) -> str:
    """A lesson of the learner with a queued job of this kind, not picked up yet."""
    c = env.container
    if kind == JobKind.RUN:
        task_id = a.post("/tasks", json=LESSON).json()["task_id"]
    elif kind == JobKind.RESUME:
        task_id = stopped_lesson(monkeypatch, env, a, "failed")
        assert a.post(f"/tasks/{task_id}/resume").status_code == 202
    else:
        task_id = interrupted_lesson(monkeypatch, env, TaskStatus.RUNNING)
        assert sweep(env).recovered == [task_id]
    job = c.task_service.job(task_id)
    assert (job.kind, job.status) == (kind, JobStatus.QUEUED)
    return task_id


def approving_class(c, learner: str) -> str:
    created = c.classes.create(teacher_id="t", tenant_id=None, name="Spanish")
    c.classes.join(learner, created.join_code, tenant_id=None)
    assert c.classes.repository.set_lesson_approval(created.class_id, True)
    return created.class_id


def in_thread(fn, *args) -> None:
    """Run to the end on a thread of its own (it starts an event loop, inside the worker's)."""
    with ThreadPoolExecutor(1) as pool:
        pool.submit(fn, *args).result(WAIT)


# --- the sweeper ------------------------------------------------------------------------------------------------------


@CLEANUP
@pytest.mark.parametrize("status", [TaskStatus.PLANNING, TaskStatus.RUNNING], ids=["planning", "running"])
def test_the_sweeper_cancels_an_interrupted_withdrawn_lesson_and_never_finds_it_again(approval_world, monkeypatch,
                                                                                    status, cleanup_fails) -> None:
    """The regression: even with a working cleanup (it can only ask a task that looks like it is running to stop), the
    sweeper queued a RECOVER job, whose resume cleared that request and generated the whole lesson."""
    env, ids, auth, _ = approval_world
    c = env.container
    task_id = interrupted_lesson(monkeypatch, env, status)
    if cleanup_fails:
        break_the_cleanup(monkeypatch, env)
    with learner_client(env, auth) as a:
        leave(a, ids, auth, "left")
    assert release(env, task_id).status == ReleaseStatus.WITHDRAWN
    assert c.task_service.get(task_id).status == status  # the departure could not stop it
    calls, before = count_model_calls(monkeypatch, env), ran(env, task_id)

    report = sweep(env)
    assert (report.withdrawn, report.recovered) == ([task_id], [])
    assert c.task_service.get(task_id).status == TaskStatus.CANCELLED
    assert c.task_service._tasks.lease(task_id) is None
    for _ in range(3):
        assert c.task_service._tasks.stranded(STRANDED, idle=timedelta(0)) == []
        again = sweep(env)
        assert (again.withdrawn, again.recovered, again.left_failed) == ([], [], [])
        assert drain(c) == []
    assert c.task_service.jobs(task_id) == []
    assert cancelled_events(env, task_id) == 1
    assert calls == [] and ran(env, task_id) == before


def test_a_withdrawn_lesson_whose_last_job_failed_is_cancelled_too(approval_world, monkeypatch) -> None:
    """Such a task is left for a manual resume, which a withdrawn lesson never gets: every pass would find it again."""
    env, ids, auth, _ = approval_world
    c = env.container
    task_id = interrupted_lesson(monkeypatch, env, TaskStatus.RUNNING)
    c.task_service.enqueue_resume(task_id)
    job = c.task_service._jobs.claim("w", timedelta(minutes=5))
    assert c.task_service._jobs.finish(job.job_id, "w", JobStatus.FAILED)
    assert sweep(env).left_failed == [task_id]  # as before, while it is pending
    with learner_client(env, auth) as a:
        leave(a, ids, auth, "left")
    report = sweep(env)
    assert (report.withdrawn, report.left_failed) == ([task_id], [])
    assert c.task_service.get(task_id).status == TaskStatus.CANCELLED


def test_the_sweeper_leaves_a_withdrawn_lesson_to_the_worker_that_took_it(approval_world, monkeypatch) -> None:
    """Listed as abandoned, then claimed by a live worker: its lease is respected, and the pass goes on."""
    env, ids, auth, _ = approval_world
    c = env.container
    task_id = interrupted_lesson(monkeypatch, env, TaskStatus.RUNNING)
    with learner_client(env, auth) as a:
        leave(a, ids, auth, "left")
    tasks = c.task_service._tasks
    real, leases = tasks.stranded, []

    def stranded(*args, **kw):
        found = real(*args, **kw)
        leases.append(tasks.claim(task_id, "live-worker", timedelta(minutes=5)))
        return found

    with monkeypatch.context() as racing:
        racing.setattr(tasks, "stranded", stranded)
        report = sweep(env)
    assert (report.withdrawn, report.recovered) == ([], [])
    assert tasks.holds(leases[0]) and c.task_service.get(task_id).status == TaskStatus.RUNNING
    tasks.release(leases[0])
    assert sweep(env).withdrawn == [task_id]


def test_a_withdrawn_lesson_that_cannot_be_cancelled_does_not_stop_the_pass(approval_world, monkeypatch) -> None:
    env, ids, auth, _ = approval_world
    c = env.container
    withdrawn = interrupted_lesson(monkeypatch, env, TaskStatus.RUNNING)
    with learner_client(env, auth) as a:
        leave(a, ids, auth, "left")
    eligible = interrupted_lesson(monkeypatch, env, TaskStatus.RUNNING)  # requested after leaving: no release

    async def stop(task_id):
        raise RuntimeError("the video provider is down")

    with monkeypatch.context() as broken:
        broken.setattr(c.orchestrator, "stop", stop)
        report = sweep(env)
    assert (report.withdrawn, report.recovered) == ([], [eligible])
    assert c.task_service.jobs(withdrawn) == []  # never recovered instead
    assert sweep(env).withdrawn == [withdrawn]


@CLEANUP
def test_a_departure_after_the_sweepers_look_is_stopped_by_the_worker(approval_world, monkeypatch,
                                                                     cleanup_fails) -> None:
    """The sweeper found the lesson PENDING, then the learner left, then the RECOVER job was stored."""
    env, ids, auth, _ = approval_world
    c = env.container
    task_id = interrupted_lesson(monkeypatch, env, TaskStatus.RUNNING)
    if cleanup_fails:
        break_the_cleanup(monkeypatch, env)
    calls, before = count_model_calls(monkeypatch, env), ran(env, task_id)
    real = c.task_service.enqueue_recovery
    with learner_client(env, auth) as a, monkeypatch.context() as racing:
        def enqueue_recovery(found):
            leave(a, ids, auth, "left")
            return real(found)

        racing.setattr(c.task_service, "enqueue_recovery", enqueue_recovery)
        assert sweep(env).recovered == [task_id]
    [job] = drain(c)
    assert (job.kind, job.status) == (JobKind.RECOVER, JobStatus.CANCELLED)
    assert c.task_service.get(task_id).status == TaskStatus.CANCELLED
    assert calls == [] and ran(env, task_id) == before
    again = sweep(env)
    assert (again.withdrawn, again.recovered) == ([], [])


@NOT_WITHDRAWN
def test_the_sweeper_still_recovers_a_lesson_that_is_not_withdrawn(approval_world, monkeypatch, approval) -> None:
    env, ids, auth, _ = approval_world
    c = env.container
    if not approval:
        with learner_client(env, auth) as a:
            leave(a, ids, auth, "left")
    task_id = interrupted_lesson(monkeypatch, env, TaskStatus.RUNNING)
    found = release(env, task_id)
    assert (found.status if found is not None else None) == (ReleaseStatus.PENDING if approval else None)
    report = sweep(env)
    assert (report.recovered, report.withdrawn) == ([task_id], [])
    assert sweep(env).recovered == []  # one active job, however often it sweeps
    [job] = drain(c)
    assert (job.kind, job.status, job.task_status) == (JobKind.RECOVER, JobStatus.DONE, "COMPLETED")
    assert c.task_service.get(task_id).status == TaskStatus.COMPLETED
    assert cancelled_events(env, task_id) == 0


# --- the worker -------------------------------------------------------------------------------------------------------


@KINDS
def test_a_queued_job_of_a_withdrawn_lesson_runs_nothing(approval_world, monkeypatch, kind) -> None:
    """The learner left after the job was queued, and the departure's cleanup has not run (or failed)."""
    env, ids, auth, _ = approval_world
    c = env.container
    break_the_cleanup(monkeypatch, env)
    with learner_client(env, auth) as a:
        task_id = queued_job(monkeypatch, env, a, kind)
        leave(a, ids, auth, "left")
        assert release(env, task_id).status == ReleaseStatus.WITHDRAWN
        calls, before = count_model_calls(monkeypatch, env), ran(env, task_id)
        [job] = drain(c)
        view = a.get(f"/tasks/{task_id}").json()
        assert (view["status"], view["job"]["status"]) == ("CANCELLED", "CANCELLED")
    assert (job.kind, job.status, job.attempts, job.error) == (kind, JobStatus.CANCELLED, 1, None)
    assert c.task_service.get(task_id).waiting is None
    assert cancelled_events(env, task_id) == 1
    assert calls == [] and ran(env, task_id) == before
    assert drain(c) == [] and sweep(env).recovered == []


@CLEANUP
@KINDS
def test_a_departure_at_the_pickup_stops_the_lesson_before_anything_runs(approval_world, monkeypatch, kind,
                                                                        cleanup_fails) -> None:
    """Two threads, one order: the worker claimed the job, found the lesson PENDING and took the task's lease; it is
    held there while the learner's departure runs to its end; then it goes on. The cancel request a working cleanup
    leaves is cleared by a resume, so only the second look, under the lease, can stop the lesson."""
    env, ids, auth, _ = approval_world
    c = env.container
    if cleanup_fails:
        break_the_cleanup(monkeypatch, env)
    with learner_client(env, auth) as a:
        task_id = queued_job(monkeypatch, env, a, kind)
        calls, spent = count_model_calls(monkeypatch, env), c.spend.entries(task_id=task_id)
        held, left = threading.Event(), threading.Event()
        real = c.orchestrator._claim

        def claim(claimed):
            lease = real(claimed)
            held.set()
            assert left.wait(WAIT)
            return lease

        monkeypatch.setattr(c.orchestrator, "_claim", claim)
        jobs: list = []
        thread = threading.Thread(target=lambda: jobs.extend(drain(c)))
        thread.start()
        try:
            assert held.wait(WAIT)
            assert release(env, task_id).status == ReleaseStatus.PENDING
            leave(a, ids, auth, "left")
            assert c.task_service.get(task_id).status != TaskStatus.CANCELLED  # the worker holds it
        finally:
            left.set()
            thread.join(WAIT)
    assert not thread.is_alive()
    assert [(j.kind, j.status) for j in jobs] == [(kind, JobStatus.CANCELLED)]
    assert c.task_service.get(task_id).status == TaskStatus.CANCELLED
    assert cancelled_events(env, task_id) == 1
    assert calls == [] and c.spend.entries(task_id=task_id) == spent
    if kind == JobKind.RUN:
        assert_nothing_ran(env, task_id, calls)


@CLEANUP
def test_a_departure_during_a_step_stops_the_lesson_after_that_step(approval_world, monkeypatch, cleanup_fails) -> None:
    """The learner leaves while the first model call is under way: it cannot be taken back, and nothing follows it."""
    env, ids, auth, _ = approval_world
    c = env.container
    if cleanup_fails:
        break_the_cleanup(monkeypatch, env)
    with learner_client(env, auth) as a:
        task_id = queued_job(monkeypatch, env, a, JobKind.RUN)
        calls = count_model_calls(monkeypatch, env)
        counted = env.llm.generate

        async def generate(request):
            if not calls:
                await asyncio.to_thread(leave, a, ids, auth, "left")
            return await counted(request)

        monkeypatch.setattr(env.llm, "generate", generate)
        [job] = drain(c)
    assert release(env, task_id).status == ReleaseStatus.WITHDRAWN
    assert (job.status, c.task_service.get(task_id).status) == (JobStatus.CANCELLED, TaskStatus.CANCELLED)
    assert len(calls) == 1 and len(c.spend.entries(task_id=task_id)) == 1
    assert "node.started" not in {e.type for e in c.task_service.events(task_id)}


@CLEANUP
def test_a_departure_during_a_step_that_ends_waiting_cancels_the_lesson(tmp_path, monkeypatch, cleanup_fails) -> None:
    """The run stops at the diagnostic's question, with no step boundary after the departure: it is not left WAITING."""
    c, llm = open_container(tmp_path / "data")
    try:
        learner = add_demo_learner(c)
        class_id = approving_class(c, learner)
        task, _ = c.task_service.enqueue_task(request=DEMO["request"], learner_id=learner, user_id="u1")
        real, left = c.orchestrator._finish, []

        def finish(stopping, *args):  # the workflow has stopped to wait; that is not stored yet
            if not left:
                left.extend(c.classes.remove(class_id, learner))
                if not cleanup_fails:
                    asyncio.run(c.learning_cycle_service.settle_withdrawn(learner, left))
            assert args[-1].status == "waiting"
            return real(stopping, *args)

        monkeypatch.setattr(c.orchestrator, "_finish", lambda *a: in_thread(finish, *a))
        [job] = drain(c)
        after = c.task_service.get(task.task_id)
        assert left == [task.task_id]
        assert (job.status, after.status, after.waiting) == (JobStatus.CANCELLED, TaskStatus.CANCELLED, None)
        calls = sum(llm.calls.values())
        assert drain(c) == [] and sum(llm.calls.values()) == calls
    finally:
        c.close()


def test_a_worker_that_died_after_cancelling_leaves_a_job_that_ends_cancelled(approval_world, monkeypatch) -> None:
    """Idempotent: the task was cancelled, the worker died before it recorded the job, and the job is claimed again."""
    env, ids, auth, _ = approval_world
    c = env.container
    break_the_cleanup(monkeypatch, env)
    with learner_client(env, auth) as a:
        task_id = queued_job(monkeypatch, env, a, JobKind.RESUME)
        leave(a, ids, auth, "left")
    calls = count_model_calls(monkeypatch, env)
    dead = c.task_service._jobs.claim("dead-worker", timedelta(0))  # its lease has run out already
    assert asyncio.run(c.task_service.stop_withdrawn(task_id)).status == TaskStatus.CANCELLED
    [job] = drain(c)
    assert (job.job_id, job.status, job.attempts) == (dead.job_id, JobStatus.CANCELLED, 2)
    assert cancelled_events(env, task_id) == 1 and calls == []


@NOT_WITHDRAWN
@KINDS
def test_a_queued_job_of_a_lesson_that_is_not_withdrawn_runs_as_before(approval_world, monkeypatch, kind,
                                                                     approval) -> None:
    env, ids, auth, _ = approval_world
    c = env.container
    with learner_client(env, auth) as a:
        if not approval:
            leave(a, ids, auth, "left")
        task_id = queued_job(monkeypatch, env, a, kind)
        found = release(env, task_id)
        assert (found.status if found is not None else None) == (ReleaseStatus.PENDING if approval else None)
        calls = count_model_calls(monkeypatch, env)
        [job] = drain(c)
    assert (job.kind, job.status) == (kind, JobStatus.DONE)
    assert c.task_service.get(task_id).status in (TaskStatus.COMPLETED, TaskStatus.WAITING)
    assert calls and cancelled_events(env, task_id) == 0


@pytest.mark.parametrize("withdrawn", [True, False], ids=["withdrawn", "pending"])
async def test_queued_answers_of_a_withdrawn_lesson_are_not_applied(tmp_path, withdrawn) -> None:
    """A SUBMIT_INPUT job queued while the lesson was pending (what `POST /tasks/{id}/answers` itself does for a
    withdrawn lesson is issue #96, item 3)."""
    c, llm = open_container(tmp_path / "data")
    try:
        learner = add_demo_learner(c)
        class_id = approving_class(c, learner)
        task = await c.task_service.create_and_run(request=DEMO["request"], learner_id=learner, user_id="u1")
        assert task.status == TaskStatus.WAITING
        c.task_service.enqueue_answers(task.task_id, answers_for(task).model_dump(mode="json"))
        if withdrawn:  # the departure commits and nothing cleans up after it
            assert c.classes.remove(class_id, learner) == [task.task_id]
        calls, spent = sum(llm.calls.values()), c.spend.entries(task_id=task.task_id)
        [job] = await c.task_worker.drain()
        after = c.task_service.get(task.task_id)
        assert job.kind == JobKind.SUBMIT_INPUT
        if withdrawn:
            assert (job.status, after.status, after.waiting) == (JobStatus.CANCELLED, TaskStatus.CANCELLED, None)
            assert sum(llm.calls.values()) == calls and c.spend.entries(task_id=task.task_id) == spent
            assert all(ns.human_input is None for ns in after.workflow.node_states.values())
        else:
            assert job.status == JobStatus.DONE and after.version > task.version
            assert sum(llm.calls.values()) > calls
    finally:
        c.close()
