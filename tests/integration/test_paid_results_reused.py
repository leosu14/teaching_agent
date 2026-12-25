"""Issue #96: a provider answer that was paid for is not paid for again when the task cannot store its checkpoint.

One failure is injected per test: a task write that fails (once, or until the run gives up), a failure after the
answer and before the checkpoint, or a worker that dies there. The lesson must then finish with exactly the provider
calls of an undisturbed one, and leave no stored answer behind. Mock providers; the retry waits are set to zero."""

from __future__ import annotations

import asyncio
import collections
from dataclasses import dataclass
from datetime import timedelta

import pytest

from app.config.settings import Settings
from app.providers.core.errors import ProviderInvalidRequest
from app.providers.core.results import PREFIX, RESULT_TTL
from app.providers.image.mock import MockImageGenerationProvider
from app.providers.llm.mock import MockLLMProvider
from app.providers.llm.mock_responders import default_responders
from app.providers.tts.mock import MockTTSProvider
from app.schemas.events import EventType
from app.schemas.job import JobStatus
from app.schemas.lease import LeaseLost, fenced_writes
from app.schemas.task import TaskStatus
from app.schemas.workflow import NodeStatus
from app.providers.storage.s3 import S3ObjectStore
from app.services import container as container_module
from app.services.container import Container, build_container
from tests.conftest import LEARNER, add_demo_learner, answers_for
from tests.deletion_residue import db_residue, learner_ids, stored_files
from tests.fake_s3 import FakeS3
from tests.integration.test_task_concurrency import AHEAD, Clock
from tests.resume_retry_fixtures import WorkerKilled, lost

PAID_NODES = ["diagnostic", "research", "plan", "teach_review", "visual", "slide_plan", "audio_plan",
              "synthesize_audio"]


class Images(MockImageGenerationProvider):
    def __init__(self) -> None:
        self.count = 0

    async def generate(self, request):
        self.count += 1
        return await super().generate(request)


class Speech(MockTTSProvider):
    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    async def synthesize(self, request):
        self.count += 1
        return await super().synthesize(request)


@dataclass
class Lesson:
    c: Container
    llm: MockLLMProvider
    images: Images
    speech: Speech
    clock: Clock
    learner: str = ""
    task_id: str = ""

    def calls(self) -> tuple[dict, int, int]:
        return dict(self.llm.calls), self.images.count, self.speech.count

    def task(self):
        return self.c.task_service.get(self.task_id)

    def paid(self) -> collections.Counter:
        """Ledger entries by outcome. Image searches are left out: no configured provider charges for them, and their
        answers are not kept."""
        return collections.Counter((e.capability, e.operation, e.state.value)
                                   for e in self.c.spend.entries(task_id=self.task_id)
                                   if e.capability != "image_search")

    def stored(self) -> list[str]:
        return [key for key in stored_files(self.c) if key.startswith(PREFIX)]

    def reused(self) -> int:
        return sum(e.type == EventType.PROVIDER_RESULT_REUSED for e in self.c.task_service.events(self.task_id))

    def start(self) -> None:
        self.learner = add_demo_learner(self.c)
        task, _ = self.c.task_service.enqueue_task(request=LEARNER["request"], learner_id=self.learner, user_id="u1")
        self.task_id = task.task_id

    async def finish(self) -> list:
        """Run the lesson's jobs, answering its questions and waiting out every backoff and lease."""
        jobs = []
        for _ in range(12):
            jobs += await self.c.task_worker.drain()
            task = self.task()
            if task.status == TaskStatus.COMPLETED:
                break
            if task.status == TaskStatus.WAITING:
                self.c.task_service.enqueue_answers(self.task_id, answers_for(task))
            elif task.status == TaskStatus.FAILED:
                self.c.task_service.enqueue_resume(self.task_id)
            else:
                self.clock.offset += AHEAD
        assert self.task().status == TaskStatus.COMPLETED, self.task().errors
        return jobs


def lesson(path, clock: Clock | None = None, **settings) -> Lesson:
    llm, images, speech = MockLLMProvider(default_responders()), Images(), Speech()
    clock = clock or Clock()
    c = build_container(Settings(data_dir=path, log_json=False, **settings), llm_providers={"mock": llm},
                        image_generation_provider=images, tts_provider=speech, clock=clock)
    c.orchestrator._save_retries = (0.0, 0.0, 0.0)
    return Lesson(c, llm, images, speech, clock)


@pytest.fixture
def world(tmp_path):
    w = lesson(tmp_path / "data")
    w.start()
    yield w
    w.c.close()


