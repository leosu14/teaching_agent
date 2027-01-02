"""Learner records and their schools (app/schemas/learner_record.py). A record's school is set once, when the record is
first written to or by the operator, and never changes. Deleting the learner's data deletes the row too, unless the
sign-in's own id is a school's record (`keeps_school`): without the row that id would be free for another school."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime

from sqlalchemy import ColumnElement, and_, exists, func, literal, or_, select, text, union, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, sessionmaker

from app.schemas.common import utcnow
from app.schemas.learner_record import PERSONAL, RecordUnavailable, derived_record_id, is_derived, school_of
from app.storage.orm import (
    AssignmentLearnerRow,
    Base,
    ClassAssignmentRow,
    ClassMemberRow,
    ClassRow,
    GradeOverrideRow,
    LearnerRecordRow,
    LearnerRow,
    LessonReleaseRow,
)

# Tables that hold a learner's id but are not their learning data: the record itself, and the spend ledger, which is
# kept when a learner is deleted.
_NOT_DATA = ("learner_records", "spend_entries")


def _named_in_a_school(learner) -> ColumnElement[bool]:
    """Whether a class of any school names the learner: on a roster, or in a lesson review, grade override or
    assignment that stayed after they left."""
    c = aliased(ClassRow)
    found = []
    for row in (ClassMemberRow, LessonReleaseRow, GradeOverrideRow):
        r = aliased(row)
        found.append(exists(select(literal(1)).select_from(r).join(c, c.class_id == r.class_id)
                            .where(r.learner_id == learner, c.tenant_id.is_not(None)).correlate_except(r, c)))
    given, assignment = aliased(AssignmentLearnerRow), aliased(ClassAssignmentRow)
    found.append(exists(select(literal(1)).select_from(given)
                        .join(assignment, assignment.assignment_id == given.assignment_id)
                        .join(c, c.class_id == assignment.class_id)
                        .where(given.learner_id == learner, c.tenant_id.is_not(None))
                        .correlate_except(given, assignment, c)))
    return or_(*found)


def of_class_school(learner, class_tenant) -> ColumnElement[bool]:
    """Whether the learner record belongs to the school of a class (`class_tenant`: NULL for an independent teacher's).
    A record without a row is from before records had schools: it counts as personal as long as no school's class names
    it, and otherwise belongs nowhere until the operator assigns it."""
    record = aliased(LearnerRecordRow)
    school = select(record.tenant_id).where(record.learner_id == learner).correlate_except(record).scalar_subquery()
    return or_(school == func.coalesce(class_tenant, PERSONAL),
               and_(school.is_(None), class_tenant.is_(None), ~_named_in_a_school(learner)))


def keeps_school() -> ColumnElement[bool]:
    """The rows a learner's deletion leaves: a sign-in's own id that the operator assigned to a school."""
    return and_(LearnerRecordRow.learner_id == LearnerRecordRow.external_id, LearnerRecordRow.tenant_id != PERSONAL)


def deletion_lock_key(learner_id: str) -> str:
    return f"learner-data-deletion:{learner_id}"


def _has_data(s: Session, learner_id: str) -> bool:
    tables = [t for name, t in Base.metadata.tables.items() if "learner_id" in t.c and name not in _NOT_DATA]
    return bool(s.scalar(select(or_(*(exists(select(literal(1)).where(t.c.learner_id == learner_id))
                                      for t in tables)))))


class SqlLearnerRecordRepository:
    def __init__(self, sessions: sessionmaker[Session], clock: Callable[[], datetime] = utcnow) -> None:
        self._sessions = sessions
        self._clock = clock

    def resolve(self, external_ids: Iterable[str], tenant_id: str | None) -> dict[str, str]:
        """The caller's learner records in their own school: record id -> the id their sign-in lists. An id whose
        existing data is not assigned to a school is left out. Reads only."""
        found: dict[str, str] = {}
        with self._sessions() as s:
            for external_id in sorted(set(external_ids)):
                record = self._resolve(s, external_id, tenant_id)
                if record is not None:
                    found[record] = external_id
        return found

    def _resolve(self, s: Session, external_id: str, tenant_id: str | None) -> str | None:
        if is_derived(external_id):  # a record id of ours, never a sign-in's
            return None
        school = school_of(tenant_id)
        own = s.scalar(select(LearnerRecordRow.learner_id).where(LearnerRecordRow.external_id == external_id,
                                                                 LearnerRecordRow.tenant_id == school))
        if own is not None:
            return own
        # Each statement may see more than the one before: another request can store the first record meanwhile.
        holder = self._holder(s, external_id)
        if holder is None and school == PERSONAL:
            return external_id if self._personal(s, external_id) else None
        if holder is None and _has_data(s, external_id):
            holder = self._holder(s, external_id)  # stored before its data, so a new record's is there by now
            if holder is None:  # from before records had schools: the operator decides whose
                return None
        return external_id if holder == school else derived_record_id(external_id, tenant_id)

    @staticmethod
    def _holder(s: Session, external_id: str) -> str | None:
        """The school whose record the sign-in's own id names; None while it has no row."""
        return s.scalar(select(LearnerRecordRow.tenant_id).where(LearnerRecordRow.learner_id == external_id))

    @staticmethod
    def _personal(s: Session, learner_id: str) -> bool:
        """Whether a learner without a record row counts as a personal record: no school's class names them."""
        return not s.scalar(select(_named_in_a_school(literal(learner_id))))

    def school(self, learner_id: str) -> str:
        """The school of a record, for what is stored per school (PERSONAL for none, and for data from before)."""
        with self._sessions() as s:
            row = s.get(LearnerRecordRow, learner_id)
        if row is None:  # a computed id without its row is being deleted: it shares nothing with anyone
            return learner_id if is_derived(learner_id) else PERSONAL
        return row.tenant_id

    def claim(self, learner_id: str, external_id: str, tenant_id: str | None) -> None:
        """Make the record this school's, or confirm that it is. RecordUnavailable when it is another's or may not be
        claimed. A school claims its computed id only, so two never claim the same one."""
        school = school_of(tenant_id)
        if self._is(learner_id, external_id, school):
            return
        try:
            with self._sessions.begin() as s:
                if is_derived(external_id):
                    raise RecordUnavailable()
                if learner_id != derived_record_id(external_id, tenant_id) and not (
                        school == PERSONAL and learner_id == external_id and self._personal(s, learner_id)):
                    raise RecordUnavailable()
                s.add(LearnerRecordRow(learner_id=learner_id, external_id=external_id, tenant_id=school,
                                       created_at=self._clock()))
        except IntegrityError:  # claimed meanwhile
            if not self._is(learner_id, external_id, school):
                raise RecordUnavailable() from None

    def confirm(self, learner_id: str, external_id: str, tenant_id: str | None) -> None:
        """After a write that needs no earlier data (a profile, a lesson request): store the record's row again when a
        deletion removed it between the claim and the write, so that no data is left without one. Nothing is stored
        when the deletion came last: it is serialised with this, as with every write for the learner. So the row is
        looked for under the lock: one seen before it may be about to go."""
        school = school_of(tenant_id)
        try:
            with self._sessions.begin() as s:
                if s.get_bind().dialect.name == "postgresql":
                    s.execute(text("SELECT pg_advisory_xact_lock_shared(hashtextextended(:key, 0))"),
                              {"key": deletion_lock_key(learner_id)})
                else:  # the first write takes the database's write lock
                    s.execute(update(LearnerRow).where(LearnerRow.learner_id == learner_id)
                              .values(version=LearnerRow.version))
                row = s.get(LearnerRecordRow, learner_id)
                if row is not None and (row.external_id, row.tenant_id) != (external_id, school):
                    raise RecordUnavailable()
                if row is None and _has_data(s, learner_id):
                    s.add(LearnerRecordRow(learner_id=learner_id, external_id=external_id, tenant_id=school,
                                           created_at=self._clock()))
        except IntegrityError:  # stored meanwhile, by another request or by the operator
            self._is(learner_id, external_id, school)

    def _is(self, learner_id: str, external_id: str, school: str) -> bool:
        """True: this school's record. False: nobody's yet. RecordUnavailable: another's."""
        with self._sessions() as s:
            row = s.get(LearnerRecordRow, learner_id)
            if row is None:
                return False
            if (row.external_id, row.tenant_id) != (external_id, school):
                raise RecordUnavailable()
            return True

    # --- the operator's assignment of existing data ------------------------------------------------------------------

    def counts(self) -> tuple[int, int, int]:
        """Records, the schools among them, and the personal ones."""
        with self._sessions() as s:
            by_school = dict(s.execute(select(LearnerRecordRow.tenant_id, func.count())
                                       .group_by(LearnerRecordRow.tenant_id)).all())
            return sum(by_school.values()), len(by_school.keys() - {PERSONAL}), by_school.get(PERSONAL, 0)

    def unassigned(self) -> dict[str, set[str]]:
        """Every learner with data and no record row, with the schools of the classes their data names (PERSONAL: an
        independent teacher's). A computed id is never listed: its school is in the id."""
        ids = union(*(select(t.c.learner_id) for name, t in Base.metadata.tables.items()
                      if "learner_id" in t.c and name not in _NOT_DATA)).subquery()
        with self._sessions() as s:
            found: dict[str, set[str]] = {i: set() for i in s.scalars(
                select(ids.c.learner_id).where(ids.c.learner_id.not_in(select(LearnerRecordRow.learner_id))))
                if not is_derived(i)}
            named = [select(r.learner_id, ClassRow.tenant_id).join(ClassRow, ClassRow.class_id == r.class_id)
                     for r in (ClassMemberRow, LessonReleaseRow, GradeOverrideRow)]
            named.append(select(AssignmentLearnerRow.learner_id, ClassRow.tenant_id)
                         .join(ClassAssignmentRow, ClassAssignmentRow.assignment_id == AssignmentLearnerRow.assignment_id)
                         .join(ClassRow, ClassRow.class_id == ClassAssignmentRow.class_id))
            for query in named:
                for learner_id, tenant_id in s.execute(query.distinct()):
                    if learner_id in found:
                        found[learner_id].add(school_of(tenant_id))
            return found

    def recorded(self) -> set[tuple[str, str]]:
        """(sign-in id, school) of every record: a person has one record per school."""
        with self._sessions() as s:
            return {(e, t) for e, t in s.execute(select(LearnerRecordRow.external_id, LearnerRecordRow.tenant_id))}

    def assign(self, assignments: dict[str, str]) -> int:
        """Record the schools of learners that have no record row, all or none (RecordUnavailable when one has a row by
        now, or has another record in that school). Returns how many."""
        try:
            with self._sessions.begin() as s:
                now = self._clock()
                for learner_id, school in sorted(assignments.items()):
                    s.add(LearnerRecordRow(learner_id=learner_id, external_id=learner_id, tenant_id=school,
                                           created_at=now))
        except IntegrityError:
            raise RecordUnavailable() from None
        return len(assignments)
