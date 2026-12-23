"""Issue #96: a database failure in the worker's last look at a lesson's release never makes a finished run run again.

Once a run has stopped and its result is stored, the worker reads the release once more, for a departure during the
last step. When that read failed, the job attempt counted as failed and was retried, and a retried RESUME ran again
what had already ended: a failed step, or a lesson that had just been paused.

Mock providers. The failure is injected into exactly the reads that follow the end of the run; a wrongly retried job
would be claimed, because the clock is moved past every backoff. What is checked is what reached the model provider,
what was spent and what was stored.
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import pytest
from sqlalchemy.exc import OperationalError

from app.schemas.job import JobKind, JobStatus
from app.schemas.review import LessonHeld, ReleaseStatus
from app.schemas.task import TaskStatus
from app.services.container import Container
from tests.conftest import LEARNER, add_demo_learner, answers_for
from tests.integration.test_task_concurrency import AHEAD, Clock, open_container

FAILING_RESEARCH = ["not json"] * 6  # every attempt of every retry layer of one run of the step
ENDS = pytest.mark.parametrize("end", [TaskStatus.WAITING, TaskStatus.FAILED, TaskStatus.PAUSED],
                               ids=lambda s: s.value.lower())
ALL_READS = 100


@dataclass
class World:
    c: Container
    llm: object
    clock: Clock
    learner: str
    class_id: str
    failed_reads: list[str] = field(default_factory=list)

    def footprint(self, task_id: str) -> tuple:
        """Everything another run of the task would add to or change."""
        service = self.c.task_service
        return (dict(self.llm.calls), self.c.spend.entries(task_id=task_id), service.get(task_id).model_dump_json(),
                [e.event_id for e in service.events(task_id)],
                sorted(a.artifact_id for a in service.artifacts(task_id)))

    async def drain_later(self) -> list:
        """The jobs that run once every backoff and lease is over."""
        self.clock.offset += AHEAD
        return await self.c.task_worker.drain()


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    c, llm = open_container(tmp_path / "data", clock=clock)
    learner = add_demo_learner(c)
    created = c.classes.create(teacher_id="t", tenant_id=None, name="Spanish")
    c.classes.join(learner, created.join_code, tenant_id=None)
    assert c.classes.repository.set_lesson_approval(created.class_id, True)
    yield World(c, llm, clock, learner, created.class_id)
    c.close()


async def queued_resume(world: World, monkeypatch, end: TaskStatus) -> str:
    """A PENDING lesson with a queued RESUME job whose run will end in this state, after paid steps that completed."""
    service = world.c.task_service
    task = await service.create_and_run(request=LEARNER["request"], learner_id=world.learner, user_id="u1")
    if end == TaskStatus.WAITING:  # paused before the second diagnostic round, which asks its questions and waits
        service.pause(task.task_id)
        task = await service.submit_assessment(task.task_id, answers_for(task))
        assert task.status == TaskStatus.PAUSED
    else:
        task = await service.submit_assessment(task.task_id, answers_for(task))
        world.llm.inject("research", *FAILING_RESEARCH)
        task = await service.submit_assessment(task.task_id, answers_for(task))
        assert (task.status, task.errors[-1].node_id) == (TaskStatus.FAILED, "research")
    if end == TaskStatus.FAILED:  # the step fails once more; a third run of it would succeed and go on
        world.llm.inject("research", *FAILING_RESEARCH)
    if end == TaskStatus.PAUSED:  # asked for during the first model call of the resumed run
        real, asked = world.llm.generate, []

        async def generate(request):
            if not asked:
                asked.append(service.pause(task.task_id))
            return await real(request)

        monkeypatch.setattr(world.llm, "generate", generate)
    assert world.c.lesson_releases.repository.get(task.task_id).status == ReleaseStatus.PENDING
    _, job = service.enqueue_resume(task.task_id)
    assert job.kind == JobKind.RESUME
    return task.task_id


def fail_reads_after_the_run(world: World, monkeypatch, times: int) -> None:
    """The next `times` reads of a release fail once a resumed run has returned: its result is stored by then."""
    repository, orchestrator = world.c.lesson_releases.repository, world.c.orchestrator
    real_get, real_resume, left = repository.get, orchestrator.resume, []

    def get(task_id):
        if left:
            left.pop()
            world.failed_reads.append(task_id)
            raise OperationalError("SELECT lesson_releases", {}, Exception("connection lost: secret=sk-test-123"))
        return real_get(task_id)

    async def resume(task_id, **kwargs):
        task = await real_resume(task_id, **kwargs)
        left.extend([None] * times)
        return task

    monkeypatch.setattr(repository, "get", get)
    monkeypatch.setattr(orchestrator, "resume", resume)


def leave_as_the_run_ends(world: World, monkeypatch, *, cleanup_fails: bool) -> None:
    """The learner leaves during the run's last step, after its last look at the release."""
    real, left = world.c.orchestrator._finish, []

    def finish(*args):
        if not left:
            left.extend(world.c.classes.remove(world.class_id, world.learner))
            if not cleanup_fails:  # it starts an event loop, so not on this thread
                with ThreadPoolExecutor(1) as pool:
                    pool.submit(asyncio.run, world.c.learning_cycle_service.settle_withdrawn(
                        world.learner, list(left))).result(60)
        return real(*args)

    monkeypatch.setattr(world.c.orchestrator, "_finish", finish)


