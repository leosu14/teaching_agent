"""Plans: which features an account has, and how much it may use in a month (TA_PLANS_ENABLED, off by default).

Who pays. One rule, in one place (`payer`): work counts against the account of the signed-in person who asked for it
(`Task.user_id`). What is done on a lesson (tutoring, graded answers) counts against the account that asked for the
lesson; an evaluation against the one that asked for the evaluation. Learners have accounts of their own.

What is counted, in calendar months of UTC:
- Lessons and evaluations: a place is held when the task is created, used when it completes, and given back when it
  fails, or is cancelled before any provider was asked. Resuming a failed one takes a place again, in the month of the
  resume. A lesson counts in the month its place was taken, also when it finishes in the next.
- Tutoring actions: starting a teaching session, each answer or question in it, and each graded answer to an
  assessment item. Given back when nothing was stored. Repeating a request counts nothing.
- Speech, searches, tokens and cost: by the spend ledger, attempt by attempt, in the account's monthly scope
  (`scope_for`). A retry that was or may have been billed counts again. What was spent on a failed lesson stays counted.

A process that dies in between leaves a place held; `reconcile` settles it from the task's stored state, before an
account is refused and on every sweep.

The plan is always the stored one. Nothing here is read from a request."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from urllib.parse import quote

from app.observability.spend import BudgetScope, SpendStore
from app.runtime.workflows.curriculum_planning import WORKFLOW_ID as CURRICULUM_WORKFLOW
from app.schemas.identity import NewUser, UserStatus
from app.schemas.learner import stable_id
from app.schemas.plans import (
    ALLOWANCE_OF,
    COUNTER_OF,
    AccountDisabled,
    Allowance,
    AllowanceFull,
    AllowanceView,
    MonthUsage,
    MyPlan,
    Period,
    PlanCatalog,
    PlanFeatureUnavailable,
    PlanFeatureView,
    PlanId,
    PlanNotAssignable,
    PlanView,
    Subscription,
    UsageEvent,
    UsageKind,
    UsageMonth,
    UsageState,
    account_month_scope,
    period_of,
    period_start,
    shift_period,
)
from app.schemas.task import Task, TaskStatus
from app.schemas.usage import BudgetDefaults, TaskBudget
from app.services.budgets import PlanAllowanceExhausted
from app.services.identity import IdentityService
from app.storage.plans import SqlPlanRepository
from app.storage.repositories import NotFound, SqlTaskJobRepository, SqlTaskRepository

logger = logging.getLogger(__name__)

GRACE = timedelta(minutes=10)  # a place held this recently may belong to a request that is still being made
ACTION_TIMEOUT = timedelta(hours=1)  # a tutoring action still held after this lost its process: it counts as used
_PRINTABLE = "".join(chr(c) for c in range(33, 127) if chr(c) != "%")


class PlanService:
    def __init__(self, repository: SqlPlanRepository, catalog: PlanCatalog, identity: IdentityService, *,
                 issuer: str, tasks: SqlTaskRepository, jobs: SqlTaskJobRepository, spend: SpendStore) -> None:
        self._repo = repository
        self.catalog = catalog
        self._identity = identity
        self._issuer = issuer
        self._tasks = tasks
        self._jobs = jobs
        self._spend = spend

    # --- accounts and their plan ------------------------------------------------------------------------------------

    @staticmethod
    def payer(task: Task) -> str:
        """The signed-in person whose account pays for a task and for what is done on it."""
        return task.user_id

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

    def scope_for(self, user_id: str) -> Callable[[datetime], BudgetScope]:
        """The monthly scope every paid provider attempt of this person's work is reserved against, resolved for each
        attempt: a new month or plan applies to the next one."""

        def scope(now: datetime) -> BudgetScope:
            account = self.account(user_id)
            limits = self.catalog.plans[account.plan].limits
            return BudgetScope(account_month_scope(account.user_id, period_of(now)), TaskBudget(
                max_tts_characters=limits.speech_characters, max_search_requests=limits.searches,
                max_llm_tokens=limits.max_llm_tokens, max_cost_usd=limits.max_provider_cost_usd,
                # No plan includes these yet.
                max_generated_images=0, max_generated_video_segments=0))

        return scope

    @staticmethod
    def without_generated_media(budgets: BudgetDefaults) -> BudgetDefaults:
        """Lessons are planned without AI images and generated video, rather than refused them halfway."""
        return budgets.model_copy(update={"task": budgets.task.model_copy(
            update={"max_generated_images": 0, "max_generated_video_segments": 0})})

    # --- counting ---------------------------------------------------------------------------------------------------

    def hold(self, user_id: str, kind: UsageKind, ref: str, *, task_id: str | None = None,
             gone: Callable[[], bool] = lambda: False) -> tuple[str, bool]:
        """Take a place in the allowance for one piece of work, named by `ref`. Returns the event's id, and whether
        this call took the place (False: it was counted before). PlanAllowanceExhausted when there is none. `gone`:
        whether the work that an event already counted no longer exists (deleted with its learner's data): then doing
        it again is new work, and is counted again."""
        account = self.account(user_id)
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
        if kind == UsageKind.LESSON and state is None:
            # A new lesson needs its research: find out before paying. A resumed one may have done it already.
            self._require_room(account, Allowance.SEARCHES, user_id)
        allowance = ALLOWANCE_OF[kind]
        limit = self.catalog.plans[account.plan].limits.of(allowance)
        for last_try in (False, True):
            try:
                return event_id, self._repo.hold(event_id=event_id, user_id=account.user_id, kind=kind,
                                                 plan=account.plan, limit=limit, task_id=task_id)
            except AllowanceFull:
                if last_try or not self.reconcile(account.user_id):
                    raise self._exhausted(account, allowance, user_id) from None
        raise AssertionError("unreachable")

    @contextmanager
    def counted(self, user_id: str, kind: UsageKind, ref: str, *, task_id: str | None = None, settle: bool = True,
                gone: Callable[[], bool] = lambda: False,
                stored: Callable[[], bool] = lambda: False) -> Iterator[None]:
        """Count the work done in the block: used when it succeeds, given back when it raises, unless its result was
        `stored` all the same. With `settle` False the place stays held, for the outcome of the task `task_id` to
        settle (`task_ended`). `gone`: see `hold`."""
        event_id, taken = self.hold(user_id, kind, ref, task_id=task_id, gone=gone)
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

    def require_lesson_room(self, user_id: str) -> None:
        """Before work that will create a lesson: PlanAllowanceExhausted when the month has no place for one."""
        account = self.account(user_id)
        self._require_room(account, Allowance.SEARCHES, user_id)
        try:
            self._require_room(account, Allowance.LESSONS, user_id)
        except PlanAllowanceExhausted:
            if not self.reconcile(account.user_id):
                raise
            self._require_room(account, Allowance.LESSONS, user_id)

    def _require_room(self, account: Subscription, allowance: Allowance, user_id: str) -> None:
        limit = self.catalog.plans[account.plan].limits.of(allowance)
        used, reserved = self._usage(account.user_id, period_of(self._repo.now()))[allowance]
        if limit is not None and used + reserved >= limit:
            raise self._exhausted(account, allowance, user_id)

    def _exhausted(self, account: Subscription, allowance: Allowance, user_id: str) -> PlanAllowanceExhausted:
        limit = self.catalog.plans[account.plan].limits.of(allowance)
        assert limit is not None
        more = [self.catalog.plans[p].limits.of(allowance) for p in self.catalog.available()]
        return PlanAllowanceExhausted(allowance, account.plan, limit, Period.of(period_of(self._repo.now())).end,
                                      upgrade_available=any(m is None or m > limit for m in more), payer=user_id)

    def task_ended(self, task: Task) -> None:
        """Settle the lesson or evaluation a task was counted as, once it stopped. Nothing for a task that goes on, or
        was never counted."""
        state = self._outcome(task)
        event_id = self._repo.event_of(task.task_id) if state is not None else None
        if state is not None and event_id is not None:  # only a finished one counts after its place was given back
            self._repo.finish(state, event_id, delivered=task.status == TaskStatus.COMPLETED)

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

    def my_plan(self, user_id: str) -> MyPlan:
        account, period = self._peek(user_id), period_of(self._repo.now())
        plan = account.plan if account is not None else self.catalog.default_plan
        limits = self.catalog.plans[plan].limits
        usage = self._usage(self._account_id(user_id), period)
        views = []
        for a, (used, reserved) in usage.items():
            limit = limits.of(a)
            views.append(AllowanceView(key=a, used=used, reserved=reserved, limit=limit,
                                       remaining=None if limit is None else max(0, limit - used - reserved)))
        return MyPlan(plan=plan, period=Period.of(period), allowances=views,
                      features={f: self.catalog.grants(plan, f) for f in self.catalog.features})

    def _account_id(self, user_id: str) -> str:
        user = self._identity.find(self._issuer, _subject(user_id))
        return user.user_id if user is not None else ""  # no account: no usage either

    def plans(self) -> list[PlanView]:
        return [PlanView(plan=p, status=d.status,
                         limits={a: d.limits.of(a) for a in Allowance} if d.status == "available" else {},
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
                usage=MonthUsage(lessons=kinds.get((p, UsageKind.LESSON), 0),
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
        lessons = self._repo.lesson_costs(period)
        return {"period": period, "plans": plans, "lessons": {
            "finished": len(lessons),
            "average_cost_usd": round(sum(x[0] for x in lessons) / len(lessons) / 1e6, 6) if lessons else None,
            "highest_cost_usd": max(x[0] for x in lessons) / 1e6 if lessons else None,
            # Above 0, the costs are a lower bound; mock requests carry made-up prices and are no measurement.
            "requests_without_a_cost": sum(x[1] for x in lessons), "mock_requests": sum(x[2] for x in lessons)}}


def _subject(user_id: str) -> str:
    """A principal's user id as an account subject (printable ASCII, no spaces): the id itself for every id the gateway
    sends, percent-encoded where a development token's id has anything else, and hashed when that is too long."""
    subject = quote(user_id, safe=_PRINTABLE)
    return subject if len(subject) <= 255 else "%sha256:" + hashlib.sha256(user_id.encode()).hexdigest()


@contextmanager
def counted(plans: PlanService | None, user_id: str, kind: UsageKind, ref: str, **how) -> Iterator[None]:
    """`PlanService.counted`, or nothing at all while plans are off."""
    if plans is None:
        yield
        return
    with plans.counted(user_id, kind, ref, **how):
        yield
