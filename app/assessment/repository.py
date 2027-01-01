"""Assessment store. `app/storage/repositories.py` implements it on SQL; the in-memory version serves unit tests.

Items and rubrics are immutable (the same id with different content is refused). An attempt and its grade are stored
together, once: the attempt id is unique, and the attempt number is assigned in the same write (per learner and
item, in order). Nothing is ever overwritten, so every attempt stays auditable.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from datetime import datetime
from typing import Protocol

from app.assessment.errors import AttemptExists, ItemConflict
from app.schemas.lease import Lease
from app.schemas.assessment import (
    AssessmentAttempt,
    AssessmentGrade,
    AssessmentItem,
    AssessmentRubric,
    AttemptOutcome,
    rubric_key,
)


class AssessmentRepository(Protocol):
    def save_item(self, item: AssessmentItem) -> bool:
        """True when stored now; False when the identical item exists; ItemConflict for different content."""
        ...

    def item(self, item_id: str) -> AssessmentItem | None: ...

    def items_for_lesson(self, lesson_ids: Iterable[str]) -> list[AssessmentItem]:
        """The items registered on any of these lessons (a lesson is addressed by its artifact or task id)."""
        ...

    def save_rubric(self, rubric: AssessmentRubric, school: str = "") -> bool:
        """Store the school's rubric (see `rubric_key`); as `save_item` otherwise."""
        ...

    def rubric(self, rubric_id: str, school: str = "") -> AssessmentRubric | None: ...

    def add_attempt(self, attempt: AssessmentAttempt, grade: AssessmentGrade,
                    fence: Lease | None = None) -> AssessmentAttempt:
        """Store both (the attempt number is assigned here); AttemptExists when the attempt id is taken. With `fence`,
        only while that task lease is current, checked in the same transaction (LeaseLost stores neither)."""
        ...

    def attempt(self, attempt_id: str) -> AssessmentAttempt | None: ...

    def attempts(self, item_id: str, learner_id: str) -> list[AssessmentAttempt]:
        """In attempt-number order."""
        ...

    def grade(self, grade_id: str) -> AssessmentGrade | None: ...

    def graded_attempts(self, learner_ids: Iterable[str]) -> list[tuple[AssessmentAttempt, AssessmentGrade]]:
        """Every attempt of these learners with its grade, by learner, item and attempt number (the teacher
        dashboard reads a class's roster at once)."""
        ...

    def complete(self, attempt_id: str, outcome: AttemptOutcome | None, at: datetime,
                 fence: Lease | None = None) -> AssessmentAttempt:
        """Mark the attempt's publication done (once; a second call keeps the first outcome). Fenced like
        `add_attempt`."""
        ...


class InMemoryAssessmentRepository:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, AssessmentItem] = {}
        self._rubrics: dict[str, AssessmentRubric] = {}
        self._attempts: dict[str, AssessmentAttempt] = {}
        self._grades: dict[str, AssessmentGrade] = {}

    @staticmethod
    def _save(table: dict, key: str, value) -> bool:
        current = table.get(key)
        if current is None:
            table[key] = value
            return True
        if current.content_hash() != value.content_hash():
            raise ItemConflict(f"{key} is already stored with different content")
        return False

    def save_item(self, item: AssessmentItem) -> bool:
        with self._lock:
            return self._save(self._items, item.assessment_item_id, item)

    def item(self, item_id: str) -> AssessmentItem | None:
        return self._items.get(item_id)

    def items_for_lesson(self, lesson_ids: Iterable[str]) -> list[AssessmentItem]:
        ids = set(lesson_ids)
        return sorted((i for i in self._items.values() if i.lesson_id in ids), key=lambda i: i.assessment_item_id)

    def save_rubric(self, rubric: AssessmentRubric, school: str = "") -> bool:
        with self._lock:
            return self._save(self._rubrics, rubric_key(rubric.rubric_id, school), rubric)

    def rubric(self, rubric_id: str, school: str = "") -> AssessmentRubric | None:
        return self._rubrics.get(rubric_key(rubric_id, school))

    def add_attempt(self, attempt: AssessmentAttempt, grade: AssessmentGrade,
                    fence: Lease | None = None) -> AssessmentAttempt:
        with self._lock:  # no task leases in memory: `fence` is accepted for the contract and not checked
            if attempt.attempt_id in self._attempts or grade.grade_id in self._grades:
                raise AttemptExists(attempt.attempt_id)
            number = 1 + sum(1 for a in self._attempts.values() if a.assessment_item_id == attempt.assessment_item_id
                             and a.learner_id == attempt.learner_id)
            stored = attempt.model_copy(update={"attempt_number": number})
            self._attempts[attempt.attempt_id] = stored
            self._grades[grade.grade_id] = grade
            return stored.model_copy(deep=True)

    def attempt(self, attempt_id: str) -> AssessmentAttempt | None:
        found = self._attempts.get(attempt_id)
        return found.model_copy(deep=True) if found else None

    def attempts(self, item_id: str, learner_id: str) -> list[AssessmentAttempt]:
        return sorted((a.model_copy(deep=True) for a in self._attempts.values()
                       if a.assessment_item_id == item_id and a.learner_id == learner_id),
                      key=lambda a: a.attempt_number)

    def grade(self, grade_id: str) -> AssessmentGrade | None:
        return self._grades.get(grade_id)

    def graded_attempts(self, learner_ids: Iterable[str]) -> list[tuple[AssessmentAttempt, AssessmentGrade]]:
        ids = set(learner_ids)
        found = sorted((a for a in self._attempts.values() if a.learner_id in ids),
                       key=lambda a: (a.learner_id, a.assessment_item_id, a.attempt_number))
        return [(a.model_copy(deep=True), self._grades[a.grade_id]) for a in found]

    def complete(self, attempt_id: str, outcome: AttemptOutcome | None, at: datetime,
                 fence: Lease | None = None) -> AssessmentAttempt:
        with self._lock:
            current = self._attempts[attempt_id]
            if current.completed_at is None:
                current = current.model_copy(update={"completed_at": at, "outcome": outcome})
                self._attempts[attempt_id] = current
            return current.model_copy(deep=True)
