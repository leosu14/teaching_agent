"""Lesson and evaluation tasks. Every route serves `TaskView`: the internal `Task` (workflow state with answer keys,
provider requests, metadata) never leaves the service layer.

Routes that would run a task's workflow (create, answers, evaluation, resume) only validate and queue the work, then
answer 202 Accepted with the task and its job; the worker runs it (app/services/worker.py). Clients poll
`GET /tasks/{task_id}` (the `Location` header) until `job.status` is no longer QUEUED or RUNNING, or read
`GET /tasks/{task_id}/stream` (server-sent events: status, progress, end; app/services/progress_stream.py) instead.
Polling keeps working as before."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Response
from fastapi.responses import StreamingResponse
from pydantic import Field

from app.api.auth import Principal
from app.api.authorization import Access, access, owned_task, principal
from app.api.deps import container
from app.api.streaming import EventStreamResponse, principal_key
from app.schemas.artifact import ArtifactView
from app.schemas.common import Schema
from app.schemas.events import LearnerEvent
from app.schemas.job import TaskJob
from app.schemas.lesson import LearnerAnswer
from app.schemas.task import Task, TaskView
from app.services.container import Container

router = APIRouter(prefix="/tasks", tags=["tasks"])


class CreateTask(Schema):
    request: str = Field(min_length=1, max_length=2000)
    learner_id: str = Field(min_length=1, max_length=128)
    # Deprecated and ignored: the task's user is the authenticated principal.
    user_id: str | None = Field(default=None, min_length=1, max_length=128)


def accepted(response: Response, queued: tuple[Task, TaskJob | None]) -> TaskView:
    task, job = queued
    response.headers["Location"] = f"/tasks/{task.task_id}"
    return TaskView.of(task, job)


def withheld(view: TaskView, owner: str, a: Access, c: Container) -> TaskView:
    """The view without its result and artifact ids when it is a lesson held for its teacher's release and the
    principal is its learner (issue #97); a teacher reading a learner of their class sees it whole."""
    if a.principal.may_access(owner) and c.lesson_releases.held(view.task_id) is not None:
        return view.model_copy(update={"result": None, "artifact_ids": []})
    return view


@router.post("", response_model=TaskView, status_code=202)
def create_task(body: CreateTask, response: Response, p: Principal = Depends(principal),
                a: Access = Depends(access), c: Container = Depends(container),
                idempotency_key: str | None = Header(default=None, min_length=1, max_length=128)) -> TaskView:
    """Create a lesson task and queue it. With an `Idempotency-Key` header, a retried request returns the same task
    instead of creating another (409 when the key was already used for a different request). A lesson withdrawn before
    it was queued (its learner left the approving class meanwhile) answers CANCELLED with no job (issue #99)."""
    owner = a.check(body.learner_id)
    view = accepted(response, c.task_service.enqueue_task(request=body.request, learner_id=body.learner_id,
                                                          user_id=p.user_id, idempotency_key=idempotency_key))
    a.stored(owner)
    # a retry under the same key can answer with a lesson that already ran and is held (issue #97): as GET /tasks/{id}
    return withheld(view, owner, a, c)


class StartEvaluation(Schema):
    # Deprecated and ignored: the evaluation's user is the authenticated principal.
    user_id: str | None = Field(default=None, min_length=1, max_length=128)


class SubmitAnswers(Schema):
    answers: list[LearnerAnswer] = Field(min_length=1)


@router.post("/{task_id}/evaluation", response_model=TaskView, status_code=202, dependencies=[Depends(owned_task)])
def start_evaluation(task_id: str, response: Response, body: StartEvaluation | None = None,
                     p: Principal = Depends(principal), c: Container = Depends(container)) -> TaskView:
    """Create the post-lesson evaluation task of a completed lesson task and queue it."""
    return accepted(response, c.task_service.enqueue_evaluation(task_id, user_id=p.user_id))


@router.post("/{task_id}/answers", response_model=TaskView, status_code=202, dependencies=[Depends(owned_task)])
def submit_answers(task_id: str, body: SubmitAnswers, response: Response,
                   c: Container = Depends(container)) -> TaskView:
    """Validate the answers to whatever the task is WAITING on (422 when they do not fit) and queue its
    continuation."""
    return accepted(response, c.task_service.enqueue_answers(task_id, body.model_dump(mode="json")))


@router.get("/{task_id}", response_model=TaskView)
def get_task(task_id: str, owner: str = Depends(owned_task), a: Access = Depends(access),
             c: Container = Depends(container)) -> TaskView:
    """The task. To its learner, a lesson held for its teacher's release keeps its status, job, release, errors and
    cost, with no result and no artifact ids (issue #97); a teacher reading a learner of their class sees it whole."""
    view = TaskView.of(c.task_service.get(task_id), c.task_service.job(task_id))
    release = c.lesson_releases.status(task_id)
    if release is None:
        return view
    return withheld(view.model_copy(update={"release": release.value}), owner, a, c)


@router.post("/{task_id}/pause", response_model=TaskView, dependencies=[Depends(owned_task)])
def pause_task(task_id: str, c: Container = Depends(container)) -> TaskView:
    return TaskView.of(c.task_service.pause(task_id), c.task_service.job(task_id))


@router.post("/{task_id}/resume", response_model=TaskView, status_code=202, dependencies=[Depends(owned_task)])
def resume_task(task_id: str, response: Response, c: Container = Depends(container)) -> TaskView:
    """Queue the continuation of a paused, failed or abandoned task from its last checkpoint. A withdrawn lesson (its
    learner left the approving class) is refused with 409 LessonHeld and nothing is queued (issue #96)."""
    return accepted(response, c.task_service.enqueue_resume(task_id))


@router.post("/{task_id}/cancel", response_model=TaskView, dependencies=[Depends(owned_task)])
def cancel_task(task_id: str, c: Container = Depends(container)) -> TaskView:
    return TaskView.of(c.task_service.cancel(task_id), c.task_service.job(task_id))


@router.get("/{task_id}/artifacts", response_model=list[ArtifactView])
def task_artifacts(task_id: str, owner: str = Depends(owned_task), a: Access = Depends(access),
                   c: Container = Depends(container)) -> list[ArtifactView]:
    """The task's artifacts; none to the learner of a lesson held for its teacher's release (issue #97)."""
    artifacts = c.task_service.artifacts(task_id)
    if a.principal.may_access(owner) and c.lesson_releases.held(task_id) is not None:
        return []
    return [ArtifactView.of(x) for x in artifacts]


@router.get("/{task_id}/events", response_model=list[LearnerEvent], dependencies=[Depends(owned_task)])
def task_events(task_id: str, c: Container = Depends(container)) -> list[LearnerEvent]:
    return [LearnerEvent.of(e) for e in c.task_service.events(task_id)]


@router.get("/{task_id}/stream", response_class=StreamingResponse, dependencies=[Depends(owned_task)],
            responses={200: {"content": {"text/event-stream": {}}}})
async def task_stream(task_id: str, p: Principal = Depends(principal), a: Access = Depends(access),
                      c: Container = Depends(container),
                      last_event_id: str | None = Header(default=None)) -> EventStreamResponse:  # long: the cursor 400s
    """The task's progress as server-sent events (`status`, `progress`, `end`, `reconnect`; docs/architecture.md).
    `Last-Event-ID` resumes after a cursor the stream sent (400 when it cannot be read); 429 when too many streams
    are open. Access is checked again, with this route's rule, before every send: when it fails the stream stops
    without another frame."""
    stream = c.progress_streams.task(task_id, principal=principal_key(p), cursor=last_event_id,
                                     check_access=lambda: a.check(c.ownership.task(task_id)))
    return EventStreamResponse(stream)
