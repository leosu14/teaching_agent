"""The operator's own library of licensed images: a directory with `library.json` and the image files.

`library.json` is a list of entries; `LibraryEntry` says what one holds. Every entry states its licence, its creator (or
credit line) and the page it was published on, and the library refuses to load, naming each bad entry, when one does not:
an image without known rights never reaches a lesson. NonCommercial licences are refused because lessons are part of a
paid product.

An entry is either a local `file` or a `url` on one of IMAGE_LIBRARY_HOSTS. Redirects are not followed, and the bytes
must be the image the entry describes. Downloads are kept by the `image.fetch` tool, so each is made once.

Searching is local and free: no query leaves the process.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, TypeAdapter, ValidationError, model_validator

from app.providers.core.errors import ProviderError, ProviderResponseError
from app.providers.core.http import HttpClient
from app.providers.image_search.base import (
    DownloadedImage,
    ImageHit,
    ImageSearchPage,
    ImageSearchProvider,
    ProviderImageSearchRequest,
)
from app.schemas.common import Schema
from app.schemas.visual import ImageUsage
from app.utils.images import ImageProbeError, probe_image
from app.utils.text import picture_words

MANIFEST = "library.json"
MAX_IMAGE_BYTES = 10_000_000
MIN_MATCH = 0.5  # share of the query's words an image must match
MIN_WORDS = 2  # and how many at least (every word of a shorter query): one shared word does not make a picture fit
NON_COMMERCIAL = re.compile(r"\bnc\b|\bby ?nc\b|(?<!\bcommercial and )(?<!\bcommercial or )\bnon ?commercial")
NON_COMMERCIAL_URL = re.compile(r"\bby ?nc\b")
NO_RIGHTS = re.compile(r"(licen[cs]e )?(unknown|none|n a|tbd|no licen[cs]e)( licen[cs]e)?|.*\b(unlicensed|all rights reserved)\b.*")


def _plain(text: str) -> str:
    """Lower case, every separator a space: CC_BY-NC/4.0 reads "cc by nc 4 0"."""
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


class LibraryError(ValueError):
    """The library cannot be used. The message names every problem."""


class LibraryEntry(Schema):
    id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,100}$")
    title: str = Field(min_length=1)
    description: str = ""
    tags: list[str] = Field(default_factory=list)  # the words it is found by, in every language lessons use
    kind: str = "photo"
    file: str | None = None  # relative to the library directory
    url: str | None = None
    # Of a `url` entry (a file's are read from its bytes).
    width: int | None = Field(default=None, ge=1)
    height: int | None = Field(default=None, ge=1)
    format: str | None = None
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    source_url: str = Field(pattern=r"^https://")  # the page it was published on
    license_name: str = Field(min_length=1)
    license_url: str | None = Field(default=None, pattern=r"^https?://")
    creator: str | None = None
    publisher: str | None = None
    attribution_text: str | None = None

    @model_validator(mode="after")
    def _usable(self) -> LibraryEntry:
        if (self.file is None) == (self.url is None):
            raise ValueError("needs either a file or a url")
        if self.url is not None and not (self.width and self.height and self.format):
            raise ValueError("a url entry needs width, height and format")
        if not (self.creator or self.attribution_text):
            raise ValueError("needs a creator or an attribution_text")
        if NO_RIGHTS.fullmatch(_plain(self.license_name)):
            raise ValueError("its licence is not known to allow use")
        if NON_COMMERCIAL.search(_plain(self.license_name)) or NON_COMMERCIAL_URL.search(_plain(self.license_url or "")):
            raise ValueError("a NonCommercial licence does not allow use in a paid product")
        return self


_ENTRIES = TypeAdapter(list[LibraryEntry])


class LibraryImageSearchProvider(ImageSearchProvider):
    name = "library"

    def __init__(self, root: Path, *, http: HttpClient | None = None, hosts: Sequence[str] = ()) -> None:
        self._root = root.resolve()
        self._http = http
        self._hosts = frozenset(h.lower() for h in hosts)
        try:
            raw = json.loads((self._root / MANIFEST).read_text(encoding="utf-8"))
            entries = _ENTRIES.validate_python(raw)
        except (OSError, ValueError) as exc:
            detail = ("; ".join(f"entry {'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
                      if isinstance(exc, ValidationError) else str(exc))
            raise LibraryError(f"{MANIFEST} cannot be used: {detail}") from None
        self._entries: dict[str, tuple[LibraryEntry, ImageHit]] = {}
        problems = []
        for entry in entries:
            if entry.id in self._entries:
                problems.append(f"entry '{entry.id}': duplicate id")
                continue
            try:
                self._entries[entry.id] = (entry, self._hit(entry))
            except (OSError, ValueError) as exc:
                problems.append(f"entry '{entry.id}': {exc}")
        if problems:
            raise LibraryError("; ".join(problems))

    def configuration(self) -> dict:
        return {"images": len(self._entries), "hosts": sorted(self._hosts)}

    def _permitted(self, url: str) -> bool:
        parts = urlsplit(url)
        return (parts.scheme == "https" and parts.username is None and parts.port in (None, 443)
                and (parts.hostname or "").lower() in self._hosts)

    def _read(self, entry: LibraryEntry) -> bytes:
        path = (self._root / (entry.file or "")).resolve()
        if self._root not in path.parents:
            raise ValueError("its file is outside the library directory")
        if path.stat().st_size > MAX_IMAGE_BYTES:
            raise ValueError(f"its file is over {MAX_IMAGE_BYTES} bytes")
        return path.read_bytes()

    def _hit(self, entry: LibraryEntry) -> ImageHit:
        if entry.file is not None:
            content = self._read(entry)
            self._verify(entry, content)
            probe = probe_image(content)
            url, width, height, media_type = entry.source_url, probe.width, probe.height, probe.media_type
        else:
            assert entry.url and entry.width and entry.height and entry.format
            url, width, height, media_type = entry.url, entry.width, entry.height, entry.format
            if not self._permitted(url):
                raise ValueError(f"its url is not https on a host of IMAGE_LIBRARY_HOSTS ({sorted(self._hosts)})")
        return ImageHit(
            provider_image_id=entry.id, url=url, title=entry.title, description=entry.description, tags=entry.tags,
            source_url=entry.source_url, width=width, height=height, format=media_type, kind=entry.kind,
            creator=entry.creator, publisher=entry.publisher, license_name=entry.license_name,
            license_url=entry.license_url, attribution_text=entry.attribution_text, source_type="media_archive",
            metadata={"sha256": entry.sha256} if entry.sha256 else {})

    @staticmethod
    def _verify(entry: LibraryEntry, content: bytes) -> None:
        if entry.sha256 and hashlib.sha256(content).hexdigest() != entry.sha256:
            raise ValueError("its bytes do not match its sha256")

    async def search(self, request: ProviderImageSearchRequest) -> ImageSearchPage:
        query = picture_words(request.query)
        needed = max(min(MIN_WORDS, len(query)), len(query) * MIN_MATCH)
        scored = []
        for entry, hit in self._entries.values():
            matched = len(query & picture_words(" ".join([entry.title, entry.description, *entry.tags])))
            if query and matched >= needed:
                scored.append((-matched, entry.id, hit))
        scored.sort(key=lambda s: s[:2])
        hits = [hit.model_copy(update={"score": float(-score)}) for score, _, hit in scored[:request.max_results]]
        return ImageSearchPage(hits=hits, usage=ImageUsage(requests=1, results=len(hits), cost_usd=0.0))

    async def download(self, provider_image_id: str, url: str) -> DownloadedImage:
        found = self._entries.get(provider_image_id)
        if found is None or found[1].url != url:
            raise ProviderError(f"the image library has no image {provider_image_id} at that address", transient=False)
        entry, hit = found
        if entry.file is not None:
            try:
                content = self._read(entry)
                self._verify(entry, content)
            except (OSError, ValueError) as exc:
                raise ProviderError(f"library image {entry.id} cannot be read: {exc}", transient=False) from exc
            return DownloadedImage(content=content, media_type=hit.format, cacheable=False)
        if self._http is None or not self._permitted(url):
            raise ProviderError(f"library image {entry.id} is not on a permitted host", transient=False)
        content = (await self._http.download(url, max_bytes=MAX_IMAGE_BYTES)).content
        try:
            self._verify(entry, content)
            media_type = probe_image(content).media_type  # from the bytes, never from a header
        except (ImageProbeError, ValueError) as exc:
            raise ProviderResponseError(f"library image {entry.id}: {exc}", provider=self.name) from exc
        return DownloadedImage(content=content, media_type=media_type)
