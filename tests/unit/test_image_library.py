"""The licensed image library, the kept downloads and AI images being off by default. No network: httpx.MockTransport."""

from __future__ import annotations

import asyncio
import hashlib
import json

import httpx
import pytest

from app.agents.visual.agent import within_sources
from app.artifacts.service import ArtifactService
from app.config.production import picture_warnings
from app.config.providers import ProviderSettings
from app.config.routing import ConfigError
from app.config.settings import Settings
from app.providers.core.errors import ProviderError
from app.providers.image_search.base import ProviderImageSearchRequest
from app.providers.image_search.library import LibraryError, LibraryImageSearchProvider
from app.schemas.providers import Capability
from app.schemas.usage import BUDGET_KEY
from app.schemas.visual import ImageFetchRequest, ImageGenerationRequest, ImageSearchRequest, VisualPlanProposal
from app.services.container import build_container, build_providers
from app.services.deployment import summarize
from app.observability.events import EventBus
from app.observability.scope import ExecutionScope, UsageLedger
from app.storage.object_store import FilesystemObjectStore
from app.tools.base import ToolError
from app.tools.visual.downloads import PREFIX, ImageDownloadCache
from app.tools.visual.generate import ImageGenerationTool
from app.tools.visual.search import ImageFetchTool, ImageSearchTool
from app.utils.images import encode_png
from tests.fake_vendors import http_client

PNG = encode_png(1200, 800, [(10, 20, 30), (200, 100, 50)])
HOST = "images.example.org"
ENTRY = {"id": "cafe", "title": "People ordering in a café", "tags": ["restaurante", "pedir"],
         "source_url": "https://images.example.org/page/cafe", "creator": "Ana Ruiz", "license_name": "CC BY 4.0",
         "license_url": "https://creativecommons.org/licenses/by/4.0/"}
LOCAL = {**ENTRY, "file": "cafe.png"}
REMOTE = {**ENTRY, "url": f"https://{HOST}/cafe.png", "width": 1200, "height": 800, "format": "image/png"}


@pytest.fixture(autouse=True)
def online(monkeypatch):
    monkeypatch.delenv("TEACHING_AGENT_OFFLINE", raising=False)  # the HTTP path runs, against a mock transport


def library(root, *entries, **kwargs) -> LibraryImageSearchProvider:
    root.mkdir(exist_ok=True)
    (root / "cafe.png").write_bytes(PNG)
    (root / "library.json").write_text(json.dumps(entries), encoding="utf-8")
    return LibraryImageSearchProvider(root, **kwargs)


class Site:
    def __init__(self, content: bytes = PNG, status: int = 200, headers: dict | None = None) -> None:
        self.content, self.status, self.headers, self.urls = content, status, headers or {}, []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        await asyncio.sleep(0.01)
        return httpx.Response(self.status, content=self.content, headers=self.headers)


def remote(root, site: Site, entry: dict = REMOTE) -> LibraryImageSearchProvider:
    return library(root, entry, http=http_client("library", f"https://{HOST}", site), hosts=[HOST])


def scope() -> ExecutionScope:
    return ExecutionScope(events=EventBus(), usage=UsageLedger(), task_id="t1", learner_id="learner-1")


async def found(provider, query: str = "ordering café"):
    return (await ImageSearchTool(provider).run(ImageSearchRequest(query=query), scope())).results


async def test_a_local_image_is_found_with_its_licence_and_read_without_any_network(tmp_path) -> None:
    provider = library(tmp_path / "lib", LOCAL)
    [hit] = await found(provider, "pedir restaurante")
    assert (hit.width, hit.height, hit.format) == (1200, 800, "image/png")  # measured, not declared
    a = hit.attribution()
    assert (a.creator, a.license.name, a.source_url) == ("Ana Ruiz", "CC BY 4.0", ENTRY["source_url"])
    store = FilesystemObjectStore(tmp_path / "objects")
    got = await ImageFetchTool(provider, ArtifactService(None, store), ImageDownloadCache(store)).run(
        ImageFetchRequest(result=hit), scope())
    assert store.get(got.object.uri) == PNG
    assert not (tmp_path / "objects" / PREFIX).exists()  # a local file is not copied into the downloads


