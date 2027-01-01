"""Search tool: provider-independent search returning traceable, deduplicatable search results."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from app.observability.scope import ExecutionScope
from app.providers.core.errors import ProviderError
from app.providers.search.base import ProviderSearchRequest, SearchHit, SearchProvider
from app.schemas.common import RetryPolicy, Schema, utcnow
from app.schemas.research import SearchQuery, SearchResult, Source
from app.tools.base import Tool, ToolError, ToolTransientError
from app.tools.research.cache import ResearchCache, research_cache_key
from app.utils.flights import Flights
from app.utils.urls import canonical_url, host_matches, source_id_for


class SearchResponse(Schema):
    query: SearchQuery
    results: list[SearchResult]
    provider: str
    cached: bool = False


class SearchTool(Tool[SearchQuery, SearchResponse]):
    name = "search.web"
    description = "Search the web through the configured provider; results carry stable source ids and metadata."
    input_model = SearchQuery
    output_model = SearchResponse
    permissions = frozenset({"network"})
    timeout_seconds = 20.0
    retry = RetryPolicy(max_attempts=3, backoff_seconds=0.2)

    def __init__(self, provider: SearchProvider, cache: ResearchCache | None = None,
                 clock: Callable[[], datetime] = utcnow, *, include_domains: list[str] | None = None,
                 exclude_domains: list[str] | None = None, retry: RetryPolicy | None = None,
                 timeout_seconds: float | None = None) -> None:
        self._provider = provider
        self._cache = cache
        self._clock = clock
        self._flights = Flights()
        # The application's provider layer already retries each request within its own policy; retrying here too would
        # multiply the paid attempts of one search.
        self.retry = retry or type(self).retry
        self.timeout_seconds = timeout_seconds or type(self).timeout_seconds
        # Operator policy: which websites research may use. Sent to providers that support it, and always enforced
        # on the results, so the restriction holds whatever the provider does.
        self._include = list(include_domains or [])
        self._exclude = list(exclude_domains or [])

    def _allowed(self, url: str) -> bool:
        if self._include and not any(host_matches(url, d) for d in self._include):
            return False
        return not any(host_matches(url, d) for d in self._exclude)

    def _cache_key(self, data: SearchQuery) -> str:
        chain = getattr(self._provider, "providers", None) or [self._provider]
        return research_cache_key(data, providers=[p.name for p in chain], include_domains=self._include,
                                  exclude_domains=self._exclude,
                                  provider_settings=[p.configuration() for p in chain])

    async def run(self, data: SearchQuery, scope: ExecutionScope) -> SearchResponse:
        service = f"search:{self._provider.name}"
        # Per learner (decision A2): a search made for no learner's lesson task is never cached, nor served from it.
        cache = self._cache if scope.learner_id is not None and scope.task_id is not None else None
        if cache is None:
            return await self._search(data, scope)
        assert scope.learner_id is not None and scope.task_id is not None
        learner_id, task_id, key = scope.learner_id, scope.task_id, self._cache_key(data)

        async def answer() -> SearchResponse:
            kept = cache.get(learner_id, key)
            if kept is not None:
                return SearchResponse(query=data, results=kept, provider=self._provider.name, cached=True)
            found = await self._search(data, scope)
            cache.set(learner_id, key, found.results, task_id=task_id)
            return found

        # Two lessons of one learner asking the same thing at the same time send one request (in this process).
        response, waited = await self._flights.once(f"{learner_id}:{key}", answer)
        if waited:
            response = response.model_copy(update={"query": data, "cached": True}, deep=True)
        if response.cached:  # free: nothing is reserved, charged or counted against a search limit
            scope.usage.record_service(service=service, results=len(response.results), cache_hit=True)
        return response

    async def _search(self, data: SearchQuery, scope: ExecutionScope) -> SearchResponse:
        request = ProviderSearchRequest(query=data.text, max_results=data.max_results, language=data.language,
                                        subject=data.subject, domain=data.domain, include_domains=self._include,
                                        exclude_domains=self._exclude)
        try:
            page = await self._provider.search(request)
        except ProviderError as exc:
            if exc.transient:
                raise ToolTransientError(f"search provider '{self._provider.name}' failed: {exc}") from exc
            raise ToolError(f"search provider '{self._provider.name}' failed: {exc}") from exc
        except (ConnectionError, OSError) as exc:
            raise ToolTransientError(f"search provider '{self._provider.name}' unavailable: {exc}") from exc
        retrieved_at = self._clock()
        provider = page.provider or self._provider.name  # the provider that answered, after any configured fallback
        hits = [hit for hit in page.hits if self._allowed(hit.url)]
        results = [self._result(hit, rank, retrieved_at, provider) for rank, hit in enumerate(hits, start=1)]
        scope.usage.record_service(service=f"search:{provider}", results=len(results), cost_usd=page.usage.cost_usd,
                                   units={"credits": page.usage.credits} if page.usage.credits is not None else None)
        return SearchResponse(query=data, results=results, provider=provider)

    def _result(self, hit: SearchHit, rank: int, retrieved_at: datetime, provider: str) -> SearchResult:
        source = Source(
            source_id=source_id_for(hit.url), url=hit.url, canonical_url=canonical_url(hit.url), title=hit.title,
            publisher=hit.publisher, author=hit.author, published_at=hit.published_at, retrieved_at=retrieved_at,
            language=hit.language, source_type=hit.source_type or "unknown", retrieved_via="web",
            provider=provider, metadata=hit.metadata,
        )
        return SearchResult(source_id=source.source_id, title=hit.title, url=hit.url, snippet=hit.snippet,
                            content=hit.content, rank=rank, provider_score=hit.score, source=source)