@pytest.fixture(scope="module")
def undisturbed(tmp_path_factory):
    w = lesson(tmp_path_factory.mktemp("undisturbed"))
    w.start()
    asyncio.run(w.finish())
    try:
        assert w.images.count and w.speech.count and w.reused() == 0 and w.stored() == []
        return w.calls(), w.paid(), summary(w)
    finally:
        w.c.close()


def summary(w: Lesson) -> tuple:
    cost = w.task().cost
    return cost.llm_calls, cost.token_usage, cost.actual_cost_usd, {
        name: line for name, line in cost.by_service.items() if name.startswith(("image_generation", "tts"))}


def fail_saves(w: Lesson, monkeypatch, node: str, times: int, *, commit: bool = False) -> list:
    """The next `times` task writes from the one that carries `node`'s output on fail (`commit`: after committing)."""
    tasks, failed = w.c.orchestrator._tasks, []
    real = tasks.save

    def save(task, **kwargs):
        state = task.workflow.node_states.get(node) if task.workflow else None
        hit = len(failed) < times and (failed or (state is not None and state.status == NodeStatus.COMPLETED))
        if not hit or commit:
            real(task, **kwargs)
        if hit:
            failed.append(node)
            raise lost("UPDATE tasks")

    monkeypatch.setattr(tasks, "save", save)
    return failed


# --- the checkpoint cannot be stored ---------------------------------------------------------------------------------


@pytest.mark.parametrize("commit", [False, True], ids=["not-stored", "stored-but-answer-lost"])
async def test_a_failed_checkpoint_is_stored_again(world, monkeypatch, undisturbed, commit) -> None:
    failed = fail_saves(world, monkeypatch, "visual", times=2, commit=commit)
    jobs = await world.finish()
    assert len(failed) == 2
    assert all((j.status, j.attempts) == (JobStatus.DONE, 1) for j in jobs)
    assert (world.calls(), world.paid(), summary(world)) == undisturbed
    assert world.reused() == 0 and world.stored() == []


@pytest.mark.parametrize("node", PAID_NODES)
async def test_a_step_whose_checkpoint_is_lost_is_not_paid_for_again(world, monkeypatch, undisturbed, node) -> None:
    failed = fail_saves(world, monkeypatch, node, times=4)
    jobs = await world.finish()
    assert len(failed) == 4  # every retry of the write: the run stopped
    assert [j.attempts for j in jobs].count(2) + sum(j.status == JobStatus.QUEUED for j in jobs) >= 1
    assert not world.task().errors  # nothing was wrong with the step
    calls, paid, usage = undisturbed
    assert (world.calls(), world.paid()) == (calls, paid)
    assert summary(world)[0] == usage[0]
    assert world.stored() == []


async def test_the_plan_is_not_paid_for_again(world, monkeypatch, undisturbed) -> None:
    tasks, failed = world.c.orchestrator._tasks, []
    real = tasks.save

    def save(task, **kwargs):
        if task.plan is not None and len(failed) < 4:
            failed.append(1)
            raise lost("UPDATE tasks")
        return real(task, **kwargs)

    monkeypatch.setattr(tasks, "save", save)
    await world.finish()
    assert len(failed) == 4 and world.reused() == 1
    assert (world.calls(), world.paid()) == undisturbed[:2]
    assert world.stored() == []


async def test_answers_are_kept_and_deleted_in_a_bucket(tmp_path, monkeypatch, undisturbed) -> None:
    fake = FakeS3()
    monkeypatch.setattr(container_module, "S3ObjectStore",
                        lambda config: S3ObjectStore(config, transport=fake.transport()))
    w = lesson(tmp_path / "data", object_store="s3", s3_bucket=fake.bucket, s3_endpoint_url=f"https://{fake.host}",
               s3_access_key_id=fake.access_key, s3_secret_access_key=fake.secret_key, s3_prefix="pilot")
    try:
        w.start()
        fail_saves(w, monkeypatch, "visual", times=4)
        await w.finish()
        assert w.calls() == undisturbed[0] and w.reused() == 3
        assert fake.objects and not any(PREFIX in key for key in fake.objects)
    finally:
        w.c.close()


# --- something fails after the answer and before the checkpoint ------------------------------------------------------