async def test_one_shared_word_does_not_make_a_picture_fit(tmp_path) -> None:
    provider = library(tmp_path / "lib", LOCAL)
    assert await found(provider, "people climate change protest") == []
    assert await found(provider, "the of") == []
    assert await found(provider, "people protest") == []  # one word of two
    assert await found(provider, "pedir en un aeropuerto") == []
    for query in ("ordering cafe", "pedir en un restaurante", "RESTAURANTE"):  # accents, stopwords, one word
        assert len(await found(provider, query)) == 1, query
    assert len((await provider.search(ProviderImageSearchRequest(query="people ordering", max_results=5))).hits) == 1


@pytest.mark.parametrize(("change", "problem"), [
    ({"license_name": ""}, "license_name"), ({"source_url": "ftp://x"}, "source_url"),
    ({"creator": None}, "creator or an attribution_text"), ({"license_name": "CC BY-NC 4.0"}, "NonCommercial"),
    ({"license_name": "CC_BY_NC_4.0"}, "NonCommercial"), ({"license_name": "CC BYNC"}, "NonCommercial"), ({"license_name": "Non Commercial"}, "NonCommercial"),
    ({"license_name": "Licence unknown"}, "not known"), ({"license_name": "All rights reserved"}, "not known"),
    ({"license_name": "CC", "license_url": "https://creativecommons.org/licenses/BY-NC/4.0/"}, "NonCommercial"),
    ({"license_name": "CC", "license_url": "https://creativecommons.org/licenses/by-nc-sa/4.0/"}, "NonCommercial"),
    ({"file": None}, "either a file or a url"), ({"file": "../secret.png"}, "outside the library"),
    ({"file": "missing.png"}, "cafe"), ({"file": "library.json"}, "image format"), ({"sha256": "0" * 64}, "sha256"),
])
def test_an_entry_without_known_rights_or_a_real_image_stops_startup(tmp_path, change, problem) -> None:
    (tmp_path / "secret.png").write_bytes(PNG)
    with pytest.raises(LibraryError, match=problem):
        library(tmp_path / "lib", {**LOCAL, **change})


@pytest.mark.parametrize("change", [
    {"license_name": "CC0"}, {"license_name": "Public domain (author unknown)"}, {"license_name": "None (public domain)"},
    {"license_name": "Free for commercial and non-commercial use"}, {"license_url": "https://www.nc.gov/terms"},
])
def test_a_usable_licence_is_not_refused(tmp_path, change) -> None:
    library(tmp_path / "lib", {**LOCAL, **change})


@pytest.mark.parametrize("url", [
    "https://other.example/cafe.png", f"http://{HOST}/cafe.png", f"https://{HOST}.evil.example/cafe.png",
    f"https://{HOST}@evil.example/cafe.png", f"https://user@{HOST}/cafe.png", f"https://{HOST}:8443/cafe.png",
    f"https://sub.{HOST}/cafe.png",
])
def test_only_listed_hosts_are_permitted(tmp_path, url) -> None:
    with pytest.raises(LibraryError, match="IMAGE_LIBRARY_HOSTS"):
        library(tmp_path / "lib", {**REMOTE, "url": url}, hosts=[HOST])


