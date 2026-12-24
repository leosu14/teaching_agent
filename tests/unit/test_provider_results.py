"""The store of paid provider answers (issue #96, app/providers/core/results.py) without a workflow around it."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.providers.core.errors import ProviderError
from app.providers.core.invoker import ProviderInvoker
from app.providers.core.results import ProviderResults
from app.providers.llm.base import LLMMessage, LLMRequest
from app.providers.llm.mock import MockLLMProvider
from app.providers.llm.router import ModelRouter
from app.providers.managed import ManagedLLMProvider
from app.schemas.lease import Lease
from app.schemas.providers import Capability, ProviderPolicy
from app.storage.object_store import FilesystemObjectStore
from tests.unit.helpers import routing, scope
from tests.unit.test_router import complete


class Holds:
    """The holds of one owner, in memory."""

    def __init__(self) -> None:
        self.held: set[str] = set()

    def hold(self, uri, owner_id):
        new = uri not in self.held
        self.held.add(uri)
        return new

    def still_held(self, uri, owner_id):
        return uri in self.held

    def drop_held(self, owner_id, uri_prefix, delete_object):
        gone = {u for u in self.held if u.startswith(uri_prefix)}
        for uri in gone:
            delete_object(uri)
        self.held -= gone
        return len(gone)

    def leftover_holds(self, uri_prefix, *, older_than, limit):
        return []


@pytest.fixture
def invoker(tmp_path) -> ProviderInvoker:
    invoker = ProviderInvoker(policies={Capability.LLM: ProviderPolicy(max_attempts=1)})
    invoker.results = ProviderResults(Holds(), FilesystemObjectStore(tmp_path))
    return invoker


def worker_scope(node_id: str = "research"):
    until = datetime.now(timezone.utc) + timedelta(minutes=5)
    return replace(scope()[0], task_id="task_1", node_id=node_id,
                   fence=Lease(resource_id="task_1", owner="w", fence=1, until=until))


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
    kept.store(answer, provider.inner, "preq_1")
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
    assert provider.inner.calls["a"] == 2 and not invoker.results._holds.held
