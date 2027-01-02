"""Subscriptions and counted usage in the database (revision 0011), with the monthly totals in `spend_counters`.

Counting is one transaction: the event's row is inserted (or a released one taken back), then the counter is raised by
one conditional UPDATE (`settled + reserved + 1 <= limit`), so parallel requests can never both take the last place. The
event comes before the counter in every transaction here, the same order as the spend ledger's. The month is the
database's on PostgreSQL (app/storage/dbclock.py), so every process counts into the same one."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TypeVar

from sqlalchemy import case, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.schemas.common import utcnow
from app.schemas.learner import stable_id
from app.schemas.plans import (
    ALLOWANCE_OF,
    COUNTER_OF,
    Allowance,
    AllowanceFull,
    PlanChange,
    PlanId,
    StudentLimits,
    Subscription,
    UsageEvent,
    UsageKind,
    UsageState,
    account_month_scope,
    period_of,
    student_month_scope,
)
from app.storage.dbclock import Clock, DbClock
from app.storage.orm import SpendCounterRow, SpendEntryRow, SubscriptionChangeRow, SubscriptionRow, UsageEventRow
from app.storage.repositories import _ensure_counter, _retryable

T = TypeVar("T")
TRIES = 5
LIVE = (UsageState.HELD.value, UsageState.USED.value)


@dataclass(frozen=True)
class AssignedWork:
    """Work of one student that a teacher assigned, as it is counted in the teacher's workspace."""

    student_id: str  # `student_ref`
    limits: StudentLimits
    lesson: str | None = None  # a lesson: what was assigned (assignment and concept). One place for every student's


def credit_id(user_id: str, lesson: str, n: int) -> str:
    """The event that takes the place of an assigned lesson: `n` is how many times a student has had it."""
    return stable_id("uevt", user_id, UsageKind.CLASS_LESSON.value, lesson, str(n))


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)  # SQLite drops the time zone


