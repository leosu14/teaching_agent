"""Issue #96: a retried RESUME job tells a run that ended from one that was interrupted.

The task's status cannot: a task that has just failed or paused looks like one still to be resumed. So whenever
something failed after the run's outcome was stored (giving the task's lease back, storing the job's result, the
process itself), the retry ran a failed step again or undid a pause, at new cost. The task now records, in the write of
the outcome, that this job's run ended. A run interrupted before that write continues, and keeps the pause or cancel
asked for during it, which a retry used to erase.

Mock providers, a clock the tests move, no sleeps. The same checks run on PostgreSQL (tests/postgres).
"""

from __future__ import annotations

import asyncio

import pytest

import app.storage.repositories as repositories
from app.runtime.orchestrator.orchestrator import STOPPED
from app.schemas.job import JobStatus
from app.schemas.task import TaskStatus
from tests.integration.test_finished_run_not_retried import queued_resume, world  # noqa: F401 - a fixture
from tests.integration.test_task_concurrency import open_container
from tests.resume_retry_fixtures import (
    ALL_ENDS,
    PAST_BACKOFF,
    check_finished_run_is_not_repeated,
    check_interrupted_run_continues,
    check_late_worker_repeats_nothing,
    fail_job_result,
    fail_lease_release,
    failed_lesson,
    kill_after_outcome_write,
    kill_before_job_result,
    lost,
    resume_ending,
)

ENDS = pytest.mark.parametrize("end", ALL_ENDS, ids=lambda s: s.value.lower())
NOT_FINAL = pytest.mark.parametrize("end", ALL_ENDS[:3], ids=lambda s: s.value.lower())


# --- the run ended ----------------------------------------------------------------------------------------------------


@ENDS
@pytest.mark.parametrize("inject", [kill_after_outcome_write, fail_lease_release, fail_job_result,
                                    kill_before_job_result],
                         ids=["killed-after-outcome", "lease-release", "job-result", "killed-before-job-result"])
async def test_a_run_that_ended_is_not_repeated(world, monkeypatch, end, inject) -> None:  # noqa: F811
    await check_finished_run_is_not_repeated(world, monkeypatch, end, inject)


@ENDS
async def test_the_retry_does_not_wait_for_a_lease_that_was_not_given_back(world, monkeypatch, end) -> None:  # noqa: F811
    task_id = await resume_ending(world, monkeypatch, end)
    fail_lease_release(world, monkeypatch)
    await world.c.task_worker.drain()
    stored = world.footprint(task_id)
    world.clock.offset += PAST_BACKOFF
    [job] = await world.c.task_worker.drain()
    assert world.c.orchestrator._tasks.lease(task_id) is not None  # still live
    assert job.status == (JobStatus.CANCELLED if end == TaskStatus.CANCELLED else JobStatus.DONE)
    assert world.footprint(task_id) == stored


@ENDS
async def test_a_failed_event_write_does_not_retry_the_job(world, monkeypatch, end) -> None:  # noqa: F811
    """The event bus reports a failing store and goes on: only the event is missing."""
    task_id = await resume_ending(world, monkeypatch, end)
    tasks, real_save, real_lock = world.c.orchestrator._tasks, world.c.orchestrator._tasks.save, \
        repositories._lock_event_order
    seen, failed = [], []

    def save(task, **kwargs):
        real_save(task, **kwargs)
        seen.append(task.status)

    def lock(session):
        if not failed and TaskStatus.RUNNING in seen and seen[-1] in STOPPED:
            failed.append(True)
            raise lost("INSERT INTO events")
        real_lock(session)

    monkeypatch.setattr(tasks, "save", save)
    monkeypatch.setattr(repositories, "_lock_event_order", lock)
    [job] = await world.c.task_worker.drain()
    assert failed and (job.attempts, job.task_status) == (1, end.value) and not job.active
    stored = world.footprint(task_id)
    assert await world.drain_later() == [] and world.footprint(task_id) == stored


