"""Paid provider results, kept until the checkpoint of the workflow step that paid for them commits (issue #96).

A provider's answer otherwise exists only in memory until the step's checkpoint. When that write failed, or the worker
died before it, the step ran again and paid for the same text, image or speech again. So each answer to a task worker
is stored here first, before it is settled, parsed or validated, and a repeated identical request of the same step
gets the stored answer: nothing is sent, reserved or charged.

- **Where.** The object store, not the database: the fault that loses a checkpoint is usually the database's. The key
  is derived from the task, the step (node), the operation, the provider chain with its configuration, and the whole
  request, so a changed prompt, model or provider is a new request.
- **Holds.** The task's hold on the object (`object_holds`) is recorded before the request is sent. So a learner's data
  deletion finds every stored answer, and nothing between the answer and its storing needs the database. A worker whose
  hold was removed meanwhile (it lost its lease) deletes what it stored, and tries again later when it could not.
- **How long.** Until the step's checkpoint commits (`forget`). A step whose output was rejected forgets its answers
  too, so running it again asks for new ones. The sweeper removes what is left (`sweep`): of finished tasks, and
  anything older than `RESULT_TTL`.
- **One at a time.** Identical requests a step makes at the same time wait for the first one's answer (`once`). Two
  workers never run one step at the same time: the task's lease decides.
- **Private.** An answer can hold answer keys and learner text. It is never an artifact and no API reads it.

Storing is best effort: when it fails the run goes on with the answer it has, unprotected. Between the provider
accepting a request and the answer being stored, a crash still loses the answer: exactly-once is not possible there,
because no provider used here offers idempotent requests.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Generic, Protocol, TypeVar

from pydantic import BaseModel

from app.observability.scope import ExecutionScope
from app.providers.core.base import Provider
from app.schemas.common import ProviderRequestRecord
from app.schemas.events import EventType
from app.schemas.lease import LearnerDataGone, LeaseLost
from app.schemas.providers import Capability
from app.utils.object_uri import SCHEME, object_uri

logger = logging.getLogger(__name__)

R = TypeVar("R", bound=BaseModel)
PREFIX = "provider-results"
FORMAT = 1  # part of every key: raise it when the stored form or the key's inputs change
HOLD_TRIES = 3  # as for settling a spend entry: a transient database error must not cost the protection
RESULT_TTL = timedelta(days=7)  # how long a failed task's answers wait for it to be resumed


class ResultHolds(Protocol):
    def hold(self, uri: str, owner_id: str) -> bool: ...

    def held(self, uri: str, owner_id: str) -> bool: ...

    def drop_unheld(self, uri: str, owner_id: str, delete_object: Callable[[str], None]) -> None: ...

    def drop_held(self, owner_id: str, uri_prefix: str, delete_object: Callable[[str], None]) -> int: ...

    def leftover_holds(self, uri_prefix: str, *, older_than: timedelta, limit: int) -> list[str]: ...


class ResultObjects(Protocol):
    def put(self, key: str, data: bytes) -> str: ...

    def get_key(self, key: str) -> bytes | None: ...

    def delete(self, uri: str) -> None: ...


@dataclass
class _Flight:
    """A request being answered, and how many callers are at it. `answer` serves the ones that waited even when it
    could not be stored."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    callers: int = 0
    answer: BaseModel | None = None


class Flights:
    """Lets one caller at a time make a request, in this process."""

    def __init__(self) -> None:
        self._flights: dict[tuple[asyncio.AbstractEventLoop, str], _Flight] = {}

    def __len__(self) -> int:
        return len(self._flights)

    async def once(self, key: str, send: Callable[[], Awaitable[R]]) -> tuple[R, bool]:
        """The answer `send` gets, and whether another caller got it: while one is sending, the others with the same
        key wait for its answer; if it fails, the next of them sends."""
        entry = (asyncio.get_running_loop(), key)
        flight = self._flights.setdefault(entry, _Flight())
        flight.callers += 1
        try:
            async with flight.lock:
                if flight.answer is not None:
                    return flight.answer, True
                flight.answer = answer = await send()
                return answer, False
        finally:
            flight.callers -= 1
            if not flight.callers:
                self._flights.pop(entry, None)


