"""The store of paid provider answers (issue #96, app/providers/core/results.py) without a workflow around it."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import DataError, OperationalError

from app.providers.core.errors import (
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidRequest,
    ProviderResponseError,
    ProviderTimeout,
)
from app.providers.core.invoker import ProviderInvoker
from app.providers.core.results import ProviderResults
from app.providers.llm.base import LLMMessage, LLMRequest
from app.providers.llm.mock import MockLLMProvider
from app.providers.llm.router import ModelRouter
from app.providers.managed import ManagedLLMProvider
from app.runtime.failures import keeps_results
from app.schemas.lease import Lease
from app.schemas.providers import Capability, ProviderPolicy
from app.storage.db import STORE_OUTAGES
from app.storage.object_store import FilesystemObjectStore
from app.tools.base import ToolError
from tests.unit.helpers import routing, scope
from tests.unit.test_router import complete


class Holds:
    """The holds of one owner, in memory."""

    def __init__(self) -> None:
        self.uris: set[str] = set()

    def hold(self, uri, owner_id):
        new = uri not in self.uris
        self.uris.add(uri)
        return new

    def held(self, uri, owner_id):
        return uri in self.uris

    def drop_unheld(self, uri, owner_id, delete_object):
        if uri not in self.uris:
            delete_object(uri)

    def drop_held(self, owner_id, uri_prefix, delete_object):
        gone = {u for u in self.uris if u.startswith(uri_prefix)}
        for uri in gone:
            delete_object(uri)
        self.uris -= gone
        return len(gone)

    def leftover_holds(self, uri_prefix, *, older_than, limit):
        return []


@pytest.fixture
def invoker(tmp_path) -> ProviderInvoker:
    invoker = ProviderInvoker(policies={Capability.LLM: ProviderPolicy(max_attempts=1)})
    invoker.results = ProviderResults(Holds(), FilesystemObjectStore(tmp_path))
    return invoker


def worker_scope(node_id: str = "research", task_id: str = "task_1", learner_id: str | None = None):
    until = datetime.now(timezone.utc) + timedelta(minutes=5)
    return replace(scope()[0], task_id=task_id, node_id=node_id, learner_id=learner_id,
                   fence=Lease(resource_id=task_id, owner="w", fence=1, until=until))


def llm(invoker, name: str) -> ManagedLLMProvider:
    return ManagedLLMProvider(MockLLMProvider({"a": lambda _: {"by": name}}, name=name), invoker)


async def test_a_fallbacks_answer_is_found_before_the_primary_is_asked_again(invoker) -> None:
    primary, backup = llm(invoker, "p1"), llm(invoker, "p2")
    primary.inner.inject("a", ProviderError("overloaded"))
    router = ModelRouter(routing(("p1", "m1"), ("p2", "m2")), {"p1": primary, "p2": backup})
    first = await complete(router, worker_scope())
    again = worker_scope()  # another worker's run: its usage summary was lost with the checkpoint
    second = await complete(router, again)
    assert (first.provider, second.text) == ("p2", first.text)
    assert (primary.inner.calls["a"], backup.inner.calls["a"]) == (1, 1)
    assert again.usage.summary.llm_calls == 1  # counted in the summary that lacked it


async def test_an_undisturbed_call_reads_nothing_from_the_store_for_its_fallbacks(invoker, monkeypatch) -> None:
    """A lookup in a bucket is a network request: none is made for an answer the task cannot have."""
    reads, objects = [], invoker.results._objects
    real = objects.get_key
    monkeypatch.setattr(objects, "get_key", lambda key: reads.append(key) or real(key))
    router = ModelRouter(routing(("p1", "m1"), ("p2", "m2")), {"p1": llm(invoker, "p1"), "p2": llm(invoker, "p2")})
    await complete(router, worker_scope())
    assert reads == []


async def test_only_the_same_request_of_the_same_step_is_reused(invoker) -> None:
    provider = llm(invoker, "p1")
    request = LLMRequest(model="m1", system="s", messages=[LLMMessage(role="user", content="hi")],
                         max_output_tokens=100, agent_id="a")
    results = invoker.results
    config = {"native": True}
    provider.inner.configuration = lambda: dict(config)

    def slot(req=request, sc=None):
        return results.slot(sc or worker_scope(), capability=Capability.LLM, operation="generate",
                            providers=[provider.inner], request=req, result_type=type(answer))

    answer = await provider.inner.generate(request)
    kept = slot()
    assert kept.claim() is None
    kept.store(answer, provider.inner, "preq_1", None)
    assert slot().stored() == answer
    assert slot(request.model_copy(update={"model": "m2"})).stored() is None
    assert slot(request.model_copy(update={"system": "other"})).stored() is None
    assert slot(sc=worker_scope("plan")).stored() is None
    config["native"] = False
    assert slot().stored() is None
    config["native"] = True
    results.forget("task_1", "plan")
    assert slot().stored() == answer
    results.forget("task_1", "research")
    assert slot().stored() is None


async def test_calls_outside_a_task_worker_are_not_kept(invoker) -> None:
    provider = llm(invoker, "p1")
    router = ModelRouter(routing(("p1", "m1")), {"p1": provider})
    for _ in range(2):
        await complete(router, replace(worker_scope(), fence=None))
    assert provider.inner.calls["a"] == 2 and not invoker.results._holds.uris


# --- identical requests at the same time -----------------------------------------------------------------------------


class SlowLLM(MockLLMProvider):
    """Answers only after every caller has had its turn, so that concurrent calls really overlap."""

    async def generate(self, request):
        for _ in range(20):
            await asyncio.sleep(0)
        return await super().generate(request)


def slow_router(invoker) -> tuple[ModelRouter, SlowLLM]:
    inner = SlowLLM({"a": lambda _: {"ok": True}}, name="p1")
    return ModelRouter(routing(("p1", "m1")), {"p1": ManagedLLMProvider(inner, invoker)}), inner


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "store-refuses"])
async def test_concurrent_identical_requests_of_a_step_are_sent_once(invoker, monkeypatch, stored) -> None:
    if not stored:
        monkeypatch.setattr(invoker.results._objects, "put", lambda key, data: (_ for _ in ()).throw(OSError("down")))
    router, inner = slow_router(invoker)
    sc = worker_scope()
    answers = await asyncio.gather(*(complete(router, sc) for _ in range(5)))
    assert inner.calls["a"] == 1 and len({a.text for a in answers}) == 1
    assert sc.usage.summary.llm_calls == 1 and len(sc.usage.summary.provider_requests) == 1
    assert not invoker.results._flights


async def test_a_waiting_request_is_sent_when_the_first_one_fails(invoker) -> None:
    router, inner = slow_router(invoker)
    inner.inject("a", ProviderError("bad request", transient=False))
    sc = worker_scope()
    first, *rest = await asyncio.gather(*(complete(router, sc) for _ in range(3)), return_exceptions=True)
    assert isinstance(first, ProviderError) and [r.text for r in rest] == [rest[0].text] * 2
    assert inner.calls["a"] == 2 and not invoker.results._flights


async def test_a_cancelled_first_request_does_not_block_the_others(invoker) -> None:
    router, inner = slow_router(invoker)
    sc = worker_scope()
    first, second = (asyncio.ensure_future(complete(router, sc)) for _ in range(2))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    first.cancel()
    assert (await second).text and first.cancelled() and not invoker.results._flights


async def test_other_tasks_learners_and_steps_never_share_an_answer(invoker) -> None:
    """The same request, at the same time and afterwards: one call per task and step, none of them reused."""
    router, inner = slow_router(invoker)
    scopes = [worker_scope("research", "task_1", "ana"), worker_scope("research", "task_2", "ana"),
              worker_scope("research", "task_3", "ben"), worker_scope("plan", "task_1", "ana")]
    await asyncio.gather(*(complete(router, sc) for sc in scopes))
    assert inner.calls["a"] == 4 and len(invoker.results._holds.uris) == 4
    await complete(router, worker_scope("plan", "task_2", "ana"))
    assert inner.calls["a"] == 5
    await complete(router, worker_scope("research", "task_3", "ben"))
    assert inner.calls["a"] == 5  # its own


# --- the database fails around an answer -----------------------------------------------------------------------------


@pytest.mark.parametrize(("failures", "kept"), [(2, True), (3, False)])
async def test_a_hold_that_cannot_be_recorded(invoker, monkeypatch, failures, kept) -> None:
    holds, failed = invoker.results._holds, []
    real = holds.hold

    def hold(uri, owner_id):
        if len(failed) < failures:
            failed.append(uri)
            raise OSError("database down")
        return real(uri, owner_id)

    monkeypatch.setattr(holds, "hold", hold)
    provider = llm(invoker, "p1")
    router = ModelRouter(routing(("p1", "m1")), {"p1": provider})
    assert (await complete(router, worker_scope())).text
    # Without a hold nothing is stored: a learner's data deletion could not find it.
    assert bool(list(invoker.results._objects._root.rglob("*.json"))) is kept


async def test_an_answer_is_kept_when_the_database_fails_right_after_it(invoker, monkeypatch) -> None:
    monkeypatch.setattr(invoker.results._holds, "drop_unheld", lambda *a: (_ for _ in ()).throw(OSError("down")))
    provider = llm(invoker, "p1")
    router = ModelRouter(routing(("p1", "m1")), {"p1": provider})
    await complete(router, worker_scope())
    await complete(router, worker_scope())
    assert provider.inner.calls["a"] == 1


async def test_an_answer_whose_hold_is_gone_is_deleted_by_the_next_cleanup(invoker, monkeypatch) -> None:
    """Its task was deleted while the request was on its way, and the database fails when the answer arrives."""
    holds, objects = invoker.results._holds, invoker.results._objects
    provider = llm(invoker, "p1")
    real = provider.inner.generate

    async def generate(request):
        holds.uris.clear()
        return await real(request)

    monkeypatch.setattr(provider.inner, "generate", generate)
    with monkeypatch.context() as broken:
        broken.setattr(holds, "drop_unheld", lambda *a: (_ for _ in ()).throw(OSError("down")))
        await complete(ModelRouter(routing(("p1", "m1")), {"p1": provider}), worker_scope())
    assert list(objects._root.rglob("*.json"))
    invoker.results.sweep()
    assert not list(objects._root.rglob("*.json")) and not invoker.results._unchecked


# --- what the task's usage summary says ------------------------------------------------------------------------------


async def test_a_reused_answer_is_counted_once_however_often_it_is_reused(invoker) -> None:
    provider = llm(invoker, "p1")
    router = ModelRouter(routing(("p1", "m1")), {"p1": provider})
    paid = worker_scope()
    await complete(router, paid)
    after = worker_scope()  # the summary was lost with the checkpoint
    for _ in range(3):
        await complete(router, after)
    assert provider.inner.calls["a"] == 1
    assert after.usage.summary.llm_calls == 1
    assert after.usage.summary.provider_requests == paid.usage.summary.provider_requests


async def test_callers_that_wait_get_the_fallbacks_answer(invoker) -> None:
    """The first caller's primary fails over; the others must not ask the primary again."""
    first = SlowLLM({"a": lambda _: {"by": "p1"}}, name="p1")
    second = SlowLLM({"a": lambda _: {"by": "p2"}}, name="p2")
    first.inject("a", ProviderError("overloaded"))
    router = ModelRouter(routing(("p1", "m1"), ("p2", "m2")), {"p1": ManagedLLMProvider(first, invoker),
                                                               "p2": ManagedLLMProvider(second, invoker)})
    sc = worker_scope()
    answers = await asyncio.gather(*(complete(router, sc) for _ in range(3)))
    assert {a.text for a in answers} == {answers[0].text}
    assert (first.calls["a"], second.calls["a"], sc.usage.summary.llm_calls) == (1, 1, 1)
    assert not router._flights


# --- which failures keep the answers ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("cause", "kept"), [
    (ProviderTimeout("slow"), True), (ProviderAuthenticationError("key revoked"), True),
    (ProviderInvalidRequest("400"), False), (ProviderResponseError("refused"), False),
    (OperationalError("UPDATE", {}, Exception("gone")), True), (DataError("INSERT", {}, Exception("bad")), False),
    (OSError("disk"), True), (ValueError("a bug"), False)], ids=lambda v: type(v).__name__)
def test_only_an_interruption_keeps_the_answers(cause, kept) -> None:
    try:
        raise ToolError("the tool failed") from cause
    except ToolError as exc:
        assert keeps_results(exc, STORE_OUTAGES) is kept
