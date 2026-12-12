"""Artifact service: versioning, content-hash deduplication and the artifact dependency graph.

Media objects (images, audio, presentations, video) are content-addressed: `put_object` stores identical bytes once, and any number of
artifacts can point at the same object.
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
from pathlib import Path
from typing import BinaryIO, Protocol

from app.observability.scope import ExecutionScope
from app.schemas.artifact import Artifact, ArtifactDraft, ArtifactType, StoredArtifacts, StoredObject
from app.schemas.common import new_id
from app.schemas.events import EventType
from app.schemas.lease import LearnerDataGone, Lease, LeaseLost, WriteConflict, learner_guard, write_fence
from app.utils.object_uri import is_object_uri, key_of

logger = logging.getLogger(__name__)

EXTENSIONS = {
    "application/json": ".json",
    "text/markdown": ".md",
    "text/plain": ".txt",
    "image/svg+xml": ".svg",
    "audio/wav": ".wav",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "video/mp4": ".mp4",
    "text/vtt": ".vtt",
    "video/x-msvideo": ".avi",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
}
CHUNK = 1 << 20


class ArtifactRepository(Protocol):
    def add(self, artifact: Artifact, fence: Lease | None = None, **kwargs) -> None: ...

    def get(self, artifact_id: str) -> Artifact: ...

    def list_for_task(self, task_id: str) -> list[Artifact]: ...

    def latest(self, task_id: str, name: str) -> Artifact | None: ...


class ObjectStore(Protocol):
    def put(self, key: str, data: bytes) -> str: ...

    def put_if_absent(self, key: str, data: bytes) -> tuple[str, bool]: ...

    def put_file_if_absent(self, key: str, source: Path) -> tuple[str, bool]: ...

    def get(self, uri: str) -> bytes: ...

    def get_key(self, key: str) -> bytes | None: ...

    def open(self, uri: str) -> BinaryIO: ...

    def exists(self, uri: str) -> bool: ...

    def delete(self, uri: str) -> None: ...


class ArtifactGraphError(ValueError):
    pass


class ArtifactService:
    def __init__(self, repository: ArtifactRepository, store: ObjectStore) -> None:
        self._repo = repository
        self._store = store

    def store(
        self,
        *,
        task_id: str,
        name: str,
        type: ArtifactType,
        media_type: str,
        content: bytes,
        provider: str,
        parent_ids: list[str],
        metadata: dict,
        scope: ExecutionScope,
    ) -> Artifact:
        digest = hashlib.sha256(content).hexdigest()
        reused = self._reusable(task_id, name, digest, parent_ids)
        if reused is not None:
            return reused
        latest = self._repo.latest(task_id, name)
        version = latest.version + 1 if latest else 1
        # Never overwrite an object: when another writer already put this version's key (a worker that lost its lease,
        # whose row is then refused, or a concurrent one), this artifact gets a key of its own.
        artifact_id = new_id("art")
        uri, created = self._store.put_if_absent(f"{task_id}/{name}/v{version}{_extension(media_type)}", content)
        if not created:
            uri = self._store.put(f"{task_id}/{name}/v{version}-{artifact_id}{_extension(media_type)}", content)
        try:
            return self._add(Artifact(
                artifact_id=artifact_id, task_id=task_id, type=type, name=name, uri=uri, media_type=media_type,
                content_hash=digest, size_bytes=len(content), version=version, provider=provider,
                parent_ids=parent_ids, metadata=metadata,
            ), scope)
        except (LeaseLost, LearnerDataGone):
            # The row was refused (a worker that lost its lease, or a learner deleted meanwhile): the object this call
            # wrote is under a key of its own that no row will ever point at, so it goes too. Otherwise a deletion
            # that ran between the put and the row could not find it, and it would keep the content.
            self._store.delete(uri)
            raise
        except WriteConflict:
            # Another writer recorded this version first (issue #84). The object this call wrote is under a key that
            # only this call created (the version's key when its put created it, else one named by this call's own
            # artifact id), and the row that won points at its own object: this one is unreferenced, so it goes.
            # The refused insert's transaction is already rolled back (`add` runs it in its own `begin()`).
            try:
                winner = self._repo.latest(task_id, name)
                if winner is None or winner.uri != uri:
                    self._store.delete(uri)
            except Exception:  # noqa: BLE001 - the conflict is raised; a failed cleanup only leaves the object
                logger.warning("artifact %s/%s: removing the refused version's object failed", task_id, name,
                               exc_info=True)
            raise

    def identical(self, *, task_id: str, name: str, type: ArtifactType, media_type: str, content: bytes,
                  provider: str, parent_ids: list[str], metadata: dict) -> Artifact | None:
        """The latest stored version of `name` when it is proven to be exactly this artifact: the same content (sha256),
        parents, type, media type, provider and metadata, and its object still stored. None otherwise (no version,
        any field differs, or the object is gone). A read only: it stores nothing (issue #84)."""
        latest = self._repo.latest(task_id, name)
        if latest is None:
            return None
        if (latest.content_hash == hashlib.sha256(content).hexdigest()
                and sorted(latest.parent_ids) == sorted(parent_ids)
                and latest.type == type
                and latest.media_type == media_type
                and latest.provider == provider
                and latest.metadata == metadata
                and self._store.exists(latest.uri)):
            return latest
        return None

    def put_object(self, content: bytes, media_type: str, *, owner: str | None = None) -> StoredObject:
        """Store bytes content-addressed by their sha256. Identical content is written once and reused.

        The object is shared by everyone who stores the same bytes, so the owner (the task being executed, by default)
        first records its hold on it (`SqlArtifactRepository.hold`, under the object's lock), and only then puts it. A
        learner's data deletion deletes a shared object only when no hold or artifact row of anyone else points at it,
        under the same lock: it either sees this hold and keeps the object, or deleted it before the hold, and the put
        below writes it afresh."""
        digest = hashlib.sha256(content).hexdigest()
        key = f"objects/sha256/{digest[:2]}/{digest}{_extension(media_type)}"
        self._hold(key, owner)
        uri, created = self._store.put_if_absent(key, content)
        return StoredObject(uri=uri, checksum=digest, media_type=media_type, size_bytes=len(content),
                            reused=not created, key=key)

    def put_object_file(self, path: Path, media_type: str, *, owner: str | None = None) -> StoredObject:
        """`put_object` for a file on disk: hashed and copied in chunks, never read into memory whole."""
        digest = file_sha256(path)
        key = f"objects/sha256/{digest[:2]}/{digest}{_extension(media_type)}"
        self._hold(key, owner)
        uri, created = self._store.put_file_if_absent(key, path)
        return StoredObject(uri=uri, checksum=digest, media_type=media_type, size_bytes=path.stat().st_size,
                            reused=not created, key=key)

    def reuse_object(self, obj: StoredObject, *, owner: str | None = None) -> StoredObject | None:
        """An object stored earlier (by another task, as the generated-video ledger records it), held for this owner
        before it is used: None when it is gone, so that the caller makes it again. As for `put_object`, the hold comes
        first, then the check, so a deletion cannot remove it in between."""
        if CONTENT_ADDRESSED in obj.uri and is_object_uri(obj.uri):
            self._hold(key_of(obj.uri), owner)
        return obj if self._store.exists(obj.uri) else None

    def _hold(self, key: str, owner: str | None) -> None:
        owner = owner or _current_owner()
        hold = getattr(self._repo, "hold", None)
        if owner is not None and hold is not None:
            hold(f"object:{key}", owner)

    def put_record(self, namespace: str, key: str, record: dict) -> str:
        """Write (or replace) a small JSON record outside any task, e.g. the generation ledger, which lets a later
        task find work an earlier one already paid for. Records hold references and ids, never content."""
        if not key.replace("_", "").replace("-", "").isalnum():
            raise ValueError(f"invalid record key {key}")
        return self._store.put(f"records/{namespace}/{key}.json",
                               json.dumps(record, sort_keys=True).encode("utf-8"))

    def read_record(self, namespace: str, key: str) -> dict | None:
        if not key.replace("_", "").replace("-", "").isalnum():
            raise ValueError(f"invalid record key {key}")
        data = self._store.get_key(f"records/{namespace}/{key}.json")
        if data is None:
            return None
        try:
            record = json.loads(data)
        except json.JSONDecodeError:
            return None
        return record if isinstance(record, dict) else None

    def object_exists(self, uri: str) -> bool:
        return self._store.exists(uri)

    def read_object(self, uri: str) -> bytes:
        return self._store.get(uri)

    def copy_object_to(self, uri: str, target: Path) -> str:
        """Stream an object into a local file (a scratch copy for tools that need a path). Returns its sha256."""
        sha = hashlib.sha256()
        with self._store.open(uri) as src, target.open("wb") as dst:
            while chunk := src.read(CHUNK):
                sha.update(chunk)
                dst.write(chunk)
        return sha.hexdigest()

    def object_checksum(self, uri: str) -> str:
        sha = hashlib.sha256()
        with self._store.open(uri) as src:
            while chunk := src.read(CHUNK):
                sha.update(chunk)
        return sha.hexdigest()

    def store_object(
        self,
        *,
        task_id: str,
        name: str,
        type: ArtifactType,
        obj: StoredObject,
        provider: str,
        parent_ids: list[str],
        metadata: dict,
        scope: ExecutionScope,
    ) -> Artifact:
        """An artifact that points at an object already in the store (see `put_object`); nothing is copied."""
        reused = self._reusable(task_id, name, obj.checksum, parent_ids)
        if reused is not None:
            return reused
        latest = self._repo.latest(task_id, name)
        return self._add(Artifact(
            artifact_id=new_id("art"), task_id=task_id, type=type, name=name, uri=obj.uri,
            media_type=obj.media_type, content_hash=obj.checksum, size_bytes=obj.size_bytes,
            version=latest.version + 1 if latest else 1, provider=provider, parent_ids=parent_ids,
            metadata=metadata,
        ), scope)

    def _reusable(self, task_id: str, name: str, digest: str, parent_ids: list[str]) -> Artifact | None:
        for pid in parent_ids:
            self._repo.get(pid)  # every parent must exist
        latest = self._repo.latest(task_id, name)
        if (latest is not None and latest.content_hash == digest and sorted(latest.parent_ids) == sorted(parent_ids)
                and self._store.exists(latest.uri)):
            return latest  # identical content: reuse instead of creating a new version
        return None

    def _add(self, artifact: Artifact, scope: ExecutionScope) -> Artifact:
        if CONTENT_ADDRESSED in artifact.uri:  # a shared object: still stored, checked under its lock with the row
            self._repo.add(artifact, fence=scope.fence, object_exists=lambda: self._store.exists(artifact.uri))
        else:  # refused (LeaseLost) once the storing worker lost its lease
            self._repo.add(artifact, fence=scope.fence)
        scope.emit(EventType.ARTIFACT_CREATED, artifact_id=artifact.artifact_id, artifact_type=artifact.type.value,
                   name=artifact.name, version=artifact.version, parent_ids=artifact.parent_ids, uri=artifact.uri)
        return artifact

    def store_batch(self, task_id: str, drafts: list[ArtifactDraft], scope: ExecutionScope) -> StoredArtifacts:
        """Store drafts in dependency order. `parent_keys` refer to other drafts in the same batch."""
        by_key = {d.key: d for d in drafts}
        if len(by_key) != len(drafts):
            raise ArtifactGraphError("duplicate draft keys")
        stored: dict[str, Artifact] = {}
        visiting: set[str] = set()

        def visit(key: str) -> Artifact:
            if key in stored:
                return stored[key]
            if key in visiting:
                raise ArtifactGraphError(f"cycle through draft '{key}'")
            if key not in by_key:
                raise ArtifactGraphError(f"unknown parent key '{key}'")
            visiting.add(key)
            draft = by_key[key]
            parents = [visit(pk).artifact_id for pk in draft.parent_keys] + list(draft.parent_ids)
            stored[key] = self.store(
                task_id=task_id, name=draft.name, type=draft.type, media_type=draft.media_type,
                content=draft.content.encode("utf-8"), provider=draft.provider, parent_ids=parents,
                metadata=draft.metadata, scope=scope,
            )
            visiting.discard(key)
            return stored[key]

        for draft in drafts:
            visit(draft.key)
        return StoredArtifacts(artifacts=[stored[d.key] for d in drafts],
                               by_key={k: a.artifact_id for k, a in stored.items()})

    def get(self, artifact_id: str) -> Artifact:
        return self._repo.get(artifact_id)

    def verify(self, artifact: Artifact) -> str | None:
        """Why an artifact's stored bytes are unusable (missing, or not matching its checksum); None when intact."""
        try:
            if not self._store.exists(artifact.uri):
                return "object missing"
            if self.object_checksum(artifact.uri) != artifact.content_hash:
                return "checksum mismatch"
        except (OSError, ValueError) as exc:
            return f"object unreadable: {exc}"
        return None

    def delete_object(self, uri: str) -> None:
        """Remove a stored object for good (a learner's data deletion). A missing object is not an error."""
        self._store.delete(uri)

    def discard_object(self, artifact: Artifact) -> None:
        """Remove an artifact's corrupt object so that storing the same content again writes it afresh."""
        self._store.delete(artifact.uri)

    def open(self, artifact: Artifact) -> BinaryIO:
        """A binary reader for an artifact's stored object, for streaming it (never read whole into memory)."""
        return self._store.open(artifact.uri)

    def read(self, artifact_id: str) -> bytes:
        return self._store.get(self._repo.get(artifact_id).uri)

    def list_for_task(self, task_id: str) -> list[Artifact]:
        return self._repo.list_for_task(task_id)

    def find(self, task_id: str, name: str) -> Artifact | None:
        """Latest version of a named artifact of a task."""
        return self._repo.latest(task_id, name)

    def graph(self, task_id: str) -> dict[str, list[str]]:
        """artifact_id -> parent artifact ids."""
        return {a.artifact_id: a.parent_ids for a in self._repo.list_for_task(task_id)}

    def lineage(self, artifact_id: str) -> list[Artifact]:
        """All ancestors of an artifact, nearest first."""
        seen: dict[str, Artifact] = {}
        frontier = list(self._repo.get(artifact_id).parent_ids)
        while frontier:
            pid = frontier.pop(0)
            if pid in seen:
                continue
            seen[pid] = self._repo.get(pid)
            frontier.extend(seen[pid].parent_ids)
        return list(seen.values())


def file_sha256(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            sha.update(chunk)
    return sha.hexdigest()


def _extension(media_type: str) -> str:
    return EXTENSIONS.get(media_type) or mimetypes.guess_extension(media_type) or ".bin"


CONTENT_ADDRESSED = "objects/sha256/"  # media stored once and shared by identical bytes (see `put_object`)


def _current_owner() -> str | None:
    """Who stores an object now: the task being executed (its lease), or the lesson task a request writes for."""
    lease = write_fence()
    if lease is not None:
        return lease.resource_id
    guard = learner_guard()
    return guard.task_id if guard is not None else None