@pytest.mark.parametrize("media", ["image", "audio"])
async def test_media_that_could_not_be_stored_is_not_generated_again(world, monkeypatch, undisturbed, media) -> None:
    artifacts, failed = world.c.artifacts, []
    real = artifacts.put_object

    def put_object(content, media_type, **kwargs):
        made = world.images.count if media == "image" else world.speech.count
        if media_type.startswith(media) and made == 2 and not failed:
            failed.append(media)
            raise lost("INSERT object_holds")
        return real(content, media_type, **kwargs)

    monkeypatch.setattr(artifacts, "put_object", put_object)
    await world.finish()
    assert failed and world.reused() >= 1
    assert (world.calls(), world.paid(), summary(world)) == undisturbed  # counted once in the task's usage, too
    assert world.stored() == []


@pytest.mark.parametrize("capability", ["llm", "image", "tts"])
async def test_a_worker_that_dies_before_settling_does_not_pay_twice(world, monkeypatch, undisturbed,
                                                                     capability) -> None:
    spend, killed = world.c.spend, []
    real = spend.settle

    def settle(entry_id, body, **kwargs):
        entry = next(e for e in spend.entries(task_id=world.task_id) if e.entry_id == entry_id)
        if entry.capability == capability and not killed:
            killed.append(entry_id)
            raise WorkerKilled()
        return real(entry_id, body, **kwargs)

    monkeypatch.setattr(spend, "settle", settle)
    with pytest.raises(WorkerKilled):
        await world.finish()
    world.clock.offset += AHEAD
    await world.finish()
    assert world.calls() == undisturbed[0] and world.reused() >= 1
    assert sum(world.paid().values()) == sum(undisturbed[1].values())
    assert world.stored() == []


async def test_an_agent_that_timed_out_keeps_the_images_it_already_paid_for(world, monkeypatch, undisturbed) -> None:
    real, timed_out = world.c.artifacts.put_object, []

    def put_object(content, media_type, **kwargs):
        if media_type.startswith("image") and world.images.count == 2 and not timed_out:
            timed_out.append(1)
            raise TimeoutError
        return real(content, media_type, **kwargs)

    monkeypatch.setattr(world.c.artifacts, "put_object", put_object)
    await world.finish()
    assert timed_out and world.calls() == undisturbed[0]


async def test_a_new_process_reuses_what_a_dead_one_paid_for(tmp_path, monkeypatch, undisturbed) -> None:
    """The checkpoint of the visual step fails and the process dies. Another one, sharing only the database and the
    object store, finishes the lesson."""
    first = lesson(tmp_path / "data")
    first.start()
    tasks = first.c.orchestrator._tasks
    real = tasks.save

    def save(task, **kwargs):
        if task.workflow and task.workflow.node_states["visual"].status == NodeStatus.COMPLETED:
            raise WorkerKilled()
        return real(task, **kwargs)

    monkeypatch.setattr(tasks, "save", save)
    with pytest.raises(WorkerKilled):
        await first.finish()
    paid = first.calls()
    first.c.close()
    second = lesson(tmp_path / "data")
    try:
        second.learner, second.task_id = first.learner, first.task_id
        second.clock.offset = AHEAD
        await second.finish()
        llm, images, speech = second.calls()
        assert images == 0 and paid[1] == undisturbed[0][1]
        assert collections.Counter(paid[0]) + collections.Counter(llm) == collections.Counter(undisturbed[0][0])
        assert paid[2] + speech == undisturbed[0][2]
        assert second.paid() == undisturbed[1] and second.reused() == 3 and second.stored() == []
    finally:
        second.c.close()


async def test_two_learners_same_lesson_share_nothing(world, monkeypatch, undisturbed) -> None:
    """Two learners ask for the same lesson and both lose the visual step's checkpoint while the other's answers are
    stored: each pays for its own lesson once, and reuses only its own answers."""
    await interrupted(world, monkeypatch)
    mine = set(world.stored())
    before = world.calls()
    other = Lesson(world.c, world.llm, world.images, world.speech, world.clock, learner="other-learner")
    add_demo_learner(world.c, "other-learner")
    task, _ = world.c.task_service.enqueue_task(request=LEARNER["request"], learner_id="other-learner", user_id="u2")
    other.task_id = task.task_id
    await interrupted(other, monkeypatch)
    theirs = set(world.stored()) - mine
    assert mine <= set(world.stored()) and theirs and all(other.task_id in key for key in theirs)
    assert world.calls() == tuple(
        {k: 2 * v for k, v in part.items()} if isinstance(part, dict) else 2 * part for part in before)
    await other.finish()
    assert other.reused() == world.reused() == 3
    assert other.paid() == undisturbed[1]


