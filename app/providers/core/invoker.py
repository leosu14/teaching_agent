"""ProviderInvoker: the one path every provider call takes. Per invocation it

- refuses network providers in offline mode,
- assigns a unique request id (in the usage record, the events and, through the adapters, the vendor request),
- admits the attempt under the capability's rate limit (in this process, or shared by every process on the database:
  app/providers/core/ratelimit.py) before anything is reserved or sent; a shared limiter that cannot decide fails
  closed (`RateLimiterUnavailable`: nothing reserved, nothing sent, retried like any transient unavailability),
- applies the capability's per-attempt timeout,
- retries timeouts, rate limits and transient unavailability with bounded exponential backoff, nothing else (with
  `resend_unclear=False`, only when the provider certainly did not accept the request),
- emits provider.request_started / request_completed / request_failed / rate_limited events, redacted,
- records a ProviderUsage per successful call,
- for a call made on behalf of a task, session or graded attempt: reserves every billable attempt against the work's
  budgets before it is sent (a request that would exceed one is never sent; a task worker that lost its lease cannot
  reserve) and settles it once its outcome is known, in the durable spend ledger, whatever happens to the lease
  afterwards. A timed-out, cancelled or garbled attempt that may have been billed is recorded as `unknown` with its
  estimate charged, as is a successful attempt whose reported usage cannot be read; every attempt is also kept in
  the work's in-memory usage summary.
- with a run-wide cap (`required_scope`, TA_BUDGET_TOTAL_MAX_COST_USD): refuses a billable attempt that would not be
  reserved against it (no work scope, or an in-memory account), so no paid call can bypass the cap.

Events go to the scope of the task being executed when there is one, otherwise to the application event bus.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from typing import TypeVar

from pydantic import BaseModel

from app.observability.budget import BudgetExceededError
from app.observability.events import EventBus
from app.observability.redaction import redact, redact_text
from app.observability.scope import UsageLedger, current_scope
from app.observability.spend import Reservation
from app.schemas.usage import BILLABLE
from app.providers.core.base import Provider, bind_request_id, new_request_id, release_request_id
from app.providers.core.errors import (
    ProviderError,
    ProviderOfflineError,
    ProviderRateLimit,
    ProviderResponseError,
    ProviderTimeout,
    ProviderUnavailable,
    RateLimiterUnavailable,
    is_retryable,
)
from app.providers.core.ratelimit import RateLimiter, SharedRateLimiter
from app.providers.core.results import ProviderResults, ResultSlot
from app.schemas.common import ProviderRequestRecord, new_id
from app.schemas.events import EventType
from app.schemas.providers import Capability, ProviderPolicy, ProviderUsage
from app.schemas.spend import Estimate, SpendState

T = TypeVar("T")
R = TypeVar("R", bound=BaseModel)
UsageOf = Callable[[T, str], ProviderUsage]  # (result, request id) -> usage
# Builds the limiter of a (capability, provider) key from its policy: the shared one on a multi-process deployment.
LimiterFactory = Callable[[Capability, str, ProviderPolicy], "RateLimiter | SharedRateLimiter"]
USAGE_LOG_SIZE = 1000


class ProviderInvoker:
    def __init__(self, *, policies: dict[Capability, ProviderPolicy] | None = None, events: EventBus | None = None,
                 offline: bool = False, clock: Callable[[], float] = time.perf_counter,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 required_scope: str | None = None, required_limit: float = 0.0,
                 limiter_factory: LimiterFactory | None = None) -> None:
        self._policies = dict(policies or {})
        self._events = events
        self.offline = offline
        # The run-wide cap's scope: every billable attempt must be reserved against it (None: no such rule).
        self.required_scope = required_scope
        self._required_limit = required_limit
        self._clock = clock
        self._sleep = sleep
        self._limiter_factory = limiter_factory
        self._limiters: dict[tuple[Capability, str], RateLimiter | SharedRateLimiter] = {}
        # Keeps task workers' paid answers until their checkpoint commits (set by the container; None: not kept).
        self.results: ProviderResults | None = None
        self.usage_log: deque[ProviderUsage] = deque(maxlen=USAGE_LOG_SIZE)

    def policy(self, capability: Capability) -> ProviderPolicy:
        return self._policies.get(capability) or ProviderPolicy()

    def limiter(self, capability: Capability, provider: str) -> RateLimiter | SharedRateLimiter:
        key = (capability, provider)
        if key not in self._limiters:
            policy = self.policy(capability)
            if self._limiter_factory is not None:
                self._limiters[key] = self._limiter_factory(capability, provider, policy)
            else:
                self._limiters[key] = RateLimiter(requests_per_minute=policy.requests_per_minute,
                                                  max_concurrency=policy.max_concurrency, sleep=self._sleep)
        return self._limiters[key]

    def result_slot(self, capability: Capability, operation: str, providers: Sequence[Provider], request: BaseModel,
                    result_type: type[R]) -> ResultSlot[R] | None:
        """Where the answer to this request of the current workflow step is kept; None when it is not."""
        if self.results is None:
            return None
        return self.results.slot(current_scope(), capability=capability, operation=operation, providers=providers,
                                 request=request, result_type=result_type)

    def emit(self, type: str, **data: object) -> None:
        data = redact(data)
        scope = current_scope()
        if scope is not None:
            scope.emit(type, **data)
        elif self._events is not None:
            self._events.emit(type, **data)

    def _require_scope(self, scope, ledger: UsageLedger | None, base: dict) -> None:
        """Fail closed: a billable attempt that would not be charged to the run-wide cap is never sent."""
        if ledger is not None and self.required_scope in ledger.account.scope_keys:
            return
        exc = BudgetExceededError(
            "budget exceeded: this paid request would not be charged to the run-wide cap "
            f"(limit TA_BUDGET_TOTAL_MAX_COST_USD={self._required_limit:g}); it is not sent",
            limit="TA_BUDGET_TOTAL_MAX_COST_USD", used=0.0, maximum=self._required_limit, scope="total")
        self._spend_event(scope, EventType.BUDGET_EXHAUSTED, budget=exc.scope, limit=exc.limit, used=exc.used,
                          maximum=exc.maximum, **base)
        raise exc

    def check_offline(self, provider: Provider) -> None:
        if self.offline and provider.requires_network:
            raise ProviderOfflineError(f"provider '{provider.name}' needs the network, but offline mode is on "
                                       "(TEACHING_AGENT_MODE=offline or TEACHING_AGENT_OFFLINE=true); only mock providers "
                                       "may run",
                                       provider=provider.name)

    async def call(self, provider: Provider, capability: Capability, operation: str,
                   fn: Callable[[], Awaitable[T]], *, usage: UsageOf, model: str | None = None,
                   estimate: Estimate | None = None, idempotency_key: str | None = None,
                   slot: ResultSlot | None = None, resend_unclear: bool = True) -> T:
        """Run one provider operation. `estimate` is what each attempt is expected to use, known before it is sent
        (e.g. the characters of a speech request, an LLM request's token bound): it is reserved against the budgets
        of the work's account before the attempt is sent, and replaced by what the provider reports afterwards.
        `idempotency_key` identifies a paid result (e.g. a video generation key): once an attempt for it was accepted,
        or may have been, no other is sent (SpendInFlight). `slot` stores the answer as soon as it arrives, before
        anything else can fail. `resend_unclear=False`: an attempt that may have been accepted is not retried."""
        self.check_offline(provider)
        policy = self.policy(capability)
        limiter = self.limiter(capability, provider.name)
        base = {"provider": provider.name, "capability": capability.value, "operation": operation, "model": model}
        scope = current_scope()
        ledger = scope.usage if scope is not None else None
        operation_id = new_id("pop")

        if self.required_scope is not None and operation in BILLABLE.get(capability, ()):
            self._require_scope(scope, ledger, base)

        attempt = 0
        while True:
            attempt += 1
            request_id = new_request_id()

            def on_wait(reason: str, seconds: float | None) -> None:
                self.emit(EventType.PROVIDER_RATE_LIMITED, **base, request_id=request_id, source="local",
                          reason=reason, wait_seconds=seconds)

            # Admission first (issue #66 D3): an attempt the rate limiter cannot admit reserves nothing and sends
            # nothing. The slot is held until the attempt's outcome is known, and given back before any retry wait.
            permit = AsyncExitStack()
            try:
                await permit.enter_async_context(limiter.slot(on_wait))
            except RateLimiterUnavailable as exc:
                exc.request_id = request_id
                retry = attempt < policy.max_attempts
                self.emit(EventType.PROVIDER_REQUEST_FAILED, **base, request_id=request_id, attempt=attempt,
                          error_type=type(exc).__name__, error=str(exc), status=None, will_retry=retry,
                          latency_ms=0.0, reason="rate_limiter_unavailable")
                if not retry:
                    raise
                await self._sleep(policy.delay_before(attempt + 1, None))
                continue
            try:
                return await self._attempt(provider, capability, operation, fn, usage=usage, model=model,
                                           estimate=estimate, idempotency_key=idempotency_key, slot=slot,
                                           resend_unclear=resend_unclear, policy=policy,
                                           base=base, scope=scope, ledger=ledger, operation_id=operation_id,
                                           attempt=attempt, request_id=request_id)
            except _Retry as again:
                await permit.aclose()
                await self._sleep(again.delay)
                continue
            finally:
                await permit.aclose()

    async def _attempt(self, provider: Provider, capability: Capability, operation: str,
                       fn: Callable[[], Awaitable[T]], *, usage: UsageOf, model: str | None,
                       estimate: Estimate | None, idempotency_key: str | None, slot: ResultSlot | None,
                       resend_unclear: bool, policy: ProviderPolicy, base: dict, scope, ledger: UsageLedger | None,
                       operation_id: str, attempt: int, request_id: str) -> T:
        """One admitted attempt: reserve, send, settle. Raises `_Retry` when the attempt failed and may be retried."""
        reservation = None
        if ledger is not None:
            try:  # BudgetExceededError, LeaseLost, SpendInFlight: nothing is sent
                reservation = ledger.reserve(
                    entry_id=request_id, operation_id=operation_id, attempt=attempt, capability=capability,
                    operation=operation, provider=provider.name, model=model, estimate=estimate or Estimate(),
                    timeout_seconds=policy.timeout_seconds, node_id=scope.node_id, agent_id=scope.agent_id,
                    idempotency_key=idempotency_key)
            except BudgetExceededError as exc:
                self._spend_event(scope, EventType.BUDGET_EXHAUSTED, budget=exc.scope, limit=exc.limit,
                                  used=exc.used, maximum=exc.maximum, **base)
                raise
            for entry_id in ledger.account.swept:
                self._spend_event(scope, EventType.SPEND_ABANDONED, entry_id=entry_id)

        self.emit(EventType.PROVIDER_REQUEST_STARTED, **base, request_id=request_id, attempt=attempt)
        token = bind_request_id(request_id)
        started = self._clock()
        sent = False
        try:
            started = self._clock()
            sent = True
            result = await asyncio.wait_for(fn(), policy.timeout_seconds)
        except asyncio.CancelledError:
            # Cancelled from outside (an agent, router or node timeout; a caller that went away). Once the request
            # was sent the provider may bill it: recorded as unknown, its estimate charged. Never swallowed.
            if ledger is not None:
                record = None
                if sent:
                    record = ProviderRequestRecord(
                        request_id=request_id, provider=provider.name, capability=capability.value,
                        operation=operation, model=model, attempt=attempt, status="failed",
                        error_type="CancelledError", latency_ms=round((self._clock() - started) * 1000, 3),
                        node_id=scope.node_id, agent_id=scope.agent_id)
                self._settle(ledger, scope, reservation, record,
                             SpendState.UNKNOWN if sent else SpendState.RELEASED, "cancelled", base)
            raise
        except Exception as raw:  # noqa: BLE001 - every failure is recorded, then re-raised typed
            exc = self._typed(raw, provider.name, policy)
            exc_request_id = getattr(exc, "request_id", None) or request_id
            if isinstance(exc, ProviderError):
                exc.request_id = exc_request_id
                exc.provider = exc.provider or provider.name
            retry = (is_retryable(exc) and attempt < policy.max_attempts
                     and (resend_unclear or not is_unclear(exc)))
            latency = round((self._clock() - started) * 1000, 3)
            if ledger is not None:
                state = failure_state(exc) if sent else SpendState.RELEASED
                self._settle(ledger, scope, reservation, ProviderRequestRecord(
                    request_id=request_id, provider=provider.name, capability=capability.value,
                    operation=operation, model=model, attempt=attempt, status="failed",
                    error_type=type(exc).__name__, latency_ms=latency, node_id=scope.node_id,
                    agent_id=scope.agent_id), state, _unknown_reason(exc), base)
            self.emit(EventType.PROVIDER_REQUEST_FAILED, **base, request_id=request_id, attempt=attempt,
                      error_type=type(exc).__name__, error=redact_text(str(exc))[:500],
                      status=getattr(exc, "status", None), will_retry=retry, latency_ms=latency)
            if isinstance(exc, ProviderRateLimit):
                self.emit(EventType.PROVIDER_RATE_LIMITED, **base, request_id=request_id, source="provider",
                          reason="http_429", wait_seconds=exc.retry_after)
            if not retry:
                if exc is raw:
                    raise
                raise exc from raw
            raise _Retry(policy.delay_before(attempt + 1, getattr(exc, "retry_after", None))) from None
        finally:
            release_request_id(token)
        latency = round((self._clock() - started) * 1000, 3)
        try:
            try:
                record = usage(result, request_id).model_copy(update={"attempt": attempt, "latency_ms": latency})
            except Exception:
                if slot is not None:
                    slot.store(result, provider, request_id, None)
                raise
            request = ProviderRequestRecord(
                request_id=request_id, provider=record.provider, capability=capability.value,
                operation=operation, model=record.model or model, attempt=attempt,
                vendor_request_id=record.vendor_request_id, latency_ms=latency, input_tokens=record.input_tokens,
                output_tokens=record.output_tokens, characters=record.characters,
                audio_seconds=record.audio_seconds, image_count=record.image_count,
                result_count=record.result_count, search_credits=record.search_credits, video_seconds=record.video_seconds,
                estimated_cost_usd=record.estimated_cost, actual_cost_usd=record.actual_cost,
                node_id=scope.node_id if scope is not None else None,
                agent_id=scope.agent_id if scope is not None else None)
            if slot is not None:  # before anything else can fail
                slot.store(result, provider, request_id, request)
        except Exception as exc:  # noqa: BLE001 - e.g. a vendor changed its usage payload
            # The provider did (and billed) the work, but what it used cannot be read. The attempt is settled at
            # once as unknown with its estimate charged, instead of staying reserved until the sweep, and is
            # not retried (a retry would pay again). The original error is re-raised.
            if ledger is not None:
                self._settle(ledger, scope, reservation, ProviderRequestRecord(
                    request_id=request_id, provider=provider.name, capability=capability.value,
                    operation=operation, model=model, attempt=attempt, status="failed",
                    error_type=type(exc).__name__, latency_ms=latency, node_id=scope.node_id,
                    agent_id=scope.agent_id), SpendState.UNKNOWN, "usage_unreadable", base)
            self.emit(EventType.PROVIDER_REQUEST_FAILED, **base, request_id=request_id, attempt=attempt,
                      error_type=type(exc).__name__, error=redact_text(str(exc))[:500], status=None,
                      will_retry=False, latency_ms=latency, reason="usage_unreadable")
            raise
        self.usage_log.append(record)
        self.emit(EventType.PROVIDER_REQUEST_COMPLETED, **base, request_id=request_id, attempt=attempt,
                  latency_ms=latency, usage=record.model_dump(mode="json", exclude_none=True))
        if ledger is not None:  # BudgetExceededError when the reported usage is over a limit (still recorded)
            self._settle(ledger, scope, reservation, request, SpendState.SETTLED, None, base)
        return result

    def _settle(self, ledger: UsageLedger, scope, reservation: Reservation | None,
                record: ProviderRequestRecord | None, state: SpendState, reason: str | None, base: dict) -> None:
        try:
            result = ledger.settle(reservation, record, state)
        except BudgetExceededError:
            # Recorded, and the reported usage took the work over a limit: nothing more is sent.
            if reservation is not None and record is not None:
                self._settled_events(scope, reservation, record, base)
            raise
        if reservation is None:
            return
        entry_id = reservation.entry_id
        if result is None:
            self._spend_event(scope, EventType.SPEND_SETTLE_FAILED, entry_id=entry_id, state=state.value, **base)
            return
        if state == SpendState.UNKNOWN and result.outcome == "applied":
            self._spend_event(scope, EventType.SPEND_UNKNOWN, entry_id=entry_id, reason=reason,
                              estimate=reservation.amounts, **base)
        if state == SpendState.SETTLED and record is not None and result.outcome == "applied":
            self._settled_events(scope, reservation, record, base)
        if result.outcome == "conflict":
            self._spend_event(scope, EventType.SPEND_SETTLE_CONFLICT, entry_id=entry_id, state=state.value, **base)
        if result.stale_lease:
            self._spend_event(scope, EventType.SPEND_AFTER_LEASE_LOSS, entry_id=entry_id, state=state.value,
                              stale_fence=scope.fence.fence if scope.fence else None, **base)

    def _settled_events(self, scope, reservation: Reservation, record: ProviderRequestRecord, base: dict) -> None:
        """A settled attempt charged more than it reserved (`spend.overrun`), or charged its reservation because the
        provider's usage could not be priced (`spend.usage_missing`). Both are recorded in the ledger as well: the
        entry's final cost above its estimated cost, or its cost source `estimate`."""
        reserved = reservation.amounts.get("cost_microusd")
        if reserved is None:
            return
        cost = record.actual_cost_usd if record.actual_cost_usd is not None else record.estimated_cost_usd
        if cost is None:
            if reserved > 0:
                self._spend_event(scope, EventType.SPEND_USAGE_MISSING, entry_id=reservation.entry_id,
                                  reserved_usd=reserved / 1_000_000, **base)
            return
        charged = int(round(cost * 1_000_000))
        if charged > reserved:
            self._spend_event(scope, EventType.SPEND_OVERRUN, entry_id=reservation.entry_id,
                              reserved_usd=reserved / 1_000_000, charged_usd=charged / 1_000_000, **base)

    def _spend_event(self, scope, type: str, **data: object) -> None:
        """Spend events are facts about money, stored even when the emitting worker has lost its lease (unfenced,
        like task.lease_lost). Ids and numbers only."""
        data = redact(data)
        bus = scope.events if scope is not None else self._events
        if bus is not None:
            bus.emit(type, task_id=scope.task_id if scope else None, node_id=scope.node_id if scope else None,
                     agent_id=scope.agent_id if scope else None, fence=None, **data)

    @staticmethod
    def _typed(exc: Exception, provider: str, policy: ProviderPolicy) -> Exception:
        """Map what is not yet a ProviderError onto the typed errors. Anything else (a programming error) is kept."""
        if isinstance(exc, ProviderError):
            return exc
        if isinstance(exc, TimeoutError):
            return ProviderTimeout(f"no answer from '{provider}' within {policy.timeout_seconds}s", provider=provider)
        if isinstance(exc, (ConnectionError, OSError)):
            return ProviderUnavailable(f"'{provider}' unreachable: {exc}", provider=provider)
        return exc

    def fallback(self, capability: Capability, operation: str, *, from_provider: str, to_provider: str,
                 error: BaseException) -> None:
        self.emit(EventType.PROVIDER_FALLBACK, capability=capability.value, operation=operation,
                  from_provider=from_provider, to_provider=to_provider, error_type=type(error).__name__,
                  error=redact_text(str(error))[:500], request_id=getattr(error, "request_id", None))


class _Retry(Exception):
    """Internal: the attempt failed and is retried after `delay` seconds (its rate-limit slot given back first)."""

    def __init__(self, delay: float) -> None:
        super().__init__(delay)
        self.delay = delay


def failure_state(exc: BaseException) -> SpendState:
    """The ledger state of a sent attempt that failed: `failed` when the provider refused or never processed it
    (only request counts are charged), `unknown` when it may have been billed (its estimate is charged)."""
    billed = getattr(exc, "possibly_billed", None)  # what the transport knows about the vendor's side, if anything
    if billed is not None:
        return SpendState.UNKNOWN if billed else SpendState.FAILED
    if isinstance(exc, (ProviderTimeout, TimeoutError, ProviderResponseError)):
        return SpendState.UNKNOWN
    if isinstance(exc, ProviderError):
        return SpendState.FAILED
    return SpendState.UNKNOWN  # an unexpected error after the request left: assume it was billed


def is_unclear(exc: BaseException) -> bool:
    """Whether the provider may have accepted (and billed) the attempt that failed this way."""
    return failure_state(exc) == SpendState.UNKNOWN


def _unknown_reason(exc: BaseException) -> str:
    if isinstance(exc, (ProviderTimeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, ProviderResponseError):
        return "response_error"
    if getattr(exc, "possibly_billed", None):
        return "server_error" if getattr(exc, "status", None) else "connection_lost"
    return "unexpected_error"