@pytest.mark.parametrize("end", [TaskStatus.FAILED, TaskStatus.PAUSED], ids=lambda s: s.value.lower())
async def test_a_new_request_still_resumes_the_task(world, monkeypatch, end) -> None:  # noqa: F811
    """Only the job whose run ended is spent: the next request continues, and repeats no completed step."""
    service = world.c.task_service
    task_id = await resume_ending(world, monkeypatch, end)
    fail_lease_release(world, monkeypatch)
    await world.c.task_worker.drain()
    [first] = await world.drain_later()
    calls = dict(world.llm.calls)
    _, second = service.enqueue_resume(task_id)
    assert second.job_id != first.job_id
    [job] = await world.drain_later()
    assert (job.status, service.get(task_id).status) == (JobStatus.DONE, TaskStatus.COMPLETED)
    for agent in ("request_interpreter", "knowledge_diagnostic"):
        assert world.llm.calls[agent] == calls[agent]
    assert world.llm.calls["research"] == calls["research"] + (1 if end == TaskStatus.FAILED else 0)


@ENDS
async def test_a_worker_that_looked_before_the_run_ended_repeats_nothing(world, tmp_path, monkeypatch,  # noqa: F811
                                                                         end) -> None:
    other, llm = open_container(tmp_path / "data", clock=world.clock)
    try:
        await check_late_worker_repeats_nothing(world, other, llm, monkeypatch, end)
    finally:
        other.close()


# --- the run was interrupted ------------------------------------------------------------------------------------------


@ENDS
async def test_a_run_whose_outcome_was_not_stored_is_finished(world, monkeypatch, end) -> None:  # noqa: F811
    await check_interrupted_run_continues(world, monkeypatch, end)


@NOT_FINAL
async def test_a_resume_interrupted_before_its_first_step_is_not_taken_for_finished(world, monkeypatch,  # noqa: F811
                                                                                    end) -> None:
    """The task still has the state it was resumed from, which is also a state a run ends in."""
    service, orchestrator = world.c.task_service, world.c.orchestrator
    task_id = await queued_resume(world, monkeypatch, end)
    resumed_from, calls = service.get(task_id).status, dict(world.llm.calls)
    real, interrupted = orchestrator._run, []

    async def run(task, lease):
        if not interrupted:
            interrupted.append(True)
            raise lost("SELECT tasks")
        return await real(task, lease)

    monkeypatch.setattr(orchestrator, "_run", run)
    await world.c.task_worker.drain()
    assert interrupted and service.get(task_id).status == resumed_from and dict(world.llm.calls) == calls
    [job] = await world.drain_later()
    assert (job.status, job.attempts, service.get(task_id).status) == (JobStatus.DONE, 2, end)
    assert dict(world.llm.calls) != calls


@pytest.mark.parametrize(("request_", "end"), [("pause", TaskStatus.PAUSED), ("cancel", TaskStatus.CANCELLED)],
                         ids=["pause", "cancel"])
async def test_a_request_made_before_the_worker_died_is_kept(world, monkeypatch, request_, end) -> None:  # noqa: F811
    """The learner asks during a model call and the worker dies in it: the retry stops before any new call. (One
    that dies while the task is still being planned repeats the planning call first, like a retried RUN.)"""
    service = world.c.task_service
    task_id = await failed_lesson(world)
    service.enqueue_resume(task_id)
    in_call = asyncio.Event()

    async def generate(request):
        in_call.set()
        await asyncio.Event().wait()  # never answers

    with monkeypatch.context() as hung:
        hung.setattr(world.llm, "generate", generate)
        worker = asyncio.create_task(world.c.task_worker.drain())
        await in_call.wait()
        getattr(service, request_)(task_id)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
    assert service.get(task_id).status == TaskStatus.RUNNING
    calls, spent = dict(world.llm.calls), len(world.c.spend.entries(task_id=task_id))
    [job] = await world.drain_later()
    assert service.get(task_id).status == end and job.attempts == 2
    assert (dict(world.llm.calls), len(world.c.spend.entries(task_id=task_id))) == (calls, spent)


async def test_a_task_cancelled_between_two_attempts_stays_cancelled(world, monkeypatch) -> None:  # noqa: F811
    task_id = await failed_lesson(world)
    world.c.task_service.enqueue_resume(task_id)
    orchestrator, real = world.c.orchestrator, world.c.orchestrator._run

    async def run(task, lease):
        raise lost("SELECT tasks")

    monkeypatch.setattr(orchestrator, "_run", run)
    await world.c.task_worker.drain()
    monkeypatch.setattr(orchestrator, "_run", real)
    assert orchestrator.request_cancel(task_id).status == TaskStatus.CANCELLED  # its queued job is still there
    stored = world.footprint(task_id)
    [job] = await world.drain_later()
    assert job.status == JobStatus.CANCELLED and world.footprint(task_id) == stored
