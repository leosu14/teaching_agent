"""The identity inventory's queries. Strictly read-only, on a connection of its own that the database itself holds to
that: a READ ONLY, REPEATABLE READ transaction on PostgreSQL (one consistent snapshot), a `mode=ro` connection with
`query_only` on SQLite (a missing file is an error, never created). It creates and requires no table or revision, so it
runs on a database from before the account tables too, and it selects only the columns it names."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.schemas.inventory import (
    RESERVED_IDS,
    IdentityInventory,
    IdSource,
    LearnerRelations,
    ListedIds,
    UserLearnerPairs,
)
from app.storage.orm import Base

ACCOUNT_TABLES = ("users", "user_identities", "user_roles", "teacher_profiles", "student_profiles",
                  "user_preferences")
# Where a person's id is stored as a user or a teacher. (table, column) or (table, a field of the JSON body).
USER_COLUMNS = (("tasks", "user_id"), ("classes", "teacher_id"), ("lesson_releases", "decided_by"))
USER_BODY_FIELDS = (("learning_cycles", "user_id"), ("class_assignments", "created_by"),
                    ("grade_overrides", "teacher_id"))
SPEND_LEDGER = "spend_entries"  # keeps a deleted learner's id
REQUIRED_TABLES = ("tasks", "learners", "classes", "class_members")


class NotAnApplicationDatabase(Exception):
    def __init__(self, missing: list[str]) -> None:
        super().__init__(f"this is not a teaching agent database: it has no {', '.join(missing)}")


@contextmanager
def read_only(url: str) -> Iterator[Connection]:
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        name = parsed.database or ""
        path = name if name.startswith("file:") else f"file:{quote(str(Path(name).absolute()))}"
        uri = f"{path}{'&' if '?' in path else '?'}mode=ro"
        # Connected here, not through a URL: SQLAlchemy would decode the quoted path and could lose `mode=ro`.
        engine = create_engine("sqlite://", poolclass=NullPool, creator=lambda: sqlite3.connect(uri, uri=True))
    else:
        engine = create_engine(url)
    try:
        with engine.connect() as conn:
            if engine.dialect.name == "postgresql":
                conn = conn.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
            else:
                conn.execute(text("PRAGMA query_only=ON"))
            yield conn
            conn.rollback()
    finally:
        engine.dispose()


@contextmanager
def read_only_sessions(url: str, *tables: str) -> Iterator[sessionmaker[Session]]:
    """Sessions on a read-only connection; NotAnApplicationDatabase unless it has the required tables and `tables`."""
    with read_only(url) as conn:
        present = set(inspect(conn).get_table_names())
        if missing := [t for t in (*REQUIRED_TABLES, *tables) if t not in present]:
            raise NotAnApplicationDatabase(missing)
        yield sessionmaker(conn)


def take_inventory(url: str, *, show_ids: bool = False) -> IdentityInventory:
    with read_only(url) as conn:
        return _Reader(conn).inventory(show_ids)


class _Reader:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn
        self.present = set(inspect(conn).get_table_names())
        if missing := [t for t in REQUIRED_TABLES if t not in self.present]:
            raise NotAnApplicationDatabase(missing)

    @staticmethod
    def _table(name: str):
        return Base.metadata.tables[name]

    def _column(self, table: str, column: str) -> tuple[IdSource, set[str]]:
        source = f"{table}.{column}"
        if table not in self.present:
            return IdSource(source=source, missing=True), set()
        col = self._table(table).c[column]
        found = {value: n for value, n in self.conn.execute(
            select(col, func.count()).where(col.is_not(None)).group_by(col))}
        return IdSource(source=source, rows=sum(found.values()), distinct_ids=len(found)), set(found)

    def _body_field(self, table: str, field: str) -> tuple[IdSource, set[str]]:
        source = f"{table}.body.{field}"
        if table not in self.present:
            return IdSource(source=source, missing=True), set()
        ids: set[str] = set()
        rows = unreadable = 0
        bodies = select(self._table(table).c.body).execution_options(yield_per=200)
        for body in self.conn.execute(bodies).scalars():
            try:
                value = json.loads(body).get(field)
            except (ValueError, TypeError, AttributeError):
                value = None
            if isinstance(value, str) and value:
                rows += 1
                ids.add(value)
            else:
                unreadable += 1
        return IdSource(source=source, rows=rows, distinct_ids=len(ids), unreadable=unreadable), ids

    def _learner_tables(self) -> list[str]:
        return [name for name, table in Base.metadata.tables.items() if "learner_id" in table.c]

    def inventory(self, show_ids: bool) -> IdentityInventory:
        users = [self._column(*c) for c in USER_COLUMNS] + [self._body_field(*f) for f in USER_BODY_FIELDS]
        learners = [self._column(t, "learner_id") for t in self._learner_tables()]
        user_ids = set().union(*(ids for _, ids in users))
        ledger = f"{SPEND_LEDGER}.learner_id"
        learner_ids = set().union(*(ids for s, ids in learners if s.source != ledger))
        in_ledger = set().union(*(ids for s, ids in learners if s.source == ledger))
        profiles = self._column("learners", "learner_id")[1]

        classes = self._table("classes")
        class_rows = self.conn.execute(select(classes.c.teacher_id, classes.c.tenant_id)).all()
        teacher_tenants: dict[str, set[str | None]] = defaultdict(set)
        for teacher, tenant in class_rows:
            teacher_tenants[teacher].add(tenant)
        tenants = {t for _, t in class_rows if t is not None}

        members = self._table("class_members")
        learner_tenants: dict[str, set[str | None]] = defaultdict(set)
        for learner, tenant in self.conn.execute(select(members.c.learner_id, classes.c.tenant_id).distinct().join(
                classes, classes.c.class_id == members.c.class_id)):
            learner_tenants[learner].add(tenant)
        several = sorted(i for i, t in learner_tenants.items() if len(t - {None}) > 1)
        mixed = sorted(i for i, t in learner_tenants.items() if None in t and len(t) == 2)

        tasks = self._table("tasks")
        pairs = self.conn.execute(select(tasks.c.user_id, tasks.c.learner_id).distinct()).all()
        users_of: dict[str, set[str]] = defaultdict(set)
        for user, learner in pairs:
            users_of[learner].add(user)

        reserved = sorted((user_ids | learner_ids) & RESERVED_IDS)
        wide_teachers = sorted(i for i, t in teacher_tenants.items() if len(t) > 1)
        return IdentityInventory(
            dialect=self.conn.dialect.name,
            revision=MigrationContext.configure(self.conn).get_current_revision(),
            account_tables={t: self._count(t) for t in ACCOUNT_TABLES},
            user_sources=[s for s, _ in users], learner_sources=[s for s, _ in learners],
            distinct_users=len(user_ids), distinct_teachers=len(teacher_tenants),
            ids_both_user_and_learner=len(user_ids & learner_ids), reserved_ids=len(reserved),
            classes=len(class_rows), classes_without_tenant=sum(t is None for _, t in class_rows),
            tenants=len(tenants), teachers_in_several_tenants=len(wide_teachers),
            learners=LearnerRelations(
                total=len(learner_ids), no_class=len(learner_ids - set(learner_tenants)),
                classes_without_tenant=sum(t == {None} for t in learner_tenants.values()),
                one_tenant=sum(len(t) == 1 and None not in t for t in learner_tenants.values()),
                several_tenants=len(several), tenant_and_no_tenant=len(mixed),
                without_profile=len(learner_ids - profiles),
                only_in_spend_ledger=len(in_ledger - learner_ids)),
            pairs=UserLearnerPairs(
                distinct_pairs=len(pairs), same_id=sum(u == i for u, i in pairs),
                different_id=sum(u != i for u, i in pairs),
                learners_with_several_users=sum(len(u) > 1 for u in users_of.values())),
            ids=ListedIds(tenants=sorted(tenants), learners_in_several_tenants=several,
                          learners_in_tenant_and_no_tenant=mixed, teachers_in_several_tenants=wide_teachers,
                          reserved_ids=reserved) if show_ids else None)

    def _count(self, table: str) -> int | None:
        if table not in self.present:
            return None
        return self.conn.execute(select(func.count()).select_from(self._table(table))).scalar_one()