async def test_an_image_is_downloaded_once_for_every_lesson_and_process(tmp_path) -> None:
    site, store = Site(), FilesystemObjectStore(tmp_path / "objects")
    provider = remote(tmp_path / "lib", site)
    [hit] = await found(provider)

    def tool() -> ImageFetchTool:  # a new one is another process on the same store
        return ImageFetchTool(provider, ArtifactService(None, store), ImageDownloadCache(store))

    first, scopes = tool(), [scope() for _ in range(3)]
    got = await asyncio.gather(*(first.run(ImageFetchRequest(result=hit), s) for s in scopes))
    later = scope()
    got.append(await tool().run(ImageFetchRequest(result=hit), later))
    assert site.urls == [REMOTE["url"]] and len({g.object.checksum for g in got}) == 1
    lines = [s.usage.summary.by_service["image_fetch:library"] for s in (*scopes, later)]
    assert sum(line.calls for line in lines) == 1 and sum(line.cache_hits for line in lines) == 3
    [entry] = (tmp_path / "objects" / PREFIX).iterdir()
    record = json.loads(entry.read_text())
    assert record["attribution"]["license"]["name"] == "CC BY 4.0"
    assert "learner" not in entry.read_text() and "ordering café" not in entry.read_text()  # nothing of the lesson

    entry.write_text('{"content": "AAAA", "sha256": "x", "media_type": "image/png"}')  # damaged: downloaded again
    await tool().run(ImageFetchRequest(result=hit), scope())
    assert len(site.urls) == 2
    changed = hit.model_copy(update={"metadata": {"sha256": "1" * 64}})  # a re-pinned image is another download
    await tool().run(ImageFetchRequest(result=changed), scope())
    assert len(site.urls) == 3


@pytest.mark.parametrize(("site", "entry"), [
    (Site(content=b"<html>not an image</html>"), REMOTE),
    (Site(status=302, headers={"location": "https://evil.example/x.png"}), REMOTE),
    (Site(), {**REMOTE, "sha256": "0" * 64}),
    (Site(content=PNG + b"\0" * 10_000_001), REMOTE),
])
async def test_a_download_that_is_not_the_described_image_is_refused_and_not_kept(tmp_path, site, entry) -> None:
    provider = remote(tmp_path / "lib", site, entry)
    store = FilesystemObjectStore(tmp_path / "objects")
    [hit] = await found(provider)
    with pytest.raises(ToolError):
        await ImageFetchTool(provider, ArtifactService(None, store), ImageDownloadCache(store)).run(
            ImageFetchRequest(result=hit), scope())
    assert len(site.urls) == 1 and not (tmp_path / "objects" / PREFIX).exists()
    with pytest.raises(ProviderError):  # an address that is not the entry's own is never fetched
        await provider.download("cafe", "https://evil.example/x.png")
    assert len(site.urls) == 1


async def test_a_pinned_download_is_accepted(tmp_path) -> None:
    provider = remote(tmp_path / "lib", Site(), {**REMOTE, "sha256": hashlib.sha256(PNG).hexdigest()})
    assert (await provider.download("cafe", REMOTE["url"])).content == PNG


# --- AI images off ---------------------------------------------------------------------------------------------------


def paid(**values) -> ProviderSettings:
    return ProviderSettings(**{"_env_file": None, "teaching_agent_mode": "production", "teaching_agent_offline": False,
                               "llm_routes": {}, "image_provider": "openai", "image_fallback_provider": "mock",
                               "image_price_per_image": 0.04, **values})