class ProviderResults:
    def __init__(self, holds: ResultHolds, objects: ResultObjects) -> None:
        self._holds = holds
        self._objects = objects
        self._flights = Flights()
        self._unchecked: set[tuple[str, str]] = set()  # stored, but whether they are still held is not known

    def slot(self, scope: ExecutionScope | None, *, capability: Capability, operation: str,
             providers: Sequence[Provider], request: BaseModel, result_type: type[R]) -> ResultSlot[R] | None:
        """Where this request's answer is kept; None for a call that is not a task worker's."""
        if scope is None or scope.fence is None or scope.task_id is None or scope.node_id is None:
            return None
        identity = {"format": FORMAT, "capability": capability.value, "operation": operation,
                    "providers": [[p.name, p.configuration()] for p in providers],
                    "request": request.model_dump(mode="json")}
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        return ResultSlot(self._holds, self._objects, self._flights, scope,
                          f"{_prefix(scope.task_id, scope.node_id)}{digest}.json", capability, operation, result_type,
                          self._drop_unheld)

    def _drop_unheld(self, uri: str, task_id: str) -> None:
        """Delete an answer just stored if its hold is gone. When that cannot be done now it is tried again with the
        next cleanup: usually the hold is there and the answer is needed."""
        try:
            self._holds.drop_unheld(uri, task_id, self._objects.delete)
            self._unchecked.discard((uri, task_id))
        except Exception:  # noqa: BLE001 - the database or the store is down
            self._unchecked.add((uri, task_id))
            logger.warning("provider result: checking the hold of a stored answer failed; checked again later",
                           exc_info=True)

    def forget(self, task_id: str, node_id: str) -> None:
        """Delete the answers of one step. Best effort: the sweeper deletes what this could not."""
        self._check_again()
        try:
            self._holds.drop_held(task_id, SCHEME + _prefix(task_id, node_id), self._objects.delete)
        except LeaseLost:  # the worker that took over uses them now
            return
        except Exception:  # noqa: BLE001 - e.g. the database or the store is down
            logger.warning("task %s: deleting the stored provider results of %s failed; the sweeper deletes them",
                           task_id, node_id, exc_info=True)

    def sweep(self, *, limit: int = 100) -> int:
        """Delete the answers of tasks that completed or were cancelled, and those older than RESULT_TTL of tasks
        nobody is executing. Returns how many were deleted."""
        self._check_again()
        deleted = 0
        prefix = f"{SCHEME}{PREFIX}/"
        for task_id in self._holds.leftover_holds(prefix, older_than=RESULT_TTL, limit=limit):
            try:
                deleted += self._holds.drop_held(task_id, prefix, self._objects.delete)
            except Exception as exc:  # noqa: BLE001 - the next pass tries again
                logger.warning("task %s: deleting its leftover provider results failed: %s", task_id,
                               type(exc).__name__)
        return deleted

    def _check_again(self) -> None:
        for uri, task_id in list(self._unchecked):
            self._drop_unheld(uri, task_id)


