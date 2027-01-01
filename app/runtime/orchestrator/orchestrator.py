"""Orchestrator: owns the task lifecycle (create, plan, execute, wait, pause, resume, cancel, recover).

It contains no educational logic: request interpretation is an agent, the workflow is a template,
and every step runs in the workflow engine.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Protocol

from app.agents.base import AgentContext
from app.agents.registry import AgentRegistry
from app.observability.events import EventBus
from app.observability.redaction import redact_text
from app.observability.scope import ExecutionScope, UsageLedger, task_usage
from app.observability.spend import AccountScope, SpendStore, task_account, task_scope, usage_counters
from app.providers.llm.router import ModelRouter
from app.runtime.failures import classify, keeps_results
from app.runtime.orchestrator.planner import WorkflowPlanner
from app.runtime.tasks.repository import TaskRepository
from app.runtime.tasks.state_machine import InvalidTransition, transition
from app.runtime.workflow.engine import EngineOutcome, WorkflowDefinition, WorkflowEngine
from app.runtime.workflow.nodes import CheckpointFailed, HumanApprovalNode, Node, ReviewNode, StateView
from app.schemas.common import new_id, utcnow
from app.schemas.events import EventType
from app.schemas.lease import LearnerDataGone, Lease, LeaseLost, WriteConflict, fenced_writes
from app.schemas.lesson import InterpretRequest, LessonRequest
from app.schemas.task import Task, TaskControl, TaskError, TaskPlan, TaskStatus
from app.schemas.usage import BudgetDefaults
from app.schemas.workflow import NodeState, NodeStatus, WorkflowState

NodeObserver = Callable[[Task, str], None]
logger = logging.getLogger(__name__)

# How long a worker's claim on a task lasts without renewal. A live worker renews it every third of this (heartbeat),
# so it only runs out when the worker died or hung; then another request may claim the task and resume it.
TASK_LEASE = timedelta(minutes=5)

# The waits before a task write that failed is made again. Short: they block this process's event loop, and a store that
# stays down longer stops the run, which then continues from its last checkpoint.
SAVE_RETRY_SECONDS = (0.1, 0.4, 1.0)
# Refused writes: made again they would be refused again.
REFUSED = (LeaseLost, WriteConflict, LearnerDataGone, ValueError)

RESUMABLE = frozenset({TaskStatus.CREATED, TaskStatus.PLANNING, TaskStatus.PAUSED, TaskStatus.RUNNING,
                       TaskStatus.REVIEWING, TaskStatus.FAILED})
# States a run ends in.
STOPPED = frozenset({TaskStatus.WAITING, TaskStatus.PAUSED, TaskStatus.FAILED, TaskStatus.COMPLETED,
                     TaskStatus.CANCELLED})

# Task.metadata key: the last resume made on behalf of a caller that may repeat it (a RESUME job), `{"id", "ended"}`.
# Stored in the same fenced writes as what it describes: `ended` False with the resumed task, True with the state its
# run ended in. So a repeated call can tell a run that ended from one that was interrupted (issue #96), which the
# task's status alone cannot: a task that has just failed or paused looks like one still to be resumed.
RESUME_RUN_KEY = "resume_run"


def _resume_run_ended(task: Task, run_id: str) -> bool:
    run = task.metadata.get(RESUME_RUN_KEY)
    # A task cancelled between two attempts was not ended by a run, and has nothing left to continue either.
    return run is not None and run["id"] == run_id and (run["ended"] or task.status == TaskStatus.CANCELLED)


# What the caller of a run asks before anything of it executes and at every step boundary: whether the task must stop
# (task id -> bool). None (the default): only the task's own pause and cancel requests stop it.
_stop_check: ContextVar[Callable[[str], bool] | None] = ContextVar("stop_check", default=None)


@contextmanager
def stopped_when(check: Callable[[str], bool]) -> Iterator[None]:
    """Cancel a task run inside the block once `check` says so. It is asked under the task's lease, after a resume has
    cleared the earlier pause and cancel requests, and before anything of the task executes; then like a cancel
    request, at every step boundary. So the stop does not depend on anyone's request having been stored."""
    token = _stop_check.set(check)
    try:
        yield
    finally:
        _stop_check.reset(token)


