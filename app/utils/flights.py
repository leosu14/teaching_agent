"""One request at a time for identical requests made at the same time: the others wait and share its answer."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypeVar

from pydantic import BaseModel

R = TypeVar("R", bound=BaseModel)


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