# --- the finished run stands ------------------------------------------------------------------------------------------


@ENDS
@pytest.mark.parametrize("reads", [1, ALL_READS], ids=["one-read-fails", "every-read-fails"])
async def test_a_resumed_run_that_ended_is_not_run_again(world, monkeypatch, caplog, end, reads) -> None:
    service = world.c.task_service
    task_id = await queued_resume(world, monkeypatch, end)
    before = dict(world.llm.calls)
    with monkeypatch.context() as broken, caplog.at_level(logging.WARNING, logger="app.services.worker"):
        fail_reads_after_the_run(world, broken, reads)
        [job] = await world.c.task_worker.drain()
    assert set(world.failed_reads) == {task_id}  # the failure really happened, after the run
    assert (job.kind, job.status, job.attempts, job.task_status) == (JobKind.RESUME, JobStatus.DONE, 1, end.value)
    assert service.get(task_id).status == end
    assert dict(world.llm.calls) != before  # the run did something, once

    stored = world.footprint(task_id)
    assert await world.drain_later() == []
    assert world.footprint(task_id) == stored

    # The failure is reported: logged each time, and kept on the job when the release was never read.
    logged = [r.getMessage() for r in caplog.records if "release" in r.getMessage()]
    assert len(logged) == (1 if reads == 1 else 3)  # each failed read, and giving up
    assert len(world.failed_reads) == (1 if reads == 1 else 2)
    assert all(job.job_id in m and task_id in m for m in logged) and "OperationalError" in logged[0]
    if reads == 1:
        assert job.error is None
    else:
        assert "OperationalError" in job.error and job.error_category is None  # clients see no failure of the job
    assert "sk-test-123" not in (job.error or "") + caplog.text


@ENDS
async def test_the_lesson_goes_on_when_asked_and_completed_paid_steps_run_once(world, monkeypatch, end) -> None:
    """After the failure the lesson continues only on request, and the whole lesson pays for each step what a lesson
    without the failure pays."""
    service = world.c.task_service
    task_id = await queued_resume(world, monkeypatch, end)
    with monkeypatch.context() as broken:
        fail_reads_after_the_run(world, broken, ALL_READS)
        await world.c.task_worker.drain()
    assert await world.drain_later() == []  # nothing goes on by itself
    paid = dict(world.llm.calls)
    if end == TaskStatus.WAITING:
        service.enqueue_answers(task_id, answers_for(service.get(task_id)).model_dump(mode="json"))
    else:
        service.enqueue_resume(task_id)
    [job] = await world.drain_later()
    task = service.get(task_id)
    assert (job.status, task.status) == (JobStatus.DONE, TaskStatus.COMPLETED)
    assert world.llm.calls["request_interpreter"] == paid["request_interpreter"] == 1
    assert world.llm.calls["knowledge_diagnostic"] == 3
    # research: 6 calls per failed run, 1 when it completes, and that one is never repeated
    failed_runs = {TaskStatus.WAITING: 0, TaskStatus.FAILED: 2, TaskStatus.PAUSED: 1}[end]
    assert world.llm.calls["research"] == 6 * failed_runs + 1
    if end == TaskStatus.PAUSED:
        assert paid["research"] == world.llm.calls["research"]


