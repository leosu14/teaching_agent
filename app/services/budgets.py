"""Budget exhaustion as callers see it.

A task that reaches a budget limit fails with the BudgetExceededError category and can be resumed once the limit is
raised (unchanged). Interactive requests (a teacher turn, the grading of an answer) cannot wait in a FAILED state, so
they answer `BudgetExhausted`: HTTP 429 with fixed text, telling the client to retry later, distinct from 503 (the
teacher or a provider is unavailable). Which limit was reached stays in the internal `budget.exhausted` event.
"""

from __future__ import annotations

from datetime import datetime

from app.observability.budget import BudgetExceededError
from app.schemas.plans import Allowance, AllowanceSource, PlanId


class BudgetExhausted(RuntimeError):
    MESSAGE = "The spending limit for this work has been reached. Try again later."

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)

    def __str__(self) -> str:
        return self.MESSAGE


def budget_cause(exc: BaseException | None) -> BudgetExceededError | None:
    """The BudgetExceededError in an exception's cause or context chain, if any."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, BudgetExceededError):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None


class PlanAllowanceExhausted(BudgetExhausted):
    """A monthly allowance of the account's plan is used up (429, with what a client needs to explain it). A kind of
    BudgetExhausted, so every caller that stops for a used-up budget stops for this one too."""

    NAMES = {Allowance.LESSONS: "lessons", Allowance.TUTORING: "tutoring actions",
             Allowance.SPEECH: "speech characters", Allowance.SEARCHES: "web searches"}

    def __init__(self, allowance: Allowance, plan: PlanId, limit: int, resets_at: datetime, *,
                 upgrade_available: bool, payer: str, source: AllowanceSource = "own") -> None:
        super().__init__()
        self.allowance = allowance
        self.plan = plan
        self.limit = limit
        self.resets_at = resets_at
        self.upgrade_available = upgrade_available
        self.payer = payer  # whose allowance it is: not always the caller's (a student on assigned work)
        self.source = source

    def __str__(self) -> str:
        if self.source == "student_limit":
            return (f"The fair-use limit of one student is reached for this month ({self.limit}). It resets on "
                    f"{self.resets_at:%Y-%m-%d} (UTC).")
        return (f"This month's {self.NAMES[self.allowance]} are used up ({self.limit} on the {self.plan.value.title()} "
                f"plan). They reset on {self.resets_at:%Y-%m-%d} (UTC).")
