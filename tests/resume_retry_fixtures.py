"""Shared by the RESUME retry tests on SQLite and PostgreSQL (issue #96): a lesson whose queued RESUME will end in a
given state, one injected failure around the end of its run, and what a retry must leave alone. Mock providers."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy.exc import OperationalError

from app.runtime.orchestrator.orchestrator import STOPPED
from app.schemas.job import JobKind, JobStatus
from app.schemas.task import TaskStatus
from tests.conftest import LEARNER, answers_for
from tests.integration.test_finished_run_not_retried import FAILING_RESEARCH, World, queued_resume

ALL_ENDS = [TaskStatus.WAITING, TaskStatus.FAILED, TaskStatus.PAUSED, TaskStatus.COMPLETED, TaskStatus.CANCELLED]
PAST_BACKOFF = timedelta(minutes=1)  # past the retry's backoff, while a lease of five minutes is still live


class WorkerKilled(BaseException):
    """The process dies here: nothing in the worker handles it."""


def lost(what: str) -> OperationalError:
    return OperationalError(what, {}, Exception("connection lost"))


async def resume_ending(world: World, monkeypatch, end: TaskStatus) -> str:
    """`queued_resume` for every state a run can end in."""
    if end not in (TaskStatus.COMPLETED, TaskStatus.CANCELLED):
        return await queued_resume(world, monkeypatch, end)
    task_id = await failed_lesson(world)
    if end == TaskStatus.CANCELLED:
        during_the_next_call(world, monkeypatch, lambda: world.c.task_service.cancel(task_id))
    world.c.task_service.enqueue_resume(task_id)
    return task_id


async def failed_lesson(world: World) -> str:
    service = world.c.task_service
    task = await service.create_and_run(request=LEARNER["request"], learner_id=world.learner, user_id="u1")
    task = await service.submit_assessment(task.task_id, answers_for(task))
    world.llm.inject("research", *FAILING_RESEARCH)
    task = await service.submit_assessment(task.task_id, answers_for(task))
    assert task.status == TaskStatus.FAILED
    return task.task_id


def during_the_next_call(world: World, monkeypatch, act) -> None:
    """`act()` while the next model call is on its way."""
    real, done = world.llm.generate, []

    async def generate(request):
        if not done:
            done.append(True)
            act()
        return await real(request)

    monkeypatch.setattr(world.llm, "generate", generate)


def fail_once(monkeypatch, target, name: str, error: BaseException, when=lambda *args, **kwargs: True,
              times: int = 1) -> list:
    """The next call (or `times` calls) of `target.name` that `when` accepts raises `error` instead. Returns the
    failures so far."""
    real, failed = getattr(target, name), []

    def call(*args, **kwargs):
        if len(failed) < times and when(*args, **kwargs):
            failed.append(name)
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, call)
    return failed


def fail_lease_release(world: World, monkeypatch) -> list:
    return fail_once(monkeypatch, world.c.orchestrator._tasks, "release", lost("UPDATE tasks"))


def fail_job_result(world: World, monkeypatch) -> list:
    return fail_once(monkeypatch, world.c.task_worker._jobs, "finish", lost("UPDATE task_jobs"))


def kill_before_job_result(world: World, monkeypatch) -> list:
    return fail_once(monkeypatch, world.c.task_worker._jobs, "finish", WorkerKilled())


def kill_after_outcome_write(world: World, monkeypatch) -> list:
    """The process dies as soon as the write of the outcome has committed: no later write can add to it."""
    tasks, seen, failed = world.c.orchestrator._tasks, [], []
    real = tasks.save

    def save(task, **kwargs):
        real(task, **kwargs)
        seen.append(task.status)
        if not failed and task.status in STOPPED and TaskStatus.RUNNING in seen:
            failed.append("save")
            raise WorkerKilled()

    monkeypatch.setattr(tasks, "save", save)
    return failed


def fail_outcome_write(world: World, monkeypatch, end: TaskStatus) -> list:
    """The write of the state the run ended in, and each time it is made again in place (PAUSED never is: that write
    clears the pause request); the one that starts the resume (it still has its old state) works."""
    seen, orchestrator = [], world.c.orchestrator
    orchestrator._save_retries = (0.0, 0.0, 0.0)

    def is_outcome(task, **_) -> bool:
        seen.append(task.status)
        return task.status in STOPPED and TaskStatus.RUNNING in seen

    return fail_once(monkeypatch, orchestrator._tasks, "save", lost("UPDATE tasks"), is_outcome,
                     times=1 if end == TaskStatus.PAUSED else 1 + len(orchestrator._save_retries))


async def drain_through(world: World, *errors: type[BaseException]) -> None:
    """Run the available jobs; a failure of the queue itself leaves the worker's loop, as in `run_forever`."""
    try:
        await world.c.task_worker.drain()
    except errors:
        pass


