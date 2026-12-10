"""Publishing a teaching session's outbox when another publisher stored the same artifact first (issue #84).

Two publishers of one outbox (a request and a repeat, a replay, or the sweeper) can both read that an artifact has no
version yet and both insert version 1; the second insert is refused by the unique version. The refused publisher
counts that artifact as stored only when the stored version is proven to be exactly the outbox item's artifact (same
content, parents, type, media type, provider and metadata, and its object still stored). Anything else is still a
WriteConflict: that publish stops with the item and everything after it pending, as before this fix (what a later
retry does with it is unchanged).

Deterministic: the competing row is written right before the publisher's own insert (between its read of the
versions and its INSERT), so the refusal comes from the real unique index on this SQLite database. The same race
between two API processes on PostgreSQL is in tests/postgres/test_multi_replica_postgres.py.
"""

from __future__ import annotations

import hashlib

import pytest

from app.schemas.common import new_id
from app.schemas.lease import WriteConflict
from tests.integration.test_teaching_flow import start
from tests.integration.test_teaching_turn_lease import answer
from tests.teaching_fixtures import Env

TURN = "teaching_turn."


async def left_pending(env: Env, monkeypatch) -> str:
    """A session whose answer and reply are stored but whose outbox was never published (a crash after the write)."""
    sid = (await start(env)).session_id
    data = await answer(env, sid, "c1")

    async def crashed(session) -> None:
        return None
    monkeypatch.setattr(env.service, "_publish", crashed)
    await env.service.submit(sid, data)
    monkeypatch.undo()
    assert any(i.kind == "artifact" and i.payload["name"].startswith(TURN)
               for i in env.service.repository.pending_outbox(sid))
    return sid


class Competitor:
    """Wraps the artifact repository's insert: right before the first teaching-turn insert, another publisher's row
    for the same version is recorded (`change` makes it differ), so the real insert is refused."""

    def __init__(self, env: Env, monkeypatch, change: dict) -> None:
        self.artifacts = env.service._artifacts
        self.repo, self.store = self.artifacts._repo, self.artifacts._store
        self.change = change
        self.competing = None
        self.loser_uri: str | None = None
        real_add = self.repo.add

        def add(artifact, *args, **kwargs):
            if self.competing is None and artifact.name.startswith(TURN):
                self.loser_uri = artifact.uri
                other_id = new_id("art")
                content = self.store.get(artifact.uri)
                if "content" in change:
                    content = change["content"]
                uri = self.store.put(f"{artifact.task_id}/{artifact.name}/competing-{other_id}.json", content)
                fields = {k: v for k, v in change.items() if k not in ("content", "missing_object")}
                if "content" in change:
                    fields["content_hash"] = hashlib.sha256(content).hexdigest()
                self.competing = artifact.model_copy(update={"artifact_id": other_id, "uri": uri, **fields})
                real_add(self.competing)
                if change.get("missing_object"):
                    self.store.delete(uri)
            return real_add(artifact, *args, **kwargs)
        monkeypatch.setattr(self.repo, "add", add)


async def test_an_identical_artifact_stored_by_another_publisher_completes_the_outbox(teaching_env, monkeypatch):
    env = teaching_env
    sid = await left_pending(env, monkeypatch)
    race = Competitor(env, monkeypatch, {})
    assert await env.service.publish_pending(sid) is True  # no WriteConflict
    assert env.service.repository.pending_outbox(sid) == []
    task_id = race.competing.task_id
    rows = [a for a in env.service._artifacts.list_for_task(task_id) if a.name == race.competing.name]
    assert [a.artifact_id for a in rows] == [race.competing.artifact_id]  # the other publisher's row, once
    assert race.loser_uri != race.competing.uri and not race.store.exists(race.loser_uri)  # its own object went
    assert race.store.exists(race.competing.uri)
    # Every other teaching turn of the outbox was published after it.
    turns = {t.turn_id for t in env.service.turns(sid)}
    assert {f"{TURN}{t}" for t in turns} <= {a.name for a in env.service._artifacts.list_for_task(task_id)}


@pytest.mark.parametrize("change", [
    {"content": b'{"not": "this turn"}'},
    {"parent_ids": []},
    {"metadata": {"session_id": "another"}},
    {"provider": "someone-else"},
    {"missing_object": True},
], ids=["content", "parents", "metadata", "provider", "object-missing"])
async def test_a_different_artifact_under_the_same_version_is_still_a_conflict(teaching_env, monkeypatch, change):
    env = teaching_env
    sid = await left_pending(env, monkeypatch)
    before = [i.item_id for i in env.service.repository.pending_outbox(sid)]
    race = Competitor(env, monkeypatch, change)
    with pytest.raises(WriteConflict):
        await env.service.publish_pending(sid)
    pending = [i.item_id for i in env.service.repository.pending_outbox(sid)]
    refused = next(i for i in env.service.repository.pending_outbox(sid)
                   if i.kind == "artifact" and i.payload["name"] == race.competing.name)
    assert pending == before[before.index(refused.item_id):]  # it and everything after it stay pending
    assert not race.store.exists(race.loser_uri)  # the refused insert's own object is not left behind
    rows = [a for a in env.service._artifacts.list_for_task(race.competing.task_id) if a.name == race.competing.name]
    assert [a.artifact_id for a in rows] == [race.competing.artifact_id]  # nothing stored in its place


async def test_a_conflict_whose_identity_cannot_be_checked_is_still_the_conflict(teaching_env, monkeypatch):
    env = teaching_env
    sid = await left_pending(env, monkeypatch)
    before = [i.item_id for i in env.service.repository.pending_outbox(sid)]
    race = Competitor(env, monkeypatch, {})  # identical, but the check of it fails

    def unreachable(**fields):
        raise OSError("object store unreachable")
    monkeypatch.setattr(race.artifacts, "identical", unreachable)
    with pytest.raises(WriteConflict):
        await env.service.publish_pending(sid)
    refused = next(i for i in env.service.repository.pending_outbox(sid)
                   if i.kind == "artifact" and i.payload["name"] == race.competing.name)
    assert [i.item_id for i in env.service.repository.pending_outbox(sid)] == before[before.index(refused.item_id):]
