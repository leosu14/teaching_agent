"""The identity inventory reports counts, writes nothing and runs on a database from before the account tables."""

from __future__ import annotations

import json

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from app.services.identity_inventory import lines, main
from app.storage.db import create_db, dispose
from app.storage.inventory import read_only, take_inventory
from app.storage.migrate import alembic_config, upgrade
from tests.identity_fixtures import ACCOUNT_TABLES, add_existing_people, contents


@pytest.fixture
def before_0009(tmp_path) -> str:
    """A database at the previous revision, with people in it."""
    url = f"sqlite:///{tmp_path / 'old db.sqlite'}"
    command.upgrade(alembic_config(url), "0008_spend_idempotency_index")
    engine = create_engine(url)
    with engine.begin() as conn:
        add_existing_people(conn)
    engine.dispose()
    return url


def snapshot(url: str) -> dict:
    engine = create_engine(url)
    with engine.connect() as conn:
        found = contents(conn)
    engine.dispose()
    return found


def test_the_counts(before_0009) -> None:
    inv = take_inventory(before_0009)
    assert inv.revision == "0008_spend_idempotency_index" and set(inv.account_tables.values()) == {None}
    users = {s.source: (s.rows, s.distinct_ids, s.unreadable) for s in inv.user_sources}
    assert users["tasks.user_id"] == (5, 4, 0) and users["classes.teacher_id"] == (4, 3, 0)
    assert users["learning_cycles.body.user_id"] == (1, 1, 1)
    # both, parent, one, production; teach-a, teach-b, solo; anonymous
    assert (inv.distinct_users, inv.distinct_teachers, inv.ids_both_user_and_learner, inv.reserved_ids) == (8, 3, 2, 2)
    assert (inv.classes, inv.classes_without_tenant, inv.tenants, inv.teachers_in_several_tenants) == (4, 1, 2, 1)
    of = inv.learners
    assert (of.total, of.no_class, of.classes_without_tenant, of.one_tenant, of.several_tenants,
            of.tenant_and_no_tenant, of.without_profile) == (6, 2, 1, 1, 1, 1, 1)
    assert of.total == (of.no_class + of.classes_without_tenant + of.one_tenant + of.several_tenants
                        + of.tenant_and_no_tenant)
    assert of.only_in_spend_ledger == 1  # a deleted learner's kept spend
    p = inv.pairs
    assert (p.distinct_pairs, p.same_id, p.different_id, p.learners_with_several_users) == (4, 2, 2, 1)
    assert inv.ids is None


def test_it_writes_nothing_and_its_connection_cannot(before_0009, tmp_path) -> None:
    before = snapshot(before_0009)
    file = (tmp_path / "old db.sqlite").read_bytes()
    take_inventory(before_0009, show_ids=True)
    assert (tmp_path / "old db.sqlite").read_bytes() == file and snapshot(before_0009) == before
    with read_only(before_0009) as conn, pytest.raises(OperationalError, match="readonly"):
        conn.execute(text("DELETE FROM learners"))


def run(monkeypatch, capsys, url: str, *args: str) -> tuple[int, str]:
    monkeypatch.setenv("TA_DATABASE_URL", url)
    code = main(list(args))
    return code, capsys.readouterr().out


def test_the_command_prints_no_id_name_or_content_unless_asked(before_0009, monkeypatch, capsys) -> None:
    code, out = run(monkeypatch, capsys, before_0009)
    assert code == 0 and "WARNING: 2 learners are in classes of more than one tenant" in out
    assert "Secret" not in out and "secret" not in out
    for some_id in ("teach-a", "school-a", "parent", "ghost"):
        assert some_id not in out
    code, out = run(monkeypatch, capsys, before_0009, "--show-ids", "--json")
    report = json.loads(out)
    assert code == 0 and "Secret" not in out and "secret" not in out
    assert report["ids"] == {"tenants": ["school-a", "school-b"], "learners_in_several_tenants": ["both"],
                             "learners_in_tenant_and_no_tenant": ["mix"], "teachers_in_several_tenants": ["solo"],
                             "reserved_ids": ["anonymous", "production"]}


def test_it_runs_on_a_migrated_and_on_an_unversioned_database(tmp_path) -> None:
    migrated, created = (f"sqlite:///{tmp_path / n}.sqlite" for n in ("migrated", "created"))
    upgrade(migrated)
    dispose(create_db(created))
    for url in (migrated, created):
        inv = take_inventory(url)
        assert inv.account_tables == dict.fromkeys(ACCOUNT_TABLES, 0) and inv.learners.total == 0
        assert not any("WARNING" in line for line in lines(inv))
    assert take_inventory(created).revision is None


def test_a_missing_or_foreign_database_is_reported_and_never_created(tmp_path, monkeypatch, capsys) -> None:
    code, out = run(monkeypatch, capsys, f"sqlite:///{tmp_path / 'none.sqlite'}")
    assert code == 3 and "UNREACHABLE" in out and str(tmp_path) not in out
    assert not (tmp_path / "none.sqlite").exists()
    engine = create_engine(f"sqlite:///{tmp_path / 'other.sqlite'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE other (x INTEGER)"))
    engine.dispose()
    code, out = run(monkeypatch, capsys, f"sqlite:///{tmp_path / 'other.sqlite'}")
    assert code == 2 and "not a teaching agent database" in out


@pytest.mark.parametrize("form", ["sqlite:///{0}/none.db?timeout=5", "sqlite:///{0}/a#b.db", "sqlite:///{0}/a%23b.db",
                                  "sqlite+pysqlite:///{0}/none.db", "sqlite:///file:{0}/none.db?uri=true"])
def test_no_form_of_url_creates_a_missing_file(tmp_path, form) -> None:
    with pytest.raises(OperationalError, match="unable to open"):
        take_inventory(form.format(tmp_path))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("form", ["sqlite:///{0}?timeout=5", "sqlite+pysqlite:///{0}", "sqlite:///file:{0}?uri=true"])
def test_every_form_of_url_reads_the_file_the_app_uses_without_touching_it(before_0009, tmp_path, form) -> None:
    file = tmp_path / ("plain.db" if "uri=true" in form else "a#b.db")  # `#` ends the name in a URI
    (tmp_path / "old db.sqlite").rename(file)
    before = file.read_bytes()
    assert take_inventory(form.format(file)).learners.total == 6
    assert file.read_bytes() == before and [p.name for p in tmp_path.iterdir()] == [file.name]