class SqlPlanRepository:
    def __init__(self, sessions: sessionmaker[Session], clock: Clock = utcnow) -> None:
        self._sessions = sessions
        self._time = DbClock(clock)

    def now(self) -> datetime:
        with self._sessions() as s:
            return self._time.now(s)

    def _write(self, work: Callable[[Session], T]) -> T:
        for attempt in range(1, TRIES + 1):
            try:
                with self._sessions.begin() as s:
                    return work(s)
            except DBAPIError as exc:  # a deadlock or a serialization failure; SQLite: the database is locked
                if attempt == TRIES or not _retryable(exc):
                    raise
        raise AssertionError("unreachable")

    # --- subscriptions ----------------------------------------------------------------------------------------------

    def subscription(self, user_id: str) -> Subscription | None:
        with self._sessions() as s:
            row = s.get(SubscriptionRow, user_id)
            return None if row is None else Subscription(user_id=row.user_id, plan=PlanId(row.plan),
                                                         source=row.source, updated_at=_aware(row.updated_at))

    def add_subscription(self, user_id: str, plan: PlanId, source: str) -> bool:
        """Give an account its first plan; False when it has one (also when a concurrent call gave it)."""
        return self._write(lambda s: self._add(s, user_id, plan, source, self._time.now(s)))

    def set_plan(self, user_id: str, plan: PlanId, source: str) -> bool:
        """Change the account's plan and record the change; False when it has that plan already. Nothing else of the
        account is touched: its usage this month stays counted."""

        def work(s: Session) -> bool:
            now = self._time.now(s)
            if self._add(s, user_id, plan, source, now):
                return True
            # the row's lock first: concurrent changes are recorded in the order they are made
            s.execute(update(SubscriptionRow).where(SubscriptionRow.user_id == user_id)
                      .values(source=SubscriptionRow.source))
            previous = s.scalar(select(SubscriptionRow.plan).where(SubscriptionRow.user_id == user_id))
            if previous == plan.value:
                return False
            s.execute(update(SubscriptionRow).where(SubscriptionRow.user_id == user_id)
                      .values(plan=plan.value, source=source, updated_at=now))
            s.add(SubscriptionChangeRow(user_id=user_id, plan=plan.value, previous=previous, source=source, at=now))
            return True

        return self._write(work)

    @staticmethod
    def _add(s: Session, user_id: str, plan: PlanId, source: str, now: datetime) -> bool:
        made = _insert_new(s, SubscriptionRow, {"user_id": user_id, "plan": plan.value, "source": source,
                                                "updated_at": now}, "user_id")
        if made:
            s.add(SubscriptionChangeRow(user_id=user_id, plan=plan.value, previous=None, source=source, at=now))
        return made

    def changes(self, user_id: str) -> list[PlanChange]:
        with self._sessions() as s:
            rows = s.scalars(select(SubscriptionChangeRow).where(SubscriptionChangeRow.user_id == user_id)
                             .order_by(SubscriptionChangeRow.seq))
            return [PlanChange(plan=PlanId(r.plan), previous=PlanId(r.previous) if r.previous else None,
                               source=r.source, at=_aware(r.at)) for r in rows]

    # --- usage events -----------------------------------------------------------------------------------------------

    def hold(self, *, event_id: str, user_id: str, kind: UsageKind, plan: PlanId, limit: int | None,
             task_id: str | None, work: AssignedWork | None = None) -> bool:
        """Take a place in this month's allowance for the event. False when it already holds or used one: nothing is
        counted again. AllowanceFull when there is no room; nothing is written then. An event released earlier is
        taken back, in the current month. With `work`, the student's own counters are raised too, and an assigned
        lesson takes a place only when no other student's has (`_join`)."""

        def apply(s: Session) -> bool:
            now = self._time.now(s)
            period = period_of(now)
            values = {"plan": plan.value, "period": period, "state": UsageState.HELD.value, "updated_at": now,
                      "task_id": task_id, "student_id": work.student_id if work else None}
            if work is not None and work.lesson is not None:
                return self._join(s, event_id, user_id, work, work.lesson, values, limit, now)
            if not _insert_new(s, UsageEventRow, {"event_id": event_id, "user_id": user_id, "kind": kind.value,
                                                  "created_at": now, **values}, "event_id"):
                back = s.execute(update(UsageEventRow).where(
                    UsageEventRow.event_id == event_id, UsageEventRow.state == UsageState.RELEASED.value)
                    .values(**values))
                if back.rowcount != 1:
                    return False
            _take(s, account_month_scope(user_id, period), COUNTER_OF[ALLOWANCE_OF[kind]], limit, now)
            if work is not None:
                _take(s, student_month_scope(work.student_id, period), COUNTER_OF[Allowance.TUTORING],
                      work.limits.tutoring_actions, now, student=True)
            return True

        return self._write(apply)

    def _join(self, s: Session, event_id: str, user_id: str, work: AssignedWork, lesson: str, values: dict,
              limit: int | None, now: datetime) -> bool:
        """Count a student's own version of an assigned lesson. Of the versions in progress or used that share a place,
        one has taken it (`joined` is False): it counts in the student's share too, and its provider use in the
        account's allowances. A lesson made for the same student again is in the next round, a place of its own.

        The place's row is locked before the version's, here and in `_finish_version`; round 1's always comes first, so
        one student's requests for a lesson are decided one at a time."""

        def place(n: int) -> UsageEventRow:
            """The row of round `n`'s place, locked. Made as RELEASED: nobody has taken it yet."""
            credit = credit_id(user_id, lesson, n)
            _insert_new(s, UsageEventRow, {**values, "event_id": credit, "user_id": user_id, "created_at": now,
                                           "kind": UsageKind.CLASS_LESSON.value, "task_id": None, "student_id": None,
                                           "state": UsageState.RELEASED.value}, "event_id")
            row = _lock_event(s, credit)
            assert row is not None
            return row

        first = place(1)
        row = _lock_event(s, event_id)
        if row is not None and row.state in LIVE:
            return False
        n = self._round(s, user_id, work.student_id, lesson)  # also for one taken back: they may have had another since
        credit = first if n == 1 else place(n)
        takes = credit.state not in LIVE
        if row is None:
            s.execute(insert(UsageEventRow).values(event_id=event_id, user_id=user_id, kind=UsageKind.LESSON.value,
                                                   created_at=now, credit_id=credit.event_id, round=n,
                                                   joined=not takes, **values))
        else:
            _set_event(s, event_id, **values, credit_id=credit.event_id, round=n, joined=not takes)
        if takes:
            _set_event(s, credit.event_id, state=UsageState.HELD.value, plan=values["plan"], period=values["period"],
                       updated_at=now)
            metric = COUNTER_OF[Allowance.LESSONS]
            _take(s, account_month_scope(user_id, values["period"]), metric, limit, now)
            _take(s, student_month_scope(work.student_id, values["period"]), metric, work.limits.lessons, now,
                  student=True)
        return True

    @staticmethod
    def _round(s: Session, user_id: str, student_id: str, lesson: str) -> int:
        """Which round the student's next lesson on this is: the first one without a lesson of theirs."""
        n = 1
        while s.scalar(select(UsageEventRow.event_id).where(
                UsageEventRow.credit_id == credit_id(user_id, lesson, n), UsageEventRow.student_id == student_id,
                UsageEventRow.state.in_(LIVE)).limit(1)) is not None:
            n += 1
        return n

    def next_lesson(self, user_id: str, student_id: str, lesson: str) -> tuple[int, bool]:
        """(the round of the student's next lesson on this, whether that round's place is taken already)."""
        with self._sessions() as s:
            n = self._round(s, user_id, student_id, lesson)
            state = s.scalar(select(UsageEventRow.state).where(
                UsageEventRow.event_id == credit_id(user_id, lesson, n)))
            return n, state in LIVE

    def state(self, event_id: str) -> UsageState | None:
        with self._sessions() as s:
            found = s.scalar(select(UsageEventRow.state).where(UsageEventRow.event_id == event_id))
            return UsageState(found) if found is not None else None

    def event_of(self, task_id: str) -> UsageEvent | None:
        """The event a task's outcome settles: the one it holds, else its latest."""
        with self._sessions() as s:
            row = s.scalar(select(UsageEventRow).where(UsageEventRow.task_id == task_id).order_by(
                case((UsageEventRow.state == UsageState.HELD.value, 0), else_=1), UsageEventRow.created_at.desc(),
                UsageEventRow.event_id).limit(1))
            return self._event(row) if row is not None else None

    def finish(self, state: UsageState, event_id: str, *, delivered: bool = True) -> bool:
        """Settle an event as USED or RELEASED, in the month it was held in. Work that was released but delivered after
        all is counted as used, without asking for room. Repeating it changes nothing."""
        named = UsageEventRow.event_id == event_id
        while (credit := self._credit_of(event_id)) is not None:
            done = self._write(lambda s, c=credit: self._finish_version(s, state, event_id, c, delivered))
            if done is not None:  # else it was taken back meanwhile, in another round
                return done

        def work(s: Session) -> bool:
            now = self._time.now(s)
            sources = [UsageState.HELD] + ([UsageState.RELEASED] if state == UsageState.USED and delivered else [])
            for source in sources:
                done = s.execute(update(UsageEventRow).where(named, UsageEventRow.state == source.value)
                                 .values(state=state.value, updated_at=now))
                if done.rowcount != 1:
                    continue
                row = s.scalars(select(UsageEventRow).where(named)).one()
                _move(s, account_month_scope(row.user_id, row.period), COUNTER_OF[ALLOWANCE_OF[UsageKind(row.kind)]],
                      source, state, now)
                if row.student_id is not None:
                    _move(s, student_month_scope(row.student_id, row.period), COUNTER_OF[Allowance.TUTORING], source,
                          state, now)
                return True
            return False

        return self._write(work)

    def _credit_of(self, event_id: str) -> str | None:
        with self._sessions() as s:
            return s.scalar(select(UsageEventRow.credit_id).where(UsageEventRow.event_id == event_id))

    def _finish_version(self, s: Session, state: UsageState, event_id: str, credit: str,
                        delivered: bool) -> bool | None:
        """`finish` for a student's version of an assigned lesson. The place is used once any version is. When the
        version that took it is given back, another one that is left takes it over; without one, so is the place."""
        now = self._time.now(s)
        place, row = _lock_event(s, credit), _lock_event(s, event_id)
        assert place is not None and row is not None
        if row.credit_id != credit:
            return None
        source, held = UsageState(row.state), UsageState(place.state)
        if source == state or source == UsageState.USED or (source == UsageState.RELEASED and not delivered):
            return False
        metric = COUNTER_OF[Allowance.LESSONS]
        account, student = account_month_scope(place.user_id, place.period), row.student_id
        assert student is not None
        own = student_month_scope(student, row.period)
        if state == UsageState.USED:
            took = not row.joined if source == UsageState.HELD else held == UsageState.RELEASED  # late: if it is free
            _set_event(s, event_id, state=state.value, joined=not took, updated_at=now)
            if held != UsageState.USED:
                _set_event(s, credit, state=state.value, updated_at=now)
                _move(s, account, metric, held, state, now)
            if took:
                _move(s, own, metric, source, state, now)
            return True
        _set_event(s, event_id, state=state.value, updated_at=now)
        if row.joined:
            return True
        heir = s.scalars(select(UsageEventRow).where(
            UsageEventRow.credit_id == credit, UsageEventRow.state.in_(LIVE)).order_by(
            UsageEventRow.created_at, UsageEventRow.event_id).limit(1)).first()
        if heir is None:
            _set_event(s, credit, state=state.value, updated_at=now)
            _move(s, account, metric, held, state, now)
        else:
            assert heir.student_id is not None
            _set_event(s, heir.event_id, joined=False)
            _move(s, student_month_scope(heir.student_id, heir.period), metric, UsageState.RELEASED,
                  UsageState(heir.state), now)
        _move(s, own, metric, source, state, now)
        return True

    def held(self, *, user_id: str | None = None, after: str = "", limit: int = 200) -> list[UsageEvent]:
        """Events still in progress, in id order from `after`. Not the places of assigned lessons: they are settled
        with the lessons that share them."""
        q = select(UsageEventRow).where(UsageEventRow.state == UsageState.HELD.value, UsageEventRow.event_id > after,
                                        UsageEventRow.kind != UsageKind.CLASS_LESSON.value)
        if user_id is not None:
            q = q.where(UsageEventRow.user_id == user_id)
        with self._sessions() as s:
            return [self._event(r) for r in s.scalars(q.order_by(UsageEventRow.event_id).limit(limit))]

    def events(self, user_id: str) -> list[UsageEvent]:
        with self._sessions() as s:
            return [self._event(r) for r in s.scalars(select(UsageEventRow).where(
                UsageEventRow.user_id == user_id).order_by(UsageEventRow.created_at, UsageEventRow.event_id))]

    def used_by_kind(self, user_id: str, periods: Iterable[str]) -> dict[tuple[str, UsageKind], int]:
        with self._sessions() as s:
            rows = s.execute(select(UsageEventRow.period, UsageEventRow.kind, func.count()).where(
                UsageEventRow.user_id == user_id, UsageEventRow.period.in_(list(periods)),
                UsageEventRow.credit_id.is_(None),  # those lessons are counted by the place they share
                UsageEventRow.state == UsageState.USED.value).group_by(UsageEventRow.period, UsageEventRow.kind))
            return {(period, UsageKind(kind)): n for period, kind, n in rows}

    def tutoring_by_student(self, user_id: str, period: str) -> dict[str | None, int]:
        """The tutoring actions used or in progress in a workspace's month, by student (None: the teacher's own)."""
        with self._sessions() as s:
            rows = s.execute(select(UsageEventRow.student_id, func.count()).where(
                UsageEventRow.user_id == user_id, UsageEventRow.period == period, UsageEventRow.state.in_(LIVE),
                UsageEventRow.kind.in_([UsageKind.TUTORING.value, UsageKind.EVALUATION.value]))
                .group_by(UsageEventRow.student_id))
            return {student: n for student, n in rows}

    # --- the operator's report --------------------------------------------------------------------------------------

    def month_counters(self, period: str, kind: str = "account") -> dict[str, dict[str, int]]:
        """Every account's settled totals in a month: {user_id: {metric: amount}}. `kind` "copies": what the further
        versions of its assigned lessons took."""
        found: dict[str, dict[str, int]] = {}
        with self._sessions() as s:
            rows = s.execute(select(SpendCounterRow.scope_key, SpendCounterRow.metric, SpendCounterRow.settled).where(
                SpendCounterRow.scope_key.like(f"{kind}:%"), SpendCounterRow.settled > 0))
            for scope, metric, settled in rows:
                user_id, _, month = scope.removeprefix(f"{kind}:").rpartition(":")
                if month == period:
                    found.setdefault(user_id, {})[metric] = settled
        return found

    def lesson_costs(self, period: str) -> list[tuple[int, int, int]]:
        """For each lesson used in a month: (known provider cost in micro-USD, requests without a known cost, requests
        answered by a mock provider)."""
        out = []
        with self._sessions() as s:
            tasks = s.scalars(select(UsageEventRow.task_id).where(
                UsageEventRow.period == period, UsageEventRow.kind == UsageKind.LESSON.value,
                UsageEventRow.state == UsageState.USED.value, UsageEventRow.task_id.is_not(None))).all()
            for task_id in tasks:
                rows = s.execute(select(SpendEntryRow.final_cost_microusd, SpendEntryRow.cost_source,
                                        SpendEntryRow.provider).where(SpendEntryRow.task_id == task_id)).all()
                out.append((sum(r[0] or 0 for r in rows), sum(r[1] == "unpriced" and r[2] != "mock" for r in rows),
                            sum(r[2] == "mock" for r in rows)))
        return out

    @staticmethod
    def _event(r: UsageEventRow) -> UsageEvent:
        return UsageEvent(event_id=r.event_id, user_id=r.user_id, kind=UsageKind(r.kind), plan=PlanId(r.plan),
                          period=r.period, state=UsageState(r.state), task_id=r.task_id, student_id=r.student_id,
                          credit_id=r.credit_id, round=r.round, joined=r.joined,
                          created_at=_aware(r.created_at), updated_at=_aware(r.updated_at))