class ResultSlot(Generic[R]):
    """One request's stored answer."""

    def __init__(self, holds: ResultHolds, objects: ResultObjects,
                 flights: Flights, scope: ExecutionScope, key: str, capability: Capability, operation: str,
                 result_type: type[R], drop_unheld: Callable[[str, str], None]) -> None:
        self._holds = holds
        self._objects = objects
        self._scope = scope
        self._key = key
        self._capability = capability
        self._operation = operation
        self._type = result_type
        self._held = False
        self._flights = flights
        self._drop_unheld = drop_unheld

    async def once(self, send: Callable[[], Awaitable[R]]) -> R:
        """The stored answer, or the one `send` gets from the provider. While one caller is sending, others with the
        same request wait for its answer; if it fails, the next of them sends."""
        async def answer() -> R:
            kept = self.claim()
            return kept if kept is not None else await send()

        result, waited = await self._flights.once(self._key, answer)
        if waited:
            self._reused(result.provider, None)
            return result.model_copy(update={"reused": True})  # the first caller counts it
        return result

    def _reused(self, provider: str | None, request_id: str | None) -> None:
        self._scope.emit(EventType.PROVIDER_RESULT_REUSED, capability=self._capability.value,
                         operation=self._operation, provider=provider, request_id=request_id)

    def claim(self) -> R | None:
        """Before the request is sent: record the task's hold, and return the answer when it is already stored."""
        assert self._scope.task_id is not None
        new = False
        for attempt in range(1, HOLD_TRIES + 1):
            try:
                new = self._holds.hold(object_uri(self._key), self._scope.task_id)
                self._held = True
                break
            except (LeaseLost, LearnerDataGone):
                raise
            except Exception:  # noqa: BLE001 - without a hold the answer could not be found again to delete
                if attempt == HOLD_TRIES:
                    logger.warning("provider result: recording the hold failed; this answer will not be stored",
                                   exc_info=True)
        return None if new else self.stored()

    def stored_before(self) -> R | None:
        """The stored answer, looked for in the store only when the task holds one: for a request that is not about
        to be sent."""
        assert self._scope.task_id is not None
        try:
            if not self._holds.held(object_uri(self._key), self._scope.task_id):
                return None
        except Exception:  # noqa: BLE001 - the database is down: the store may still have it
            logger.warning("provider result: looking up a hold failed", exc_info=True)
        return self.stored()

    def stored(self) -> R | None:
        """The stored answer, or None (not stored, unreadable or corrupt: the request is then sent)."""
        try:
            data = self._objects.get_key(self._key)
            if data is None:
                return None
            record = json.loads(data)
            body = dict(record["result"])
            if "content" in record:
                body["content"] = base64.b64decode(record["content"], validate=True)
            result = self._type.model_validate(body)
            request_id = str(record["request_id"])
            made = (ProviderRequestRecord.model_validate(record["request"]) if record.get("request") else
                    ProviderRequestRecord(request_id=request_id, provider=record["provider"],
                                          capability=self._capability.value, operation=self._operation,
                                          node_id=self._scope.node_id, agent_id=self._scope.agent_id))
        except Exception:  # noqa: BLE001 - a store failure or a damaged record: ask the provider
            logger.warning("provider result: a stored answer could not be read; asking the provider again",
                           exc_info=True)
            return None
        self._reused(record.get("provider"), request_id)
        # The task's usage summary already counts it, unless the summary was lost with the checkpoint.
        requests = self._scope.usage.summary.provider_requests
        counted = any(r.request_id == request_id for r in requests)
        if not counted:
            requests.append(made)  # what it cost is in the spend ledger already
        return result.model_copy(update={"reused": counted})

    def store(self, result: R, provider: Provider, request_id: str, request: ProviderRequestRecord | None) -> None:
        """Keep an answer the provider just gave, with the record of the request (None: its usage could not be read).
        Never raises: the run has the answer whatever happens here."""
        if not self._held:
            return
        assert self._scope.task_id is not None
        content = getattr(result, "content", None)
        binary = isinstance(content, bytes)
        try:
            record = {"provider": provider.name, "request_id": request_id,
                      "request": request.model_dump(mode="json") if request is not None else None,
                      "result": result.model_dump(mode="json", exclude={"content"} if binary else None)}
            if "provider" in type(result).model_fields:
                record["result"]["provider"] = provider.name
            if binary:
                record["content"] = base64.b64encode(content).decode("ascii")
            uri = self._objects.put(self._key, json.dumps(record).encode("utf-8"))
        except Exception:  # noqa: BLE001
            logger.warning("provider result: storing an answer failed; if this step's checkpoint is lost too, it "
                           "is paid for again", exc_info=True)
            return
        self._drop_unheld(uri, self._scope.task_id)


def _prefix(task_id: str, node_id: str) -> str:
    return f"{PREFIX}/{task_id}/{hashlib.sha256(node_id.encode('utf-8')).hexdigest()[:16]}/"
