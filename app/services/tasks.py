"""Task application service: the single entry point used by the API and the CLI."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from app.artifacts.service import ArtifactService
from app.runtime.orchestrator.orchestrator import RESUMABLE, Orchestrator, TaskBusy, stopped_when
from app.runtime.workflows.lesson_evaluation import LESSON_TASK
from app.runtime.workflows.lesson_evaluation import WORKFLOW_ID as EVALUATION_WORKFLOW
from app.runtime.workflows.lesson_generation import WORKFLOW_ID as LESSON_WORKFLOW
from app.schemas.artifact import Artifact
from app.schemas.common import new_id
from app.schemas.lease import learner_writes
from app.schemas.events import Event
from app.schemas.job import JobConflict, JobKind, TaskJob
from app.schemas.lesson import DiagnosticAnswers, LessonRequest
from app.schemas.plans import UsageKind
from app.schemas.review import WITHDRAWN_MESSAGE, LessonHeld, ReleaseStatus
from app.schemas.task import Task, TaskStatus
from app.services.plans import Charge, PlanService, counted
from app.services.releases import LessonReleaseService
from app.runtime.tasks.state_machine import InvalidTransition
from app.storage.repositories import NotFound, SqlEventRepository, SqlTaskJobRepository, SqlTaskRepository

__all__ = ["JobConflict", "TaskBusy", "TaskService"]

logger = logging.getLogger(__name__)


class TaskService:
    """Two ways to execute a task. The `enqueue_*` methods (the API) validate, persist a job and return at once; the
    worker (app/services/worker.py) runs the job. The awaiting methods (`create_and_run`, `run`, `submit_answers`,
    `resume`, ...) run the workflow in the caller, for the CLI demos and the services that drive tasks themselves."""

    def __init__(self, orchestrator: Orchestrator, tasks: SqlTaskRepository, events: SqlEventRepository,
                 artifacts: ArtifactService, jobs: SqlTaskJobRepository | None = None,
                 job_max_attempts: int = 3, has_profile: Callable[[str], bool] | None = None,
                 releases: LessonReleaseService | None = None, plans: PlanService | None = None) -> None:
        self._orchestrator = orchestrator
        # Lesson approval (Important item 2): a lesson task created for a learner in a class that approves lessons
        # gets its PENDING release in the creating request; an evaluation of a held lesson is refused.
        self.releases = releases
        # Monthly allowances (app/services/plans.py; None: plans are off). A lesson or evaluation is counted before its
        # task exists (PlanAllowanceExhausted: nothing is created or spent), and settled by how the task ends.
        self.plans = plans
        # Whether a learner has a profile row: a lesson may be queued before onboarding (no profile yet), and then a
        # missing learner row is not a deletion (`learner_writes(profile=False)`). Without it, assumed so.
        self._has_profile = has_profile or (lambda learner_id: True)
        self._tasks = tasks
        self._events = events
        self._artifacts = artifacts
        self._jobs = jobs
        self._job_max_attempts = job_max_attempts

    # --- background execution: validate, enqueue, return ----------------------------------------------------------

    def enqueue_task(self, *, request: str, learner_id: str, user_id: str,
                     idempotency_key: str | None = None) -> tuple[Task, TaskJob | None]:
        """Create a lesson task from its request and queue its execution. With an `idempotency_key`, a repeated
        call by the same user returns the same task and job (JobConflict when the key was used for another request).
        No job (None) when the lesson was already withdrawn: its task is cancelled and nothing is queued (#99)."""
        # Refused once the learner is deleted (also while it is being deleted); a learner without a profile may queue.
        with self._writes(learner_id):
            return self._enqueue_task(request=request, learner_id=learner_id, user_id=user_id,
                                      idempotency_key=idempotency_key)

    def _enqueue_task(self, *, request: str, learner_id: str, user_id: str,
                      idempotency_key: str | None) -> tuple[Task, TaskJob | None]:
        task_id = None
        if idempotency_key is not None:
            digest = hashlib.sha256(json.dumps(["task", user_id, idempotency_key]).encode()).hexdigest()
            task_id = f"task_{digest[:24]}"
        existed = task_id is not None and self._exists(task_id)
        task_id = task_id or new_id("task")
        # A retry of a request that was not queued yet is counted here again (one event either way); one whose task ran
        # keeps its outcome.
        new = not existed or self._tasks.get(task_id).status == TaskStatus.CREATED
        with self._counted(UsageKind.LESSON, task_id, self._charge(user_id, learner_id)) if new else nullcontext():
            if not existed:  # a retry of an earlier request keeps what was decided for it then
                self._request_release(task_id, learner_id)
            task = self._orchestrator.create_task(request=request, learner_id=learner_id, user_id=user_id,
                                                  task_id=task_id)
        if idempotency_key is not None and (task.request != request or task.learner_id != learner_id or task.user_id != user_id):
            raise JobConflict(task.task_id)
        if idempotency_key is not None and task.status != TaskStatus.CREATED:  # a retry of a request that already ran
            job = self._job_store().latest_for_task(task.task_id)
            if job is not None or task.status == TaskStatus.CANCELLED:  # cancelled before it was queued: still no job
                return task, job
        # A job can be claimed as soon as it is stored, so a lesson already withdrawn is stopped before it has one
        # (issue #99). A departure that commits after this check finds the task written and cancels it.
        stopped = self._stop_if_withdrawn(task)
        if stopped is not task:
            return stopped, self._job_store().latest_for_task(task.task_id)
        job = self._enqueue(task.task_id, JobKind.RUN, {})
        # Again for a departure since that check, in case its own settling fails (that is only logged).
        stopped = self._stop_if_withdrawn(task)
        if stopped is not task:  # the job was cancelled with it: answer with its stored state
            job = self._job_store().latest_for_task(task.task_id) or job
        return stopped, job

    def enqueue_answers(self, task_id: str, payload: dict) -> tuple[Task, TaskJob]:
        """Validate the answers to whatever the task is waiting on (InvalidInput, InvalidTransition) and queue them.
        The same answers submitted again while queued return the same job; different ones get JobConflict."""
        task = self._tasks.get(task_id)
        if task.status != TaskStatus.WAITING or task.waiting is None:
            raise InvalidTransition(f"task {task_id} is not waiting for answers")
        node_id = task.waiting.node_id
        data = self._orchestrator.check_input(task, node_id, payload)
        with self._writes(task.learner_id, task_id):
            return task, self._enqueue(task_id, JobKind.SUBMIT_INPUT,
                                       {"node_id": node_id, "answers": data, "task_version": task.version})

    def enqueue_assessment_for(self, learner_id: str, task_id: str,
                               answers: DiagnosticAnswers) -> tuple[Task, TaskJob]:
        task = self._tasks.get(task_id)
        if task.learner_id != learner_id:
            raise NotFound(f"task {task_id} does not belong to learner {learner_id}")
        return self.enqueue_answers(task_id, answers.model_dump(mode="json"))

    def enqueue_evaluation(self, lesson_task_id: str, *, user_id: str) -> tuple[Task, TaskJob]:
        """Create the evaluation task of a completed lesson and queue its execution."""
        lesson = self._tasks.get(lesson_task_id)
        with self._writes(lesson.learner_id, lesson_task_id):
            task = self.create_evaluation(lesson_task_id, user_id=user_id)
            return task, self._enqueue(task.task_id, JobKind.RUN, {})

    def enqueue_resume(self, task_id: str) -> tuple[Task, TaskJob]:
        """Queue the continuation of a paused, failed or abandoned task (InvalidTransition when it cannot resume,
        LessonHeld when it is a withdrawn lesson: nothing is queued, so nothing is spent on it, issue #96)."""
        task = self._tasks.get(task_id)
        if task.status not in RESUMABLE and not self._orchestrator.waiting_on_work(task):
            raise InvalidTransition(f"task {task_id} in status {task.status.value} cannot be resumed")
        # Before the enqueue: a job can be claimed as soon as it is stored.
        if self.withdrawn(task_id):
            raise LessonHeld(WITHDRAWN_MESSAGE)
        with self._writes(task.learner_id, task_id), self._recounted(task):
            job = self._enqueue(task_id, JobKind.RESUME, {})
            # Again for a departure since that check: its settling ran before this job was stored, or failed.
            if self.withdrawn(task_id):
                try:
                    self.cancel(task_id)
                except InvalidTransition:  # the settling cancelled the task: only this job is left
                    self._job_store().cancel_queued(task_id)
                raise LessonHeld(WITHDRAWN_MESSAGE)
            return task, job

    def enqueue_recovery(self, task_id: str) -> tuple[TaskJob, bool]:
        """Queue the continuation of a task left mid-run by a worker that died with no job left to reclaim (the
        sweeper). Returns (the task's active job, whether this call queued it): when the task already has an active
        job, that job will continue it and nothing is added."""
        task = self._tasks.get(task_id)  # NotFound once the learner's data is deleted
        job = TaskJob(job_id=new_id("job"), task_id=task_id, kind=JobKind.RECOVER, dedupe_key="RECOVER",
                      max_attempts=self._job_max_attempts)
        # LearnerDataGone when the deletion lands after the read: the task row, deleted with the learner's data, is the
        # check (a lesson may have been queued before onboarding, with no profile row)
        with learner_writes(task.learner_id, task_id, profile=False):
            return self._job_store().enqueue(job)

    def _writes(self, learner_id: str, task_id: str | None = None):
        """The writes of a request for this learner's task: refused once the learner or the task is deleted."""
        return learner_writes(learner_id, task_id, profile=self._has_profile(learner_id))

    def job(self, task_id: str) -> TaskJob | None:
        """The task's latest job (None for a task that was only ever run in-process)."""
        return self._jobs.latest_for_task(task_id) if self._jobs is not None else None

    def jobs(self, task_id: str) -> list[TaskJob]:
        return self._jobs.for_task(task_id) if self._jobs is not None else []

    def _enqueue(self, task_id: str, kind: JobKind, payload: dict) -> TaskJob:
        """One active job per task: the same work again returns the queued job; other work is a JobConflict."""
        body = json.dumps({k: v for k, v in payload.items() if k != "task_version"}, sort_keys=True)
        dedupe_key = f"{kind.value}:{hashlib.sha256(body.encode()).hexdigest()[:32]}"
        job = TaskJob(job_id=new_id("job"), task_id=task_id, kind=kind, payload=payload, dedupe_key=dedupe_key,
                      max_attempts=self._job_max_attempts)
        active, inserted = self._job_store().enqueue(job)
        if not inserted and active.dedupe_key != dedupe_key:
            raise JobConflict(task_id)
        return active

    def _job_store(self) -> SqlTaskJobRepository:
        if self._jobs is None:
            raise RuntimeError("no job queue is configured")
        return self._jobs

    # --- in-process execution --------------------------------------------------------------------------------------

    async def create_and_run(self, *, request: str, learner_id: str, user_id: str) -> Task:
        task_id = new_id("task")
        with self._counted(UsageKind.LESSON, task_id, self._charge(user_id, learner_id)):
            self._request_release(task_id, learner_id)
            task = self._stop_if_withdrawn(self._orchestrator.create_task(
                request=request, learner_id=learner_id, user_id=user_id, task_id=task_id))
        if task.status == TaskStatus.CANCELLED:
            return task
        return await self.run(task.task_id)

    def create_lesson(self, *, lesson_request: LessonRequest, learner_id: str, user_id: str,
                      metadata: dict | None = None) -> Task:
        """A lesson task whose request is already structured (no interpretation step). `metadata` may carry the
        task's budget."""
        task_id = new_id("task")
        with self._counted(UsageKind.LESSON, task_id, self._charge(user_id, learner_id, metadata)):
            self._request_release(task_id, learner_id)
            return self._stop_if_withdrawn(self._orchestrator.create_planned_task(
                request=lesson_request.raw_request, learner_id=learner_id, user_id=user_id,
                workflow_id=LESSON_WORKFLOW, lesson_request=lesson_request, inputs={}, metadata=metadata,
                task_id=task_id))

    # --- monthly allowances (app/services/plans.py) -----------------------------------------------------------------

    def _charge(self, user_id: str, learner_id: str, metadata: dict | None = None) -> Charge:
        """Who pays for a new lesson: the teacher's workspace for an assigned one, else `user_id`."""
        return self.plans.lesson_charge(user_id, learner_id, metadata) if self.plans is not None else Charge(user_id)

    def _counted(self, kind: UsageKind, task_id: str, charge: Charge):
        """Takes a place for the lesson or evaluation created in the block. It stays held until the task ends."""
        return counted(self.plans, charge, kind, task_id, task_id=task_id, settle=False,
                       gone=lambda: not self._exists(task_id))

    def _recounted(self, task: Task):
        """A failed lesson or evaluation gave its place back, and so may one that was never run: running it takes one
        again (PlanAllowanceExhausted). One that still has its place keeps it."""
        workflow = task.plan.workflow_id if task.plan is not None else LESSON_WORKFLOW  # failed before it was planned
        kind = {LESSON_WORKFLOW: UsageKind.LESSON, EVALUATION_WORKFLOW: UsageKind.EVALUATION}.get(workflow)
        if task.status not in (TaskStatus.FAILED, TaskStatus.CREATED) or kind is None or self.plans is None \
                or self.plans.holds(task.task_id):
            return nullcontext()
        made = kind == UsageKind.LESSON and not self.plans.own_lesson(task.task_id)
        return self._counted(kind, task.task_id, self._charge(task.user_id, task.learner_id, task.metadata)
                             if made else self.plans.charge_on(task))

    def _settled(self, task: Task) -> Task:
        """After anything that can end a task. A failure here never fails the work: the sweeper settles it later."""
        if self.plans is not None:
            try:
                self.plans.task_ended(task)
            except Exception as exc:  # noqa: BLE001 - see above
                logger.warning("task %s: its usage could not be settled: %s", task.task_id, type(exc).__name__)
        return task

    def _exists(self, task_id: str) -> bool:
        try:
            self._tasks.get(task_id)
            return True
        except NotFound:
            return False

    def _request_release(self, task_id: str, learner_id: str) -> None:
        """Before the lesson task is created (Important item 2): the release, when one is due, is stored first, so a
        task never exists without the release it was owed. A failure here creates no task and the request can be
        retried; a task that failed to be created after it leaves a release of no task, never shown."""
        if self.releases is not None:
            self.releases.request(task_id, learner_id)

    def withdrawn(self, task_id: str) -> bool:
        """Whether the task is a lesson its learner's departure withdrew (final: it is held for good)."""
        return self.releases is not None and self.releases.held(task_id) == ReleaseStatus.WITHDRAWN

    async def stop_withdrawn(self, task_id: str) -> Task | None:
        """For the worker and the sweeper (issue #96), before they run or queue anything: when the task is a withdrawn
        lesson, cancel it, whatever state it was left in, and return it as stored now (one that already ended stays as
        it is). None when it is not withdrawn. Decided by the release alone, so it holds when the departure's own
        cleanup failed or has not run yet. TaskBusy while another worker's lease is live."""
        if not self.withdrawn(task_id):
            return None
        task = await self._orchestrator.stop(task_id)
        if task.status == TaskStatus.CANCELLED:
            self._job_store().cancel_queued(task_id)
        return self._settled(task)

    def stop_withdrawn_now(self, task_id: str) -> Task | None:
        """`stop_withdrawn` for synchronous callers (the sweeper)."""
        return _run_sync(self.stop_withdrawn(task_id)) if self.withdrawn(task_id) else None

    @contextmanager
    def withdrawal_stops(self) -> Iterator[None]:
        """A lesson run inside the block is cancelled once its release is withdrawn: before anything of it runs, or at
        its next step (the worker; a departure can land after `stop_withdrawn` looked)."""
        with stopped_when(self.withdrawn):
            yield

    def _stop_if_withdrawn(self, task: Task) -> Task:
        """Once a lesson task is written, before it is run or queued: when its learner left the approving class between
        the release and the task (the departure withdrew a release of no task yet, so it had nothing to stop), cancel
        it before any of it runs, so a withdrawn lesson spends nothing (issues #59, #99). A departure after this point
        finds the task. Returns `task` itself when there is nothing to stop, else the task as stored now."""
        if task.status != TaskStatus.CREATED or not self.withdrawn(task.task_id):
            return task
        try:
            return self.cancel(task.task_id)
        except InvalidTransition:  # it ended meanwhile (e.g. the departure's own settling cancelled it)
            return self._tasks.get(task.task_id)

    def create_planned(self, *, request: LessonRequest, learner_id: str, user_id: str, workflow_id: str,
                       inputs: dict[str, str], metadata: dict | None = None, task_id: str | None = None) -> Task:
        """A task for a known workflow (e.g. curriculum planning) with its inputs; not run yet. With a deterministic
        `task_id`, an existing task of that id is returned instead of a second one being created."""
        return self._orchestrator.create_planned_task(
            request=request.raw_request, learner_id=learner_id, user_id=user_id, workflow_id=workflow_id,
            lesson_request=request, inputs=inputs, metadata=metadata, task_id=task_id)

    async def run(self, task_id: str) -> Task:
        """Execute a created task until it completes, waits, pauses or fails."""
        with self._recounted(self._tasks.get(task_id)):
            return self._settled(await self._orchestrator.run(task_id))

    async def submit_assessment_for(self, learner_id: str, task_id: str, answers: DiagnosticAnswers) -> Task:
        task = self._tasks.get(task_id)
        if task.learner_id != learner_id:
            raise NotFound(f"task {task_id} does not belong to learner {learner_id}")
        return await self.submit_assessment(task_id, answers)

    async def submit_assessment(self, task_id: str, answers: DiagnosticAnswers) -> Task:
        return await self.submit_answers(task_id, answers.model_dump(mode="json"))

    async def submit_answers(self, task_id: str, payload: dict) -> Task:
        """Attach the learner's answers to whatever the task is waiting on, then resume it.

        The waiting node validates the payload (diagnostic answers or assessment answers)."""
        task = self._tasks.get(task_id)
        if task.status != TaskStatus.WAITING or task.waiting is None:
            raise InvalidTransition(f"task {task_id} is not waiting for answers")
        return self._settled(await self._orchestrator.submit_input(task_id, task.waiting.node_id, payload))

    async def start_evaluation(self, lesson_task_id: str, *, user_id: str) -> Task:
        """Start the post-lesson evaluation of a completed lesson task. Runs until it waits for answers."""
        task = self.create_evaluation(lesson_task_id, user_id=user_id)
        return await self.run(task.task_id)

    def create_evaluation(self, lesson_task_id: str, *, user_id: str, metadata: dict | None = None) -> Task:
        """The evaluation task of a completed lesson task, created but not run (`metadata`: e.g. a learning cycle's
        step key)."""
        lesson = self._tasks.get(lesson_task_id)
        if lesson.status != TaskStatus.COMPLETED or lesson.plan is None or lesson.plan.workflow_id != LESSON_WORKFLOW:
            raise InvalidTransition(f"task {lesson_task_id} is not a completed lesson")
        if self.releases is not None:
            self.releases.check(lesson_task_id)  # a held lesson is not evaluated (LessonHeld, 409)
        task_id = new_id("task")
        charge = self.plans.charge_on(lesson, user_id=user_id) if self.plans is not None else Charge(user_id)
        with self._counted(UsageKind.EVALUATION, task_id, charge):
            return self._orchestrator.create_planned_task(
                request=f"Evaluate lesson {lesson_task_id}", learner_id=lesson.learner_id, user_id=user_id,
                workflow_id=EVALUATION_WORKFLOW, lesson_request=lesson.plan.lesson_request,
                inputs={LESSON_TASK: lesson_task_id}, metadata=metadata, task_id=task_id,
            )

    async def resume(self, task_id: str, *, run_id: str | None = None) -> Task:
        """`run_id`: see `Orchestrator.resume` (a RESUME job passes its id, so its retry repeats no run that ended)."""
        with self._recounted(self._tasks.get(task_id)):
            return self._settled(await self._orchestrator.resume(task_id, run_id=run_id))

    def invalidate(self, task_id: str, node_ids: list[str]) -> list[str]:
        return self._orchestrator.invalidate(task_id, node_ids)

    def save(self, task: Task) -> None:
        self._tasks.save(task)

    def list_for_learner(self, learner_id: str) -> list[Task]:
        return self._tasks.list_for_learner(learner_id)

    def verify_artifact(self, artifact: Artifact) -> str | None:
        return self._artifacts.verify(artifact)

    def discard_artifact_object(self, artifact: Artifact) -> None:
        self._artifacts.discard_object(artifact)

    def export_artifact(self, artifact_id: str, target: Path) -> Path:
        """Copy an artifact's content to a local file (streamed). The artifact itself stays in the object store."""
        artifact = self._artifacts.get(artifact_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        self._artifacts.copy_object_to(artifact.uri, target)
        return target

    def pause(self, task_id: str) -> Task:
        return self._orchestrator.request_pause(task_id)

    def cancel(self, task_id: str) -> Task:
        """Cancel a task. A task waiting on outside work (a video generation job) also has that work released: the
        job is cancelled at the provider when it supports it, otherwise recorded as cancelled locally."""
        before = self._tasks.get(task_id)
        on_work = self._orchestrator.waiting_on_work(before)
        task = self._orchestrator.request_cancel(task_id)
        if self._jobs is not None:  # queued work for a cancelled task never starts
            self._jobs.cancel_queued(task_id)
        if on_work:
            _run_sync(self._orchestrator.release(task_id))
            task = self._tasks.get(task_id)
        return self._settled(task)

    def get(self, task_id: str) -> Task:
        return self._tasks.get(task_id)

    def artifacts(self, task_id: str) -> list[Artifact]:
        self._tasks.get(task_id)
        return self._artifacts.list_for_task(task_id)

    def artifact_content(self, artifact_id: str) -> tuple[Artifact, bytes]:
        return self._artifacts.get(artifact_id), self._artifacts.read(artifact_id)

    def events(self, task_id: str) -> list[Event]:
        self._tasks.get(task_id)
        return self._events.list_for_task(task_id)


def _run_sync(coro: Coroutine) -> Any:
    """Run a coroutine to completion from synchronous code, even when the caller's thread runs an event loop."""
    result: dict = {}

    def target() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:  # re-raised in the caller's thread
            result["error"] = exc

    thread = threading.Thread(target=target, name="task-release")
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")
