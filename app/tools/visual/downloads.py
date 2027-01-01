"""Downloaded images, kept in the object store so the same image is never downloaded twice.

Shared by every lesson on purpose: an entry holds a public image's bytes and the source and licence its provider stated,
and nothing of who used it or what they searched for. It is found only by the exact image (provider, id, address and
checksum), never by a query. Generated images are never kept here: their prompts come from a learner's lesson.

An entry is not an artifact and no API serves it. A lesson that uses the image stores its own object, so deleting a
learner's data works as before (an entry stays: it says nothing about them). Removing an image from the library stops its use; its entry is then never read.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from typing import Protocol

from app.providers.image_search.base import DownloadedImage
from app.schemas.common import Schema
from app.schemas.visual import ImageSearchResult

logger = logging.getLogger(__name__)

PREFIX = "image-downloads"
FORMAT = 1  # part of every key: raise it when the stored form changes


class CachedDownload(Schema):
    image: DownloadedImage
    hit: bool


class DownloadObjects(Protocol):
    def put(self, key: str, data: bytes) -> str: ...

    def get_key(self, key: str) -> bytes | None: ...


def download_key(image: ImageSearchResult) -> str:
    identity = [FORMAT, image.provider, image.provider_image_id, image.url, image.metadata.get("sha256")]
    return f"{PREFIX}/{hashlib.sha256(json.dumps(identity).encode('utf-8')).hexdigest()}.json"


class ImageDownloadCache:
    """Never fails a lesson: an entry that cannot be read is downloaded again, one that cannot be stored is not kept."""

    def __init__(self, objects: DownloadObjects) -> None:
        self._objects = objects

    def get(self, key: str) -> DownloadedImage | None:
        try:
            data = self._objects.get_key(key)
            if data is None:
                return None
            record = json.loads(data)
            content = base64.b64decode(record["content"], validate=True)
            if hashlib.sha256(content).hexdigest() != record["sha256"]:
                raise ValueError("checksum mismatch")
            return DownloadedImage(content=content, media_type=record["media_type"])
        except Exception as exc:  # noqa: BLE001 - a store failure or a damaged entry is a miss
            logger.warning("image downloads: an entry could not be read (%s); downloading again", type(exc).__name__)
            return None

    def put(self, key: str, image: DownloadedImage, source: ImageSearchResult) -> None:
        try:
            self._objects.put(key, json.dumps({
                "media_type": image.media_type, "sha256": hashlib.sha256(image.content).hexdigest(),
                "attribution": source.attribution().model_dump(mode="json", exclude={"retrieved_at"}),
                "content": base64.b64encode(image.content).decode("ascii")}).encode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - not kept
            logger.warning("image downloads: an entry could not be stored (%s)", type(exc).__name__)