async def test_a_worker_taken_over_mid_call_is_the_other_limit(world, undisturbed) -> None:
    """The documented limit: while a frozen worker's request is on its way its lease runs out, and the worker that
    takes over cannot know of the answer. One more call; the frozen worker's answer is not stored for good."""
    other = lesson(world.c.settings.data_dir, world.clock)
    other.learner, other.task_id = world.learner, world.task_id
    real, taken = world.images.generate, []

    async def generate(request):
        if not taken:
            taken.append(1)
            world.clock.offset += AHEAD
            await other.finish()
        return await real(request)

    world.images.generate = generate
    try:
        lost_lease = []
        run = world.c.orchestrator._lease_lost
        world.c.orchestrator._lease_lost = lambda lease: (lost_lease.append(LeaseLost), run(lease))
        await world.finish()
        assert taken and lost_lease
        assert world.images.count + other.images.count == undisturbed[0][1] + 1
        assert world.stored() == []
    finally:
        other.c.close()


async def test_a_withdrawn_lessons_stored_answers_do_not_let_it_go_on(world, monkeypatch) -> None:
    """The learner leaves the class while paid answers wait for the retry: it runs nothing, and they are deleted."""
    created = world.c.classes.create(teacher_id="t", tenant_id=None, name="Spanish")
    world.c.classes.join(world.learner, created.join_code, tenant_id=None)
    world.c.classes.repository.set_lesson_approval(created.class_id, True)
    task, _ = world.c.task_service.enqueue_task(request=LEARNER["request"], learner_id=world.learner, user_id="u1")
    world.c.orchestrator._tasks.request_control(world.task_id, cancel=True)  # the fixture's own lesson
    world.task_id = task.task_id
    await interrupted(world, monkeypatch)
    calls, paid = world.calls(), world.paid()
    world.c.classes.remove(created.class_id, world.learner)
    world.clock.offset += AHEAD
    await world.c.task_worker.drain()
    assert world.task().status == TaskStatus.CANCELLED
    assert (world.calls(), world.paid(), world.reused()) == (calls, paid, 0)
    world.c.task_worker.sweep()
    assert world.stored() == []


@pytest.mark.parametrize("status", [TaskStatus.REVIEWING, TaskStatus.RUNNING])
async def test_a_store_that_is_down_when_a_step_starts_fails_no_step(world, monkeypatch, undisturbed, status) -> None:
    tasks, failed = world.c.orchestrator._tasks, []
    real = tasks.save

    def save(task, **kwargs):
        teaching = task.workflow and task.workflow.node_states.get("plan")
        done = teaching and teaching.status == NodeStatus.COMPLETED
        if len(failed) < 4 and (failed or (done and task.status == status and world.task().status != status)):
            failed.append(task.status)
            raise lost("UPDATE tasks")
        return real(task, **kwargs)

    monkeypatch.setattr(tasks, "save", save)
    await world.finish()
    assert len(failed) == 4 and world.task().errors == []
    assert world.calls() == undisturbed[0]


async def test_an_optional_video_is_not_given_up_because_the_store_is_down(tmp_path, monkeypatch) -> None:
    """The composed video's checkpoint cannot be stored: the lesson is retried, not completed without its video."""
    w = lesson(tmp_path / "data", video_failure_policy="continue")
    w.start()
    tasks, failed = w.c.orchestrator._tasks, []
    real = tasks.save

    def save(task, **kwargs):
        video = task.workflow.node_states.get("compose_video") if task.workflow else None
        if len(failed) < 4 and (failed or (video is not None and "composed" in video.progress)):
            failed.append(1)
            raise lost("UPDATE tasks")
        return real(task, **kwargs)

    monkeypatch.setattr(tasks, "save", save)
    try:
        await w.finish()
        assert len(failed) == 4 and w.task().errors == []
        assert w.task().workflow.node_states["compose_video"].output["status"] == "complete"
    finally:
        w.c.close()


# --- what cannot be, or must not be, reused --------------------------------------------------------------------------


async def test_the_window_before_the_answer_is_stored_costs_one_more_call(world, monkeypatch, undisturbed) -> None:
    """The documented limit: the worker dies between the answer and its storing, so the request is sent again."""
    store, killed = world.c.artifacts._store, []
    real = store.put

    def put(key, data):
        if key.startswith(PREFIX) and world.images.count == 1 and not killed:
            killed.append(key)
            raise WorkerKilled()
        return real(key, data)

    monkeypatch.setattr(store, "put", put)
    with pytest.raises(WorkerKilled):
        await world.finish()
    world.clock.offset += AHEAD
    await world.finish()
    (llm, images, speech), _, _ = undisturbed
    assert world.calls() == (llm, images + 1, speech)


