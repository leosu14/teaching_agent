"""A small database of existing people, for the identity migration and inventory tests (SQLite and PostgreSQL)."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import insert, select
from sqlalchemy.engine import Connection

from app.storage.orm import Base

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
ACCOUNT_TABLES = ("users", "user_identities", "user_roles", "teacher_profiles", "student_profiles",
                  "user_preferences")
NEW_TABLES = (*ACCOUNT_TABLES, "learner_records")  # since revision 0008, which the tests start from
T = Base.metadata.tables


def add_existing_people(conn: Connection) -> None:
    """Learners: `both` in two schools, `mix` in a school and with an independent teacher, `one` in one school, `ind`
    with the independent teacher, `alone` in no class, `ghost` named by a goal only. `parent` asks for `one`."""
    for learner in ("both", "mix", "one", "ind", "alone"):
        conn.execute(insert(T["learners"]).values(learner_id=learner, updated_at=NOW, version=3, body=json.dumps(
            {"display_name": f"Secret Name {learner}"})))
    conn.execute(insert(T["learning_goals"]).values(goal_id="g", learner_id="ghost", domain="d", status="ACTIVE",
                                                    body="{}"))
    spend = {c.name: "x" if c.type.python_type is str else 1 for c in T["spend_entries"].c if not c.nullable}
    conn.execute(insert(T["spend_entries"]).values({**spend, "learner_id": "deleted", "created_at": NOW}))
    for i, (user, learner) in enumerate((("both", "both"), ("both", "both"), ("parent", "one"), ("one", "one"),
                                         ("production", "alone"))):
        conn.execute(insert(T["tasks"]).values(task_id=f"t{i}", user_id=user, learner_id=learner, status="COMPLETED",
                                               created_at=NOW, updated_at=NOW, body='{"request": "secret lesson"}'))
    for class_id, teacher, tenant in (("a", "teach-a", "school-a"), ("b", "teach-b", "school-b"), ("i", "solo", None),
                                      ("a2", "solo", "school-a")):
        conn.execute(insert(T["classes"]).values(class_id=class_id, teacher_id=teacher, tenant_id=tenant,
                                                 name="Secret Class", join_code_hash=class_id, created_at=NOW))
    for class_id, learner in (("a", "both"), ("b", "both"), ("a", "mix"), ("i", "mix"), ("a", "one"), ("a2", "one"),
                              ("i", "ind")):
        conn.execute(insert(T["class_members"]).values(class_id=class_id, learner_id=learner, joined_at=NOW))
    for cycle, body in (("c1", '{"user_id": "anonymous"}'), ("c2", "not json")):
        conn.execute(insert(T["learning_cycles"]).values(cycle_id=cycle, learner_id="alone", status="COMPLETED",
                                                         version=1, created_at=NOW, body=body))


def contents(conn: Connection, *, without: tuple[str, ...] = ()) -> dict[str, list]:
    """Every row of every table there is, for comparing a database before and after."""
    from sqlalchemy import inspect

    present = set(inspect(conn).get_table_names())
    return {name: sorted((tuple(r) for r in conn.execute(select(table))), key=repr)
            for name, table in T.items() if name in present and name not in without}
