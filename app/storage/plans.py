"""Subscriptions and counted usage in the database (revision 0011), with the monthly totals in `spend_counters`.

Counting is one transaction: the event's row is inserted (or a released one taken back), then the counter is raised by
one conditional UPDATE (`settled + reserved + 1 <= limit`), so parallel requests can never both take the last place. The
event comes before the counter in every transaction here, the same order as the spend ledger's. The month is the
database's on PostgreSQL (app/storage/dbclock.py), so every process counts into the same one."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import TypeVar

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.schemas.common import utcnow
from app.schemas.plans import (
    ALLOWANCE_OF,
    COUNTER_OF,
    AllowanceFull,
    PlanChange,
    PlanId,
    Subscription,
    UsageEvent,
    UsageKind,
    UsageState,
    account_month_scope,
    period_of,
)
from app.storage.dbclock import Clock, DbClock
from app.storage.orm import SpendCounterRow, SpendEntryRow, SubscriptionChangeRow, SubscriptionRow, UsageEventRow
from app.storage.repositories import _ensure_counter, _retryable

T = TypeVar("T")
TRIES = 5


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
             task_id: str | None) -> bool:
        """Take a place in this month's allowance for the event. False when it already holds or used one: nothing is
        counted again. AllowanceFull when there is no room; nothing is written then. An event released earlier is
        taken back, in the current month."""

        def work(s: Session) -> bool:
            now = self._time.now(s)
            period = period_of(now)
            values = {"plan": plan.value, "period": period, "state": UsageState.HELD.value, "updated_at": now}
            if not _insert_new(s, UsageEventRow, {"event_id": event_id, "user_id": user_id, "kind": kind.value,
                                                  "task_id": task_id, "created_at": now, **values}, "event_id"):
                back = s.execute(update(UsageEventRow).where(
                    UsageEventRow.event_id == event_id, UsageEventRow.state == UsageState.RELEASED.value)
                    .values(**values))
                if back.rowcount != 1:
                    return False
            scope, metric = account_month_scope(user_id, period), COUNTER_OF[ALLOWANCE_OF[kind]]
            _ensure_counter(s, scope, metric, now)
            where = [SpendCounterRow.scope_key == scope, SpendCounterRow.metric == metric]
            if limit is not None:
                where.append(SpendCounterRow.settled + SpendCounterRow.reserved + 1 <= limit)
            done = s.execute(update(SpendCounterRow).where(*where).values(reserved=SpendCounterRow.reserved + 1,
                                                                          updated_at=now))
            if done.rowcount != 1:
                raise AllowanceFull()
            return True

        return self._write(work)

    def state(self, event_id: str) -> UsageState | None:
        with self._sessions() as s:
            found = s.scalar(select(UsageEventRow.state).where(UsageEventRow.event_id == event_id))
            return UsageState(found) if found is not None else None

    def event_of(self, task_id: str) -> str | None:
        """The event a task's outcome settles: the one it holds, else its latest."""
        with self._sessions() as s:
            return s.scalar(select(UsageEventRow.event_id).where(UsageEventRow.task_id == task_id).order_by(
                case((UsageEventRow.state == UsageState.HELD.value, 0), else_=1), UsageEventRow.created_at.desc(),
                UsageEventRow.event_id).limit(1))

    def finish(self, state: UsageState, event_id: str, *, delivered: bool = True) -> bool:
        """Settle an event as USED or RELEASED, in the month it was held in. Work that was released but delivered after
        all is counted as used, without asking for room. Repeating it changes nothing."""
        named = UsageEventRow.event_id == event_id

        def work(s: Session) -> bool:
            now = self._time.now(s)
            sources = [UsageState.HELD] + ([UsageState.RELEASED] if state == UsageState.USED and delivered else [])
            for source in sources:
                done = s.execute(update(UsageEventRow).where(named, UsageEventRow.state == source.value)
                                 .values(state=state.value, updated_at=now))
                if done.rowcount != 1:
                    continue
                row = s.scalars(select(UsageEventRow).where(named)).one()
                scope = account_month_scope(row.user_id, row.period)
                metric = COUNTER_OF[ALLOWANCE_OF[UsageKind(row.kind)]]
                _ensure_counter(s, scope, metric, now)
                s.execute(update(SpendCounterRow).where(SpendCounterRow.scope_key == scope,
                                                        SpendCounterRow.metric == metric).values(
                    reserved=SpendCounterRow.reserved - (1 if source == UsageState.HELD else 0),
                    settled=SpendCounterRow.settled + (1 if state == UsageState.USED else 0), updated_at=now))
                return True
            return False

        return self._write(work)

    def held(self, *, user_id: str | None = None, after: str = "", limit: int = 200) -> list[UsageEvent]:
        """Events still in progress, in id order from `after`."""
        q = select(UsageEventRow).where(UsageEventRow.state == UsageState.HELD.value, UsageEventRow.event_id > after)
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
                UsageEventRow.state == UsageState.USED.value).group_by(UsageEventRow.period, UsageEventRow.kind))
            return {(period, UsageKind(kind)): n for period, kind, n in rows}

    # --- the operator's report --------------------------------------------------------------------------------------

    def month_counters(self, period: str) -> dict[str, dict[str, int]]:
        """Every account's settled totals in a month: {user_id: {metric: amount}}."""
        found: dict[str, dict[str, int]] = {}
        with self._sessions() as s:
            rows = s.execute(select(SpendCounterRow.scope_key, SpendCounterRow.metric, SpendCounterRow.settled).where(
                SpendCounterRow.scope_key.like("account:%"), SpendCounterRow.settled > 0))
            for scope, metric, settled in rows:
                user_id, _, month = scope.removeprefix("account:").rpartition(":")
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
                          period=r.period, state=UsageState(r.state), task_id=r.task_id,
                          created_at=_aware(r.created_at), updated_at=_aware(r.updated_at))


def _insert_new(s: Session, row_type, values: dict, key: str) -> bool:
    """Insert the row unless its key exists; whether this call made it. The first statement of its transaction, so that
    SQLite takes its write lock at once; on PostgreSQL it waits for a concurrent insert of the same key."""
    insert = postgresql_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert
    made = s.execute(insert(row_type).values(**values).on_conflict_do_nothing(index_elements=[key])
                     .returning(getattr(row_type, key)))  # the row count of such an insert is not known on PostgreSQL
    return made.first() is not None
