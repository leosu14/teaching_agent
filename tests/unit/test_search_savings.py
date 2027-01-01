"""Web searches are paid for once: shared answers, one retry layer, reported credits, a configurable lifetime."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
import pytest
from pydantic import ValidationError

from app.config.settings import Settings
from app.observability.budget import BudgetExceededError
from app.observability.events import EventBus
from app.observability.scope import ExecutionScope, UsageLedger, active_scope
from app.providers.core.errors import ProviderUnavailable
from app.providers.core.invoker import ProviderInvoker
from app.providers.managed import ManagedSearchProvider
from app.providers.search.base import SearchHit, SearchPage, SearchProvider, SearchUsage
from app.providers.search.tavily import TavilySearchProvider
from app.schemas.research import SearchQuery
from app.schemas.usage import TaskBudget
from app.services.container import build_container
from app.tools.research.cache import InMemoryResearchCache
from app.tools.web.search import SearchTool
from tests.fake_vendors import http_client


class Slow(SearchProvider):
    name = "slow"

    def __init__(self, failures: int = 0, credits: float | None = None) -> None:
        self.calls, self.failures, self.credits = 0, failures, credits

    async def search(self, request):
        self.calls += 1
        call = self.calls
        await asyncio.sleep(0.01)
        if call <= self.failures:
            raise ProviderUnavailable("down", provider=self.name)
        return SearchPage(hits=[SearchHit(url="https://a.example/1", title="t", snippet="s")],
                          usage=SearchUsage(results=1, credits=self.credits))


def scope(learner: str = "learner-1", task: str = "t1", budget: TaskBudget | None = None) -> ExecutionScope:
    return ExecutionScope(events=EventBus(), usage=UsageLedger(budget=budget), task_id=task, learner_id=learner)


def managed(provider: SearchProvider, price: float | None = 0.008) -> ManagedSearchProvider:
    return ManagedSearchProvider([provider], ProviderInvoker(), price_per_request=price)


async def run(tool: SearchTool, sc: ExecutionScope, text: str = "football"):
    with active_scope(sc):
        return await tool.run(SearchQuery(text=text), sc)


async def test_identical_searches_at_the_same_time_send_and_charge_one_request() -> None:
    provider = Slow(credits=1)
    tool = SearchTool(managed(provider), cache=InMemoryResearchCache())
    scopes = [scope(task=f"t{i}", budget=TaskBudget(max_search_requests=1)) for i in range(4)]
    answers = await asyncio.gather(*(run(tool, s, t) for s, t in zip(scopes, ["football", "Football ", "FOOTBALL",
                                                                             "football"])))
    assert provider.calls == 1 and sum(a.cached for a in answers) == 3
    assert answers[1].query.text == "Football " and len({a.results[0].source_id for a in answers}) == 1
    usages = [s.usage.usage() for s in scopes]
    assert sum(u.search_requests for u in usages) == 1 and sum(u.search_credits for u in usages) == 1
    assert sum(u.estimated_cost_usd for u in usages) == 0.008
    # a cached answer needs no room in a search limit; a new search does
    assert (await run(tool, scopes[0])).cached
    with pytest.raises(BudgetExceededError):
        await run(tool, scopes[0], "another question")
    assert provider.calls == 1


async def test_another_learners_search_is_never_shared_even_at_the_same_time() -> None:
    provider = Slow()
    tool = SearchTool(managed(provider), cache=InMemoryResearchCache())
    answers = await asyncio.gather(run(tool, scope("learner-1")), run(tool, scope("learner-2")))
    assert provider.calls == 2 and not any(a.cached for a in answers)


async def test_a_waiting_search_sends_its_own_request_when_the_first_fails() -> None:
    provider = Slow(failures=1)
    tool = SearchTool(provider, cache=InMemoryResearchCache())
    answers = await asyncio.gather(run(tool, scope()), run(tool, replace(scope(), task_id="t2")),
                                   return_exceptions=True)
    assert isinstance(answers[0], Exception) and answers[1].results and provider.calls == 2


@pytest.mark.parametrize(("credits", "charged"), [(None, 0.008), (0, 0.008), (1, 0.008), (2, 0.016)])
async def test_a_search_is_charged_for_the_credits_it_used_and_never_less_than_its_price(credits, charged) -> None:
    sc = scope()
    await run(SearchTool(managed(Slow(credits=credits))), sc)
    assert sc.usage.usage().estimated_cost_usd == charged


@pytest.mark.parametrize(("usage", "credits"), [({"credits": 1}, 1), ({"credits": "1"}, None), ({"credits": True}, None),
                                                 ({"credits": -1}, None), (None, None), ([], None)])
async def test_tavily_credits_are_read_or_unknown(monkeypatch, usage, credits) -> None:
    monkeypatch.delenv("TEACHING_AGENT_OFFLINE", raising=False)
    bodies = []

    async def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(200, json={"results": [], "usage": usage})

    http = http_client("tavily", "https://api.tavily.example", handler)
    sc = scope()
    await run(SearchTool(managed(TavilySearchProvider(http))), sc)
    assert b'"include_usage": true' in bodies[0] and sc.usage.usage().search_credits == (credits or 0)
    assert TavilySearchProvider(http, search_depth="advanced").credits_per_request == 2


def test_the_application_retries_a_search_in_one_layer_and_sets_the_lifetime(tmp_path) -> None:
    c = build_container(Settings(data_dir=tmp_path, log_json=False, research_cache_ttl_hours=12))
    try:
        tool = c.tools.registry.get("search.web")
        assert tool.retry.max_attempts == 1  # SEARCH_MAX_ATTEMPTS is the provider layer's
        # room for a whole search after waiting for an identical one that failed
        assert tool.timeout_seconds > 2 * c.providers.invoker.policy(next(iter(Slow.capabilities))).deadline_seconds()
        assert tool._cache._ttl.total_seconds() == 12 * 3600
    finally:
        c.close()
    for hours in (0, 169):  # never longer than the privacy notes promise
        with pytest.raises(ValidationError):
            Settings(data_dir=tmp_path, research_cache_ttl_hours=hours)
