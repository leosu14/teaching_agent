"""Lesson approval before release (Important item 2).

A class's teacher may require approving lessons before its learners see them (`classes.lesson_approval`). The
decision is taken when a lesson is requested: `request` (called by the TaskService when it creates a lesson task,
inside the request's learner-writes guard) stores a PENDING release for the first class of the learner that requires
approval. No release row means released, so nothing changes for learners in no such class or for lessons requested
before the setting was turned on.

A lesson is *held* while its release is anything but APPROVED (PENDING, REJECTED or WITHDRAWN), whatever its learner's
roster: leaving or being removed from the class never releases it (issue #59). Every learner surface of a held lesson
asks `check` (or `held`) and refuses (`LessonHeld`, 409): the reading, a teaching session (its start, reads, answers,
pause, resume and cancel), an evaluation, an attempt on its items, its artifacts' content; a learning cycle observes it
and waits BLOCKED (PENDING), fails (REJECTED) or is cancelled (WITHDRAWN). The learner's metadata reads show nothing of
it either (issue #97): `GET /tasks/{id}`, and `POST /tasks` replayed under its idempotency key, keep the task's
status, job, release, errors and cost but no result and no artifact ids, `GET /tasks/{id}/artifacts` is empty, and
`GET /learning-cycles/{id}/artifacts` leaves out the artifacts that belong to it (`released`).

A learner who leaves (or is removed from) a class cannot have that class's teacher decide their lessons any more, so
the roster change withdraws their PENDING releases of that class in the same transaction
(`SqlClassRepository.remove`): WITHDRAWN is final, held for good and never reused, and the learner's next lesson is
requested afresh. A teacher's decision is a compare-and-set on PENDING too, so of a decision and a departure that race,
exactly one moves the release.

The teacher decides through the class routes (`taught_class`): a decision is final, a compare-and-set on PENDING."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from app.artifacts.service import ArtifactService
from app.learner.memory import LearnerMemoryService, UnknownLearner
from app.schemas.artifact import Artifact
from app.schemas.classroom import Classroom
from app.schemas.common import utcnow
from app.schemas.events import EventType
from app.schemas.lease import learner_writes
from app.schemas.review import (
    CLOSED_STATUSES,
    HELD_MESSAGE,
    REJECTED_MESSAGE,
    WITHDRAWN_MESSAGE,
    LessonHeld,
    LessonRelease,
    LessonReleaseView,
    ReleaseConflict,
    ReleaseStatus,
)
from app.schemas.task import Task, TaskStatus
from app.storage.repositories import NotFound, SqlClassRepository, SqlLessonReleaseRepository, SqlTaskRepository


class ReleaseNotFound(Exception):
    """No release of this lesson for this class, or its learner left the class: the uniform 404."""

    def __init__(self) -> None:
        super().__init__("not found")


class LessonReleaseService:
    def __init__(self, repository: SqlLessonReleaseRepository, classes: SqlClassRepository, tasks: SqlTaskRepository,
                 artifacts: ArtifactService, memory: LearnerMemoryService, events=None,
                 clock: Callable[[], datetime] = utcnow) -> None:
        self.repository = repository
        self._classes = classes
        self._tasks = tasks
        self._artifacts = artifacts
        self._memory = memory
        self._events = events
        self._clock = clock

    # --- requesting and the gate ---------------------------------------------------------------------------------

    def request(self, task_id: str, learner_id: str) -> LessonRelease | None:
        """A PENDING release for a lesson task about to be created, when a class of its learner requires approval.
        Called inside the creating request's learner-writes guard and before the task row is written, so a lesson
        task never exists without the release it was owed; idempotent (a task keeps its first release)."""
        existing = self.repository.get(task_id)
        if existing is not None:
            return existing
        while True:  # ends: each pass that finds no member saw the learner leave one more class
            class_id = self._classes.approving_class(learner_id)
            if class_id is None:
                return None
            release = self.repository.request(LessonRelease(
                task_id=task_id, learner_id=learner_id, class_id=class_id, status=ReleaseStatus.PENDING,
                requested_at=self._clock()))
            if release is not None:
                self._emit(EventType.LESSON_RELEASE_REQUESTED, release)
                return release
            # the learner left that class between the read and the insert: look again (issue #59)

    def held(self, task_id: str) -> ReleaseStatus | None:
        """PENDING, REJECTED or WITHDRAWN while the lesson is held from its learner; None when it is released
        (APPROVED, or no release). The learner's roster is never consulted (issue #59)."""
        release = self.repository.get(task_id)
        if release is None or release.status == ReleaseStatus.APPROVED:
            return None
        return release.status

    def status(self, task_id: str) -> ReleaseStatus | None:
        """What the task view shows: the release's status; None without a release."""
        release = self.repository.get(task_id)
        return release.status if release is not None else None

    def check(self, task_id: str) -> None:
        status = self.held(task_id)
        if status is not None:
            raise LessonHeld(_MESSAGES[status])

    def check_artifact(self, artifact_id: str) -> None:
        """`check` for the lesson task that stored the artifact (an unknown artifact is left to the caller)."""
        try:
            artifact = self._artifacts.get(artifact_id)
        except (NotFound, KeyError):
            return
        self.check(artifact.task_id)

    def released(self, artifacts: list[Artifact]) -> list[Artifact]:
        """The artifacts that belong to no held lesson, in order. An artifact belongs to the lesson task that stored it
        and, when it derives from an artifact of a held lesson (a learning cycle's artifact citing the cycle's lesson),
        to that lesson too. A parent that cannot be found is left to the caller, as in `check_artifact`."""
        owners: dict[str, str | None] = {a.artifact_id: a.task_id for a in artifacts}
        held: dict[str, bool] = {}

        def is_held(task_id: str | None) -> bool:
            if task_id is None:
                return False
            if task_id not in held:
                held[task_id] = self.held(task_id) is not None
            return held[task_id]

        def owner(artifact_id: str) -> str | None:
            if artifact_id not in owners:
                try:
                    owners[artifact_id] = self._artifacts.get(artifact_id).task_id
                except (NotFound, KeyError):
                    owners[artifact_id] = None
            return owners[artifact_id]

        return [a for a in artifacts if not is_held(a.task_id) and not any(is_held(owner(p)) for p in a.parent_ids)]

    def closed(self, task_id: str) -> bool:
        """Held for good (REJECTED or WITHDRAWN): never reused by a learning cycle."""
        return self.held(task_id) in CLOSED_STATUSES

    def withdrawn(self, task_ids: list[str]) -> None:
        """Record the releases a learner's departure withdrew (`ClassService.remove` returned their ids)."""
        for task_id in task_ids:
            release = self.repository.get(task_id)
            if release is not None and release.status == ReleaseStatus.WITHDRAWN:
                self._emit(EventType.LESSON_RELEASE_WITHDRAWN, release)

    # --- the teacher's side --------------------------------------------------------------------------------------

    def for_class(self, classroom: Classroom, status: ReleaseStatus | None = None) -> list[LessonReleaseView]:
        """The class's releases of learners still on its roster, newest first. A WITHDRAWN release is never listed:
        its learner left while it was pending, and no teacher decides it any more."""
        members = {m.learner_id for m in self._classes.members(classroom.class_id)}
        names: dict[str, str] = {}
        out = []
        for release in self.repository.for_class(classroom.class_id, status):
            if release.learner_id not in members or release.status == ReleaseStatus.WITHDRAWN:
                continue
            view = self._view(release, names)
            if view is not None:
                out.append(view)
        return out

    def release_for(self, classroom: Classroom, task_id: str) -> LessonRelease:
        """The release of this lesson for this class, its learner still on the roster and the release not WITHDRAWN;
        ReleaseNotFound otherwise (a withdrawn lesson is never shown to, or decided by, a teacher)."""
        release = self.repository.get(task_id)
        if release is None or release.class_id != classroom.class_id or release.status == ReleaseStatus.WITHDRAWN \
                or self._classes.member(classroom.class_id, release.learner_id) is None:
            raise ReleaseNotFound()
        return release

    def view(self, classroom: Classroom, task_id: str) -> LessonReleaseView:
        view = self._view(self.release_for(classroom, task_id), {})
        if view is None:
            raise ReleaseNotFound()
        return view

    def decide(self, classroom: Classroom, task_id: str, status: ReleaseStatus, *, teacher_id: str,
               note: str | None) -> LessonReleaseView:
        """Approve or reject a completed lesson. Final: the same decision again returns the release as it is; the
        other decision, or a lesson that has not completed, is ReleaseConflict."""
        assert status in (ReleaseStatus.APPROVED, ReleaseStatus.REJECTED)
        release = self.release_for(classroom, task_id)
        if release.status == ReleaseStatus.PENDING:
            task = self._task(task_id)
            if task.status != TaskStatus.COMPLETED:
                raise ReleaseConflict(f"the lesson is {task.status.value}: it can be decided on once it is completed")
            note = (note or "").strip() or None
            with learner_writes(release.learner_id, task_id):  # refused once the learner's data is deleted
                won = self.repository.decide(task_id, status, at=self._clock(), by=teacher_id, note=note)
            release = self.release_for(classroom, task_id)
            if won:
                self._emit(EventType.LESSON_RELEASE_APPROVED if status == ReleaseStatus.APPROVED
                           else EventType.LESSON_RELEASE_REJECTED, release)
        if release.status != status:
            raise ReleaseConflict(f"the lesson was already {release.status.value.lower()}")
        return self.view(classroom, task_id)

    # --- parts ---------------------------------------------------------------------------------------------------

    def _task(self, task_id: str) -> Task:
        try:
            return self._tasks.get(task_id)
        except NotFound:
            raise ReleaseNotFound() from None

    def _view(self, release: LessonRelease, names: dict[str, str]) -> LessonReleaseView | None:
        try:
            task = self._tasks.get(release.task_id)
        except NotFound:  # its task was never created (the request failed after the release): nothing to show
            return None
        if release.learner_id not in names:
            try:
                names[release.learner_id] = self._memory.get(release.learner_id).display_name or release.learner_id
            except UnknownLearner:
                names[release.learner_id] = release.learner_id
        lesson = self._artifacts.find(task.task_id, "lesson") if task.status == TaskStatus.COMPLETED else None
        request = task.plan.lesson_request if task.plan is not None else None
        return LessonReleaseView(
            task_id=task.task_id, lesson_id=lesson.artifact_id if lesson is not None else None,
            learner_id=release.learner_id, display_name=names[release.learner_id],
            topic=request.topic if request is not None else task.request[:200],
            subject=request.subject if request is not None else "", task_status=task.status.value,
            status=release.status, requested_at=release.requested_at, decided_at=release.decided_at,
            note=release.note)

    def _emit(self, type: str, release: LessonRelease) -> None:
        """Ids and the status only: never the teacher's note."""
        if self._events is not None:
            self._events.emit(type, task_id=release.task_id, learner_id=release.learner_id,
                              class_id=release.class_id, status=release.status.value)


_MESSAGES = {ReleaseStatus.PENDING: HELD_MESSAGE, ReleaseStatus.REJECTED: REJECTED_MESSAGE,
             ReleaseStatus.WITHDRAWN: WITHDRAWN_MESSAGE}