def _take(s: Session, scope: str, metric: str, limit: int | None, now: datetime, *, student: bool = False) -> None:
    """One more in progress on a counter; AllowanceFull, which undoes the transaction, when it is over its limit."""
    _ensure_counter(s, scope, metric, now)
    where = [SpendCounterRow.scope_key == scope, SpendCounterRow.metric == metric]
    if limit is not None:
        where.append(SpendCounterRow.settled + SpendCounterRow.reserved + 1 <= limit)
    done = s.execute(update(SpendCounterRow).where(*where).values(reserved=SpendCounterRow.reserved + 1, updated_at=now))
    if done.rowcount != 1:
        raise AllowanceFull(student=student)


def _move(s: Session, scope: str, metric: str, source: UsageState, state: UsageState, now: datetime) -> None:
    """What an event that went from `source` to `state` changes on a counter."""
    _ensure_counter(s, scope, metric, now)
    s.execute(update(SpendCounterRow).where(SpendCounterRow.scope_key == scope, SpendCounterRow.metric == metric).values(
        reserved=(SpendCounterRow.reserved + (1 if state == UsageState.HELD else 0)
                  - (1 if source == UsageState.HELD else 0)),
        settled=SpendCounterRow.settled + (1 if state == UsageState.USED else 0), updated_at=now))


def _lock_event(s: Session, event_id: str) -> UsageEventRow | None:
    """The event as it is now, its row locked until the commit (SQLite: the transaction holds the write lock)."""
    s.execute(update(UsageEventRow).where(UsageEventRow.event_id == event_id).values(state=UsageEventRow.state))
    return s.scalars(select(UsageEventRow).where(UsageEventRow.event_id == event_id)
                     .execution_options(populate_existing=True)).one_or_none()


def _set_event(s: Session, event_id: str, **values) -> None:
    s.execute(update(UsageEventRow).where(UsageEventRow.event_id == event_id).values(**values)
              .execution_options(synchronize_session=False))


def _insert_new(s: Session, row_type, values: dict, key: str) -> bool:
    """Insert the row unless its key exists; whether this call made it. The first statement of its transaction, so that
    SQLite takes its write lock at once; on PostgreSQL it waits for a concurrent insert of the same key."""
    insert = postgresql_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert
    made = s.execute(insert(row_type).values(**values).on_conflict_do_nothing(index_elements=[key])
                     .returning(getattr(row_type, key)))  # the row count of such an insert is not known on PostgreSQL
    return made.first() is not None
