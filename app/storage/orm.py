"""Metadata tables. Each row stores indexed columns plus the full schema as JSON."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TaskRow(Base):
    """A task. `version` is its optimistic lock (raised by every write of the body). The lease columns say which
    worker may execute it: `lease_fence` only ever grows (each claim raises it), and a holder's writes apply only while
    it is unchanged and `lease_expires_ms` is in the future. Pause and cancel requests are their own columns, so a
    request from another caller is never lost to the holder's next write."""

    __tablename__ = "tasks"
    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(128), index=True)
    learner_id: Mapped[str] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    lease_fence: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lease_expires_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)
    pause_requested: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class EventRow(Base):
    __tablename__ = "events"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    type: Mapped[str] = mapped_column(String(64), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[str] = mapped_column(Text)


class ArtifactRow(Base):
    __tablename__ = "artifacts"
    __table_args__ = (UniqueConstraint("task_id", "name", "version", name="uq_artifact_version"),)
    artifact_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(256), index=True)
    type: Mapped[str] = mapped_column(String(32))
    version: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    body: Mapped[str] = mapped_column(Text)


class LearnerRow(Base):
    """A learner's profile. `version` is its optimistic lock: every save raises it and applies only at the version
    the profile was read at."""

    __tablename__ = "learners"
    learner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class LearningEvidenceRow(Base):
    """Append-only: one immutable LearningEvidence per row, read back in recording order (seq)."""

    __tablename__ = "learning_evidence"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    evidence_id: Mapped[str] = mapped_column(String(64), unique=True)
    learner_id: Mapped[str] = mapped_column(String(128), index=True)
    concept_id: Mapped[str] = mapped_column(String(128), index=True)
    source_type: Mapped[str] = mapped_column(String(32))
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[str] = mapped_column(Text)


class LearningEventRow(Base):
    __tablename__ = "learning_events"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    learner_id: Mapped[str] = mapped_column(String(128), index=True)
    type: Mapped[str] = mapped_column(String(64), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[str] = mapped_column(Text)


class LearningGoalRow(Base):
    __tablename__ = "learning_goals"
    goal_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    learner_id: Mapped[str] = mapped_column(String(128), index=True)
    domain: Mapped[str] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(32))
    body: Mapped[str] = mapped_column(Text)


class CurriculumRow(Base):
    """The current-version pointer of a goal's curriculum; `version` is its optimistic lock (as for learners)."""

    __tablename__ = "curricula"
    curriculum_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    learner_id: Mapped[str] = mapped_column(String(128), index=True)
    goal_id: Mapped[str] = mapped_column(String(64), index=True)
    body: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class CurriculumVersionRow(Base):
    """Append-only: one immutable curriculum version per row."""

    __tablename__ = "curriculum_versions"
    version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    curriculum_id: Mapped[str] = mapped_column(String(64), index=True)
    version: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64))
    body: Mapped[str] = mapped_column(Text)


class CurriculumProgressRow(Base):
    """The last progress snapshot of a curriculum (to report objective transitions once)."""

    __tablename__ = "curriculum_progress"
    curriculum_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    body: Mapped[str] = mapped_column(Text)


class TeachingSessionRow(Base):
    """An interactive teaching session; `version` is its optimistic lock."""

    __tablename__ = "teaching_sessions"
    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    learner_id: Mapped[str] = mapped_column(String(128), index=True)
    lesson_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32))
    version: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(Text)
    # The teaching-turn lease (issue #66 PR 1): who produces the teacher turns the session owes, until when (database
    # time, epoch ms). Single-flight: a concurrent request makes no teacher call while it is live.
    turn_lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    turn_lease_expires_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class TeachingTurnRow(Base):
    """Append-only: one turn per row; a sequence number is stored once per session."""

    __tablename__ = "teaching_turns"
    __table_args__ = (UniqueConstraint("session_id", "sequence"),)
    turn_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(Text)


