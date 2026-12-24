"""A retried RESUME job on PostgreSQL (issue #96), opt-in like the other PostgreSQL tests (TA_TEST_POSTGRES_URL).

The checks of tests/integration/test_resume_retry.py where the database decides: the outcome and the record that the
run ended are one fenced UPDATE, and leases and backoffs end in database time. Each test has its own database."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from app.config.settings import Settings
from app.providers.llm.mock import MockLLMProvider
from app.providers.llm.mock_responders import default_responders
from app.services.container import build_container
from app.storage.dbclock import DbClock
from app.storage.migrate import upgrade
from tests.conftest import add_demo_learner
from tests.integration.test_finished_run_not_retried import World
from tests.integration.test_task_concurrency import Clock
from tests.resume_retry_fixtures import (
    ALL_ENDS,
    check_finished_run_is_not_repeated,
    check_interrupted_run_continues,
    check_late_worker_repeats_nothing,
    fail_job_result,
    fail_lease_release,
    kill_after_outcome_write,
)

URL = os.environ.get("TA_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set TA_TEST_POSTGRES_URL to run the PostgreSQL RESUME retry tests")
ENDS = pytest.mark.parametrize("end", ALL_ENDS, ids=lambda s: s.value.lower())


@pytest.fixture
def open_on(fresh_db, tmp_path, monkeypatch):
    """Containers ("replicas") on one new database whose clock every repository sees moved by `clock.offset`."""
    upgrade(fresh_db)
    clock, opened = Clock(), []
    monkeypatch.setattr(DbClock, "_database", lambda self, s: s.scalar(
        text("SELECT clock_timestamp() + make_interval(secs => :secs)"), {"secs": clock.offset.total_seconds()}))

    def open_():
        llm = MockLLMProvider(default_responders())
        opened.append(build_container(Settings(data_dir=tmp_path / "data", database_url=fresh_db, log_json=False),
                                      llm_providers={"mock": llm}, clock=clock))
        return opened[-1], llm

    open_.clock = clock
    yield open_
    for c in opened:
        c.close()


@pytest.fixture
def world(open_on):
    c, llm = open_on()
    learner = add_demo_learner(c)
    created = c.classes.create(teacher_id="t", tenant_id=None, name="Spanish")
    c.classes.join(learner, created.join_code, tenant_id=None)
    assert c.classes.repository.set_lesson_approval(created.class_id, True)
    return World(c, llm, open_on.clock, learner, created.class_id)


@ENDS
@pytest.mark.parametrize("inject", [kill_after_outcome_write, fail_lease_release, fail_job_result],
                         ids=["killed-after-outcome", "lease-release", "job-result"])
async def test_a_run_that_ended_is_not_repeated(world, monkeypatch, end, inject) -> None:
    await check_finished_run_is_not_repeated(world, monkeypatch, end, inject)


@ENDS
async def test_a_run_whose_outcome_was_not_stored_is_finished(world, monkeypatch, end) -> None:
    await check_interrupted_run_continues(world, monkeypatch, end)


@ENDS
async def test_a_worker_that_looked_before_the_run_ended_repeats_nothing(world, open_on, monkeypatch, end) -> None:
    other, llm = open_on()
    await check_late_worker_repeats_nothing(world, other, llm, monkeypatch, end)
