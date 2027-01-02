"""Plans (Free, Pro, School), subscriptions and monthly usage.

A plan says which features an account has and how much it may use in a calendar month (UTC). Definitions come from
config/plans.toml and nowhere else; an account's plan is read from `subscriptions`, never from a request. A
subscription records a plan and who set it. It holds no price, invoice or payment state: a payment provider would later
only call the same `PlanService.set_plan`."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import Field, model_validator

from app.schemas.common import Schema
from app.schemas.learner import stable_id


class PlanId(str, Enum):
    FREE = "free"
    PRO = "pro"
    SCHOOL = "school"


class Allowance(str, Enum):
    """What a plan limits per month, as clients see it."""

    LESSONS = "lessons"
    TUTORING = "tutoring_actions"  # one shared allowance for tutoring and evaluation
    SPEECH = "speech_characters"
    SEARCHES = "searches"


class UsageKind(str, Enum):
    """What one usage event counts."""

    LESSON = "lesson"  # one generated lesson; for assigned work it takes no place itself, its CLASS_LESSON does
    CLASS_LESSON = "class_lesson"  # one assigned lesson: one place, however many students' lessons join it
    TUTORING = "tutoring"
    EVALUATION = "evaluation"


ALLOWANCE_OF = {UsageKind.LESSON: Allowance.LESSONS, UsageKind.CLASS_LESSON: Allowance.LESSONS,
                UsageKind.TUTORING: Allowance.TUTORING, UsageKind.EVALUATION: Allowance.TUTORING}
# The counter (spend_counters.metric) behind each allowance, in the account's monthly scope. The last two are counted
# by the spend ledger itself, one provider attempt at a time.
COUNTER_OF = {Allowance.LESSONS: "lessons", Allowance.TUTORING: "tutoring_actions",
              Allowance.SPEECH: "tts_characters", Allowance.SEARCHES: "search_requests"}


REPEATS = "repeat_lessons"  # the counter, in a student's monthly scope, of assigned lessons made for them again


class UsageState(str, Enum):
    HELD = "held"  # in progress: it takes a place in the allowance
    USED = "used"
    RELEASED = "released"  # it failed or never started: it counts for nothing


Availability = Literal["available", "planned"]
# Whose allowance refused: the one of the person who asked, the teacher's workspace, or a student's fair use of it.
AllowanceSource = Literal["own", "workspace", "student_limit"]


class PlanLimits(Schema):
    """Per calendar month; None: not limited. The last three are never shown to users."""

    lessons: int | None = Field(default=None, ge=0)
    tutoring_actions: int | None = Field(default=None, ge=0)
    speech_characters: int | None = Field(default=None, ge=0)
    searches: int | None = Field(default=None, ge=0)
    max_llm_tokens: int | None = Field(default=None, ge=0)
    max_provider_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    # Everything the further students' own versions of assigned lessons may cost: they use none of the limits above.
    max_class_copies_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    def of(self, allowance: Allowance) -> int | None:
        return getattr(self, allowance.value)


class StudentLimits(Schema):
    """Fair use: what one student may use of a teacher's workspace allowance per calendar month; None: not limited.
    The last two are never shown to users."""

    tutoring_actions: int | None = Field(default=None, ge=0)
    repeat_lessons: int | None = Field(default=None, ge=0)  # an assigned lesson made for the same student again
    max_llm_tokens: int | None = Field(default=None, ge=0)
    max_provider_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class PlanDefinition(Schema):
    status: Availability
    limits: PlanLimits = Field(default_factory=PlanLimits)
    student_limits: StudentLimits = Field(default_factory=StudentLimits)
    features: list[str] = Field(default_factory=list)


class PlanCatalog(Schema):
    """config/plans.toml. `features` lists every feature and whether the application has it yet: a planned feature is
    never granted, whatever a plan includes."""

    default_plan: PlanId = PlanId.FREE
    features: dict[str, Availability]
    plans: dict[PlanId, PlanDefinition]

    @model_validator(mode="after")
    def _consistent(self) -> PlanCatalog:
        if missing := [p.value for p in PlanId if p not in self.plans]:
            raise ValueError(f"no definition for the plan(s) {missing}")
        for plan, d in self.plans.items():
            if unknown := sorted(set(d.features) - set(self.features)):
                raise ValueError(f"plan {plan.value} names unknown features {unknown}")
        if self.plans[PlanId.SCHOOL].status != "planned":
            raise ValueError("the school plan cannot be made available: it needs school-level data isolation first")
        if self.plans[self.default_plan].status != "available":
            raise ValueError("the default plan must be available")
        return self

    def available(self) -> list[PlanId]:
        return [p for p in PlanId if self.plans[p].status == "available"]

    def grants(self, plan: PlanId, feature: str) -> bool:
        return self.features.get(feature) == "available" and feature in self.plans[plan].features


class Subscription(Schema):
    user_id: str
    plan: PlanId
    source: str  # who set it: "default", "admin", later a payment provider's name
    updated_at: datetime


class PlanChange(Schema):
    plan: PlanId
    previous: PlanId | None
    source: str
    at: datetime


class UsageEvent(Schema):
    """One counted lesson, tutoring action or evaluation. Ids and numbers only: no request or answer, and a student
    only as a one-way id within the workspace that pays (`student_ref`)."""

    event_id: str  # deterministic: the idempotency key
    user_id: str  # the account that pays
    kind: UsageKind
    plan: PlanId  # the plan it was counted under
    period: str  # YYYY-MM (UTC)
    state: UsageState
    task_id: str | None = None  # the lesson or evaluation task whose outcome settles it
    student_id: str | None = None  # assigned work, paid by the teacher's workspace: whose it was
    credit_id: str | None = None  # a lesson of assigned work: the CLASS_LESSON event whose place it shares
    round: int | None = None  # ... and the how-manieth lesson on this it is for the student
    joined: bool = False  # ... and whether that place was taken before, by another student's lesson
    created_at: datetime
    updated_at: datetime


# --- months ----------------------------------------------------------------------------------------------------------


def period_of(now: datetime) -> str:
    """The calendar month (UTC) an instant is counted in. A naive datetime is taken as UTC."""
    at = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    return f"{at.year:04d}-{at.month:02d}"


def period_start(period: str) -> datetime:
    if re.fullmatch(r"\d{4}-\d{2}", period) is None:
        raise ValueError(f"not a month (YYYY-MM): {period!r}")
    return datetime(int(period[:4]), int(period[5:7]), 1, tzinfo=timezone.utc)


def shift_period(period: str, months: int) -> str:
    n = int(period[:4]) * 12 + int(period[5:7]) - 1 + months
    return f"{n // 12:04d}-{n % 12 + 1:02d}"


def account_month_scope(user_id: str, period: str) -> str:
    """The spend ledger's scope of an account's month."""
    return f"account:{user_id}:{period}"


def copies_month_scope(user_id: str, period: str) -> str:
    """Where a workspace's further versions of assigned lessons are recorded, apart from its allowances."""
    return f"copies:{user_id}:{period}"