async def test_a_store_that_refuses_answers_does_not_stop_the_lesson(world, monkeypatch, undisturbed) -> None:
    store = world.c.artifacts._store
    real = store.put

    def put(key, data):
        if key.startswith(PREFIX):
            raise OSError("object store PUT failed")
        return real(key, data)

    monkeypatch.setattr(store, "put", put)
    await world.finish()
    assert (world.calls(), world.paid(), summary(world)) == undisturbed


@pytest.mark.parametrize("damage", [b"", b"{", b'{"result": {}}'], ids=["empty", "cut-off", "incomplete"])
async def test_a_damaged_answer_is_asked_for_again(world, monkeypatch, undisturbed, damage) -> None:
    fail_saves(world, monkeypatch, "research", times=4)
    store = world.c.artifacts._store
    real = store.get_key
    monkeypatch.setattr(store, "get_key", lambda key: damage if key.startswith(PREFIX) else real(key))
    await world.finish()
    llm, images, speech = world.calls()
    assert sum(llm.values()) == sum(undisturbed[0][0].values()) + 1 and world.reused() == 0


async def test_rejected_output_is_not_replayed(world, undisturbed) -> None:
    """Every attempt of the step was invalid: the resumed step asks the model again instead of failing for ever."""
    world.llm.inject("research", *["not json"] * 6)
    await world.finish()
    assert world.task().errors[-1].node_id == "research" and world.reused() == 0
    assert world.llm.calls["research"] == undisturbed[0][0]["research"] + 6
    assert world.stored() == []


async def test_an_answer_whose_correction_is_refused_is_not_replayed(world, undisturbed) -> None:
    """The model answers nothing, and the provider refuses for good the correction that quotes it. RESUME asks anew."""
    generate, world_llm = world.llm.generate, world.llm
    world_llm.inject("research", "")

    async def refusing(request):
        if any(m.role == "assistant" and not m.content for m in request.messages):
            raise ProviderInvalidRequest("messages: text content blocks must be non-empty")
        return await generate(request)

    world_llm.generate = refusing
    await world.finish()
    assert [e.node_id for e in world.task().errors] == ["research"]
    assert world.reused() == 0 and world.stored() == []


async def test_a_cancel_made_after_a_resumes_lost_commit_holds(world, monkeypatch) -> None:
    """The resume's first write commits, its answer is lost, and the learner cancels before anything is repeated."""
    world.llm.inject("research", *["not json"] * 6)
    while world.task().status != TaskStatus.FAILED:
        await world.c.task_worker.drain()
        if world.task().status == TaskStatus.WAITING:
            world.c.task_service.enqueue_answers(world.task_id, answers_for(world.task()))
    tasks, cancelled = world.c.orchestrator._tasks, []
    real, before = tasks.save, world.calls()

    def save(task, **kwargs):
        real(task, **kwargs)
        if kwargs.get("clear_control") and not cancelled:
            cancelled.append(1)
            world.c.task_service.cancel(world.task_id)
            raise lost("COMMIT")

    monkeypatch.setattr(tasks, "save", save)
    world.c.task_service.enqueue_resume(world.task_id)
    for _ in range(3):
        await world.c.task_worker.drain()
        world.clock.offset += AHEAD
    assert cancelled and world.task().status == TaskStatus.CANCELLED and world.calls() == before


async def test_usage_is_counted_once_when_a_step_is_interrupted_twice(world, monkeypatch, undisturbed) -> None:
    """Its checkpoint is lost, then its next run is interrupted too: each paid answer is in the summary once."""
    fail_saves(world, monkeypatch, "visual", times=4)
    put_object, interrupted_again = world.c.artifacts.put_object, []

    def put(content, media_type, **kwargs):
        if media_type.startswith("image") and world.reused() >= 3 and not interrupted_again:
            interrupted_again.append(1)
            raise TimeoutError
        return put_object(content, media_type, **kwargs)

    monkeypatch.setattr(world.c.artifacts, "put_object", put)
    await world.finish()
    assert interrupted_again and world.calls() == undisturbed[0]
    assert summary(world) == undisturbed[2]
    requests = [r.request_id for r in world.task().cost.provider_requests]
    assert len(requests) == len(set(requests))


