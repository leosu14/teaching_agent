"""The identity inventory: `python -m app.services.identity_inventory [--json] [--show-ids]`.

What the database configured by TA_DATABASE_URL holds about people today: which ids stand for users, teachers and
learners, how learners relate to classes and tenants, and which cases are ambiguous. It is read before any stored
record is linked to an account, and it links, guesses and changes nothing (app/storage/inventory.py: a connection the
database keeps read-only). It runs on a database that has not been migrated yet.

It prints counts. Ids can be personal (some sign-in providers use an email address), so the few needed to settle the
ambiguous cases are listed only with `--show-ids`. Names, answers and lessons are never printed.

Exit codes: 0 done, 2 configuration problem or not this application's database, 3 the database could not be read.
"""

from __future__ import annotations

import argparse

from app.config.routing import ConfigError
from app.schemas.inventory import IdentityInventory, IdSource
from app.storage.inventory import NotAnApplicationDatabase, take_inventory


def _source(s: IdSource) -> str:
    if s.missing:
        return f"  {s.source}: no such table yet"
    unreadable = f", {s.unreadable} without a readable id" if s.unreadable else ""
    return f"  {s.source}: {s.distinct_ids} ids in {s.rows} rows{unreadable}"


def lines(inv: IdentityInventory) -> list[str]:
    learners, pairs = inv.learners, inv.pairs
    out = [
        "Identity inventory (read-only; nothing was changed)",
        f"database: {inv.dialect}, schema revision {inv.revision or 'none (not under migrations)'}",
        "",
        "Account tables",
        *(f"  {t}: {'not there yet' if n is None else f'{n} rows'}" for t, n in inv.account_tables.items()),
        "",
        f"User ids in existing data: {inv.distinct_users} distinct",
        *map(_source, inv.user_sources),
        f"  also used as a learner id: {inv.ids_both_user_and_learner}",
        f"  built-in ids that are nobody's (anonymous, production): {inv.reserved_ids}",
        "",
        f"Learner ids in existing data: {learners.total} distinct",
        *map(_source, inv.learner_sources),
        f"  without a learner profile: {learners.without_profile}",
        f"  only in the spend ledger, which outlives a deleted learner (not counted above or below): "
        f"{learners.only_in_spend_ledger}",
        "",
        f"Classes: {inv.classes} ({inv.classes_without_tenant} without a tenant), of {inv.distinct_teachers} teachers "
        f"and {inv.tenants} tenants",
        f"  teachers with classes in more than one tenant, or with and without one: {inv.teachers_in_several_tenants}",
        "",
        "Learners by their classes now (each counted once)",
        f"  in no class: {learners.no_class}",
        f"  only in classes without a tenant: {learners.classes_without_tenant}",
        f"  in one tenant: {learners.one_tenant}",
        f"  in several tenants: {learners.several_tenants}",
        f"  in one tenant and in classes without one: {learners.tenant_and_no_tenant}",
        "",
        "Who asked for lessons for whom (tasks; this is not proof of who owns the learner's data)",
        f"  user and learner pairs: {pairs.distinct_pairs} ({pairs.same_id} with the same id, {pairs.different_id} "
        "with different ids)",
        f"  learners several users asked for: {pairs.learners_with_several_users}",
    ]
    if shared := learners.several_tenants + learners.tenant_and_no_tenant:
        out += ["", f"WARNING: {shared} learners are in classes of more than one tenant, or of a tenant and of an "
                    "independent teacher. Decide the school of each by hand (python -m app.services.learner_schools)."]
    if inv.ids is not None:
        out += ["", "Ids (may be personal data: do not share this output)"]
        out += [f"  {name.replace('_', ' ')}: {', '.join(ids) or 'none'}" for name, ids in inv.ids.model_dump().items()]
    return out


def main(argv: list[str] | None = None) -> int:
    from app.config.secrets import load_secret_files
    from app.config.settings import Settings

    parser = argparse.ArgumentParser(description="Report the identities in the existing data. Changes nothing.")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--show-ids", action="store_true",
                        help="also list the tenants and the ids of the ambiguous cases (may be personal data)")
    args = parser.parse_args(argv)
    try:
        load_secret_files()
        url = Settings().resolved_database_url
    except (ConfigError, ValueError) as exc:
        print(f"PROBLEM: {exc}")
        return 2
    try:
        inventory = take_inventory(url, show_ids=args.show_ids)
    except NotAnApplicationDatabase as exc:
        print(f"PROBLEM: {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 - reported by type only: messages can carry the URL
        print(f"UNREACHABLE: the database could not be read ({type(exc).__name__})")
        return 3
    print(inventory.model_dump_json(indent=2) if args.json else "\n".join(lines(inventory)))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
