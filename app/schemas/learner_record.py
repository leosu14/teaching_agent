"""Which school a learner record belongs to.

Everything stored about a learner hangs on one learner id, so a school is kept apart by giving each learner record
exactly one school: the tenant of the sign-in that made it, or none (a personal record, which independent teachers
share). A person in two schools has two records with two ids. The ids a sign-in lists (`external_id`) are turned into
the record of the caller's own school before any access check.

No id ever passes from one school to another, so a check made for a school holds however long the request takes: a
school's new record has an id computed from the school and the sign-in's id, and the sign-in's id itself names the
personal record, or the record the operator gave to one school (app/services/learner_schools.py)."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

from pydantic import Field

from app.schemas.common import Schema

PERSONAL = ""  # the stored tenant of a record that belongs to no school
_DERIVED = re.compile(r"lrn_[0-9a-f]{32}")


def school_of(tenant_id: str | None) -> str:
    return tenant_id or PERSONAL


def derived_record_id(external_id: str, tenant_id: str | None) -> str:
    """The record id of a person in a school (or of their personal record, when their own id names a school's). Computed,
    so a read can name the record before anything of it is stored."""
    digest = hashlib.sha256(json.dumps([school_of(tenant_id), external_id]).encode()).hexdigest()
    return f"lrn_{digest[:32]}"


def is_derived(learner_id: str) -> bool:
    return _DERIVED.fullmatch(learner_id) is not None


class LearnerRecord(Schema):
    learner_id: str
    external_id: str
    tenant_id: str  # PERSONAL: no school
    created_at: datetime


class RecordUnavailable(Exception):
    """The learner record belongs to another school, or existing data has not been assigned to one: for the caller, not
    found."""

    def __init__(self) -> None:
        super().__init__("not found")


class SchoolAssignments(Schema):
    """Counts for the operator. `unassigned_*`: learners with data and no record row, by the classes their data names
    (the rosters now, and the classes of their lesson reviews, grade overrides and assignments)."""

    records: int = 0
    schools: int = 0
    personal_records: int = 0
    unassigned_no_class: int = 0
    unassigned_independent: int = 0
    unassigned_one_school: int = 0
    unassigned_several: int = 0  # several schools, or a school and an independent teacher: the operator decides
    assigned_now: int = 0
    targets: list[str] = Field(default_factory=list)  # the schools those are assigned to
    applied: bool = False


class UnassignedLearner(Schema):
    learner_id: str
    schools: list[str] = Field(default_factory=list)