class InteractionEvidenceRow(Base):
    """Append-only: one interaction evidence item per row, read back in recording order (seq)."""

    __tablename__ = "interaction_evidence"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    evidence_id: Mapped[str] = mapped_column(String(64), unique=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    body: Mapped[str] = mapped_column(Text)


class TeachingRequestRow(Base):
    """An applied learner request by its client_turn_id (idempotent answers)."""

    __tablename__ = "teaching_requests"
    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_turn_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    body: Mapped[str] = mapped_column(Text)


class TeachingOutboxRow(Base):
    """Events and artifacts to publish after a session change, stored in the change's transaction."""

    __tablename__ = "teaching_outbox"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(String(64), unique=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    published: Mapped[bool] = mapped_column(Boolean, default=False)
    body: Mapped[str] = mapped_column(Text)


class AssessmentItemRow(Base):
    """An immutable assessment item (the full item as JSON; its content hash detects a conflicting re-registration)."""

    __tablename__ = "assessment_items"
    item_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    lesson_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    body: Mapped[str] = mapped_column(Text)


class AssessmentRubricRow(Base):
    __tablename__ = "assessment_rubrics"
    rubric_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    body: Mapped[str] = mapped_column(Text)


class AssessmentAttemptRow(Base):
    """Append-only: one attempt per row. The attempt number is unique per learner and item."""

    __tablename__ = "assessment_attempts"
    __table_args__ = (UniqueConstraint("item_id", "learner_id", "attempt_number"),)
    attempt_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    item_id: Mapped[str] = mapped_column(String(128), index=True)
    learner_id: Mapped[str] = mapped_column(String(128), index=True)
    attempt_number: Mapped[int] = mapped_column(Integer)
    grade_id: Mapped[str] = mapped_column(String(64), unique=True)
    body: Mapped[str] = mapped_column(Text)


class AssessmentGradeRow(Base):
    """Append-only and immutable: one grade per attempt."""

    __tablename__ = "assessment_grades"
    grade_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    attempt_id: Mapped[str] = mapped_column(String(128), unique=True)
    body: Mapped[str] = mapped_column(Text)


class LearningCycleRow(Base):
    """A learning cycle; `version` is its optimistic lock."""

    __tablename__ = "learning_cycles"
    cycle_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    learner_id: Mapped[str] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(32))
    version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[str] = mapped_column(Text)
    # Copies of the body's drive lease, so a driver's write can check its token and expiry in the same statement.
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    lease_expires_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)


class LearningCycleSlotRow(Base):
    """At most one active (running, waiting or blocked) cycle per learner: the row exists while it is active."""

    __tablename__ = "learning_cycle_slots"
    learner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    cycle_id: Mapped[str] = mapped_column(String(64), unique=True)


class LearningCycleRequestRow(Base):
    """A learner response received by a cycle, by its client_response_id (idempotent responses)."""

    __tablename__ = "learning_cycle_requests"
    cycle_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_response_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    body: Mapped[str] = mapped_column(Text)


class SpendEntryRow(Base):
    """The spend ledger: one row per billable provider attempt, reserved before it is sent and settled once. Ids and
    numbers only (amounts in counter units: tokens, characters, ms, micro-USD)."""

    __tablename__ = "spend_entries"
    __table_args__ = (
        UniqueConstraint("operation_id", "attempt", name="uq_spend_operation_attempt"),
        Index("ix_spend_state_until", "state", "reserved_until_ms"),
        # At most one in-flight (reserved) attempt per idempotency key. (SqlSpendRepository.reserve also refuses one
        # after an unknown or settled attempt; older rows can hold several of those, so no constraint says it.)
        Index("uq_spend_inflight_key", "idempotency_key", unique=True,
              sqlite_where=text("state = 'reserved' AND idempotency_key IS NOT NULL"),
              postgresql_where=text("state = 'reserved' AND idempotency_key IS NOT NULL")),
    )
    entry_id: Mapped[str] = mapped_column(String(64), primary_key=True)  # our request id (preq_...)
    operation_id: Mapped[str] = mapped_column(String(64))
    attempt: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    capability: Mapped[str] = mapped_column(String(32))
    operation: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    attempt_ref: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    learner_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    worker: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_fence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    scope_keys: Mapped[str] = mapped_column(Text)  # JSON list
    state: Mapped[str] = mapped_column(String(16))
    estimate: Mapped[str] = mapped_column(Text)  # JSON {metric: amount}
    charged: Mapped[str] = mapped_column(Text, default="{}")  # JSON {metric: amount}
    reported: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON provider-reported units
    usage_source: Mapped[str] = mapped_column(String(16), default="none")
    estimated_cost_microusd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    final_cost_microusd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost_source: Mapped[str] = mapped_column(String(16), default="none")
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    vendor_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reserved_until_ms: Mapped[int] = mapped_column(BigInteger)


