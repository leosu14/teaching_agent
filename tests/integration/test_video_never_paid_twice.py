"""A generated clip whose submission was accepted, or may have been, is never submitted again (issue #96). One fault at
a time in the science lesson that plans two clips, with mock providers and limits high enough not to hide a duplicate;
each test counts what reached the provider."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

import pytest

from app.config.settings import Settings
from app.providers.core.errors import ProviderTimeout
from app.providers.core.invoker import ProviderInvoker
from app.providers.video_generation.mock import MockVideoGenerationProvider
from app.schemas.common import utcnow
from app.schemas.spend import SpendState
from app.schemas.task import TaskStatus
from app.services.container import build_container
from app.storage.orm import SpendEntryRow
from app.tools.video.generation import LEDGER, GeneratedVideoService
from tests.integration.test_generative_video_flow import FIXTURES, finish, generation, start

CLIPS = 2


class Killed(BaseException):
    """The worker process died here."""


class Vendor(MockVideoGenerationProvider):
    """Counts the submissions that reach it; the answers of the first `lost` ones never arrive."""

    def __init__(self, *, lost: int = 0, **kwargs) -> None:
        super().__init__(**kwargs)
        self.lost = lost
        self.prompts: list[str] = []

    async def submit(self, request, *, generation_key):
        self.prompts.append(request.prompt)
        if len(self.prompts) <= self.lost:
            raise ProviderTimeout("the answer never arrived")
        return await super().submit(request, generation_key=generation_key)

    @property
    def per_clip(self) -> list[int]:
        return sorted(Counter(self.prompts).values())


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_GENERATED_VIDEO_SEGMENTS", "10")
    monkeypatch.setenv("MAX_GENERATED_VIDEO_SECONDS", "200")
    made = []

    def build(vendor: Vendor, **settings):
        c = build_container(Settings(data_dir=tmp_path / "data", corpus_dir=FIXTURES, log_json=False,
                                     video_composer="mock", generated_video_poll_interval_seconds=0.0, **settings),
                            video_generation_provider=vendor)
        made.append(c)
        return c

    yield build
    for c in made:
        c.close()


def submissions(c) -> list:
    return [e for e in c.spend.entries() if e.operation == "submit"]


def once(monkeypatch, owner, name: str, fault: BaseException, *, when=lambda *a, **k: True, times: int = 1) -> None:
    """The next `times` matching calls of owner.name raise `fault` instead of running."""
    real, left = getattr(owner, name), [times]

    def patched(*args, **kwargs):
        if left[0] and when(*args, **kwargs):
            left[0] -= 1
            raise fault
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, patched)


async def killed_then_resumed(c):
    with pytest.raises(Killed):
        await start(c)
    return await finish(c, await c.task_service.resume(submissions(c)[0].task_id))


async def test_a_lost_answer_is_not_sent_again_by_this_or_any_other_lesson(world) -> None:
    vendor = Vendor(lost=1)
    c = world(vendor)
    task = await finish(c, await start(c))
    assert task.status == TaskStatus.COMPLETED, task.errors
    assert vendor.per_clip == [1, 1]
    result = generation(task)
    assert (result.status, len(result.assets), [f.stage for f in result.failures]) == ("partial", 1, ["submit"])
    assert sorted(e.state for e in submissions(c)) == [SpendState.SETTLED, SpendState.UNKNOWN]

    other = await finish(c, await start(c, learner_id="another-learner"))
    assert other.status == TaskStatus.COMPLETED and vendor.per_clip == [1, 1]
    result = generation(other)
    assert len(result.assets) == 1 and "may have been accepted" in result.failures[0].error


async def test_a_worker_killed_before_the_job_is_recorded_finds_it_in_the_spend_ledger(world, monkeypatch) -> None:
    vendor = Vendor()
    c = world(vendor)
    once(monkeypatch, GeneratedVideoService, "remember", Killed())
    task = await killed_then_resumed(c)
    assert vendor.per_clip == [1, 1] and len(generation(task).assets) == CLIPS
    assert {j.provider_job_id for j in generation(task).jobs} == {e.vendor_request_id for e in submissions(c)}


async def test_a_worker_killed_before_the_outcome_is_known_never_sends_the_clip_again(world, monkeypatch) -> None:
    vendor = Vendor()
    c = world(vendor)
    once(monkeypatch, ProviderInvoker, "_settle", Killed(), when=lambda *a, **k: a[-1]["operation"] == "submit")
    task = await killed_then_resumed(c)  # at once: the reservation is still open
    assert task.status == TaskStatus.COMPLETED, task.errors  # not failed with SpendInFlight
    assert vendor.per_clip == [1, 1] and len(generation(task).assets) == 1
    c.spend.expire_abandoned(utcnow() + timedelta(hours=1))
    assert SpendState.UNKNOWN in {e.state for e in submissions(c)}
    other = await finish(c, await start(c, learner_id="another-learner"))
    assert vendor.per_clip == [1, 1] and len(generation(other).assets) == 1


async def test_a_worker_killed_before_sending_submits_after_the_resume(world, monkeypatch) -> None:
    vendor = Vendor()
    c = world(vendor)
    real, hit = GeneratedVideoService.submit, []

    async def submit(self, *args):
        if not hit:
            hit.append(1)
            raise Killed()
        return await real(self, *args)

    monkeypatch.setattr(GeneratedVideoService, "submit", submit)
    with pytest.raises(Killed):
        await start(c)
    [task_id] = {e.task_id for e in c.spend.entries()}
    task = await finish(c, await c.task_service.resume(task_id))
    assert vendor.per_clip == [1, 1] and len(generation(task).assets) == CLIPS


@pytest.mark.parametrize("failures", [1, 3])
async def test_a_job_record_that_cannot_be_stored_does_not_lose_the_clip(world, monkeypatch, failures) -> None:
    vendor = Vendor()
    c = world(vendor)
    once(monkeypatch, GeneratedVideoService, "remember", OSError("the object store is down"), times=failures)
    task = await finish(c, await start(c))
    assert vendor.per_clip == [1, 1] and len(generation(task).assets) == CLIPS


async def test_a_lost_record_is_rebuilt_from_the_spend_ledger_for_a_later_lesson(world) -> None:
    vendor = Vendor()
    c = world(vendor)
    await finish(c, await start(c))
    for entry in submissions(c):
        c.artifacts.put_record(LEDGER, entry.idempotency_key, {})
    other = await finish(c, await start(c, learner_id="another-learner"))
    assert vendor.per_clip == [1, 1] and len(generation(other).assets) == CLIPS


def another_lesson_submits_first(monkeypatch) -> None:
    """Another lesson's whole submission happens between this lesson's look into the ledgers and its reservation."""
    real, raced = GeneratedVideoService.submit, []

    async def submit(self, segment, key, spend_key=None):
        if not raced:
            raced.append(1)
            await real(self, segment, key, spend_key)
        return await real(self, segment, key, spend_key)

    monkeypatch.setattr(GeneratedVideoService, "submit", submit)


@pytest.mark.parametrize("recorded", [True, False], ids=["the winner's record is there", "only its spend entry"])
async def test_a_lesson_that_loses_the_race_uses_the_winners_job(world, monkeypatch, recorded) -> None:
    vendor = Vendor()
    c = world(vendor)
    if not recorded:
        once(monkeypatch, GeneratedVideoService, "remember", OSError("the object store is down"), times=3)
    another_lesson_submits_first(monkeypatch)
    task = await finish(c, await start(c))
    assert vendor.per_clip == [1, 1] and len(generation(task).assets) == CLIPS


async def test_the_race_after_a_failed_job_also_submits_once(world, monkeypatch) -> None:
    vendor = Vendor(fail_job=True)
    c = world(vendor)
    await finish(c, await start(c))
    vendor.fail_job = False
    another_lesson_submits_first(monkeypatch)
    task = await finish(c, await start(c, learner_id="second"))
    assert vendor.per_clip == [2, 2] and len(generation(task).assets) == CLIPS


async def test_a_damaged_record_is_rebuilt_from_the_spend_ledger(world) -> None:
    vendor = Vendor()
    c = world(vendor)
    await finish(c, await start(c))
    for entry in submissions(c):
        c.artifacts.put_record(LEDGER, entry.idempotency_key, {"job": {"job_id": "x"}})
    other = await finish(c, await start(c, learner_id="another-learner"))
    assert vendor.per_clip == [1, 1] and len(generation(other).assets) == CLIPS


async def test_an_unclear_attempt_of_an_earlier_version_still_blocks_a_clip_whose_later_job_failed(world) -> None:
    """Before #96 an unclear attempt was sent again under the same key, so both can stand beside a failed job."""
    vendor = Vendor(fail_job=True)
    c = world(vendor)
    await finish(c, await start(c))
    for entry in submissions(c):
        with c.spend._sessions.begin() as s:
            row = s.get(SpendEntryRow, entry.entry_id)
            values = {col.name: getattr(row, col.name) for col in SpendEntryRow.__table__.columns}
            s.add(SpendEntryRow(**{**values, "entry_id": f"old_{entry.entry_id}"[:64], "attempt": 2,
                                   "state": SpendState.UNKNOWN.value, "vendor_request_id": None}))
    other = await finish(c, await start(c, learner_id="another-learner"))
    assert vendor.per_clip == [1, 1] and not generation(other).assets


async def test_a_clip_whose_job_failed_can_be_submitted_once_more_per_failure(world) -> None:
    vendor = Vendor(fail_job=True)
    c = world(vendor)
    task = await finish(c, await start(c))
    assert not generation(task).assets and vendor.per_clip == [1, 1]
    vendor.lost = 10  # the second submissions stay unclear
    await finish(c, await start(c, learner_id="second"))
    assert vendor.per_clip == [2, 2]
    await finish(c, await start(c, learner_id="third"))
    assert vendor.per_clip == [2, 2]


async def test_a_required_clip_with_an_unclear_outcome_fails_the_lesson_and_is_not_sent_by_a_resume(world) -> None:
    vendor = Vendor(lost=CLIPS)
    c = world(vendor, generated_video_required=True)
    task = await finish(c, await start(c))
    assert task.status == TaskStatus.FAILED and vendor.per_clip == [1, 1]
    task = await finish(c, await c.task_service.resume(task.task_id))
    assert task.status == TaskStatus.FAILED and vendor.per_clip == [1, 1]