def student_ref(user_id: str, learner_id: str) -> str:
    """A student in the usage of the workspace `user_id`: found from the learner id, never the other way round."""
    return stable_id("stu", user_id, learner_id)


def student_month_scope(student_id: str, period: str) -> str:
    return f"student:{student_id}:{period}"


# --- what the API serves ---------------------------------------------------------------------------------------------


class Period(Schema):
    start: datetime
    end: datetime  # when the allowances reset

    @classmethod
    def of(cls, period: str) -> Period:
        return cls(start=period_start(period), end=period_start(shift_period(period, 1)))


class AllowanceView(Schema):
    key: Allowance
    used: int
    reserved: int  # in progress
    limit: int | None
    remaining: int | None


class StudentAllowanceView(Schema):
    """One student's use of a teacher's workspace, against their fair-use limit."""

    key: Literal["tutoring_actions", "repeat_lessons"]
    used: int
    reserved: int
    limit: int | None
    remaining: int | None


class ClassAllowance(Schema):
    """What a student may see of a class they are in: their own share, and whether the teacher's allowance has any
    tutoring left. Never the teacher's plan, limits or totals."""

    class_id: str
    name: str
    learner_id: str
    available: bool
    allowances: list[StudentAllowanceView]


class MyPlan(Schema):
    plan: PlanId
    scope: Literal["workspace", "own"]  # a teacher's allowances are shared by their classes
    period: Period
    allowances: list[AllowanceView]
    student_limits: dict[str, int | None] | None  # a teacher's: what one student may use of them
    features: dict[str, bool]
    classes: list[ClassAllowance] = Field(default_factory=list)


class StudentUsage(Schema):
    learner_id: str
    display_name: str
    allowances: list[StudentAllowanceView]


class WorkspaceUsage(Schema):
    """Who used the workspace's tutoring actions this month: the parts add up to used + reserved in `MyPlan`."""

    period: Period
    students: list[StudentUsage]  # on the teacher's rosters now
    teacher_tutoring_actions: int
    other_students_tutoring_actions: int  # students who left since


class PlanFeatureView(Schema):
    key: str
    included: bool
    status: Availability


class PlanView(Schema):
    plan: PlanId
    status: Availability
    limits: dict[Allowance, int | None]  # empty for a planned plan
    student_limits: dict[str, int | None]  # fair use of a teacher's allowances; empty likewise, and for non-teachers
    features: list[PlanFeatureView]


class MonthUsage(Schema):
    lessons: int = 0
    tutoring: int = 0
    evaluations: int = 0
    speech_characters: int = 0
    searches: int = 0


class UsageMonth(Schema):
    period: Period
    plan: PlanId
    usage: MonthUsage


# --- refusals --------------------------------------------------------------------------------------------------------


class AllowanceFull(Exception):
    """A counter has no room for one more (storage's answer; the service turns it into PlanAllowanceExhausted).
    `student`: it is the student's fair-use counter, not the account's."""

    def __init__(self, *, student: bool = False) -> None:
        super().__init__("no room")
        self.student = student


class PlanFeatureUnavailable(Exception):
    """403: the account's plan does not include the feature, or the application does not have it yet."""

    def __init__(self, feature: str, required_plan: PlanId | None) -> None:
        super().__init__(f"This needs the {required_plan.value.title()} plan." if required_plan is not None
                         else "This feature is not available yet.")
        self.feature = feature
        self.required_plan = required_plan


class PlanNotAssignable(Exception):
    """The plan is not available (School), or is not a plan."""


class AccountDisabled(Exception):
    """403: the account that would pay is disabled. `payer`: its signed-in person, who may not be the caller."""

    def __init__(self, *, payer: str) -> None:
        super().__init__("the account this work counts against is disabled")
        self.payer = payer
