"""The spend ledger on PostgreSQL (PR19), opt-in: skipped unless TA_TEST_POSTGRES_URL names a database the test may
write to (e.g. postgresql+psycopg://user@localhost/ta_test; needs a driver such as `pip install "psycopg[binary]"`).

The same races as tests/integration/test_spend_concurrency.py, where row locks (not SQLite's single writer)
serialize the conditional increments, plus the lease fence, the in-flight idempotency key (a partial unique index)
and the abandoned-reservation sweep. Every run uses fresh ids, so the database can be reused.
"""

from __future__ import annotations

import multiprocessing
import os
import threading
from datetime import timedelta

import pytest

from app.schemas.common import new_id, utcnow
from app.schemas.lease import LeaseLost
from app.schemas.spend import Charge, SpendInFlight, SpendReservation, SpendSettlement, SpendState
from app.schemas.task import Task
from app.storage.db import create_db, dispose
from app.storage.repositories import SqlSpendRepository, SqlTaskRepository
from tests.integration.test_spend_concurrency import EACH, WORKERS, _process, check, race
from tests.unit.test_google_tts import race_provider_month
from tests.unit.test_spend_daily_scope import race_across_midnight
from tests.unit.test_spend_run_cap import race_total
from tests.postgres.dbclock import PinnedDbClock, ShiftedDbClock

URL = os.environ.get("TA_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set TA_TEST_POSTGRES_URL to run the PostgreSQL spend tests")


@pytest.fixture
def store():
    sessions = create_db(URL)
    yield SqlSpendRepository(sessions), SqlTaskRepository(sessions)
    dispose(sessions)


def test_threads_never_reserve_past_the_limit_on_postgres() -> None:
    dispose(create_db(URL))
    scope = f"session:{new_id('pg')}"
    results: list[tuple[int, int]] = []
    barrier = threading.Barrier(WORKERS)

    def worker() -> None:
        results.append(race(URL, scope, EACH, settle_half=True, start=barrier))

    threads = [threading.Thread(target=worker) for _ in range(WORKERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert len(results) == WORKERS
    check(URL, scope, sum(a for a, _ in results))


def test_processes_never_reserve_past_the_limit_on_postgres() -> None:
    dispose(create_db(URL))
    scope = f"session:{new_id('pg')}"
    ctx = multiprocessing.get_context("spawn")
    out, start = ctx.Queue(), ctx.Barrier(4)
    procs = [ctx.Process(target=_process, args=(URL, scope, EACH, out, start)) for _ in range(4)]
    for p in procs:
        p.start()
    results = [out.get(timeout=120) for _ in procs]
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    check(URL, scope, sum(a for a, _ in results))


def _reservation(task_id: str, entry_id: str, *, key: str | None = None, fence=None, ttl: float = 60):
    charge = Charge(scope_key=f"task:{task_id}", metric="llm_tokens", amount=100, check=100, limit=10_000)
    return SpendReservation(entry_id=entry_id, operation_id=new_id("pop"), attempt=1, idempotency_key=key,
                            capability="llm", operation="generate", provider="p", task_id=task_id,
                            worker=fence.owner if fence else None, lease_fence=fence.fence if fence else None,
                            charges=[charge], estimate={"llm_tokens": 100},
                            reserved_until=utcnow() + timedelta(seconds=ttl))


def test_fence_idempotency_and_sweep_on_postgres(store) -> None:
    spend, tasks = store
    task_id = new_id("task")
    assert tasks.create(Task(task_id=task_id, user_id="u", learner_id="l", request="r"))
    lease = tasks.claim(task_id, "w1", timedelta(minutes=5))
    a, b = new_id("preq"), new_id("preq")
    key = f"video:{new_id('k')}"
    spend.reserve(_reservation(task_id, a, key=key, fence=lease), fence=lease, now=utcnow())
    spend.reserve(_reservation(task_id, a, key=key, fence=lease), fence=lease, now=utcnow())  # no-op
    with pytest.raises(SpendInFlight):
        spend.reserve(_reservation(task_id, b, key=key, fence=lease), fence=lease, now=utcnow())
    done = SpendSettlement(state=SpendState.SETTLED, charged={"llm_tokens": 40})
    assert spend.settle(a, done, now=utcnow()).outcome == "applied"
    assert spend.settle(a, done, now=utcnow()).outcome == "duplicate"

    later = utcnow() + timedelta(minutes=6)  # in database time: the lease is judged by the database's clock
    newer = SqlTaskRepository(tasks._sessions, db_clock=ShiftedDbClock(timedelta(minutes=6))).claim(
        task_id, "w2", timedelta(minutes=5))
    assert newer is not None
    with pytest.raises(LeaseLost):
        spend.reserve(_reservation(task_id, b, fence=lease), fence=lease, now=later)

    c = new_id("preq")
    spend.reserve(_reservation(task_id, c, ttl=1), fence=None, now=utcnow())
    later = utcnow() + timedelta(seconds=5)
    sweeper = SqlSpendRepository(spend._sessions, db_clock=ShiftedDbClock(timedelta(seconds=5)))  # 5 s later
    while sweeper.expire_abandoned(later):  # a reused database may hold older expired entries: a sweep takes 100
        pass
    [swept] = [e for e in spend.entries(task_id=task_id) if e.entry_id == c]
    assert swept.state == SpendState.UNKNOWN and swept.error_type == "Abandoned"
    totals = spend.totals([f"task:{task_id}"])[f"task:{task_id}"]["llm_tokens"]
    assert (totals.reserved, totals.settled) == (0, 140)


def test_workers_crossing_midnight_never_exceed_either_days_cap_on_postgres() -> None:
    """F8 on PostgreSQL: each reservation resolves its learner day, so workers whose clocks straddle midnight UTC
    race for two day counters; each day admits exactly its cap, and every counter equals the sum of its entries."""
    race_across_midnight(URL, pinned=PinnedDbClock)


def test_workers_never_pass_the_run_wide_cap_on_postgres() -> None:
    """MVP item 10 on PostgreSQL: concurrent reservations of different tasks and learners race for the one
    run-wide counter (`total:all`); row locks admit exactly what fits under the cap."""
    race_total(URL)


def test_lessons_never_pass_a_vendors_monthly_characters_on_postgres() -> None:
    """Concurrent lessons race for the one counter of Google's characters this month."""
    race_provider_month(URL)


def test_one_submission_per_key_is_ever_accepted_on_postgres(store) -> None:
    """Workers race for one key; each winner's attempt ends at once. A refused attempt frees the key; one that was, or
    may have been, accepted keeps it for good, also against a worker that was already waiting to insert (#96)."""
    spend, _ = store
    for outcome in (SpendState.UNKNOWN, SpendState.SETTLED):
        key, task_id = f"video:{new_id('k')}", new_id("task")
        start, results = threading.Barrier(WORKERS), []

        def worker(n: int) -> None:
            start.wait(timeout=30)
            for _ in range(10):
                entry = new_id("preq")
                try:
                    spend.reserve(_reservation(task_id, entry, key=key), fence=None, now=utcnow())
                except SpendInFlight:
                    results.append("refused")
                    continue
                state = SpendState.FAILED if n % 2 else outcome
                spend.settle(entry, SpendSettlement(state=state), now=utcnow())
                results.append(state)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(WORKERS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert len(results) == WORKERS * 10  # no worker failed with a database error
        assert results.count(outcome) == 1
        assert [e.state for e in spend.entries(idempotency_key=key)].count(outcome) == 1