async def check_finished_run_is_not_repeated(world: World, monkeypatch, end: TaskStatus, inject) -> None:
    """One failure after the outcome was stored: the retry records that outcome and changes nothing else."""
    service = world.c.task_service
    task_id = await resume_ending(world, monkeypatch, end)
    before = dict(world.llm.calls)
    failed = inject(world, monkeypatch)
    await drain_through(world, OperationalError, WorkerKilled)
    assert len(failed) == 1
    assert service.get(task_id).status == end and dict(world.llm.calls) != before  # it ran, once, to its end
    job = service.job(task_id)
    assert job.kind == JobKind.RESUME and job.active  # so it is claimed again
    stored = world.footprint(task_id)

    [retried] = await world.drain_later()
    assert (retried.job_id, retried.attempts, retried.task_status) == (job.job_id, 2, end.value)
    assert retried.status == (JobStatus.CANCELLED if end == TaskStatus.CANCELLED else JobStatus.DONE)
    assert world.footprint(task_id) == stored
    assert await world.drain_later() == [] and world.footprint(task_id) == stored


async def check_interrupted_run_continues(world: World, monkeypatch, end: TaskStatus) -> None:
    """The outcome itself could not be stored: the run is not over. The retry finishes it, keeps a pause or cancel
    asked for during it, and repeats no completed step."""
    service = world.c.task_service
    task_id = await resume_ending(world, monkeypatch, end)
    failed = fail_outcome_write(world, monkeypatch, end)
    await world.c.task_worker.drain()
    assert len(failed) == (1 if end == TaskStatus.PAUSED else 4)
    task, job = service.get(task_id), service.job(task_id)
    assert task.status not in STOPPED and (job.status, job.attempts) == (JobStatus.QUEUED, 1)
    calls, spent = dict(world.llm.calls), world.c.spend.entries(task_id=task_id)

    [retried] = await world.drain_later()
    task = service.get(task_id)
    assert retried.attempts == 2
    if end == TaskStatus.FAILED:  # the step that failed is not a completed one: it runs again, and works this time
        assert (retried.status, task.status) == (JobStatus.DONE, TaskStatus.COMPLETED)
        assert {k: world.llm.calls[k] for k in ("request_interpreter", "knowledge_diagnostic")} == \
            {k: calls[k] for k in ("request_interpreter", "knowledge_diagnostic")}
        assert world.llm.calls["research"] == calls["research"] + 1
        return
    assert task.status == end
    assert retried.status == (JobStatus.CANCELLED if end == TaskStatus.CANCELLED else JobStatus.DONE)
    assert (dict(world.llm.calls), world.c.spend.entries(task_id=task_id)) == (calls, spent)


async def check_late_worker_repeats_nothing(world: World, other, other_llm, monkeypatch, end: TaskStatus) -> None:
    """Two workers with the same job: the second read the task before the first one's run ended, and gets the task's
    lease after it. Only the look under the lease can tell it."""
    task_id = await resume_ending(world, monkeypatch, end)
    job_id = world.c.task_service.job(task_id).job_id
    early = other.task_service.get(task_id)
    await world.c.task_worker.drain()
    stored = world.footprint(task_id)
    tasks = other.orchestrator._tasks
    real, reads = tasks.get, []

    def get(task_id):
        reads.append(task_id)
        return early if len(reads) == 1 else real(task_id)

    monkeypatch.setattr(tasks, "get", get)
    task = await other.orchestrator.resume(task_id, run_id=job_id)
    assert len(reads) == 2 and task.status == end
    assert not other_llm.calls and world.footprint(task_id) == stored