def _must_stop(task_id: str) -> bool:
    check = _stop_check.get()
    return check is not None and check(task_id)


class StoredResults(Protocol):
    """The paid provider answers kept until their step's checkpoint commits (app/providers/core/results.py)."""

    def forget(self, task_id: str, node_id: str) -> None: ...


class InvalidInput(ValueError):
    pass


class TaskBusy(InvalidTransition):
    """Another worker holds the task's live lease: this request executes nothing. Fixed text."""

    def __init__(self, task_id: str) -> None:
        super().__init__(f"task {task_id} is being executed by another request: read it again later")
        self.task_id = task_id


class Orchestrator:
    def __init__(
        self,
        *,
        tasks: TaskRepository,
        engine: WorkflowEngine,
        planner: WorkflowPlanner,
        agents: AgentRegistry,
        tools,
        router: ModelRouter,
        events: EventBus,
        interpreter_agent: str = "request_interpreter",
        observers: Sequence[NodeObserver] = (),
        lease_ttl: timedelta = TASK_LEASE,
        heartbeat_seconds: float | None = None,
        spend: SpendStore | None = None,
        budgets: BudgetDefaults | None = None,
        clock: Callable[[], datetime] = utcnow,
        results: StoredResults | None = None,
        store_errors: tuple[type[Exception], ...] = (),
        account_scopes: Callable[[str], AccountScope] | None = None,
        save_retry_seconds: Sequence[float] = SAVE_RETRY_SECONDS,
    ) -> None:
        self._tasks = tasks
        self._engine = engine
        self._planner = planner
        self._agents = agents
        self._tools = tools
        self._router = router
        self._events = events
        self._interpreter = interpreter_agent
        self._observers = list(observers)
        self._lease_ttl = lease_ttl
        self._heartbeat = heartbeat_seconds if heartbeat_seconds is not None else lease_ttl.total_seconds() / 3
        self._spend = spend
        self._budgets = budgets or BudgetDefaults()
        self._clock = clock
        self._results = results
        self._account_scopes = account_scopes  # user id -> the monthly allowance its tasks' provider calls count in
        self._store_errors = store_errors  # what the database raises when it is not available
        self._save_retries = tuple(save_retry_seconds)

    # --- commands ----------------------------------------------------------------------------

    def create_task(self, *, request: str, learner_id: str, user_id: str, task_id: str | None = None) -> Task:
        """A new task to be planned from its free-text request. A deterministic `task_id` makes creation idempotent:
        when that task exists it is returned unchanged."""
        task = Task(task_id=task_id or new_id("task"), user_id=user_id, learner_id=learner_id, request=request)
        if not self._tasks.create(task):
            return self._tasks.get(task.task_id)
        self._events.emit(EventType.TASK_CREATED, task_id=task.task_id, learner_id=learner_id, request=request)
        return task

    def create_planned_task(self, *, request: str, learner_id: str, user_id: str, workflow_id: str,
                            lesson_request: LessonRequest, inputs: dict[str, str],
                            metadata: dict | None = None, task_id: str | None = None) -> Task:
        """Create a task whose workflow is already known (no request interpretation needed). `metadata` may carry
        the task's budget (see TaskBudget). A deterministic `task_id` makes creation idempotent: when that task
        exists it is returned unchanged, so concurrent callers share one task instead of each creating one."""
        template = self._planner.template(workflow_id)
        definition = template.build(lesson_request)
        estimate = self._planner.estimate(template)
        task = Task(task_id=task_id or new_id("task"), user_id=user_id, learner_id=learner_id, request=request,
                    metadata=dict(metadata or {}))
        task.plan = TaskPlan(lesson_request=lesson_request, workflow_id=workflow_id, steps=list(definition.all_nodes),
                             estimated_cost_usd=estimate, inputs=inputs)
        task.cost.estimated_cost_usd = estimate
        task.workflow = definition.initial_state()
        if not self._tasks.create(task):
            return self._tasks.get(task.task_id)
        self._events.emit(EventType.TASK_CREATED, task_id=task.task_id, learner_id=learner_id, request=request)
        self._events.emit(EventType.TASK_PLANNED, task_id=task.task_id, workflow_id=workflow_id,
                          estimated_cost_usd=estimate, **inputs)
        return task

    async def run(self, task_id: str) -> Task:
        """Plan (if needed) and execute until the task completes, waits, pauses, or fails. Raises TaskBusy (and
        executes nothing) while another worker holds the task's lease."""
        async with self._held(task_id) as lease:
            return await self._run(self._tasks.get(task_id), lease)

    async def _run(self, task: Task, lease: Lease) -> Task:
        if _must_stop(task.task_id):
            return await self._stop(task, lease)
        ledger = self._ledger(task, lease)
        scope = self._scope(task, ledger, lease)
        if task.plan is None:
            if not await self._plan(task, scope, ledger, lease):
                return task
        elif task.status in (TaskStatus.CREATED, TaskStatus.PAUSED) and not task.metadata.get("started"):
            transition(task, TaskStatus.PLANNING)  # pre-planned task: planning already happened at creation
        return await self._execute(task, scope, ledger, lease)

    async def submit_input(self, task_id: str, node_id: str, payload: dict) -> Task:
        async with self._held(task_id) as lease:  # checked under the lease: a concurrent submit cannot also pass
            return await self._submit_input(self._tasks.get(task_id), node_id, payload, lease)

    def check_input(self, task: Task, node_id: str, payload: dict) -> dict:
        """Validate a waiting task's input without changing anything (no lease): what `submit_input` would store.
        Lets a caller refuse bad answers before queueing them; `submit_input` validates again under the lease."""
        if task.status != TaskStatus.WAITING or task.waiting is None or task.waiting.node_id != node_id:
            raise InvalidTransition(f"task {task.task_id} is not waiting for input at '{node_id}'")
        definition = self._definition(task)
        node = definition.all_nodes[node_id]
        assert isinstance(node, HumanApprovalNode)
        assert task.workflow is not None
        try:
            data = node.response_model.model_validate(payload)
            if node.validate_input is not None:
                node.validate_input(StateView(task.workflow, task, self._budgets.for_task(task.metadata)), data)
        except ValueError as exc:  # includes pydantic ValidationError
            raise InvalidInput(str(exc)) from exc
        return data.model_dump(mode="json")

    async def _submit_input(self, task: Task, node_id: str, payload: dict, lease: Lease) -> Task:
        task_id = task.task_id
        data = self.check_input(task, node_id, payload)
        node = self._definition(task).all_nodes[node_id]
        assert task.workflow is not None
        task.workflow.node_states[node_id].human_input = data
        task.waiting = None
        self._save(task, None, lease)
        if node.submitted_event:
            self._events.emit(node.submitted_event, task_id=task_id, node_id=node_id, fence=lease)
        self._events.emit(EventType.TASK_RESUMED, task_id=task_id, node_id=node_id, reason="input received",
                          fence=lease)
        return await self._run(task, lease)

    def waiting_on_work(self, task: Task) -> bool:
        """Whether a WAITING task waits on outside work (e.g. a video generation job), not on a person. Such a task
        is resumed (it checks the work again) rather than given input."""
        if task.status != TaskStatus.WAITING or task.waiting is None or task.plan is None:
            return False
        node = self._definition(task).all_nodes.get(task.waiting.node_id)
        return node is not None and not isinstance(node, HumanApprovalNode)

    async def resume(self, task_id: str, *, run_id: str | None = None) -> Task:
        """Continue a task from its last checkpoint. A RUNNING or REVIEWING task is resumable only once its worker's
        lease has run out (the worker died or hung): while it is live this raises TaskBusy and runs nothing.

        `run_id` names this resume for a caller that may repeat it after a failure (issue #96). Repeated once its run
        has ended, it runs nothing and returns the task as stored now. Repeated after an interruption, it continues
        from the checkpoint and keeps the pause and cancel requests made since the first call."""
        if run_id is not None:  # needs no lease: a run that ended stays ended, even if its lease was never given back
            task = self._tasks.get(task_id)
            if _resume_run_ended(task, run_id):
                return task
        async with self._held(task_id) as lease:
            task = self._tasks.get(task_id)
            if run_id is not None:
                if _resume_run_ended(task, run_id):  # another worker's run of it ended since that look
                    return task
                if (task.metadata.get(RESUME_RUN_KEY) or {}).get("id") == run_id:
                    return await self._run(task, lease)
            if task.status not in RESUMABLE and not self.waiting_on_work(task):
                raise InvalidTransition(f"task {task_id} in status {task.status.value} cannot be resumed")
            task.control = TaskControl()
            task.waiting = None
            if task.workflow is not None:
                for ns in task.workflow.node_states.values():
                    if ns.status == NodeStatus.FAILED:
                        ns.status = NodeStatus.PENDING
            if run_id is not None:
                task.metadata[RESUME_RUN_KEY] = {"id": run_id, "ended": False}
            from_status = task.status.value
            self._save(task, None, lease, clear_control=("pause", "cancel"))
            self._events.emit(EventType.TASK_RESUMED, task_id=task_id, from_status=from_status, fence=lease)
            return await self._run(task, lease)

    def invalidate(self, task_id: str, node_ids: Sequence[str]) -> list[str]:
        """Mark nodes (and everything downstream of them) to run again on the next resume: for a task whose stored
        artifacts turned out to be missing or corrupt. Returns the node ids that were reset."""
        with self._held_now(task_id) as lease:
            return self._invalidate(self._tasks.get(task_id), node_ids, lease)

    def _invalidate(self, task: Task, node_ids: Sequence[str], lease: Lease) -> list[str]:
        task_id = task.task_id
        if task.status not in RESUMABLE or task.status == TaskStatus.CREATED:
            raise InvalidTransition(f"task {task_id} in status {task.status.value} cannot be repaired")
        assert task.workflow is not None
        definition = self._definition(task)
        dependents: dict[str, set[str]] = {nid: set() for nid in definition.all_nodes}
        for node in definition.all_nodes.values():
            for upstream in (*node.depends_on, *node.after):
                dependents[upstream].add(node.id)
        reset: set[str] = set()
        frontier = [nid for nid in node_ids if nid in definition.all_nodes]
        while frontier:
            nid = frontier.pop()
            if nid not in reset:
                reset.add(nid)
                frontier.extend(dependents[nid])
        for nid in reset:
            task.workflow.node_states[nid] = NodeState()
        task.workflow.execution_order = [n for n in task.workflow.execution_order if n not in reset]
        self._save(task, None, lease)
        ordered = [nid for nid in definition.all_nodes if nid in reset]
        self._events.emit(EventType.TASK_RESUMED, task_id=task_id, reason="artifacts invalid", reset_nodes=ordered,
                          fence=lease)
        return ordered

    def request_pause(self, task_id: str) -> Task:
        task = self._tasks.get(task_id)
        if task.status in (TaskStatus.COMPLETED, TaskStatus.CANCELLED):
            raise InvalidTransition(f"task {task_id} is already {task.status.value}")
        # The request is recorded first, in its own column: a worker that starts meanwhile still sees it.
        # A running task stops at the next node boundary; a waiting task stops once its input arrives.
        self._tasks.request_control(task_id, pause=True)
        if task.status == TaskStatus.CREATED:
            with self._try_hold(task_id) as lease:  # nobody executes it: pause it now (else the worker will)
                if lease is not None:
                    task = self._tasks.get(task_id)
                    if task.status == TaskStatus.CREATED:
                        transition(task, TaskStatus.PAUSED)
                        self._save(task, None, lease)
                        self._events.emit(EventType.TASK_PAUSED, task_id=task_id, at_step=None, fence=lease)
        return self._tasks.get(task_id)

    def request_cancel(self, task_id: str) -> Task:
        task = self._tasks.get(task_id)
        if task.status in (TaskStatus.COMPLETED, TaskStatus.CANCELLED):
            raise InvalidTransition(f"task {task_id} is already {task.status.value}")
        self._tasks.request_control(task_id, cancel=True)  # an executing worker stops at its next node boundary
        idle = (TaskStatus.CREATED, TaskStatus.WAITING, TaskStatus.PAUSED, TaskStatus.FAILED)
        if task.status in idle:
            with self._try_hold(task_id) as lease:  # nothing is executing: cancel immediately
                if lease is not None:
                    task = self._tasks.get(task_id)
                    if task.status in idle:
                        task.status = TaskStatus.CANCELLED
                        task.waiting = None
                        self._save(task, None, lease)
                        self._events.emit(EventType.TASK_CANCELLED, task_id=task_id, fence=lease)
        return self._tasks.get(task_id)

    async def stop(self, task_id: str) -> Task:
        """Cancel a task that nobody is executing, also one its last worker left mid-run (`request_cancel` can only ask
        such a task to stop, and nobody is there to do it). TaskBusy while a worker's lease is live. A finished task is
        returned as it is; a cancelled one whose outside work was not released (that failed) has it released now."""
        async with self._held(task_id) as lease:
            return await self._stop(self._tasks.get(task_id), lease)

    async def _stop(self, task: Task, lease: Lease) -> Task:
        if task.status not in (TaskStatus.COMPLETED, TaskStatus.CANCELLED):
            task.status = TaskStatus.CANCELLED  # from any unfinished state, as in `request_cancel`
            task.waiting = None
            self._save(task, None, lease)
            self._events.emit(EventType.TASK_CANCELLED, task_id=task.task_id, fence=lease)
        if task.status == TaskStatus.CANCELLED and self._waits_on_work(task):  # work already released is left alone
            await self._release(task, lease)
        return task

    def _waits_on_work(self, task: Task) -> bool:
        """Whether the task stopped at a node waiting for outside work, which `release` cancels if it is still open."""
        if task.plan is None or task.workflow is None:
            return False
        return any(task.workflow.node_states[node.id].status == NodeStatus.WAITING
                   and not isinstance(node, HumanApprovalNode) for node in self._definition(task).nodes)

    async def release(self, task_id: str) -> list[str]:
        """For a cancelled task: let the nodes it was waiting in release their outside work (cancel provider jobs).
        Returns the node ids released. Artifacts already stored are untouched."""
        async with self._held(task_id) as lease:
            task = self._tasks.get(task_id)
            if task.status != TaskStatus.CANCELLED or task.plan is None or task.workflow is None:
                return []
            return await self._release(task, lease)

    async def _release(self, task: Task, lease: Lease) -> list[str]:
        ledger = self._ledger(task, lease)
        scope = self._scope(task, ledger, lease)
        released = await self._engine.release(self._definition(task), task, scope, _Hooks(self, task, ledger, lease))
        self._save(task, ledger, lease)
        return released

    # --- the execution lease -----------------------------------------------------------------------------------

    @asynccontextmanager
    async def _held(self, task_id: str) -> AsyncIterator[Lease]:
        """Claim the task's lease for this request (TaskBusy while another worker's is live), renew it while the
        work runs, and give it back however the work ends. Everything written under it is fenced at commit by the
        storage layer: the task record, events, artifact rows and assessment grades by the lease they are given, and
        learner-memory and curriculum writes by `fenced_writes` (see docs/architecture.md, execution leases)."""
        lease = self._claim(task_id)
        beat = asyncio.create_task(self._renew_until_lost(lease)) if self._heartbeat > 0 else None
        try:
            with fenced_writes(lease):
                yield lease
        except LeaseLost:
            self._lease_lost(lease)
            raise
        finally:
            if beat is not None:
                beat.cancel()
            self._tasks.release(lease)

    @contextmanager
    def _held_now(self, task_id: str) -> Iterator[Lease]:
        """`_held` for a short synchronous change (no heartbeat)."""
        lease = self._claim(task_id)
        try:
            with fenced_writes(lease):
                yield lease
        except LeaseLost:
            self._lease_lost(lease)
            raise
        finally:
            self._tasks.release(lease)

    @contextmanager
    def _try_hold(self, task_id: str) -> Iterator[Lease | None]:
        lease = self._tasks.claim(task_id, new_id("worker"), self._lease_ttl)
        try:
            yield lease
        finally:
            if lease is not None:
                self._tasks.release(lease)

    def _ledger(self, task: Task, lease: Lease) -> UsageLedger:
        """The worker's usage ledger. Its budget is the task's own (production runs keep it in the metadata), else
        the default task budget. With a spend store, every billable attempt is reserved against the task's counters
        (and the configured daily caps) in the durable ledger, fenced by this worker's lease, and settled there even
        if the lease is lost: what earlier workers spent stays counted, whatever their task saves did."""
        budget = self._budgets.for_task(task.metadata)
        if self._spend is None:
            return UsageLedger(task.cost, budget=budget)
        # A task last run before the ledger existed: its counters start from the spend its record already shows.
        self._spend.seed(task_scope(task.task_id), usage_counters(task_usage(task.cost)), now=self._clock())
        account = task_account(self._spend, self._budgets, task_id=task.task_id, learner_id=task.learner_id,
                               budget=budget, fence=lease, clock=self._clock,
                               account_scope=self._account_scopes(task.user_id) if self._account_scopes else None)
        return UsageLedger(task.cost, budget=budget, account=account)

    def _scope(self, task: Task, ledger: UsageLedger, lease: Lease) -> ExecutionScope:
        def check() -> None:
            if not self._tasks.holds(lease):
                raise LeaseLost(lease)

        return ExecutionScope(events=self._events, usage=ledger, task_id=task.task_id, learner_id=task.learner_id,
                              fence=lease, fence_check=check)

    def _claim(self, task_id: str) -> Lease:
        lease = self._tasks.claim(task_id, new_id("worker"), self._lease_ttl)
        if lease is None:
            raise TaskBusy(task_id)
        return lease

    async def _renew_until_lost(self, lease: Lease) -> None:
        while True:
            await asyncio.sleep(self._heartbeat)
            renewed = self._tasks.renew(lease, self._lease_ttl)
            if renewed is None:  # expired or taken over: this worker's next write is refused
                return
            lease = renewed

    def _lease_lost(self, lease: Lease) -> None:
        """Internal diagnostics for a stale worker whose write was refused (stored unfenced: it is about the loss)."""
        logger.warning("task %s: worker %s lost its lease (fence %s); its writes were refused",
                       lease.resource_id, lease.owner, lease.fence)
        self._events.emit(EventType.TASK_LEASE_LOST, task_id=lease.resource_id, owner=lease.owner,
                          fence=None, stale_fence=lease.fence)

    # --- internals ---------------------------------------------------------------------------

    async def _plan(self, task: Task, scope: ExecutionScope, ledger: UsageLedger, lease: Lease) -> bool:
        transition(task, TaskStatus.PLANNING)
        self._save(task, ledger, lease)
        try:
            interpreter = self._agents.get(self._interpreter)
            ctx = AgentContext(router=self._router, tools=self._tools, scope=scope.for_node("interpret_request"))
            lesson_request = await interpreter.execute(
                InterpretRequest(request=task.request, learner_id=task.learner_id), ctx
            )
            assert isinstance(lesson_request, LessonRequest)
            template = self._planner.select(lesson_request)
            definition = template.build(lesson_request)
        except LeaseLost:
            raise
        except Exception as exc:
            self._attempt_failed(task.task_id, "interpret_request", exc)
            self._fail(task, ledger, lease, "planning", exc, node_id="interpret_request")
            return False
        estimate = self._planner.estimate(template)
        task.plan = TaskPlan(lesson_request=lesson_request, workflow_id=template.id,
                             steps=list(definition.all_nodes), estimated_cost_usd=estimate)
        ledger.summary.estimated_cost_usd = estimate
        task.workflow = definition.initial_state()
        self._events.emit(EventType.TASK_PLANNED, task_id=task.task_id, workflow_id=template.id,
                          estimated_cost_usd=estimate, subject=lesson_request.subject, topic=lesson_request.topic,
                          fence=lease)
        self._save(task, ledger, lease)
        self._forget_results(task.task_id, "interpret_request")
        return True

    async def _execute(self, task: Task, scope: ExecutionScope, ledger: UsageLedger, lease: Lease) -> Task:
        assert task.plan is not None
        definition = self._definition(task)
        first_start = not task.metadata.get("started")
        transition(task, TaskStatus.RUNNING)
        task.metadata["started"] = True
        self._save(task, ledger, lease)
        if first_start:
            self._events.emit(EventType.TASK_STARTED, task_id=task.task_id, workflow_id=definition.id, fence=lease)

        hooks = _Hooks(self, task, ledger, lease)
        outcome = await self._engine.run(definition, task, scope, hooks)
        self._finish(task, ledger, lease, definition, outcome)
        return task

    def _finish(self, task: Task, ledger: UsageLedger, lease: Lease, definition: WorkflowDefinition,
                outcome: EngineOutcome) -> None:
        """Record the outcome: the state write comes first and is fenced, so a worker that lost its lease publishes
        no result and no success event."""
        if outcome.status == "completed":
            assert task.workflow is not None
            try:
                task.result = definition.summarize(StateView(task.workflow, task,
                                                             self._budgets.for_task(task.metadata)))
            except Exception as exc:
                self._fail(task, ledger, lease, "summarize", exc)
                return
            task.artifact_ids = [a.artifact_id for a in task.result.artifacts]
            transition(task, TaskStatus.COMPLETED)
            task.current_step = None
            self._save(task, ledger, lease)
            self._events.emit(EventType.TASK_COMPLETED, task_id=task.task_id,
                              actual_cost_usd=task.cost.actual_cost_usd,
                              estimated_cost_usd=task.cost.estimated_cost_usd,
                              total_tokens=task.cost.token_usage.total_tokens, artifacts=len(task.artifact_ids),
                              fence=lease)
        elif outcome.status == "waiting":
            task.waiting = outcome.wait
            transition(task, TaskStatus.WAITING)
            self._save(task, ledger, lease)
            assert outcome.wait is not None
            self._events.emit(EventType.TASK_WAITING, task_id=task.task_id, node_id=outcome.wait.node_id,
                              kind=outcome.wait.kind, fence=lease)
        elif outcome.status == "paused":
            task.control.pause_requested = False
            transition(task, TaskStatus.PAUSED)
            self._save(task, ledger, lease, clear_control=("pause",))
            self._events.emit(EventType.TASK_PAUSED, task_id=task.task_id, at_step=task.current_step, fence=lease)
        elif outcome.status == "cancelled":
            transition(task, TaskStatus.CANCELLED)
            self._save(task, ledger, lease)
            self._events.emit(EventType.TASK_CANCELLED, task_id=task.task_id, fence=lease)
        else:
            self._fail(task, ledger, lease, "workflow", RuntimeError(outcome.error or "workflow failed"),
                       node_id=outcome.failed_node, category=outcome.category, stage=outcome.stage)

    def _fail(self, task: Task, ledger: UsageLedger, lease: Lease, kind: str, exc: Exception,
              node_id: str | None = None, category: str | None = None, stage: str | None = None) -> None:
        if category is None:
            classified, staged = classify(exc, node_id)
            category, stage = classified.value, staged.value
        task.errors.append(TaskError(kind=kind, message=redact_text(f"{type(exc).__name__}: {exc}"), node_id=node_id,
                                     category=category, stage=stage))
        transition(task, TaskStatus.FAILED)
        self._save(task, ledger, lease)
        self._events.emit(EventType.TASK_FAILED, task_id=task.task_id, node_id=node_id, category=category,
                          error=redact_text(str(exc))[:1000], fence=lease)

    def _definition(self, task: Task) -> WorkflowDefinition:
        assert task.plan is not None
        return self._planner.build(task.plan.workflow_id, task.plan.lesson_request)

    def _save(self, task: Task, ledger: UsageLedger | None, lease: Lease,
              clear_control: Iterable[str] = ()) -> None:
        """A fenced write of the task (LeaseLost once `lease` is not the current, unexpired one). Pause and cancel
        requests live in their own columns, so this never overwrites one another caller just made. A write that failed
        is made again a few times, then raises: under the same lease that is safe even when the first one did commit
        and only its answer was lost, because it stores the same state. A write that clears a pause or cancel request is
        not repeated: it would also clear one the learner made after the first write did commit."""
        if ledger is not None:
            task.cost = ledger.summary.model_copy(deep=True)
            if task.status in STOPPED and RESUME_RUN_KEY in task.metadata:  # a run's own write of how it ended
                task.metadata[RESUME_RUN_KEY]["ended"] = True
        task.updated_at = utcnow()
        for wait in (*(() if clear_control else self._save_retries), None):
            try:
                return self._tasks.save(task, lease=lease, clear_control=clear_control)
            except REFUSED:
                raise
            except Exception as exc:
                if wait is None:
                    raise
                logger.warning("task %s: storing it failed, trying again in %.1fs: %s", task.task_id, wait,
                               type(exc).__name__)
                time.sleep(wait)

    def _forget_results(self, task_id: str, node_id: str) -> None:
        if self._results is not None:
            self._results.forget(task_id, node_id)

    def _attempt_failed(self, task_id: str, node_id: str, exc: Exception) -> None:
        if not keeps_results(exc, self._store_errors):
            self._forget_results(task_id, node_id)

    def _node_started(self, task: Task, ledger: UsageLedger, lease: Lease, node: Node) -> None:
        target = TaskStatus.REVIEWING if isinstance(node, ReviewNode) else TaskStatus.RUNNING
        if task.status != target:
            transition(task, target)
            self._save(task, ledger, lease)

    def _node_finished(self, task: Task, node_id: str) -> None:
        for observer in self._observers:
            observer(task, node_id)