# --- a withdrawn lesson is still stopped ------------------------------------------------------------------------------


@ENDS
@pytest.mark.parametrize("cleanup_fails", [False, True], ids=["settled", "cleanup-fails"])
async def test_one_failed_read_does_not_hide_a_departure_during_the_last_step(world, monkeypatch, end,
                                                                             cleanup_fails) -> None:
    task_id = await queued_resume(world, monkeypatch, end)
    leave_as_the_run_ends(world, monkeypatch, cleanup_fails=cleanup_fails)
    fail_reads_after_the_run(world, monkeypatch, 1)
    [job] = await world.c.task_worker.drain()
    assert world.failed_reads == [task_id]
    assert (job.status, job.attempts, job.error) == (JobStatus.CANCELLED, 1, None)
    assert world.c.task_service.get(task_id).status == TaskStatus.CANCELLED
    stored = world.footprint(task_id)
    assert await world.drain_later() == [] and world.footprint(task_id) == stored


@ENDS
async def test_a_withdrawn_lesson_whose_release_could_not_be_read_still_never_runs(world, monkeypatch, end) -> None:
    """Every read failed and so did the departure's cleanup: the lesson keeps its state, but nothing continues it."""
    service = world.c.task_service
    task_id = await queued_resume(world, monkeypatch, end)
    leave_as_the_run_ends(world, monkeypatch, cleanup_fails=True)
    with monkeypatch.context() as broken:
        fail_reads_after_the_run(world, broken, ALL_READS)
        [job] = await world.c.task_worker.drain()
    assert (job.status, service.get(task_id).status) == (JobStatus.DONE, end)
    assert world.c.lesson_releases.repository.get(task_id).status == ReleaseStatus.WITHDRAWN
    calls, spent = dict(world.llm.calls), world.c.spend.entries(task_id=task_id)
    if end == TaskStatus.WAITING:
        service.enqueue_answers(task_id, answers_for(service.get(task_id)).model_dump(mode="json"))
        [job] = await world.drain_later()
        assert (job.status, service.get(task_id).status) == (JobStatus.CANCELLED, TaskStatus.CANCELLED)
    else:
        with pytest.raises(LessonHeld):
            service.enqueue_resume(task_id)
        assert await world.drain_later() == []
    assert (dict(world.llm.calls), world.c.spend.entries(task_id=task_id)) == (calls, spent)


@ENDS
async def test_a_withdrawn_lesson_that_could_not_be_cancelled_is_by_the_retry(world, monkeypatch, end) -> None:
    """Only the read may be given up. A lesson known to be withdrawn is still to be cancelled, so failing to do it
    retries the job, and that runs nothing: the worker finds the lesson withdrawn before anything else."""
    task_id = await queued_resume(world, monkeypatch, end)
    leave_as_the_run_ends(world, monkeypatch, cleanup_fails=True)
    with monkeypatch.context() as broken:
        async def stop(task_id):
            raise OperationalError("UPDATE tasks", {}, Exception("connection lost"))

        broken.setattr(world.c.orchestrator, "stop", stop)
        [job] = await world.c.task_worker.drain()
    assert (job.status, job.attempts) == (JobStatus.QUEUED, 1) and "OperationalError" in job.error
    calls, spent = dict(world.llm.calls), world.c.spend.entries(task_id=task_id)
    [job] = await world.drain_later()
    assert (job.status, job.attempts) == (JobStatus.CANCELLED, 2)
    assert world.c.task_service.get(task_id).status == TaskStatus.CANCELLED
    assert (dict(world.llm.calls), world.c.spend.entries(task_id=task_id)) == (calls, spent)
