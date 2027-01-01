"""Learner records and their schools, for the API's authorization boundary and for the operator.

`python -m app.services.learner_schools [--one-school] [--no-class SCHOOL] [--learner ID=SCHOOL ...] [--list] [--apply]`

Existing learners have no school recorded. Once a deployment has schools, a learner whose data was stored before that
is open to nobody until the operator assigns it, because the data does not say which school it was made for. Without
options the command counts what is unassigned. The options choose what to assign, and nothing is written without
`--apply`:

- `--one-school`: learners whose classes, now and in their history, are all of one school;
- `--no-class SCHOOL`: learners no class names (a deployment that always had one school);
- `--learner ID=SCHOOL`: one learner, decided by hand; an empty SCHOOL is a personal record.

An assignment is final and gives the school's teachers the learner's whole history. Learners of several schools are
only ever assigned by `--learner`. Learner ids may be personal data and are printed only with `--list`.

Exit codes: 0 done, 2 configuration or a refused assignment, 3 the database could not be used.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable

from app.schemas.learner_record import PERSONAL, RecordUnavailable, SchoolAssignments, UnassignedLearner
from app.storage.learner_records import SqlLearnerRecordRepository


class LearnerRecordService:
    def __init__(self, repository: SqlLearnerRecordRepository) -> None:
        self._repo = repository

    def resolve(self, external_ids: Iterable[str], tenant_id: str | None) -> dict[str, str]:
        """The caller's records in their own school: record id -> the learner id their sign-in lists."""
        return self._repo.resolve(external_ids, tenant_id)

    def claim(self, learner_id: str, external_id: str, tenant_id: str | None) -> None:
        """Before a change to the record: it is this school's from now on (RecordUnavailable when it cannot be)."""
        self._repo.claim(learner_id, external_id, tenant_id)

    # --- the operator -------------------------------------------------------------------------------------------------

    def unassigned(self) -> list[UnassignedLearner]:
        return [UnassignedLearner(learner_id=i, schools=sorted(s)) for i, s in sorted(self._repo.unassigned().items())]

    def assign(self, *, one_school: bool = False, no_class: str | None = None,
               learners: dict[str, str] | None = None, apply: bool = False) -> SchoolAssignments:
        found = self._repo.unassigned()
        chosen: dict[str, str] = {}
        for learner_id, schools in found.items():
            if one_school and len(schools) == 1:
                chosen[learner_id] = next(iter(schools))
            elif no_class is not None and not schools:
                chosen[learner_id] = no_class
        for learner_id, school in (learners or {}).items():
            if learner_id not in found:
                raise RecordUnavailable()
            chosen[learner_id] = school
        if apply and chosen:
            self._repo.assign(chosen)
        records, schools_, personal = self._repo.counts()
        left = [s for i, s in found.items() if not (apply and i in chosen)]
        return SchoolAssignments(
            records=records, schools=schools_, personal_records=personal,
            unassigned_no_class=sum(not s for s in left), unassigned_independent=sum(s == {PERSONAL} for s in left),
            unassigned_one_school=sum(len(s) == 1 and s != {PERSONAL} for s in left),
            unassigned_several=sum(len(s) > 1 for s in left), assigned_now=len(chosen), applied=apply)


def lines(r: SchoolAssignments) -> list[str]:
    return [
        f"learner records with a school set: {r.records} ({r.schools} schools, {r.personal_records} personal records)",
        "learners with data and no school set:",
        f"  no class names them: {r.unassigned_no_class}",
        f"  independent teachers' classes only: {r.unassigned_independent}",
        f"  one school: {r.unassigned_one_school}",
        f"  several schools, or a school and an independent teacher: {r.unassigned_several}",
        f"assigned: {r.assigned_now}" if r.applied else
        f"chosen by the options: {r.assigned_now} (nothing written; add --apply)",
    ]


def _learner(value: str) -> tuple[str, str]:
    learner_id, separator, school = value.rpartition("=")
    if not separator or not learner_id:
        raise argparse.ArgumentTypeError("expected ID=SCHOOL")
    return learner_id, school


def main(argv: list[str] | None = None) -> int:
    from app.config.routing import ConfigError
    from app.config.secrets import load_secret_files
    from app.config.settings import Settings
    from app.storage.db import create_db, dispose

    parser = argparse.ArgumentParser(description="Assign existing learners to their school.")
    parser.add_argument("--one-school", action="store_true", help="learners whose classes are all of one school")
    parser.add_argument("--no-class", metavar="SCHOOL", help="learners no class names")
    parser.add_argument("--learner", metavar="ID=SCHOOL", type=_learner, action="append", default=[])
    parser.add_argument("--list", action="store_true", help="list the unassigned learners (may be personal data)")
    parser.add_argument("--apply", action="store_true", help="write the assignments (final)")
    args = parser.parse_args(argv)
    try:
        load_secret_files()
        settings = Settings()
        sessions = create_db(settings.resolved_database_url, settings.resolved_database_schema)
    except (ConfigError, ValueError) as exc:
        print(f"PROBLEM: {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 - reported by type only: messages can carry the URL
        print(f"UNREACHABLE: the database could not be used ({type(exc).__name__})")
        return 3
    try:
        service = LearnerRecordService(SqlLearnerRecordRepository(sessions))
        if args.list:
            for learner in service.unassigned():
                print(f"{learner.learner_id}: {', '.join(s or '(independent)' for s in learner.schools) or '(no class)'}")
        print("\n".join(lines(service.assign(one_school=args.one_school, no_class=args.no_class,
                                             learners=dict(args.learner), apply=args.apply))))
        return 0
    except RecordUnavailable:
        print("PROBLEM: a --learner has no data, or has its school set already; nothing was written")
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"UNREACHABLE: the database could not be used ({type(exc).__name__})")
        return 3
    finally:
        dispose(sessions)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
