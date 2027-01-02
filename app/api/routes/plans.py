"""Plans and monthly allowances (app/services/plans.py): what each plan includes, and the signed-in person's own plan
and usage. Read-only: no route changes a plan, and none takes one from the client. 404 while TA_PLANS_ENABLED is off."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.api.auth import TEACHER, Principal
from app.api.authorization import ResourceNotFound, principal
from app.api.deps import container
from app.learner.memory import UnknownLearner
from app.schemas.plans import MyPlan, PlanView, UsageMonth, WorkspaceUsage
from app.services.container import Container
from app.services.plans import PlanService

router = APIRouter(tags=["plans"])


def service(c: Container = Depends(container)) -> PlanService:
    if c.plans is None:
        raise ResourceNotFound()
    return c.plans


@router.get("/plans", response_model=list[PlanView])
def plans(p: Principal = Depends(principal), s: PlanService = Depends(service)) -> list[PlanView]:
    return s.plans(teacher=p.has_role(TEACHER))


@router.get("/me/plan", response_model=MyPlan)
def my_plan(p: Principal = Depends(principal), s: PlanService = Depends(service),
            c: Container = Depends(container)) -> MyPlan:
    """The caller's own plan and usage; for a student also their share in each class they are in, without anything of
    the teacher's plan."""
    found = s.my_plan(p.user_id, teacher=p.has_role(TEACHER))
    for learner_id in sorted(p.learner_ids):
        classes = [k for k, _ in c.classes.repository.enrollments(learner_id) if k.tenant_id == p.tenant_id]
        found.classes.extend(s.class_allowances(learner_id, classes))
    return found


@router.get("/me/workspace/usage", response_model=WorkspaceUsage)
def workspace_usage(p: Principal = Depends(principal), s: PlanService = Depends(service),
                    c: Container = Depends(container)) -> WorkspaceUsage:
    """Who used the teacher's allowance this month: the learners of their classes, and no one else's."""
    if not p.has_role(TEACHER):
        raise ResourceNotFound()
    learners = {}
    for room in c.classes.for_teacher(teacher_id=p.user_id, tenant_id=p.tenant_id):
        for m in room.learners:
            if m.learner_id not in learners:
                learners[m.learner_id] = _name(c, m.learner_id)
    return s.workspace_usage(p.user_id, learners)


def _name(c: Container, learner_id: str) -> str:
    try:
        return c.memory.get(learner_id).display_name or learner_id
    except UnknownLearner:
        return learner_id


@router.get("/me/usage/history", response_model=list[UsageMonth])
def my_usage(months: int = Query(default=6, ge=1, le=24), p: Principal = Depends(principal),
             s: PlanService = Depends(service)) -> list[UsageMonth]:
    return s.history(p.user_id, months)