class SpendCounterRow(Base):
    """A budget scope's running totals for one metric: `reserved` (estimates of attempts in flight) and `settled`
    (what settled attempts charged). Kept in step with spend_entries in the same transactions."""

    __tablename__ = "spend_counters"
    scope_key: Mapped[str] = mapped_column(String(192), primary_key=True)
    metric: Mapped[str] = mapped_column(String(32), primary_key=True)
    reserved: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    settled: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TaskJobRow(Base):
    """The task job queue (see app/schemas/job.py). A worker claims a job with one conditional UPDATE (QUEUED and
    available, or RUNNING with an expired lease); its later writes apply only while `lease_owner` is still its own.
    At most one active (QUEUED or RUNNING) job per task: a partial unique index, so concurrent enqueues of the same
    task cannot both insert."""

    __tablename__ = "task_jobs"
    __table_args__ = (
        Index("ix_task_jobs_claim", "status", "available_at_ms"),
        Index("uq_task_jobs_active", "task_id", unique=True,
              sqlite_where=text("status IN ('QUEUED', 'RUNNING')"),
              postgresql_where=text("status IN ('QUEUED', 'RUNNING')")),
    )
    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    dedupe_key: Mapped[str] = mapped_column(String(128))
    payload: Mapped[str] = mapped_column(Text)  # JSON
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer)
    available_at_ms: Mapped[int] = mapped_column(BigInteger)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    task_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ClassRow(Base):
    """A teacher's class (app/schemas/classroom.py). `join_code_hash` is the SHA-256 of the current join code: the
    plain code is never stored. It is unique, so a code names at most one class."""

    __tablename__ = "classes"
    class_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    teacher_id: Mapped[str] = mapped_column(String(128), index=True)
    tenant_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    name: Mapped[str] = mapped_column(String(200))
    join_code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lesson_approval: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))


class ClassMemberRow(Base):
    """A learner on a class's roster. The primary key makes a join idempotent: a learner is on a roster once."""

    __tablename__ = "class_members"
    class_id: Mapped[str] = mapped_column(String(64), ForeignKey("classes.class_id"), primary_key=True)
    learner_id: Mapped[str] = mapped_column(String(128), primary_key=True, index=True)
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class LessonReleaseRow(Base):
    """A lesson requested while a class of its learner required approval (app/schemas/review.py). One per lesson
    task; `status` moves from PENDING to APPROVED or REJECTED once, by a compare-and-set on PENDING."""

    __tablename__ = "lesson_releases"
    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    learner_id: Mapped[str] = mapped_column(String(128), index=True)
    class_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)


class GradeOverrideRow(Base):
    """A teacher's outcome for an UNCERTAIN grade (app/schemas/review.py). The primary key makes it one per attempt."""

    __tablename__ = "grade_overrides"
    attempt_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    learner_id: Mapped[str] = mapped_column(String(128), index=True)
    class_id: Mapped[str] = mapped_column(String(64), index=True)
    body: Mapped[str] = mapped_column(Text)


class ClassAssignmentRow(Base):
    """A teacher's assignment to a class (app/schemas/assignment.py): teacher data, kept on a learner's deletion, and
    naming no learner. `body` is the ClassAssignment; `due_at` and `status` are columns too, for queries. `version`
    rises with every change, and a change of the deadline or the status is made under the row's write lock, which the
    goal updates that carry it to the learners take as well (`SqlAssignmentRepository.sync_goal`)."""

    __tablename__ = "class_assignments"
    assignment_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    class_id: Mapped[str] = mapped_column(String(64), ForeignKey("classes.class_id"), index=True)
    status: Mapped[str] = mapped_column(String(16))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, default=1)
    body: Mapped[str] = mapped_column(Text)


