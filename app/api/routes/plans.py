"""Plans and monthly allowances (app/services/plans.py): what each plan includes, and the signed-in person's own plan
and usage. Read-only: no route changes a plan, and none takes one from the client. 404 while TA_PLANS_ENABLED is off."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.api.auth import Principal
from app.api.authorization import ResourceNotFound, principal
from app.api.deps import container
from app.schemas.plans import MyPlan, PlanView, UsageMonth
from app.services.container import Container
from app.services.plans import PlanService

router = APIRouter(tags=["plans"])


def service(c: Container = Depends(container)) -> PlanService:
    if c.plans is None:
        raise ResourceNotFound()
    return c.plans


@router.get("/plans", response_model=list[PlanView])
def plans(s: PlanService = Depends(service)) -> list[PlanView]:
    return s.plans()


@router.get("/me/plan", response_model=MyPlan)
def my_plan(p: Principal = Depends(principal), s: PlanService = Depends(service)) -> MyPlan:
    return s.my_plan(p.user_id)


@router.get("/me/usage/history", response_model=list[UsageMonth])
def my_usage(months: int = Query(default=6, ge=1, le=24), p: Principal = Depends(principal),
             s: PlanService = Depends(service)) -> list[UsageMonth]:
    return s.history(p.user_id, months)
