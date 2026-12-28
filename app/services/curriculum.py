"""Curriculum application service: learning goals, their curricula, the next learning action and lessons started
from it. The API and the demos use it; the curriculum state itself is only changed by the CurriculumEngine.

- A goal is created once per idempotency key (without one, per its content); its target concepts come from the
  request or, for a target level, from the knowledge base's concepts up to that level.
- A curriculum is planned by a `curriculum_planning` task. Building the same goal again reuses the finished task
  (or resumes an unfinished one) and stores no second version when nothing changed.
- Changing a goal's definition or target date replans its curriculum as a new version; history is kept.
- The next learning action is computed from every goal's curriculum and the learner model, deterministically.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from app.curriculum.engine import CurriculumEngine
from app.curriculum.planner import targets_for_level
from app.curriculum.tracker import DEFAULT_FRAMEWORK, FRAMEWORK_KEY, CurriculumTracker, TrackedGoals
from app.curriculum.validation import CurriculumValidationError
from app.learner.memory import LearnerMemoryService, UnknownGoal
from app.observability.scope import ExecutionScope, UsageLedger
from app.pedagogy.graph import ConceptGraph
from app.pedagogy.knowledge import KnowledgeBase
from app.runtime.workflows.curriculum_planning import AS_OF_KEY, CAPABILITY, GOAL_INPUT, REASON_INPUT
from app.runtime.workflows.curriculum_planning import WORKFLOW_ID as CURRICULUM_WORKFLOW
from app.runtime.workflows.lesson_generation import FOCUS_KEY, GOAL_KEY
from app.observability.events import EventBus
from app.schemas.common import utcnow
from app.schemas.lease import learner_writes
from app.schemas.curriculum import (
    LESSON_ACTIONS,
    Curriculum,
    CurriculumStatus,
    CurriculumVersion,
    GoalInput,
    GoalSpec,
    GoalUpdate,
    NextLearningAction,
    ReplanReason,
    curriculum_id_for,
)
from app.schemas.assignment import ASSIGNMENT_KEYS, GoalLocked, goal_language
from app.schemas.events import EventType
from app.schemas.learner import GoalStatus, LearningGoal, stable_id
from app.schemas.lesson import LessonRequest
from app.schemas.pedagogy import LessonFocus
from app.runtime.tasks.state_machine import InvalidTransition
from app.schemas.task import Task, TaskStatus
from app.services.tasks import TaskService

BUILD_KEY = "curriculum_build"  # Task.metadata: the idempotency key of a curriculum build
LESSON_CAPABILITIES = ["lesson.text", "lesson.review", "slides.plan"]


class InvalidGoal(ValueError):
    """The goal cannot be planned: unknown concepts, an unknown level, or a conflicting idempotency key."""


LEARNER_ASSIGNED_FIELDS = frozenset({"priority", "status"})  # what a learner may change on an assigned goal (D7)


def check_assigned_update(goal: LearningGoal, data: GoalUpdate) -> None:
    """The learner's change to a goal their teacher assigned (#62, D7 and D13): only `priority`, and pausing or
    resuming (`ACTIVE` <-> `PAUSED`). Nothing of a COMPLETED or CANCELLED assigned goal changes. GoalLocked (409)
    otherwise, before anything is written."""
    if not data.model_fields_set <= LEARNER_ASSIGNED_FIELDS:
        raise GoalLocked()
    if goal.status not in (GoalStatus.ACTIVE, GoalStatus.PAUSED):
        raise GoalLocked()
    if data.status is not None and data.status not in (GoalStatus.ACTIVE, GoalStatus.PAUSED):
        raise GoalLocked()


class CurriculumService:
    def __init__(self, memory: LearnerMemoryService, knowledge: KnowledgeBase, engine: CurriculumEngine,
                 tasks: TaskService, events: EventBus, clock: Callable[[], datetime] = utcnow) -> None:
        # Whether a goal is locked by an active class assignment of a class its learner is on (set by the container to
        # AssignmentService.locks; None: no goal is locked).
        self.goal_lock: Callable[[LearningGoal], bool] | None = None
        self._memory = memory
        self._knowledge = knowledge
        self._engine = engine
        self._tracker = CurriculumTracker(memory, engine)
        self._tasks = tasks
        self._events = events
        self._clock = clock

    @property
    def engine(self) -> CurriculumEngine:
        return self._engine

    def _scope(self) -> ExecutionScope:
        return ExecutionScope(events=self._events, usage=UsageLedger())

    def follow_goal(self, goal_id: str) -> CurriculumStatus | None:
        """Set the goal's curriculum status from the goal as stored now (#65); call it after a goal status change."""
        return self._tracker.follow_goal(goal_id)

    # --- goals --------------------------------------------------------------------------------------------------

    async def create_goal(self, learner_id: str, data: GoalInput) -> tuple[LearningGoal, bool]:
        # Refused once the learner is deleted, inside each write's own transaction (LearnerDataGone, 404).
        with learner_writes(learner_id):
            return await self._create_goal(learner_id, data)

    async def _create_goal(self, learner_id: str, data: GoalInput) -> tuple[LearningGoal, bool]:
        """Returns (goal, created). The same idempotency key (or, without one, the same content) returns the stored
        goal instead of creating a second one."""
        fields = data.model_dump(mode="json", exclude={"idempotency_key", "metadata"})
        key = data.idempotency_key or stable_id("goalreq", *(str(fields[k]) for k in sorted(fields)))
        goal_id = stable_id("goal", learner_id, key)
        try:
            existing = self._memory.goal(goal_id)
        except UnknownGoal:
            existing = None
        framework = data.metadata.get(FRAMEWORK_KEY) or self._memory.framework_for(learner_id, data.domain,
                                                                                    DEFAULT_FRAMEWORK)
        targets, source = await self._targets(data.domain, data.target_concepts, data.target_level, framework)
        if existing is not None:
            same = (existing.domain, existing.target_level, existing.target_concepts) == \
                   (data.domain, data.target_level, targets)
            if not same:
                raise InvalidGoal(f"idempotency key {data.idempotency_key!r} was used for a different goal")
            return existing, False
        now = self._clock()
        goal = LearningGoal(
            goal_id=goal_id, learner_id=learner_id, title=data.title, description=data.description,
            domain=data.domain, target_level=data.target_level, target_concepts=targets, target_source=source,
            target_date=data.target_date, priority=data.priority, status=GoalStatus.ACTIVE, created_at=now,
            updated_at=now, metadata={**data.metadata, FRAMEWORK_KEY: framework})
        self._memory.save_goal(goal)
        self._scope().emit(EventType.GOAL_CREATED, learner_id=learner_id, goal_id=goal_id, domain=goal.domain,
                           target_level=goal.target_level, targets=len(targets), priority=goal.priority)
        return goal, True

    async def resolve_targets(self, domain: str, concepts: list[str], level: str | None,
                              framework_id: str) -> tuple[list[str], str]:
        """The target concepts of a goal: the given knowledge-base concepts, or those up to a level (InvalidGoal)."""
        return await self._targets(domain, concepts, level, framework_id)

    async def graph(self, domain: str) -> ConceptGraph:
        return await self._knowledge.graph(domain)

    async def _targets(self, domain: str, concepts: list[str], level: str | None,
                       framework_id: str) -> tuple[list[str], str]:
        graph = await self._knowledge.graph(domain)
        if concepts:
            unknown = [c for c in concepts if c not in graph]
            if unknown:
                raise InvalidGoal(f"the knowledge base does not know these {domain} concepts: {unknown}")
            return list(concepts), "explicit"
        assert level is not None
        levels = self._memory.frameworks.get(framework_id).levels
        try:
            targets = targets_for_level(graph.concepts(), level, levels)
        except CurriculumValidationError as exc:
            raise InvalidGoal(str(exc)) from exc
        if not targets:
            raise InvalidGoal(f"the knowledge base has no {domain} concepts up to level {level}")
        return targets, "level"

    def goal(self, goal_id: str) -> LearningGoal:
        return self._memory.goal(goal_id)

    def goals(self, learner_id: str) -> list[LearningGoal]:
        return self._memory.goals(learner_id)

    async def update_goal(self, goal_id: str, data: GoalUpdate, *, user_id: str) -> tuple[LearningGoal, Task | None]:
        with learner_writes(self._memory.goal(goal_id).learner_id):  # as in `create_goal`
            return await self._update_goal(goal_id, data, user_id=user_id)

    async def _update_goal(self, goal_id: str, data: GoalUpdate, *, user_id: str) -> tuple[LearningGoal, Task | None]:
        """Apply the change; a changed definition or target date replans an existing curriculum (a new version)."""
        goal = self._memory.goal(goal_id)
        locked = self.goal_lock is not None and self.goal_lock(goal)
        if locked:  # before anything is resolved or written: a teacher-controlled field is a 409, not a 422
            check_assigned_update(goal, data)
        if goal.status == GoalStatus.COMPLETED and data.status is None:
            raise InvalidGoal(f"goal {goal_id} is completed")
        update = data.model_dump(exclude_unset=True, exclude={"clear_target_date"})
        if data.clear_target_date:
            update["target_date"] = None
        if "target_concepts" in update or "target_level" in update:
            framework = goal.metadata.get(FRAMEWORK_KEY) or DEFAULT_FRAMEWORK
            level = update.get("target_level", goal.target_level)
            concepts = update.get("target_concepts") or ([] if "target_level" in update else goal.target_concepts)
            update["target_concepts"], update["target_source"] = await self._targets(goal.domain, concepts, level,
                                                                                      framework)
        if "metadata" in update:  # the framework and an assignment link are not the learner's to change (#62)
            kept = {k: goal.metadata[k] for k in ASSIGNMENT_KEYS if k in goal.metadata}
            given = {k: v for k, v in update["metadata"].items() if k not in ASSIGNMENT_KEYS}
            update["metadata"] = {**given, FRAMEWORK_KEY: goal.metadata.get(FRAMEWORK_KEY), **kept}
        now = self._clock()

        stored_before: list[GoalStatus] = []  # the status this change replaced, as stored (under the goal's lock)

        def apply(current: LearningGoal) -> LearningGoal:
            stored_before[:] = [current.status]
            if locked:  # the lock's status rules hold against the goal as stored now (D7, D13)
                check_assigned_update(current, data)
            changes = {**update, "updated_at": now}
            if current.status == GoalStatus.COMPLETED and update.get("status", current.status) != GoalStatus.COMPLETED:
                changes["completed_at"] = None  # reopened: a completion time belongs to a completed goal only
            return LearningGoal.model_validate(current.model_copy(update=changes).model_dump())

        # One atomic update of the stored goal: a concurrent change (a teacher's new deadline, a refresh completing
        # it) is applied before or after this one, never overwritten by a stale copy.
        changed = self._memory.update_goal(goal_id, apply)
        if stored_before and changed.status != stored_before[0]:
            # This change moved the stored status (judged against the goal it replaced, not the earlier read `goal`):
            # the curriculum follows the goal as stored now, not `changed`, which a racing writer can make stale (#65).
            self.follow_goal(goal_id)
        self._scope().emit(EventType.GOAL_UPDATED, learner_id=goal.learner_id, goal_id=goal_id,
                           fields=sorted(update), status=changed.status.value)
        before, after = GoalSpec.of(goal), GoalSpec.of(changed)
        task = None
        if changed.is_active and self._engine.current(curriculum_id_for(goal_id)) is not None:
            definition = ("domain", "target_level", "target_concepts")
            if any(getattr(before, f) != getattr(after, f) for f in definition):
                task = await self.build_curriculum(goal_id, user_id=user_id, reason=ReplanReason.GOAL_CHANGED)
            elif before.target_date != after.target_date:
                task = await self.build_curriculum(goal_id, user_id=user_id, reason=ReplanReason.TARGET_DATE_CHANGED)
        return changed, task

    def _teaching_language(self, goal: LearningGoal) -> str:
        """What the goal's curriculum and lessons are written in: its assignment's teaching language, else the
        learner's own preference. Decided when the task is created and kept in its request."""
        profile = self._memory.get_or_create(goal.learner_id)
        return goal_language(goal) or profile.preferences.language_of_instruction

    # --- curricula ----------------------------------------------------------------------------------------------

    async def build_curriculum(self, goal_id: str, *, user_id: str, reason: ReplanReason | None = None) -> Task:
        with learner_writes(self._memory.goal(goal_id).learner_id):  # as in `create_goal`
            return await self._build_curriculum(goal_id, user_id=user_id, reason=reason)

    async def _build_curriculum(self, goal_id: str, *, user_id: str, reason: ReplanReason | None = None) -> Task:
        """Run (or reuse) the planning task for the goal's curriculum. Idempotent: the same goal, definition,
        current version and reason reuse the same task; an unfinished one is resumed, never duplicated."""
        goal = self._memory.goal(goal_id)
        if not goal.is_active:
            raise InvalidGoal(f"goal {goal_id} is {goal.status.value}: only an active goal is planned")
        current = self._engine.current(curriculum_id_for(goal_id))
        why = reason or (ReplanReason.INITIAL if current is None else ReplanReason.REBUILD)
        spec = GoalSpec.of(goal).model_dump_json()
        key = stable_id("build", goal_id, spec, current.version_id if current else "", why.value,
                        self._engine.config.fingerprint())
        given_up = 0
        for task in self._tasks.list_for_learner(goal.learner_id):
            if task.metadata.get(BUILD_KEY) != key:
                continue
            if task.status == TaskStatus.COMPLETED:
                return task
            if task.status in (TaskStatus.FAILED, TaskStatus.CANCELLED):
                given_up += 1
                continue
            return await self._drive_build(task)
        framework = goal.metadata.get(FRAMEWORK_KEY) or DEFAULT_FRAMEWORK
        request = LessonRequest(raw_request=f"Plan the curriculum for {goal.title or goal.description}",
                                subject=goal.domain, topic=goal.title or goal.domain, framework_id=framework,
                                target_level=goal.target_level,
                                language_of_instruction=self._teaching_language(goal),
                                capabilities=[CAPABILITY])
        # The task id is derived from the build key (and how many earlier attempts were given up), so concurrent
        # callers create one planning task, not one each; the task's lease then lets only one of them run it.
        task = self._tasks.create_planned(
            request=request, learner_id=goal.learner_id, user_id=user_id, workflow_id=CURRICULUM_WORKFLOW,
            inputs={GOAL_INPUT: goal_id, REASON_INPUT: why.value},
            metadata={BUILD_KEY: key, AS_OF_KEY: self._clock().isoformat()},
            task_id=stable_id("task", key, str(given_up)))
        return await self._drive_build(task)

    async def _drive_build(self, task: Task) -> Task:
        """Run or resume the build task once. Raises TaskBusy while another request runs it; a task another request
        finished meanwhile is returned as it is."""
        try:
            if task.status == TaskStatus.COMPLETED:
                return task
            return await (self._tasks.run(task.task_id) if task.status == TaskStatus.CREATED
                          else self._tasks.resume(task.task_id))
        except InvalidTransition:
            current = self._tasks.get(task.task_id)
            if current.status == TaskStatus.COMPLETED:
                return current
            raise

    def curriculum(self, goal_id: str, *, as_of: datetime | None = None) -> Curriculum | None:
        """The goal's current curriculum with its progress now (read-only: nothing is recorded)."""
        goal = self._memory.goal(goal_id)
        version = self._engine.current(curriculum_id_for(goal_id))
        record = self._engine.record(curriculum_id_for(goal_id))
        if version is None or record is None:
            return None
        when = as_of or self._clock()
        model = self._tracker.model(goal, [], when, create=False)  # a read: no profile is stored (#66 PR 3)
        counts = self._tracker.review_counts(model, {o.concept_id: o.evidence_required for o in version.objectives})
        progress = self._engine.progress(version, model, when, counts)
        objectives = [o.model_copy(update={"current_mastery": progress.of(o.objective_id).current_mastery,
                                           "status": progress.of(o.objective_id).status}) for o in version.objectives]
        versions = len(self._engine.versions(record.curriculum_id))
        if versions == 0:  # deleted with the learner's data since the version was read: no curriculum any more
            return None
        return Curriculum(curriculum_id=record.curriculum_id, learner_id=record.learner_id, goal_id=record.goal_id,
                          title=record.title, objectives=objectives, version=version.version,
                          version_id=version.version_id, versions=versions,
                          status=record.status, created_at=record.created_at, updated_at=record.updated_at,
                          progress=progress, warnings=version.warnings)

    def completion_time(self, goal: LearningGoal, as_of: datetime) -> datetime | None:
        """When the learner reached the mastery that completes the goal's current curriculum (D11; read-only, for a
        completion no refresh has recorded yet). None without a curriculum."""
        version = self._engine.current(curriculum_id_for(goal.goal_id))
        return self._tracker.completion_time(goal, version, as_of) if version is not None else None

    def versions(self, goal_id: str) -> list[CurriculumVersion]:
        self._memory.goal(goal_id)
        return self._engine.versions(curriculum_id_for(goal_id))

    # --- next learning action -----------------------------------------------------------------------------------

    async def tracked(self, learner_id: str, *, as_of: datetime | None = None) -> TrackedGoals:
        """Refresh every curriculum of the learner (transitions and completion are recorded once)."""
        when = as_of or self._clock()
        domains = sorted({g.domain for g in self._memory.goals(learner_id)})
        graphs = {d: await self._knowledge.graph(d) for d in domains}
        # Replanning needs a task (its artifacts belong to one): evaluations and explicit rebuilds replan. The refresh
        # writes (progress, transitions, a completed goal): refused once the learner is deleted (LearnerDataGone).
        with learner_writes(learner_id):
            return self._tracker.tracked(learner_id, when, graphs=graphs, replan=False, scope=self._scope())

    async def next_action(self, learner_id: str, *, as_of: datetime | None = None) -> NextLearningAction:
        """The learner's next action after a stored refresh, for a write that just changed what the learner knows (an
        answer, a grade, a finished cycle): the progress refresh and completion are stored and the selection is
        emitted (`learning.action_selected`). Each write is refused once the learner is deleted, so a deletion racing
        it leaves nothing and the request answers 404. A read uses `peek_next_action`."""
        self._memory.get(learner_id)  # unknown learners are rejected
        with learner_writes(learner_id):
            tracked = await self.tracked(learner_id, as_of=as_of)
            return self._tracker.next_action(learner_id, tracked, self._scope())

    async def peek_next_action(self, learner_id: str, *, as_of: datetime | None = None) -> NextLearningAction:
        """The learner's next action, read-only (issue #66 PR 3): computed in memory from the stored state as of
        `as_of` (default now; A1: a what-if, never stored). Nothing is written: no progress, no completion, no
        event. Completion is stored by the evidence write that reaches it, and by the sweeper."""
        self._memory.get(learner_id)  # unknown learners are rejected
        when = as_of or self._clock()
        graphs = {d: await self._knowledge.graph(d) for d in sorted({g.domain for g in self._memory.goals(learner_id)})}
        return self._tracker.next_action(learner_id, self._tracker.peek(learner_id, when, graphs=graphs))

    async def start_lesson(self, action: NextLearningAction, *, user_id: str) -> Task:
        """Start the lesson a LEARN / REVIEW / PRACTICE / EVALUATE action asks for, planned around its objective."""
        task = await self.create_lesson(action, user_id=user_id)
        return await self._tasks.run(task.task_id)

    async def create_lesson(self, action: NextLearningAction, *, user_id: str, metadata: dict | None = None,
                            cycle_artifact_id: str | None = None) -> Task:
        """The lesson task for the action, created but not run. `metadata` is added to the task's (a learning cycle's
        step key); `cycle_artifact_id` makes the lesson's LEARNING_ACTION derive from that LEARNING_CYCLE artifact."""
        if action.action not in LESSON_ACTIONS:
            raise InvalidGoal(f"a {action.action.value} action does not start a lesson")
        assert action.goal_id and action.objective_id and action.concept_id and action.curriculum_id
        goal = self._memory.goal(action.goal_id)
        version = self._engine.current(action.curriculum_id)
        if version is None or version.version != action.curriculum_version:
            raise InvalidGoal("the curriculum changed since this action was selected; ask for the next action again")
        objective = version.objective(action.objective_id)
        graph: ConceptGraph = await self._knowledge.graph(goal.domain)
        concept = graph.concept(objective.concept_id)
        focus = LessonFocus(action=action.action.value, concept_id=objective.concept_id,
                            objective_id=objective.objective_id, description=objective.description,
                            goal_id=goal.goal_id, curriculum_id=version.curriculum_id,
                            curriculum_version=version.version, action_id=action.action_id,
                            objective_artifact_id=version.artifact_ids.get(objective.objective_id),
                            cycle_artifact_id=cycle_artifact_id)
        request = LessonRequest(
            raw_request=f"{action.action.value.title()} {concept.name} ({goal.title or goal.domain})",
            subject=goal.domain, topic=concept.topic or concept.name,
            framework_id=goal.metadata.get(FRAMEWORK_KEY) or DEFAULT_FRAMEWORK, target_level=goal.target_level,
            language_of_instruction=self._teaching_language(goal), capabilities=LESSON_CAPABILITIES)
        return self._tasks.create_lesson(lesson_request=request, learner_id=goal.learner_id, user_id=user_id,
                                         metadata={**(metadata or {}), GOAL_KEY: goal.goal_id,
                                                   FOCUS_KEY: focus.model_dump(mode="json")})

    def lesson_for(self, learner_id: str, goal_id: str, concept_id: str) -> Task | None:
        """The learner's newest completed lesson for a goal's concept (started from one of its actions), if any; a
        lesson its teacher did not release, or one withdrawn when its learner left the class, is never reused (a
        pending one is, and the cycle waits for it)."""
        releases = self._tasks.releases
        found = [t for t in self._tasks.list_for_learner(learner_id)
                 if t.status == TaskStatus.COMPLETED and t.metadata.get(GOAL_KEY) == goal_id
                 and (t.metadata.get(FOCUS_KEY) or {}).get("concept_id") == concept_id
                 and not (releases is not None and releases.closed(t.task_id))]  # never a lesson closed for good
        return max(found, key=lambda t: (t.created_at, t.task_id), default=None)
