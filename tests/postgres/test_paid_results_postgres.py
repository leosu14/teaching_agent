"""Paid answers and lost checkpoints (issue #96) on PostgreSQL, opt-in like the other PostgreSQL tests
(TA_TEST_POSTGRES_URL): the holds, their object locks and the cleanup, which the database decides."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from app.storage.dbclock import DbClock
from app.storage.migrate import upgrade
from tests.integration import test_paid_results_reused as checks
from tests.integration.test_task_concurrency import Clock

URL = os.environ.get("TA_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set TA_TEST_POSTGRES_URL to run the PostgreSQL paid-result tests")
undisturbed = checks.undisturbed  # what a lesson costs does not depend on the database


@pytest.fixture
def world(fresh_db, tmp_path, monkeypatch):
    """A lesson on a new database whose clock every repository sees moved by `clock.offset`."""
    upgrade(fresh_db)
    clock = Clock()
    monkeypatch.setattr(DbClock, "_database", lambda self, s: s.scalar(
        text("SELECT clock_timestamp() + make_interval(secs => :secs)"), {"secs": clock.offset.total_seconds()}))
    w = checks.lesson(tmp_path / "data", clock, database_url=fresh_db)
    w.start()
    yield w
    w.c.close()


@pytest.mark.parametrize("commit", [False, True], ids=["not-stored", "stored-but-answer-lost"])
async def test_a_failed_checkpoint_is_stored_again(world, monkeypatch, undisturbed, commit) -> None:
    await checks.test_a_failed_checkpoint_is_stored_again(world, monkeypatch, undisturbed, commit)


@pytest.mark.parametrize("node", ["research", "visual", "synthesize_audio"])
async def test_a_step_whose_checkpoint_is_lost_is_not_paid_for_again(world, monkeypatch, undisturbed, node) -> None:
    await checks.test_a_step_whose_checkpoint_is_lost_is_not_paid_for_again(world, monkeypatch, undisturbed, node)


async def test_a_learners_deletion_removes_stored_answers(world, monkeypatch) -> None:
    await checks.test_a_learners_deletion_removes_stored_answers(world, monkeypatch)


async def test_the_sweeper_keeps_answers_until_they_are_useless(world, monkeypatch) -> None:
    await checks.test_the_sweeper_keeps_answers_until_they_are_useless(world, monkeypatch)


async def test_a_worker_that_lost_its_lease_leaves_no_answer_behind(world, monkeypatch) -> None:
    await checks.test_a_worker_that_lost_its_lease_leaves_no_answer_behind(world, monkeypatch)
