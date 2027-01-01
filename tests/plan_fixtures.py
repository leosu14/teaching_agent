"""Plans for tests: a plans file with small limits, and the race both databases run."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config.plans import load_plans
from app.config.settings import Settings
from app.schemas.common import new_id
from app.schemas.identity import NewUser
from app.schemas.plans import AllowanceFull, PlanId, UsageKind, account_month_scope, period_of
from app.services.identity import IdentityService
from app.services.plans import PlanService
from app.storage.identity import SqlIdentityRepository
from app.storage.plans import SqlPlanRepository
from app.storage.repositories import SqlSpendRepository, SqlTaskJobRepository, SqlTaskRepository

ISSUER = "gateway"
FREE = {"lessons": 2, "tutoring_actions": 3, "speech_characters": 100000, "searches": 1000}
PRO = {"lessons": 10, "tutoring_actions": 30, "speech_characters": 200000, "searches": 2000}


class Clock:
    """A process clock the test moves (SQLite: it is the database's too)."""

    def __init__(self, at: datetime = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def forward(self, **kw) -> None:
        self.at += timedelta(**kw)


def plans_file(directory: Path, free: dict | None = None, pro: dict | None = None) -> Path:
    def limits(d: dict) -> str:
        return "\n".join(f"{k} = {v}" for k, v in d.items() if v is not None)

    path = directory / "plans.toml"
    path.write_text(f"""
[features]
lesson_history = "available"
ppt_layouts = "available"
ai_images = "planned"
[plans.free]
status = "available"
features = ["lesson_history"]
[plans.free.limits]
{limits({**FREE, **(free or {})})}
[plans.pro]
status = "available"
features = ["lesson_history", "ppt_layouts", "ai_images"]
[plans.pro.limits]
{limits({**PRO, **(pro or {})})}
[plans.school]
status = "planned"
""", encoding="utf-8")
    return path


def plan_settings(directory: Path, *, free: dict | None = None, pro: dict | None = None, **kw) -> Settings:
    return Settings(data_dir=directory / "data", log_json=False, plans_enabled=True,
                    plans_file=plans_file(directory, free, pro), **kw)


def plan_service(sessions, directory: Path, clock, **limits) -> PlanService:
    """The service alone, on any database."""
    return PlanService(SqlPlanRepository(sessions, clock), load_plans(plans_file(directory, **limits)),
                       IdentityService(SqlIdentityRepository(sessions), clock), issuer=ISSUER,
                       tasks=SqlTaskRepository(sessions, clock), jobs=SqlTaskJobRepository(sessions, clock),
                       spend=SqlSpendRepository(sessions, clock))


def race_for_places(sessions, clock, *, limit: int, workers: int = 8, each: int = 4) -> None:
    """Threads that all take places of one account at once, each event sent twice: exactly `limit` are given, each
    event counts once, and the counter equals the events."""
    user, _ = IdentityService(SqlIdentityRepository(sessions), clock).create_user(
        NewUser(issuer=ISSUER, subject=new_id("race")))
    repo = SqlPlanRepository(sessions, clock)
    results: list[tuple[str, str]] = []
    start = threading.Barrier(workers)

    def work(n: int) -> None:
        start.wait()
        for i in range(each):
            event = f"uevt_{user.user_id}_{n // 2}_{i}"  # two threads share each event
            try:
                taken = repo.hold(event_id=event, user_id=user.user_id, kind=UsageKind.LESSON, plan=PlanId.FREE,
                                  limit=limit, task_id=None)
                results.append((event, "taken" if taken else "repeat"))
            except AllowanceFull:
                results.append((event, "full"))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert len(results) == workers * each
    taken = [e for e, outcome in results if outcome == "taken"]
    assert len(taken) == len(set(taken)) == limit < workers * each / 2
    assert sorted(e.event_id for e in repo.events(user.user_id)) == sorted(taken)
    scope = account_month_scope(user.user_id, period_of(repo.now()))
    lessons = SqlSpendRepository(sessions, clock).totals([scope])[scope]["lessons"]
    assert (lessons.reserved, lessons.settled) == (limit, 0)