class _Hooks:
    def __init__(self, orchestrator: Orchestrator, task: Task, ledger: UsageLedger, lease: Lease) -> None:
        self._o = orchestrator
        self._task = task
        self._ledger = ledger
        self._lease = lease

    def checkpoint(self, state: WorkflowState, current_step: str | None) -> None:
        self._task.workflow = state
        self._task.current_step = current_step
        with self._storing():
            self._o._save(self._task, self._ledger, self._lease)

    @contextmanager
    def _storing(self) -> Iterator[None]:
        """A store that stays down is not a failure of the step that ran (its result may be paid for)."""
        try:
            yield
        except REFUSED:
            raise
        except Exception as exc:
            raise CheckpointFailed(f"the task could not be stored: {type(exc).__name__}: {exc}") from exc

    def forget_results(self, node_id: str) -> None:
        self._o._forget_results(self._task.task_id, node_id)

    def attempt_failed(self, node_id: str, exc: Exception) -> None:
        self._o._attempt_failed(self._task.task_id, node_id, exc)

    def control(self) -> TaskControl:
        control = self._o._tasks.control(self._task.task_id)
        if not control.cancel_requested and _must_stop(self._task.task_id):
            control.cancel_requested = True
        return control

    def node_started(self, node: Node) -> None:
        with self._storing():
            self._o._node_started(self._task, self._ledger, self._lease, node)

    def node_finished(self, node: Node, state: NodeState) -> None:
        self._o._node_finished(self._task, node.id)
