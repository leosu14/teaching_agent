"""The identity inventory: what a database holds about people before anything is linked to accounts. Counts only, but
for the ids listed on request; never a name, an email field or learning content."""

from __future__ import annotations

from pydantic import Field

from app.schemas.common import Schema


class IdSource(Schema):
    """One place that stores a person's id. `missing`: this (older) schema does not have the table."""

    source: str  # table.column, or table.body.field for an id inside a JSON body
    rows: int = 0  # rows with an id
    distinct_ids: int = 0
    unreadable: int = 0  # JSON bodies without a readable value
    missing: bool = False


class LearnerRelations(Schema):
    """Every learner id found outside the spend ledger, counted once, by the classes it is in now."""

    total: int = 0
    no_class: int = 0
    classes_without_tenant: int = 0
    one_tenant: int = 0
    several_tenants: int = 0
    tenant_and_no_tenant: int = 0
    without_profile: int = 0  # an id some table names, with no `learners` row
    only_in_spend_ledger: int = 0  # not in `total`: the ledger is kept when a learner is deleted


class UserLearnerPairs(Schema):
    """The (user id, learner id) pairs of stored tasks: who asked for work for whom. Never a proof of ownership."""

    distinct_pairs: int = 0
    same_id: int = 0
    different_id: int = 0
    learners_with_several_users: int = 0


class ListedIds(Schema):
    """With --show-ids only."""

    tenants: list[str] = Field(default_factory=list)
    learners_in_several_tenants: list[str] = Field(default_factory=list)
    learners_in_tenant_and_no_tenant: list[str] = Field(default_factory=list)
    teachers_in_several_tenants: list[str] = Field(default_factory=list)
    reserved_ids: list[str] = Field(default_factory=list)


class IdentityInventory(Schema):
    dialect: str
    revision: str | None = None  # the schema revision; None for a database that is not under migrations
    account_tables: dict[str, int | None]  # rows; None when the table is not there yet
    user_sources: list[IdSource]
    learner_sources: list[IdSource]
    distinct_users: int
    distinct_teachers: int
    ids_both_user_and_learner: int
    reserved_ids: int  # built-in ids (RESERVED_IDS) in use, which are nobody's
    classes: int
    classes_without_tenant: int
    tenants: int
    teachers_in_several_tenants: int
    learners: LearnerRelations
    pairs: UserLearnerPairs
    ids: ListedIds | None = None


# Ids the application itself writes when no person is named (app/schemas/learning_cycle.py, app/schemas/production.py).
RESERVED_IDS = frozenset({"anonymous", "production"})