@pytest.mark.parametrize("operation", ["hold", "drop_held"])
async def test_a_worker_without_its_lease_changes_no_hold(world, monkeypatch, operation) -> None:
    """A stale worker can neither start another request nor delete the answers the new worker needs."""
    await interrupted(world, monkeypatch)
    kept, repo, store = world.stored(), world.c.artifacts._repo, world.c.artifacts._store
    tasks = world.c.orchestrator._tasks
    world.clock.offset += AHEAD
    stale = tasks.claim(world.task_id, "stale", timedelta(seconds=30))
    world.clock.offset += AHEAD
    assert tasks.claim(world.task_id, "new", AHEAD) is not None
    with fenced_writes(stale), pytest.raises(LeaseLost):
        if operation == "hold":
            repo.hold(f"object:{PREFIX}/{world.task_id}/x.json", world.task_id)
        else:
            repo.drop_held(world.task_id, f"object:{PREFIX}/", store.delete)
    assert world.stored() == kept
    world.clock.offset += RESULT_TTL + timedelta(minutes=1)
    claimed = tasks.claim(world.task_id, "newer", RESULT_TTL)
    assert claimed is not None and world.c.orchestrator._results.sweep() == 0  # old, but a worker is executing it
    assert world.stored() == kept


# --- what is left is deleted -----------------------------------------------------------------------------------------


async def interrupted(world: Lesson, monkeypatch) -> None:
    """The lesson's run stopped with paid answers stored."""
    with monkeypatch.context() as broken:
        fail_saves(world, broken, "visual", times=1000)
        for _ in range(4):
            await world.c.task_worker.drain()
            if world.task().status == TaskStatus.WAITING:
                world.c.task_service.enqueue_answers(world.task_id, answers_for(world.task()))
    assert world.task().status not in (TaskStatus.WAITING, TaskStatus.COMPLETED)
    assert len(world.stored()) >= 3  # the visual plan and two images


async def test_a_learners_deletion_removes_stored_answers(world, monkeypatch) -> None:
    await interrupted(world, monkeypatch)
    ids = learner_ids(world.c.task_service._tasks._sessions, world.learner)
    for _ in range(4):  # the interrupted job uses up its attempts: nothing is in progress any more
        world.clock.offset += AHEAD
        with monkeypatch.context() as broken:
            fail_saves(world, broken, "visual", times=1000)
            await world.c.task_worker.drain()
    world.c.learner_deletion.delete(world.learner)
    assert world.stored() == []
    assert db_residue(world.c.task_service._tasks._sessions, ids) == []


async def test_the_sweeper_keeps_answers_until_they_are_useless(world, monkeypatch) -> None:
    await interrupted(world, monkeypatch)
    results = world.c.orchestrator._results
    kept = world.stored()
    assert results.sweep() == 0 and world.stored() == kept
    world.clock.offset += RESULT_TTL + timedelta(minutes=1)
    assert results.sweep() == len(kept) and world.stored() == []


async def test_the_sweeper_deletes_a_cancelled_lessons_answers(world, monkeypatch) -> None:
    await interrupted(world, monkeypatch)
    await world.c.orchestrator.stop(world.task_id)
    assert world.c.task_worker.sweep().results_deleted >= 3 and world.stored() == []


async def test_a_cleanup_that_fails_is_done_by_the_sweeper(world, monkeypatch) -> None:
    store = world.c.artifacts._store
    with monkeypatch.context() as broken:
        broken.setattr(store, "delete", lambda uri: (_ for _ in ()).throw(OSError("object store DELETE failed")))
        await world.finish()
        assert world.stored()
    world.c.task_worker.sweep()
    assert world.stored() == []


async def test_a_worker_that_lost_its_lease_leaves_no_answer_behind(world, monkeypatch) -> None:
    """Its hold was removed by the worker that took over: what it then stores would be found by nobody."""
    artifacts, answers, left = world.c.artifacts, [], []
    generate, put_object = world.images.generate, artifacts.put_object

    async def taken_over_meanwhile(request):
        image = await generate(request)
        if not answers:
            answers.append(image)
            artifacts._repo.drop_held(world.task_id, f"object:{PREFIX}/", artifacts._store.delete)
        return image

    def next_step(content, media_type, **kwargs):  # what the tool does with the answer, once it was stored
        if answers and not left:
            left.append(world.stored())
        return put_object(content, media_type, **kwargs)

    monkeypatch.setattr(world.images, "generate", taken_over_meanwhile)
    monkeypatch.setattr(artifacts, "put_object", next_step)
    await world.finish()
    assert left == [[]]