class AssignmentLearnerRow(Base):
    """Which learner got an assignment, and their goal (or NOT_ASSIGNED): learner data, erased with the learner. The
    primary key makes materializing idempotent."""

    __tablename__ = "assignment_learners"
    assignment_id: Mapped[str] = mapped_column(String(64), ForeignKey("class_assignments.assignment_id"),
                                               primary_key=True)
    learner_id: Mapped[str] = mapped_column(String(128), primary_key=True, index=True)
    goal_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(16))
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(16))


class ObjectHoldRow(Base):
    """A durable reference to a stored object by one owner (a task or a learning cycle), made before the object is put
    or reused and kept with the owner. Content-addressed objects (`objects/sha256/...`) are shared by identical bytes,
    so an object may be deleted only when no hold and no artifact row of anyone still points at it. Holds and that check
    are made under the object's own lock (app/storage/repositories.py, `_lock_object`)."""

    __tablename__ = "object_holds"
    uri: Mapped[str] = mapped_column(String(512), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), primary_key=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ObjectDeletionRow(Base):
    """A stored object to delete once nothing points at it any more: queued by a learner's data deletion in the same
    transaction as the rows it deletes, and done after that commits (at once, and by the sweeper on failure). Holds an
    object reference and its content hash only; a row is removed once its object is deleted or found shared."""

    __tablename__ = "object_deletions"
    deletion_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    uri: Mapped[str] = mapped_column(String(512), index=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


# --- shared state of several processes (multi-replica readiness, issue #66 PR 2) -----------------------------------
# Bookkeeping, not domain data: a provider's rate-limit window and concurrency slots, the open progress-stream slots,
# and the research cache. Every expiry is database time (epoch milliseconds, app/storage/dbclock.py). The rate-limit
# and stream-slot tables are the only tables a GET route may write (decision A3: a stream's slot is acquired, renewed
# and released while `GET .../stream` is open); they hold no learner data.


class RateLimitStartRow(Base):
    """One admitted provider request in the requests-per-minute window of a (capability, provider) `limit_key`.
    Rows older than the window are deleted by the next admission of that key, and by the sweeper."""

    __tablename__ = "rate_limit_starts"
    __table_args__ = (Index("ix_rate_limit_starts_key", "limit_key", "started_ms"),)
    start_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    limit_key: Mapped[str] = mapped_column(String(160))
    started_ms: Mapped[int] = mapped_column(BigInteger)


class RateLimitSlotRow(Base):
    """One in-flight provider request of a (capability, provider) `limit_key`: a concurrency slot, held as a lease
    that its process renews while the request runs and deletes when it ends. A killed process's slot frees itself at
    `expires_ms`."""

    __tablename__ = "rate_limit_slots"
    __table_args__ = (Index("ix_rate_limit_slots_key", "limit_key", "expires_ms"),)
    slot_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    limit_key: Mapped[str] = mapped_column(String(160))
    expires_ms: Mapped[int] = mapped_column(BigInteger)


class StreamSlotRow(Base):
    """One open progress stream (SSE), as a lease its API process renews while the stream is open and deletes when it
    closes. `principal_hash` is a SHA-256 of whose streams count together (never the identity itself). A killed
    process's slot frees itself at `expires_ms`."""

    __tablename__ = "stream_slots"
    __table_args__ = (Index("ix_stream_slots_principal", "principal_hash", "expires_ms"),
                      Index("ix_stream_slots_expires", "expires_ms"))
    slot_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    principal_hash: Mapped[str] = mapped_column(String(64))
    expires_ms: Mapped[int] = mapped_column(BigInteger)


class ResearchCacheRow(Base):
    """A cached web search result, per learner (decision A2: one learner's entry is never served to another).
    `cache_key` is a SHA-256 of the normalised query and every setting that shapes the results
    (app/tools/research/cache.py). Read only until `expires_ms` (7 days, database time; D4), deleted by the sweeper
    after it, and erased with the learner's data."""

    __tablename__ = "research_cache"
    __table_args__ = (Index("ix_research_cache_expires", "expires_ms"),)
    learner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    body: Mapped[str] = mapped_column(Text)
    created_ms: Mapped[int] = mapped_column(BigInteger)
    expires_ms: Mapped[int] = mapped_column(BigInteger)


# --- accounts (multi-user identity, PR 1: app/schemas/identity.py) ---------------------------------------------------
# Who a person is, beside the learning tables and pointing at none of them. No route or access check reads these yet,
# and nothing links a stored teacher, user or learner id to an account. No delete cascades: an account is disabled.


class UserRow(Base):
    """One person's account. `user_id` is made by the server; it is as wide as the ids the learning tables hold."""

    __tablename__ = "users"
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    status: Mapped[str] = mapped_column(String(16))
    display_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class UserIdentityRow(Base):
    """A sign-in of a user: the subject one issuer knows them by. A subject is unique within its issuer only, so the
    pair names at most one user; a user may have several."""

    __tablename__ = "user_identities"
    __table_args__ = (UniqueConstraint("issuer", "subject", name="uq_user_identities_issuer_subject"),)
    identity_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(128), ForeignKey("users.user_id"), index=True)
    issuer: Mapped[str] = mapped_column(String(512))
    subject: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserRoleRow(Base):
    """A platform role of a user. The primary key makes a grant idempotent."""

    __tablename__ = "user_roles"
    user_id: Mapped[str] = mapped_column(String(128), ForeignKey("users.user_id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(32), primary_key=True)
    granted_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TeacherProfileRow(Base):
    """The user as a teacher. A profile describes; it never grants access (`user_roles` does)."""

    __tablename__ = "teacher_profiles"
    user_id: Mapped[str] = mapped_column(String(128), ForeignKey("users.user_id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StudentProfileRow(Base):
    """The user as a student. What they learn stays in the learning tables, under learner ids; none is named here."""

    __tablename__ = "student_profiles"
    user_id: Mapped[str] = mapped_column(String(128), ForeignKey("users.user_id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserPreferencesRow(Base):
    """A user's settings on every device; `version` is its optimistic lock."""

    __tablename__ = "user_preferences"
    user_id: Mapped[str] = mapped_column(String(128), ForeignKey("users.user_id"), primary_key=True)
    interface_language: Mapped[str | None] = mapped_column(String(35), nullable=True)
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


# --- plans (app/schemas/plans.py) ------------------------------------------------------------------------------------
# An account's plan and its counted lessons and tutoring actions. They name accounts and random task ids, never a
# learner. The monthly totals are in spend_counters, under the scope `account:{user_id}:{YYYY-MM}`.


class SubscriptionRow(Base):
    """An account's plan. An account without a row is on the default plan. No payment state is kept here."""

    __tablename__ = "subscriptions"
    user_id: Mapped[str] = mapped_column(String(128), ForeignKey("users.user_id"), primary_key=True)
    plan: Mapped[str] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SubscriptionChangeRow(Base):
    """Append-only: every plan an account was given, in order."""

    __tablename__ = "subscription_changes"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(128), ForeignKey("users.user_id"), index=True)
    plan: Mapped[str] = mapped_column(String(16))
    previous: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source: Mapped[str] = mapped_column(String(64))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UsageEventRow(Base):
    """One counted lesson, tutoring action or evaluation. `event_id` is its idempotency key, derived from the account
    and what is counted, so the same work is counted once however often it is asked for."""

    __tablename__ = "usage_events"
    __table_args__ = (Index("ix_usage_events_user_period", "user_id", "period"),
                      Index("ix_usage_events_state", "state", "updated_at"))
    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(128), ForeignKey("users.user_id"))
    kind: Mapped[str] = mapped_column(String(16))
    plan: Mapped[str] = mapped_column(String(16))
    period: Mapped[str] = mapped_column(String(7))
    state: Mapped[str] = mapped_column(String(16))
    task_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    student_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # assigned work (app/schemas/plans.py)
    credit_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    round: Mapped[int | None] = mapped_column(Integer, nullable=True)
    joined: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