def test_ai_images_are_off_by_default_and_the_paid_provider_is_never_built(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("AI_IMAGE_GENERATION_ENABLED")
    off = paid(openai_api_key="sk-test-0123456789")
    assert off.ai_image_generation_enabled is False and off.chain(Capability.IMAGE) == ["mock"]
    assert paid().problems() == []  # its missing key is no problem: it is not used
    settings = Settings(data_dir=tmp_path, providers=off)
    assert "openai" not in settings.real_vendors() and settings.task_budget().max_generated_images == 0
    stack = build_providers(settings, EventBus())
    assert [p.name for p in stack.image_generation.providers] == ["mock"]
    on = paid(ai_image_generation_enabled=True, openai_api_key="sk-test-0123456789")
    assert on.chain(Capability.IMAGE) == ["openai", "mock"]


async def test_the_disabled_tool_touches_no_provider() -> None:
    class Untouchable:
        def __getattr__(self, name):
            raise AssertionError(f"the provider was used: {name}")

    with pytest.raises(ToolError, match="AI_IMAGE_GENERATION_ENABLED=false"):
        await ImageGenerationTool(Untouchable(), None, enabled=False).run(
            ImageGenerationRequest(prompt="a cat"), scope())


def test_no_stored_task_budget_turns_images_back_on(tmp_path) -> None:
    for enabled, allowed in ((False, 0), (True, 4)):
        s = Settings(data_dir=tmp_path, providers=paid(ai_image_generation_enabled=enabled))
        assert s.budget_defaults().for_task({BUDGET_KEY: {"max_generated_images": 4}}).max_generated_images == allowed


def test_the_library_is_available_without_raising_another_limit(tmp_path) -> None:
    library(tmp_path / "lib", LOCAL)
    providers = paid(ai_image_generation_enabled=False, image_search_provider="library",
                     image_library_dir=tmp_path / "lib")
    settings = Settings(data_dir=tmp_path, providers=providers, visual_max_per_lesson=5)
    assert providers.problems() == [] and settings.real_vendors() == [] and settings.pricing_gaps() == []
    assert settings.task_budget().max_searched_images == 5
    settings.production = type(settings.production)(max_searched_images=0)
    assert settings.task_budget().max_searched_images == 0  # an explicit limit wins
    assert any("IMAGE_LIBRARY_DIR" in p for p in paid(image_search_provider="library").problems())


def test_production_mode_never_gives_api_lessons_the_mock_catalogue_and_says_so(tmp_path, caplog) -> None:
    off = paid(ai_image_generation_enabled=False)
    settings = Settings(data_dir=tmp_path, providers=off)
    assert settings.budget_defaults().task.max_searched_images == 0
    assert Settings(data_dir=tmp_path).budget_defaults().task.max_searched_images is None  # off production: mock pictures
    ignored, none = picture_warnings(off)
    assert "IMAGE_PROVIDER=openai is not used" in ignored and "no pictures" in none
    assert "no pictures" in summarize(settings)["pictures"]
    assert picture_warnings(paid(ai_image_generation_enabled=True)) == []
    library(tmp_path / "lib", LOCAL)
    with_library = paid(ai_image_generation_enabled=False, image_provider="mock", image_search_provider="library",
                        image_library_dir=tmp_path / "lib")
    assert picture_warnings(with_library) == []
    assert Settings(data_dir=tmp_path, providers=with_library).budget_defaults().task.max_searched_images == 6
    build_container(settings).close()
    assert any("no pictures" in r.getMessage() for r in caplog.records)


def test_a_broken_library_stops_the_application(tmp_path) -> None:
    library(tmp_path / "lib", LOCAL)
    (tmp_path / "lib" / "library.json").write_text("{")
    with pytest.raises(ConfigError, match="IMAGE_LIBRARY_DIR"):
        build_container(Settings(data_dir=tmp_path, providers=ProviderSettings(
            image_search_provider="library", image_library_dir=tmp_path / "lib")))


def test_a_plan_is_cut_to_the_sources_it_may_use_instead_of_failing_the_lesson() -> None:
    base = {"purpose": "p", "lesson_section_id": "s1", "concept": "c", "description": "d"}
    photo = {**base, "visual_type": "photo", "preferred_source": "search", "search_query": "q"}
    drawn = {**base, "visual_type": "diagram", "preferred_source": "generate", "generation_prompt": "g"}
    either = {**drawn, "search_query": "q"}
    proposal = VisualPlanProposal.model_validate({"requirements": [photo, drawn, either, photo]})

    def sources(searched, generated):
        cut = within_sources(proposal, searched, generated)
        VisualPlanProposal.model_validate(cut.model_dump())  # still a valid plan
        return [r.sources() for r in cut.requirements]

    search, generate = ["search"], ["generate"]
    assert within_sources(proposal, None, None) == proposal
    blank = VisualPlanProposal.model_validate({"requirements": [{**drawn, "search_query": " "}]})
    assert within_sources(blank, None, 0).requirements == []
    assert sources(None, 0) == [search, search, search]
    assert sources(1, 0) == [search]
    assert sources(0, 4) == [generate, generate]  # the photo that can only be searched is left out
    assert sources(1, 4) == [search, generate, generate]
    assert sources(0, 0) == []
