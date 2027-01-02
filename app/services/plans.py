"""Plans: which features an account has, and how much it may use in a month (TA_PLANS_ENABLED, off by default).

Who pays. One rule, in one place (`charge`), from stored records only:
- Assigned work is paid by the teacher's workspace: the account of the teacher whose class has the assignment. Work is
  assigned when it is on a goal that an active assignment gave to this learner, who is on that class's roster now, and
  the goal still asks for what was assigned (a learner who left the class could change it, and join again). So a
  student can use no teacher's allowance but that of a class they are in, and only for what was assigned to them.
- Everything else is paid by the account of the signed-in person who asked for it: a student's independent practice, a
  teacher's own lessons. What is done on a lesson counts against the one who asked for the lesson.
Assigned work never moves to the student's own allowance: it stops when the workspace's, or the student's fair share
of it (`student_limits`), is used up. Once the learner has left the class, or the assignment is cancelled, what they go
on with is their own.

What is counted, in calendar months of UTC:
- Lessons and evaluations: a place is held when the task is created, used when it completes, and given back when it
  fails, or is cancelled before any provider was asked. Resuming a failed one takes a place again, in the month of the
  resume. A lesson counts in the month its place was taken, also when it finishes in the next.
- An assigned lesson is one place for the whole class. Every student gets a version of their own, made when they reach
  it: the first takes the place, and the others join it, in later months too. Their provider use is recorded apart
  (`copies_month_scope`), not against the workspace's speech and searches. A lesson made for the same student again
  takes another place, shared the same way. A place counts in the fair share of the student whose version took it.
- Tutoring actions: starting a teaching session, each answer or question in it, and each graded answer to an
  assessment item, for every student. Given back when nothing was stored. Repeating a request counts nothing.
- Speech, searches, tokens and cost: by the spend ledger, attempt by attempt, in the monthly scopes of `scope_for` and
  `task_scope`. A retry that was or may have been billed counts again. What was spent on a failed lesson stays counted.

A process that dies in between leaves a place held; `reconcile` settles it from the task's stored state, before an
account is refused and on every sweep.

The plan is always the stored one. Nothing here is read from a request."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote

from app.observability.spend import AccountScope, BudgetScope, SpendStore
from app.runtime.workflows.curriculum_planning import GOAL_INPUT
from app.runtime.workflows.curriculum_planning import WORKFLOW_ID as CURRICULUM_WORKFLOW
from app.runtime.workflows.lesson_evaluation import LESSON_TASK
from app.runtime.workflows.lesson_generation import FOCUS_KEY, GOAL_KEY
from app.schemas.assignment import ClassAssignment
from app.schemas.classroom import Classroom
from app.schemas.identity import NewUser, UserStatus
from app.schemas.learner import LearningGoal, stable_id
from app.schemas.plans import (
    ALLOWANCE_OF,
    COUNTER_OF,
    AccountDisabled,
    Allowance,
    AllowanceFull,
    AllowanceSource,
    AllowanceView,
    ClassAllowance,
    MonthUsage,
    MyPlan,
    Period,
    PlanCatalog,
    PlanFeatureUnavailable,
    PlanFeatureView,
    PlanId,
    PlanNotAssignable,
    PlanView,
    StudentAllowanceView,
    StudentLimits,
    StudentUsage,
    Subscription,
    UsageEvent,
    UsageKind,
    UsageMonth,
    UsageState,
    WorkspaceUsage,
    account_month_scope,
    copies_month_scope,
    period_of,
    period_start,
    shift_period,
    student_month_scope,
    student_ref,
)
from app.schemas.task import Task, TaskStatus
from app.schemas.usage import BudgetDefaults, TaskBudget
from app.services.budgets import BudgetExhausted, PlanAllowanceExhausted, budget_cause
from app.services.identity import IdentityService
from app.storage.plans import LIVE, AssignedWork, SqlPlanRepository
from app.storage.repositories import (
    NotFound,
    SqlAssignmentRepository,
    SqlClassRepository,
    SqlTaskJobRepository,
    SqlTaskRepository,
)

logger = logging.getLogger(__name__)

GRACE = timedelta(minutes=10)  # a place held this recently may belong to a request that is still being made
ACTION_TIMEOUT = timedelta(hours=1)  # a tutoring action still held after this lost its process: it counts as used
_PRINTABLE = "".join(chr(c) for c in range(33, 127) if chr(c) != "%")


@dataclass(frozen=True)
class Charge:
    """Who pays for a piece of work."""

    payer: str  # the signed-in person whose account it is
    student: str | None = None  # assigned work: the learner it is for. The payer is then their teacher
    lesson: str | None = None  # an assigned lesson: what was assigned (assignment and concept)


class PlanService:
    def __init__(self, repository: SqlPlanRepository, catalog: PlanCatalog, identity: IdentityService, *,
                 issuer: str, tasks: SqlTaskRepository, jobs: SqlTaskJobRepository, spend: SpendStore,
                 classes: SqlClassRepository, assignments: SqlAssignmentRepository,
                 goal: Callable[[str], LearningGoal | None]) -> None:
        self._repo = repository
        self.catalog = catalog
        self._identity = identity
        self._issuer = issuer
        self._tasks = tasks
        self._jobs = jobs
        self._spend = spend
        self._classes = classes
        self._assignments = assignments
        self._goal = goal

    # --- who pays ---------------------------------------------------------------------------------------------------

    def charge(self, user_id: str, learner_id: str, goal_id: str | None, concept_id: str | None = None) -> Charge:
        """Who pays for work on a learner's goal that `user_id` asks for (see the module). `concept_id`: of a lesson."""
        if goal_id is None:
            return Charge(user_id)
        for assignment, record in self._assignments.for_learner(learner_id):
            if record.goal_id != goal_id or not assignment.is_active:
                continue
            if self._classes.member(assignment.class_id, learner_id) is None:  # left, or not of the class's school
                continue
            classroom, goal = self._classes.get(assignment.class_id), self._goal(goal_id)
            if classroom is not None and goal is not None and _as_assigned(goal, assignment):
                return Charge(classroom.teacher_id, learner_id,
                              f"{assignment.assignment_id}:{concept_id}" if concept_id is not None else None)
        return Charge(user_id)

    def charge_on(self, task: Task, *, user_id: str | None = None) -> Charge:
        """Who pays for a task as it is now, and for what is done on it. `user_id`: who asks, when it is not the one who
        asked for the task."""
        metadata, goal, lesson_id = task.metadata, None, task.task_id
        if task.plan is not None and task.plan.workflow_id == CURRICULUM_WORKFLOW:
            goal = task.plan.inputs.get(GOAL_INPUT)
        elif task.plan is not None and (lesson := task.plan.inputs.get(LESSON_TASK)) is not None:
            lesson_id = lesson
            try:
                metadata = self._tasks.get(lesson).metadata
            except NotFound:
                metadata = {}
        if goal is None and self.own_lesson(lesson_id):
            return Charge(user_id or task.user_id)  # the lesson was someone's own, whatever its goal is now
        return self.charge(user_id or task.user_id, task.learner_id, goal or metadata.get(GOAL_KEY))

    def own_lesson(self, task_id: str) -> bool:
        """Whether a lesson was counted as someone's own: it stays theirs, also when it is resumed after their goal
        became a class's again."""
        made = self._repo.event_of(task_id)
        return made is not None and made.student_id is None

    def holds(self, task_id: str) -> bool:
        """Whether a task has its place in an allowance: it keeps it while it runs, whoever would pay for it now."""
        event = self._repo.event_of(task_id)
        return event is not None and event.state == UsageState.HELD

    def lesson_charge(self, user_id: str, learner_id: str, metadata: dict | None) -> Charge:
        """Who pays for a lesson that is to be made, from its task's metadata."""
        metadata = metadata or {}
        return self.charge(user_id, learner_id, metadata.get(GOAL_KEY),
                           (metadata.get(FOCUS_KEY) or {}).get("concept_id"))

    def stopped_by(self, task: Task, exc: BudgetExhausted | None = None) -> AllowanceSource:
        """Whose allowance stopped work on a task, for the learner's screens (`exc`: the refusal, when there is one)."""
        if isinstance(exc, PlanAllowanceExhausted):
            return exc.source
        cause = budget_cause(exc)
        if cause is not None and cause.scope == "student":
            return "student_limit"
        return "workspace" if self.charge_on(task).student is not None else "own"

    def _work(self, account: Subscription, charge: Charge) -> AssignedWork | None:
        if charge.student is None:
            return None
        return AssignedWork(student_ref(account.user_id, charge.student),
                            self.catalog.plans[account.plan].student_limits, charge.lesson)

    # --- accounts and their plan ------------------------------------------------------------------------------------

    def account(self, user_id: str) -> Subscription:
        """The plan of a signed-in person's account; both are made when they have none (so never for a GET request).
        `user_id` is the authenticated principal's. AccountDisabled for a disabled account."""
        user = self._identity.find(self._issuer, _subject(user_id))
        if user is None:
            user, _ = self._identity.create_user(NewUser(issuer=self._issuer, subject=_subject(user_id)))
        if user.status != UserStatus.ACTIVE:
            raise AccountDisabled(payer=user_id)
        found = self._repo.subscription(user.user_id)
        if found is None:
            self._repo.add_subscription(user.user_id, self.catalog.default_plan, "default")
            found = self._repo.subscription(user.user_id)
            assert found is not None
        return found

    def _peek(self, user_id: str) -> Subscription | None:
        """`account` for a read: None when the person has no account or plan yet (they are on the default plan)."""
        user = self._identity.find(self._issuer, _subject(user_id))
        if user is not None and user.status != UserStatus.ACTIVE:
            raise AccountDisabled(payer=user_id)
        return self._repo.subscription(user.user_id) if user is not None else None

    def known(self, user_id: str) -> bool:
        return self._identity.find(self._issuer, _subject(user_id)) is not None

    def set_plan(self, user_id: str, plan: str, *, source: str) -> bool:
        """Give a signed-in person's account a plan; whether it changed. The only way to change one: the operator's
        command uses it, and a payment provider's adapter would. No lesson or usage is deleted either way."""
        try:
            wanted = PlanId(plan)
        except ValueError:
            raise PlanNotAssignable(f"{plan!r} is not a plan") from None
        if wanted not in self.catalog.available():
            raise PlanNotAssignable(f"the {wanted.value} plan is not available")
        return self._repo.set_plan(self.account(user_id).user_id, wanted, source)

    def require_feature(self, user_id: str, feature: str) -> None:
        """For a route or service that a plan must unlock: PlanFeatureUnavailable (403) unless it does."""
        plan = self.account(user_id).plan
        if not self.catalog.grants(plan, feature):
            raise PlanFeatureUnavailable(feature, next((p for p in self.catalog.available()
                                                        if self.catalog.grants(p, feature)), None))

    # --- the spend ledger's monthly scope ---------------------------------------------------------------------------

    def scope_for(self, charge: Charge | str) -> AccountScope:
        """The monthly scopes every paid provider attempt of this work is reserved against, resolved for each attempt:
        a new month or plan applies to the next one."""
        who = charge if isinstance(charge, Charge) else Charge(charge)

        def scope(now: datetime) -> tuple[BudgetScope, ...]:
            account = self.account(who.payer)
            return self._scopes(account, student_ref(account.user_id, who.student) if who.student else None, False, now)

        return scope

    def task_scope(self, task: Task) -> AccountScope:
        """`scope_for` of a task's own work: the account it was counted in, also when the learner leaves the class or
        the assignment is cancelled while it runs."""

        def scope(now: datetime) -> tuple[BudgetScope, ...]:
            event = self._repo.event_of(task.task_id)
            if event is None or event.state.value not in LIVE:
                return self.scope_for(self.charge_on(task))(now)
            user = self._identity.get(event.user_id)
            account = self._repo.subscription(event.user_id)
            assert user is not None and account is not None  # a counted event has both
            if user.status != UserStatus.ACTIVE:
                raise AccountDisabled(payer=user.subject)
            return self._scopes(account, event.student_id, event.joined, now)

        return scope

    def _scopes(self, account: Subscription, student: str | None, copy: bool, now: datetime) -> tuple[BudgetScope, ...]:
        """In the order of their keys, as the ledger locks them."""
        plan, month = self.catalog.plans[account.plan], period_of(now)
        none = dict(max_generated_images=0, max_generated_video_segments=0)  # no plan includes these yet
        if copy:
            first = BudgetScope(copies_month_scope(account.user_id, month),
                                TaskBudget(max_cost_usd=plan.limits.max_class_copies_cost_usd, **none))
        else:
            first = BudgetScope(account_month_scope(account.user_id, month), TaskBudget(
                max_tts_characters=plan.limits.speech_characters, max_search_requests=plan.limits.searches,
                max_llm_tokens=plan.limits.max_llm_tokens, max_cost_usd=plan.limits.max_provider_cost_usd, **none))
        if student is None:
            return (first,)
        fair = plan.student_limits
        return (first, BudgetScope(student_month_scope(student, month), TaskBudget(
            max_llm_tokens=fair.max_llm_tokens, max_cost_usd=fair.max_provider_cost_usd)))

    @staticmethod
    def without_generated_media(budgets: BudgetDefaults) -> BudgetDefaults:
        """Lessons are planned without AI images and generated video, rather than refused them halfway."""
        return budgets.model_copy(update={"task": budgets.task.model_copy(
            update={"max_generated_images": 0, "max_generated_video_segments": 0})})

    # --- counting ---------------------------------------------------------------------------------------------------

    def hold(self, charge: Charge | str, kind: UsageKind, ref: str, *, task_id: str | None = None,
             gone: Callable[[], bool] = lambda: False) -> tuple[str, bool]:
        """Take a place in the payer's allowance for one piece of work, named by `ref`. Returns the event's id, and
        whether this call took the place (False: it was counted before). PlanAllowanceExhausted when there is none.
        `gone`: whether the work that an event already counted no longer exists (deleted with its learner's data): then
        doing it again is new work, and is counted again."""
        who = charge if isinstance(charge, Charge) else Charge(charge)
        account = self.account(who.payer)
        work = self._work(account, who)
        event_id, n = stable_id("uevt", account.user_id, kind.value, ref), 1
        state = self._repo.state(event_id)
        while state == UsageState.USED:  # the work's latest event; a further one only once the work is gone
            n += 1
            later = stable_id("uevt", account.user_id, kind.value, ref, str(n))
            found = self._repo.state(later)
            if found is None and not gone():
                break
            event_id, state = later, found
        if state in (UsageState.HELD, UsageState.USED):
            return event_id, False
        if kind == UsageKind.LESSON and state is None and not self._joins(account, work):
            # A new lesson needs its research: find out before paying. A resumed one may have done it already.
            self._require_room(account, Allowance.SEARCHES, who)
        allowance = ALLOWANCE_OF[kind]
        limit = self.catalog.plans[account.plan].limits.of(allowance)
        for last_try in (False, True):
            try:
                return event_id, self._repo.hold(event_id=event_id, user_id=account.user_id, kind=kind,
                                                 plan=account.plan, limit=limit, task_id=task_id, work=work)
            except AllowanceFull as full:
                if last_try or not self.reconcile(account.user_id):
                    raise self._exhausted(account, allowance, who, student=full.student) from None
        raise AssertionError("unreachable")

    def _joins(self, account: Subscription, work: AssignedWork | None) -> bool:
        """Whether a lesson would share the place another student's version of it has."""
        return work is not None and work.lesson is not None and \
            self._repo.next_lesson(account.user_id, work.student_id, work.lesson)[1]

    @contextmanager
    def counted(self, charge: Charge | str, kind: UsageKind, ref: str, *, task_id: str | None = None, settle: bool = True,
                gone: Callable[[], bool] = lambda: False,
                stored: Callable[[], bool] = lambda: False) -> Iterator[None]:
        """Count the work done in the block: used when it succeeds, given back when it raises, unless its result was
        `stored` all the same. With `settle` False the place stays held, for the outcome of the task `task_id` to
        settle (`task_ended`). `gone`: see `hold`."""
        event_id, taken = self.hold(charge, kind, ref, task_id=task_id, gone=gone)
        try:
            yield
        except BaseException:
            if taken:  # else a concurrent or earlier request holds it
                self._settle(event_id, lambda: UsageState.USED if stored() else UsageState.RELEASED)
            raise
        if settle:
            self._settle(event_id, lambda: UsageState.USED)

    def _settle(self, event_id: str, state: Callable[[], UsageState]) -> None:
        """The work is done or has failed already, so an error here is only logged: `reconcile` settles it later."""
        try:
            self._repo.finish(state(), event_id)
        except Exception as exc:  # noqa: BLE001 - see above
            logger.warning("usage event %s could not be settled: %s", event_id, type(exc).__name__)

    def require_lesson_room(self, charge: Charge | str) -> None:
        """Before work that will create a lesson: PlanAllowanceExhausted when the month has no place for one."""
        who = charge if isinstance(charge, Charge) else Charge(charge)
        account = self.account(who.payer)
        for last_try in (False, True):
            try:
                return self._require_lesson_room(account, who)
            except PlanAllowanceExhausted:
                if last_try or not self.reconcile(account.user_id):
                    raise

    def _require_lesson_room(self, account: Subscription, who: Charge) -> None:
        work = self._work(account, who)
        if work is not None and work.lesson is not None:
            if self._joins(account, work):
                return
            used = self._student_usage(work.student_id, period_of(self._repo.now()))[Allowance.LESSONS.value]
            if work.limits.lessons is not None and sum(used) >= work.limits.lessons:
                raise self._exhausted(account, Allowance.LESSONS, who, student=True)
        self._require_room(account, Allowance.SEARCHES, who)
        self._require_room(account, Allowance.LESSONS, who)

    def _require_room(self, account: Subscription, allowance: Allowance, who: Charge) -> None:
        limit = self.catalog.plans[account.plan].limits.of(allowance)
        used, reserved = self._usage(account.user_id, period_of(self._repo.now()))[allowance]
        if limit is not None and used + reserved >= limit:
            raise self._exhausted(account, allowance, who)

    def _exhausted(self, account: Subscription, allowance: Allowance, who: Charge, *,
                   student: bool = False) -> PlanAllowanceExhausted:
        def limit_of(plan: PlanId) -> int | None:
            d = self.catalog.plans[plan]
            if not student:
                return d.limits.of(allowance)
            return d.student_limits.lessons if allowance == Allowance.LESSONS else d.student_limits.tutoring_actions

        limit = limit_of(account.plan)
        assert limit is not None
        more = [limit_of(p) for p in self.catalog.available()]
        source: AllowanceSource = "student_limit" if student else "workspace" if who.student else "own"
        return PlanAllowanceExhausted(allowance, account.plan, limit, Period.of(period_of(self._repo.now())).end,
                                      upgrade_available=any(m is None or m > limit for m in more), payer=who.payer,
                                      source=source)

    def task_ended(self, task: Task) -> None:
        """Settle the lesson or evaluation a task was counted as, once it stopped. Nothing for a task that goes on, or
        was never counted."""
        state = self._outcome(task)
        event = self._repo.event_of(task.task_id) if state is not None else None
        if state is not None and event is not None:  # only a finished one counts after its place was given back
            self._repo.finish(state, event.event_id, delivered=task.status == TaskStatus.COMPLETED)

    def _outcome(self, task: Task) -> UsageState | None:
        if task.status == TaskStatus.COMPLETED:
            curriculum = task.plan is not None and task.plan.workflow_id == CURRICULUM_WORKFLOW  # asked for in words
            return UsageState.RELEASED if curriculum else UsageState.USED
        if task.status == TaskStatus.FAILED:
            return UsageState.RELEASED
        if task.status == TaskStatus.CANCELLED:  # stopping a lesson that was already paid for does not give it back
            return self._paid(task.task_id)
        return None

    def _paid(self, task_id: str) -> UsageState:
        sent = any(e.state.value not in ("released", "failed") for e in self._spend.entries(task_id=task_id))
        return UsageState.USED if sent else UsageState.RELEASED

    # --- recovery ---------------------------------------------------------------------------------------------------

    def reconcile(self, user_id: str | None = None) -> int:
        """Settle the places that work which already stopped still holds (its process died, or could not store it):
        one account's, or everyone's. Returns how many it settled. `user_id` is the account's own id."""
        settled, after = 0, ""
        while batch := self._repo.held(user_id=user_id, after=after):
            after = batch[-1].event_id
            for event in batch:
                try:
                    state = self._abandoned(event)
                    if state is not None and self._repo.finish(state, event.event_id, delivered=False):
                        settled += 1
                except Exception as exc:  # noqa: BLE001 - one event must not stop the others: the next sweep retries
                    logger.warning("usage event %s could not be settled: %s", event.event_id, type(exc).__name__)
        return settled

    def _abandoned(self, event: UsageEvent) -> UsageState | None:
        age = self._repo.now() - event.updated_at
        if event.task_id is None:
            return UsageState.USED if age > ACTION_TIMEOUT else None
        if age <= GRACE:
            return None
        try:
            task = self._tasks.get(event.task_id)
        except NotFound:  # never created, or deleted with its learner's data
            return self._paid(event.task_id)
        if task.status in (TaskStatus.FAILED, TaskStatus.CREATED):
            job = self._jobs.latest_for_task(task.task_id)
            if job is not None and job.active:  # queued, or being resumed
                return None
            if task.status == TaskStatus.CREATED:  # never queued: running it after all takes a place again
                return UsageState.RELEASED
        return self._outcome(task)

    # --- reads (they write nothing) ---------------------------------------------------------------------------------

    def _usage(self, account_id: str, period: str) -> dict[Allowance, tuple[int, int]]:
        """(used, reserved) of each allowance in a month."""
        scope = account_month_scope(account_id, period)
        totals = self._spend.totals([scope]).get(scope, {})
        return {a: (totals[m].settled, totals[m].reserved) if m in totals else (0, 0) for a, m in COUNTER_OF.items()}

    def _student_usage(self, student: str, period: str) -> dict[str, tuple[int, int]]:
        """(used, reserved) of a student's fair-use counters in a month."""
        scope = student_month_scope(student, period)
        totals = self._spend.totals([scope]).get(scope, {})
        return {m: (totals[m].settled, totals[m].reserved) if m in totals else (0, 0)
                for m in (COUNTER_OF[Allowance.TUTORING], COUNTER_OF[Allowance.LESSONS])}

    def _student_views(self, student: str, limits: StudentLimits, period: str) -> list[StudentAllowanceView]:
        usage, out = self._student_usage(student, period), []
        for key, limit in _shown(limits).items():
            used, reserved = usage[key]
            out.append(StudentAllowanceView(key=key, used=used, reserved=reserved, limit=limit,  # type: ignore[arg-type]
                                            remaining=None if limit is None else max(0, limit - used - reserved)))
        return out

    def class_allowances(self, learner_id: str, classes: Iterable[Classroom]) -> list[ClassAllowance]:
        """A student's share in the allowances of the classes they are in, for the student."""
        period, out = period_of(self._repo.now()), []
        for c in classes:
            try:
                account, active = self._peek(c.teacher_id), True
            except AccountDisabled:
                account, active = None, False
            account_id = self._account_id(c.teacher_id)
            plan = self.catalog.plans[account.plan if account is not None else self.catalog.default_plan]
            used, reserved = self._usage(account_id, period)[Allowance.TUTORING]
            pool = plan.limits.tutoring_actions
            out.append(ClassAllowance(
                class_id=c.class_id, name=c.name, learner_id=learner_id,
                available=active and (pool is None or used + reserved < pool),
                allowances=self._student_views(student_ref(account_id, learner_id), plan.student_limits, period)))
        return out

    def workspace_usage(self, user_id: str, learners: dict[str, str]) -> WorkspaceUsage:
        """Who used a teacher's allowance this month. `learners`: the learners on their rosters, with their names."""
        account, period = self._peek(user_id), period_of(self._repo.now())
        account_id = self._account_id(user_id)
        plan = self.catalog.plans[account.plan if account is not None else self.catalog.default_plan]
        actions = self._repo.tutoring_by_student(account_id, period)
        students = [StudentUsage(learner_id=i, display_name=name, allowances=self._student_views(
            student_ref(account_id, i), plan.student_limits, period)) for i, name in learners.items()]
        here = {student_ref(account_id, i) for i in learners}
        return WorkspaceUsage(
            period=Period.of(period), students=sorted(students, key=lambda x: (x.display_name.casefold(), x.learner_id)),
            teacher_tutoring_actions=actions.get(None, 0),
            other_students_tutoring_actions=sum(n for s, n in actions.items() if s is not None and s not in here))

    def my_plan(self, user_id: str, *, teacher: bool = False) -> MyPlan:
        account, period = self._peek(user_id), period_of(self._repo.now())
        plan = account.plan if account is not None else self.catalog.default_plan
        limits = self.catalog.plans[plan].limits
        usage = self._usage(self._account_id(user_id), period)
        views = []
        for a, (used, reserved) in usage.items():
            limit = limits.of(a)
            views.append(AllowanceView(key=a, used=used, reserved=reserved, limit=limit,
                                       remaining=None if limit is None else max(0, limit - used - reserved)))
        return MyPlan(plan=plan, scope="workspace" if teacher else "own", period=Period.of(period), allowances=views,
                      student_limits=_shown(self.catalog.plans[plan].student_limits) if teacher else None,
                      features={f: self.catalog.grants(plan, f) for f in self.catalog.features})

    def _account_id(self, user_id: str) -> str:
        user = self._identity.find(self._issuer, _subject(user_id))
        return user.user_id if user is not None else ""  # no account: no usage either

    def plans(self, *, teacher: bool = False) -> list[PlanView]:
        return [PlanView(plan=p, status=d.status,
                         limits={a: d.limits.of(a) for a in Allowance} if d.status == "available" else {},
                         student_limits=_shown(d.student_limits) if teacher and d.status == "available" else {},
                         features=[PlanFeatureView(key=f, included=f in d.features, status=s)
                                   for f, s in self.catalog.features.items()])
                for p, d in ((p, self.catalog.plans[p]) for p in PlanId)]

    def history(self, user_id: str, months: int) -> list[UsageMonth]:
        """The last `months` months, newest first, from the account's first month on."""
        account = self._peek(user_id)
        if account is None:
            return []
        changes = self._repo.changes(account.user_id)
        first = period_of(changes[0].at)
        now = period_of(self._repo.now())
        periods = [p for p in (shift_period(now, -i) for i in range(months)) if p >= first]
        kinds = self._repo.used_by_kind(account.user_id, periods)
        out = []
        for p in periods:
            usage, period = self._usage(account.user_id, p), Period.of(p)
            out.append(UsageMonth(
                period=period, plan=[c.plan for c in changes if c.at < period.end][-1],  # the month's last plan
                usage=MonthUsage(lessons=(kinds.get((p, UsageKind.LESSON), 0)
                                          + kinds.get((p, UsageKind.CLASS_LESSON), 0)),
                                 tutoring=kinds.get((p, UsageKind.TUTORING), 0),
                                 evaluations=kinds.get((p, UsageKind.EVALUATION), 0),
                                 speech_characters=usage[Allowance.SPEECH][0],
                                 searches=usage[Allowance.SEARCHES][0])))
        return out

    # --- the operator's report --------------------------------------------------------------------------------------

    def report(self, period: str) -> dict:
        """Totals of a month by plan, for operators: counts, tokens and known provider cost. No account is named. The
        plan is the account's present one."""
        period_start(period)  # a malformed month raises
        plans: dict[str, dict] = {}
        for account_id, totals in self._repo.month_counters(period).items():
            sub = self._repo.subscription(account_id)
            row = plans.setdefault((sub.plan if sub is not None else self.catalog.default_plan).value,
                                   {"active_accounts": 0, "totals": {}, "highest_cost_usd": 0.0})
            row["active_accounts"] += 1
            for metric, amount in totals.items():
                row["totals"][metric] = row["totals"].get(metric, 0) + amount
            row["highest_cost_usd"] = max(row["highest_cost_usd"], totals.get("cost_microusd", 0) / 1e6)
        for row in plans.values():
            row["average_cost_usd"] = round(row["totals"].get("cost_microusd", 0) / 1e6 / row["active_accounts"], 6)
        copies = self._repo.month_counters(period, "copies").values()
        lessons = self._repo.lesson_costs(period)
        return {"period": period, "plans": plans,
                # What students' further versions of assigned lessons took; not part of the plans' totals above.
                "class_copies": {"cost_usd": sum(t.get("cost_microusd", 0) for t in copies) / 1e6,
                                 "speech_characters": sum(t.get("tts_characters", 0) for t in copies)},
                "lessons": {
            "finished": len(lessons),
            "average_cost_usd": round(sum(x[0] for x in lessons) / len(lessons) / 1e6, 6) if lessons else None,
            "highest_cost_usd": max(x[0] for x in lessons) / 1e6 if lessons else None,
            # Above 0, the costs are a lower bound; mock requests carry made-up prices and are no measurement.
            "requests_without_a_cost": sum(x[1] for x in lessons), "mock_requests": sum(x[2] for x in lessons)}}


def _as_assigned(goal: LearningGoal, assignment: ClassAssignment) -> bool:
    return (goal.domain, goal.target_level, sorted(goal.target_concepts)) == (
        assignment.domain, assignment.target_level, sorted(assignment.target_concepts))


def _shown(limits: StudentLimits) -> dict[str, int | None]:
    """The fair-use limits people see."""
    return {COUNTER_OF[Allowance.TUTORING]: limits.tutoring_actions, COUNTER_OF[Allowance.LESSONS]: limits.lessons}


def _subject(user_id: str) -> str:
    """A principal's user id as an account subject (printable ASCII, no spaces): the id itself for every id the gateway
    sends, percent-encoded where a development token's id has anything else, and hashed when that is too long."""
    subject = quote(user_id, safe=_PRINTABLE)
    return subject if len(subject) <= 255 else "%sha256:" + hashlib.sha256(user_id.encode()).hexdigest()


@contextmanager
def counted(plans: PlanService | None, charge: Charge | str, kind: UsageKind, ref: str, **how) -> Iterator[None]:
    """`PlanService.counted`, or nothing at all while plans are off."""
    if plans is None:
        yield
        return
    with plans.counted(charge, kind, ref, **how):
        yield
