"""The Google Cloud speech provider (app/providers/tts/google.py) on a fake Google: the request it sends, the audio it
accepts, its sign-in, its configuration, and how its characters are reserved, limited and recorded. Nothing here
reaches the network, and the service account is made for the test."""

from __future__ import annotations

import base64
import json
import threading
from datetime import datetime, timezone

import httpx
import jwt
import pytest

from app.agents.video.agent import subtitle_cues
from app.config.google import DEFAULT_VOICES, parse_service_account
from app.config.production import production_readiness
from app.config.providers import ProviderSettings
from app.config.routing import ConfigError
from app.config.settings import Settings
from app.observability.budget import BudgetExceededError, Estimate
from app.observability.events import EventBus
from app.observability.redaction import redact_text
from app.observability.scope import ExecutionScope, UsageLedger, active_scope
from app.observability.spend import TOTAL_SCOPE, task_account
from app.providers.core.errors import (
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidRequest,
    ProviderResponseError,
)
from app.providers.managed import ManagedTTSProvider
from app.providers.tts.base import ProviderSpeechRequest
from app.providers.tts.google import GoogleTTSProvider, ServiceAccountTokens
from app.schemas.common import new_id
from app.schemas.production import ProductionTask
from app.schemas.providers import Capability
from app.schemas.spend import SpendState
from app.schemas.usage import BudgetDefaults, TaskBudget
from app.schemas.video import AudioTrack, VideoConfig
from app.services.container import build_container
from app.services import deployment
from app.services.deployment import summarize
from app.storage.db import create_db, dispose
from app.storage.repositories import SqlSpendRepository
from app.utils.audio import encode_wav, probe_audio
from tests.fake_vendors import FakeGoogleSpeech, google_credentials, google_tts, pcm_for
from tests.unit.test_spend_run_cap import invoker, store  # noqa: F401 - the store fixture

TEXT = "¡Hola, niños!\n  «El pingüino» cuesta 3 € & <b>no</b> es mío…  ¿Y tú?"


@pytest.fixture(autouse=True)
def online(monkeypatch) -> None:
    monkeypatch.delenv("TEACHING_AGENT_OFFLINE", raising=False)


def speech(text: str = "Hola a todos.", **changes) -> ProviderSpeechRequest:
    return ProviderSpeechRequest(**{"text": text, "language": "es-ES", "voice_id": "es-ES-Standard-E",
                                    "format": "wav", **changes})


# --- the request and the audio ------------------------------------------------------------------------------------------


async def test_the_exact_text_the_locale_and_the_voice_are_sent() -> None:
    fake = FakeGoogleSpeech()
    result = await google_tts(fake).synthesize(speech(TEXT, voice_id="es-ES-Standard-G", speaking_rate=0.9, pitch=-2))
    [body] = fake.bodies()
    assert body == {"input": {"text": TEXT}, "voice": {"languageCode": "es-ES", "name": "es-ES-Standard-G"},
                    "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": 24000, "speakingRate": 0.9,
                                    "pitch": -2.0}}
    assert result.usage.characters == len(TEXT) < len(TEXT.encode())  # a multibyte character is billed once
    assert result.usage.cost_usd is None  # Google reports no cost: none is invented
    probe = probe_audio(result.content)
    assert (result.duration, result.sample_rate, result.channels) == (probe.duration, 24000, 1)


async def test_the_request_and_the_token_are_the_ones_googles_own_client_sends() -> None:
    """`official` was recorded offline from google-cloud-texttospeech 2.38.0 (REST) and google-auth 2.63.7, with a
    throwaway key. This is the closest check possible without calling Google."""
    official = {"method": "POST", "url": "https://texttospeech.googleapis.com/v1/text:synthesize",
                "type": "application/json", "token": {"typ": "JWT", "alg": "RS256", "kid": "the key's id"},
                "body": {"input": {"text": "¡Hola!"}, "voice": {"languageCode": "es-ES", "name": "es-ES-Standard-E"},
                         "audioConfig": {"audioEncoding": "LINEAR16", "speakingRate": 1.0, "sampleRateHertz": 24000}},
                "claims": {"iss": "the account", "sub": "the account", "aud": "https://texttospeech.googleapis.com/"}}
    fake = FakeGoogleSpeech()
    await google_tts(fake).synthesize(speech("¡Hola!"))
    [sent] = fake.requests
    scheme, token = sent.headers["authorization"].split()
    account = json.loads(google_credentials())
    header, claims = jwt.get_unverified_header(token), jwt.decode(token, options={"verify_signature": False})
    assert scheme == "Bearer" and claims.pop("exp") - claims.pop("iat") == 3600
    assert header.pop("kid") == account["private_key_id"] and {claims.pop("iss"), claims.pop("sub")} == {
        account["client_email"]}
    assert {"method": sent.method, "url": str(sent.url), "type": sent.headers["content-type"],
            "token": {**header, "kid": "the key's id"}, "body": json.loads(sent.content),
            "claims": {"iss": "the account", "sub": "the account", **claims}} == official


TRICKY = {
    "punctuation": "¿De verdad? ¡Claro que sí! —dijo ella—; «quizá», (tal vez)... 'sí' \"no\" …",
    "accents": "El pingüino, la cigüeña y el ñandú comían maíz; José oyó el camión. ÁÉÍÓÚÜÑ áéíóúüñ",
    "decomposed-accents": "El nin\u0303o comio\u0301 aqui\u0301.",
    "numbers": "El 6/1/2027 a las 18:30 pagué 1.234,56 € (un 21 % más): el 3.º de 10 kg, -5 °C y 2½ tazas.",
    "markup": "Usa <break time='3s'/> & <b>negrita</b> \\n {llaves} [corchetes] *asterisco*",
    "symbols": "correo@ejemplo.es #tema 5+3=8 50 $ ✓ 😀",
    "line-breaks": "Primera línea.\n\n  Segunda\tlínea.",
    "long": " ".join(f"Frase número {n}: el niño comió maíz en Cádiz." for n in range(95)),
}


@pytest.mark.parametrize("text", TRICKY.values(), ids=TRICKY)
async def test_every_text_is_spoken_unchanged_and_its_subtitles_keep_every_word_within_the_audio(text: str) -> None:
    fake = FakeGoogleSpeech()
    assert len(text.encode()) <= 5000
    result = await google_tts(fake).synthesize(speech(text))
    assert fake.texts() == [text] and result.usage.characters == len(text)
    track = AudioTrack(track_id="a1", artifact_id="art_1", slide_id="s1", uri="u", checksum="c",
                       media_type="audio/wav", asset_duration=result.duration, start_time=2.5,
                       end_time=round(2.5 + result.duration, 3), duration=result.duration)
    cues = subtitle_cues(track, text, "es", VideoConfig())
    assert " ".join(" ".join(c.text for c in cues).split()) == " ".join(text.split())
    assert cues[0].start_time == 2.5 and cues[-1].end_time == track.end_time
    assert all(a.end_time == b.start_time for a, b in zip(cues, cues[1:]))


async def test_a_lesson_in_es_is_spoken_by_the_first_spanish_voice_with_its_locale() -> None:
    fake = FakeGoogleSpeech()
    tts = google_tts(fake)
    assert [v.voice_id for v in await tts.voices()] == list(DEFAULT_VOICES) == [
        *(f"es-ES-Standard-{letter}" for letter in "EFGH"), "en-US-Standard-C"]
    await tts.synthesize(speech(language="es"))  # the lesson's language has no region; the voice has
    assert fake.bodies()[0]["voice"] == {"languageCode": "es-ES", "name": "es-ES-Standard-E"}


@pytest.mark.parametrize("bad", [
    dict(voice_id="es-ES-Standard-A"), dict(voice_id="es-ES-Wavenet-E"), dict(language="en-US"),
    dict(language="es-MX"), dict(format="mp3"), dict(speaking_rate=2.5), dict(speaking_rate=0.1), dict(pitch=21),
    dict(sample_rate=12345), dict(text="ñ" * 2501),
])
async def test_a_request_google_cannot_serve_as_asked_is_refused_before_it_is_sent(bad: dict) -> None:
    fake = FakeGoogleSpeech()
    with pytest.raises(ProviderInvalidRequest):
        await google_tts(fake).synthesize(speech(**bad))
    assert fake.requests == []
    assert len("ñ" * 2500) == (await google_tts(fake).synthesize(speech("ñ" * 2500))).usage.characters


async def test_a_mandarin_voice_speaks_chinese_lessons_under_googles_own_locale() -> None:
    fake = FakeGoogleSpeech(voices=("cmn-CN-Standard-A",))
    await google_tts(fake, voices=["cmn-CN-Standard-A"]).synthesize(speech("你好", language="zh-CN",
                                                                          voice_id="cmn-CN-Standard-A"))
    assert fake.bodies()[0]["voice"] == {"languageCode": "cmn-CN", "name": "cmn-CN-Standard-A"}


def answer(content: bytes) -> httpx.Response:
    return httpx.Response(200, json={"audioContent": base64.b64encode(content).decode()})


WAV = encode_wav(pcm_for("Hola"), sample_rate=24000)


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={}), httpx.Response(200, json={"audioContent": 7}),
    httpx.Response(200, json={"audioContent": "%%%"}), answer(b"ID3 not a wav"), answer(WAV[:-100]),
    answer(encode_wav(b"", sample_rate=24000)), answer(encode_wav(pcm_for("Hola"), sample_rate=16000)),
], ids=["missing", "not-text", "not-base64", "not-wav", "truncated", "silent", "other-rate"])
async def test_an_answer_without_the_complete_audio_is_an_error(response: httpx.Response) -> None:
    fake = FakeGoogleSpeech()
    fake.fail.append(response)
    with pytest.raises(ProviderResponseError):
        await google_tts(fake).synthesize(speech())


async def test_the_health_check_finds_a_voice_google_does_not_offer_and_synthesizes_nothing() -> None:
    fake = FakeGoogleSpeech()
    assert (await google_tts(fake).health_check()).available
    fake.offered = ("es-ES-Standard-E",)
    status = await google_tts(fake).health_check()
    assert not status.available and "es-ES-Standard-F" in status.error
    assert {r.method for r in fake.requests} == {"GET"}


# --- sign-in ------------------------------------------------------------------------------------------------------------


async def test_the_token_is_signed_for_this_api_reused_and_renewed_before_it_expires() -> None:
    now = [1_800_000_000.0]
    tokens = ServiceAccountTokens(parse_service_account(google_credentials()), clock=lambda: now[0])
    first = tokens.token()
    claims = jwt.decode(first, options={"verify_signature": False})
    email = "speech@test.iam.gserviceaccount.com"
    assert claims == {"iss": email, "sub": email, "aud": "https://texttospeech.googleapis.com/",
                      "iat": 1_800_000_000, "exp": 1_800_003_600}
    assert jwt.get_unverified_header(first) == {"alg": "RS256", "typ": "JWT", "kid": "key-1"}
    now[0] += 3000
    assert tokens.token() == first
    now[0] += 400
    assert tokens.token() != first
    assert redact_text(f"token {first}") == "token ***"


async def test_a_rejected_sign_in_is_not_retried_and_shows_no_credential() -> None:
    fake = FakeGoogleSpeech()
    fake.fail.append(httpx.Response(403, json={"error": {"message": "permission denied"}}))
    with pytest.raises(ProviderAuthenticationError) as refused:
        await ManagedTTSProvider([google_tts(fake)], invoker(attempts=3, cap=None)).synthesize(speech())
    assert len(fake.requests) == 1 and "Bearer" not in str(refused.value)


PRIVATE_KEY_LINE = json.loads(google_credentials())["private_key"].splitlines()[5]


def google_settings(**changes) -> ProviderSettings:
    return ProviderSettings(**{**dict(teaching_agent_mode="production", teaching_agent_offline=False, llm_routes={},
                                      llm_provider="openai", llm_model="gpt-x", openai_api_key="sk-test-0123456789",
                                      tts_provider="google", google_tts_credentials=google_credentials(),
                                      google_tts_price_per_mchar=4.0), **changes})


def without(name: str) -> str:
    return json.dumps({k: v for k, v in json.loads(google_credentials()).items() if k != name})


@pytest.mark.parametrize(("change", "problem"), [
    ({"google_tts_credentials": None}, "set GOOGLE_TTS_CREDENTIALS"),
    ({"google_tts_credentials": google_credentials()[:-40]}, "not valid JSON"),
    ({"google_tts_credentials": without("type")}, "not a service account key"),
    ({"google_tts_credentials": without("private_key")}, 'no "private_key"'),
    ({"google_tts_voices": "es-ES-Standard-E,es-ES-Neural2-A"}, "not: es-ES-Neural2-A"),
    ({"google_tts_voices": ","}, "GOOGLE_TTS_VOICES must list"),
    ({"tts_model": "tts-1"}, "unset it"),
    ({"tts_fallback_provider": "openai", "tts_model": "speech-x"}, "cannot combine"),
    ({"tts_provider": "openai", "tts_model": "speech-x", "tts_fallback_provider": "google"}, "cannot combine"),
])
def test_a_missing_or_wrong_setting_is_named_and_no_secret_is_shown(change: dict, problem: str) -> None:
    settings = google_settings(**change)
    [found] = [p for p in settings.problems()]
    assert problem in found and PRIVATE_KEY_LINE not in found
    assert PRIVATE_KEY_LINE not in repr(settings) + str(settings.describe())


def test_an_unreadable_private_key_stops_startup_without_quoting_it(tmp_path) -> None:
    broken = json.dumps({**json.loads(google_credentials()), "private_key": "-----BEGIN NOTHING\nsecret-body"})
    with pytest.raises(ConfigError, match="not a readable PEM") as stopped:
        build_container(Settings(data_dir=tmp_path, log_json=False,
                                 providers=google_settings(google_tts_credentials=broken)))
    assert "secret-body" not in str(stopped.value) and stopped.value.__cause__ is None


def test_the_container_builds_the_adapter_and_the_private_key_is_redacted_everywhere(tmp_path) -> None:
    c = build_container(Settings(data_dir=tmp_path, log_json=False, providers=google_settings(
        tts_base_url="https://api.openai.example/v1")))
    try:
        [adapter] = c.providers.tts.providers
        assert isinstance(adapter, GoogleTTSProvider)
        config = adapter.configuration()  # TTS_BASE_URL is the OpenAI adapter's: no token goes there
        assert config["base_url"] == "https://texttospeech.googleapis.com/v1"
        assert "PRIVATE" not in json.dumps(config) and "speech@test" not in json.dumps(config)
    finally:
        c.close()
    key = json.loads(google_credentials())["private_key"]
    for form in (google_credentials(), key, json.dumps(key), key.replace("\n", "\\n"), f"cut {PRIVATE_KEY_LINE} here"):
        assert PRIVATE_KEY_LINE not in redact_text(form)


# --- characters: reserved, limited, recorded ----------------------------------------------------------------------------

JANUARY = datetime(2027, 1, 31, 23, 59, tzinfo=timezone.utc)
FEBRUARY = datetime(2027, 2, 1, 0, 1, tzinfo=timezone.utc)
MONTH = "provider:tts:google:2027-01"


def defaults(*, run: int | None = None, month: int | None = None) -> BudgetDefaults:
    return BudgetDefaults(total=TaskBudget(max_cost_usd=1.0, max_tts_characters=run),
                          provider_monthly={"tts:google": TaskBudget(max_tts_characters=month)})


async def say(store, fake, text="Hola a todos.", *, attempts=1, limits=None, at=JANUARY, task="t1", budget=None):  # noqa: F811
    account = task_account(store, limits or defaults(), task_id=task, learner_id=None, budget=budget, fence=None,
                           clock=lambda: at)
    tts = ManagedTTSProvider([google_tts(fake)], invoker(attempts=attempts), price_per_mchar=4.0)
    with active_scope(ExecutionScope(events=EventBus(), usage=UsageLedger(account=account), task_id=task)):
        return await tts.synthesize(speech(text))


def counted(store, scope: str, metric: str = "tts_characters") -> int:  # noqa: F811
    totals = store.totals([scope]).get(scope, {}).get(metric)
    assert totals is None or totals.reserved == 0
    return totals.settled if totals else 0


async def test_the_reserved_characters_and_cost_are_exactly_the_ones_recorded(store) -> None:  # noqa: F811
    await say(store, FakeGoogleSpeech(), TEXT)
    [entry] = store.entries(task_id="t1")
    assert (entry.provider, entry.state, entry.usage_source) == ("google", SpendState.SETTLED, "reported")
    assert entry.estimate["tts_characters"] == entry.charged["tts_characters"] == len(TEXT)
    assert entry.estimated_cost_microusd == entry.final_cost_microusd == len(TEXT) * 4
    assert counted(store, MONTH) == counted(store, TOTAL_SCOPE) == len(TEXT)
    assert counted(store, MONTH, "cost_microusd") == len(TEXT) * 4


async def test_a_retry_is_counted_when_google_may_have_billed_the_first_try_and_not_when_it_refused(store) -> None:  # noqa: F811
    text = "Hola a todos."
    fake = FakeGoogleSpeech()
    fake.fail += [httpx.Response(429, json={}), httpx.Response(503, json={})]  # refused: nothing was spoken
    await say(store, fake, text, attempts=3)
    assert counted(store, MONTH) == len(text)
    fake.fail += [httpx.ReadTimeout("slow"), httpx.Response(500, json={})]  # either may have been billed
    await say(store, fake, text, attempts=3)
    assert counted(store, MONTH) == counted(store, TOTAL_SCOPE) == len(text) * 4
    assert len(fake.requests) == 6


async def test_a_retry_the_run_has_no_characters_left_for_is_not_sent(store) -> None:  # noqa: F811
    text = "Hola a todos."
    fake = FakeGoogleSpeech()
    fake.fail.append(httpx.ReadTimeout("slow"))
    with pytest.raises(BudgetExceededError) as stopped:
        await say(store, fake, text, attempts=3, limits=defaults(run=2 * len(text) - 1))
    assert len(fake.requests) == 1 and stopped.value.limit == "MAX_TTS_CHARACTERS"


async def test_unusable_audio_is_charged_and_not_paid_for_again(store) -> None:  # noqa: F811
    fake = FakeGoogleSpeech()
    fake.fail.append(httpx.Response(200, json={}))
    with pytest.raises(ProviderResponseError):
        await say(store, fake, attempts=3)
    assert len(fake.requests) == 1 and counted(store, MONTH) == len("Hola a todos.")


@pytest.mark.parametrize("limits", [dict(run=20), dict(month=20)], ids=["run", "month"])
async def test_a_character_limit_covers_every_lesson_and_stops_the_request_that_would_pass_it(store, limits) -> None:  # noqa: F811
    fake = FakeGoogleSpeech()
    await say(store, fake, "x" * 15, limits=defaults(**limits), task="t1")
    with pytest.raises(BudgetExceededError):
        await say(store, fake, "x" * 6, limits=defaults(**limits), task="t2")
    await say(store, fake, "x" * 5, limits=defaults(**limits), task="t2")
    assert [len(t) for t in fake.texts()] == [15, 5]


async def test_the_monthly_ledger_starts_again_on_the_first_of_the_utc_month(store) -> None:  # noqa: F811
    fake, limits = FakeGoogleSpeech(), defaults(month=10)
    await say(store, fake, "x" * 10, limits=limits, at=JANUARY)
    with pytest.raises(BudgetExceededError, match="next month starts"):
        await say(store, fake, "x", limits=limits, at=JANUARY)
    await say(store, fake, "x" * 10, limits=limits, at=FEBRUARY)
    assert counted(store, MONTH) == counted(store, "provider:tts:google:2027-02") == 10


def race_provider_month(url: str) -> None:
    """Eight workers, each its own lesson, race 40 reservations of 30 characters for a month of 400: exactly 13 are
    admitted, whatever the interleaving. Shared with the PostgreSQL suite (a new vendor name per run, so a reused
    database starts at zero)."""
    sessions = create_db(url)
    spend = SqlSpendRepository(sessions)
    vendor = new_id("vendor")
    limits = BudgetDefaults(provider_monthly={f"tts:{vendor}": TaskBudget(max_tts_characters=400)})
    admitted: list[int] = []
    barrier = threading.Barrier(8)

    def worker(n: int) -> None:
        account = task_account(spend, limits, task_id=f"{vendor}-t{n}", learner_id=None, budget=None, fence=None)
        barrier.wait(timeout=60)
        for _ in range(5):
            entry = new_id("preq")
            try:
                account.reserve(entry_id=entry, operation_id=f"pop_{entry}", attempt=1, capability=Capability.TTS,
                                operation="synthesize", provider=vendor, model="standard",
                                estimate=Estimate(characters=30, cost_usd=0.00012), timeout_seconds=60)
                admitted.append(n)
            except BudgetExceededError:
                pass

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    held = [e.estimate["tts_characters"] for n in range(8) for e in spend.entries(task_id=f"{vendor}-t{n}")]
    dispose(sessions)
    assert len(admitted) == len(held) == 13 and sum(held) == 390


def test_concurrent_lessons_never_pass_the_monthly_characters(tmp_path) -> None:
    race_provider_month(f"sqlite:///{tmp_path / 'db.sqlite'}")


async def test_one_lessons_own_limit_still_applies(store) -> None:  # noqa: F811
    fake = FakeGoogleSpeech()
    with pytest.raises(BudgetExceededError):
        await say(store, fake, "x" * 11, budget=TaskBudget(max_tts_characters=10))
    assert fake.requests == []


# --- configuration of the limits and the cap ----------------------------------------------------------------------------


def app_settings(*, provider: dict | None = None, **changes) -> Settings:
    return Settings(providers=google_settings(llm_input_price_per_mtok=1.0, llm_output_price_per_mtok=1.0,
                                              **(provider or {})), **changes)


def test_google_speech_is_bounded_by_its_own_price_under_the_cap() -> None:
    assert app_settings(budget_total_max_cost_usd=1.0).cost_cap_problems() == []
    unpriced = app_settings(budget_total_max_cost_usd=1.0, provider={"google_tts_price_per_mchar": None,
                                                                     "tts_price_per_mchar": 15.0})
    [problem] = unpriced.cost_cap_problems()
    assert "GOOGLE_TTS_PRICE_PER_MCHAR" in problem


def test_the_configured_limits_reach_the_budgets() -> None:
    settings = app_settings(budget_total_max_tts_characters=500,
                            provider={"google_tts_max_characters_per_month": 900})
    budgets = settings.budget_defaults()
    assert budgets.total == TaskBudget(max_tts_characters=500)
    assert budgets.provider_monthly == {"tts:google": TaskBudget(max_tts_characters=900)}
    assert app_settings().budget_defaults().provider_monthly == {"tts:google": TaskBudget()}  # counted, not limited
    assert Settings(providers=ProviderSettings(llm_routes={})).budget_defaults().provider_monthly == {}
    shown = summarize(settings)
    assert "max_tts_characters=500" in shown["run-wide cap"] and "characters per month 900" in shown["speech"]


def test_a_deployment_needs_a_voice_for_each_teaching_language() -> None:
    assert app_settings().narration_problems() == []  # the default voices speak both
    spanish = {"google_tts_voices": "es-ES-Standard-E"}
    [problem] = app_settings(provider=spanish).narration_problems()
    assert "taught in en" in problem
    with pytest.raises(ConfigError, match="taught in en"):  # every start, whatever TA_DEPLOYMENT is
        app_settings(provider=spanish).validate_runtime()
    assert app_settings(provider=spanish, audio_language="es-ES").narration_problems() == []
    assert app_settings().narration_problems(["es-MX"]) == []  # a regional tag is served by the language's own voice
    [configured] = app_settings(audio_language="es-MX").narration_problems()  # a configured one is taken literally
    assert "es-MX" in configured


@pytest.mark.parametrize(("changes", "problem"), [
    ({"audio_voice": "nova"}, "TA_AUDIO_VOICE='nova' is not one of GOOGLE_TTS_VOICES"),
    ({"audio_voice": "es-ES-Standard-E"}, "cannot narrate lessons taught in en"),
    ({"audio_voice": "es-ES-Standard-E", "audio_language": "es-ES"}, None),
    ({"audio_sample_rate": 32000}, "TA_AUDIO_SAMPLE_RATE=32000"),
    ({"audio_sample_rate": 48000}, None),
])
def test_narration_settings_left_over_from_another_provider_are_found_at_startup(changes, problem) -> None:
    found = app_settings(provider={"google_tts_voices": "es-ES-Standard-E,en-US-Standard-C"},
                         **changes).narration_problems()
    assert (len(found) == 1 and problem in found[0]) if problem else found == []


async def test_a_production_plan_checks_the_lessons_language_and_its_key_names_the_voice(tmp_path) -> None:
    def container(n: int, voices: str):
        return build_container(Settings(data_dir=tmp_path / str(n), log_json=False,
                                        providers=google_settings(google_tts_voices=voices)))

    async def plan(c, language: str):
        try:
            return await c.production.plan(ProductionTask(topic="Travel", level="A2", language=language,
                                                          subject="spanish", learner_id="l1"))
        finally:
            c.close()

    french = await plan(container(1, "es-ES-Standard-E,en-US-Standard-C"), "fr")
    assert any("taught in fr" in p for p in french.problems) and not french.ready
    first, added, other = [await plan(container(2 + i, v), "es") for i, v in enumerate((
        "es-ES-Standard-E,en-US-Standard-C", "es-ES-Standard-E,es-ES-Standard-G,en-US-Standard-C",
        "es-ES-Standard-F,es-ES-Standard-E,en-US-Standard-C"))]
    assert not any("GOOGLE_TTS" in p for p in first.problems)
    assert first.run_key == added.run_key != other.run_key  # only the voice that narrates the lesson counts


# --- OpenAI's ending speech models ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("model", [None, "tts-1", "tts-1-hd", "tts-1-1106", "gpt-4o-mini-tts",
                                   "gpt-4o-mini-tts-2025-12-15"])
@pytest.mark.parametrize("selected", ["primary", "fallback"])
def test_an_ending_openai_speech_model_cannot_be_selected(tmp_path, model, selected) -> None:
    chain = ({"tts_provider": "openai"} if selected == "primary"
             else {"tts_provider": "mock", "tts_fallback_provider": "openai"})
    settings = google_settings(**chain, tts_model=model)
    [problem] = settings.problems()
    assert f"'{model or 'gpt-4o-mini-tts'}'" in problem and "set TTS_PROVIDER=google" in problem
    assert problem in production_readiness(settings, {Capability.TTS})[0]  # a production run
    app = Settings(data_dir=tmp_path, log_json=False, providers=settings)
    assert any(problem in p for p in deployment.check(app).problems)  # the deployment check
    with pytest.raises(ConfigError, match="set TTS_PROVIDER=google"):  # the API and the worker
        build_container(app)
    regional = settings.model_copy(update={"tts_base_url": "https://eu.api.openai.com/v1"})
    assert regional.problems() == [problem]
    compatible = settings.model_copy(update={"tts_base_url": "https://speech.example/v1"})
    assert compatible.problems() == []  # another vendor's server


async def test_a_google_failure_is_never_answered_by_openai(tmp_path, monkeypatch) -> None:
    """Every OpenAI speech setting is present except the selection; Google is down, then refuses, then times out."""
    app = Settings(data_dir=tmp_path, log_json=False, providers=google_settings(
        tts_api_key="sk-speech-0123456789", tts_price_per_mchar=15.0, tts_max_attempts=1))
    c = build_container(app)
    try:
        assert [p.name for p in c.providers.tts.providers] == ["google"]
        assert c.providers.selector.select(Capability.TTS).fallbacks == ()
        [adapter] = c.providers.tts.providers
        fake = FakeGoogleSpeech()
        for failure in (httpx.Response(503, json={}), httpx.Response(403, json={}), httpx.ReadTimeout("slow")):
            fake.fail = [failure] * 5
            monkeypatch.setattr(adapter, "_http", google_tts(fake)._http)
            with pytest.raises(ProviderError) as failed:
                await c.providers.tts.synthesize(speech())
            assert "openai" not in str(failed.value).lower()
        assert {r.url.host for r in fake.requests} == {"texttospeech.googleapis.com"}
    finally:
        c.close()


# --- the speech health check of a deployment ------------------------------------------------------------------------------


def test_the_deployment_check_signs_in_and_finds_every_voice_without_speaking(monkeypatch) -> None:
    fake = FakeGoogleSpeech()
    monkeypatch.setattr("app.services.container.google_tts", lambda settings: google_tts(fake))
    settings = app_settings()
    assert deployment._speech_health(settings) == []
    assert [(r.method, r.url.path) for r in fake.requests] == [("GET", "/v1/voices")]
    fake.offered = ("es-ES-Standard-F", "es-ES-Standard-G", "es-ES-Standard-H")
    [missing] = deployment._speech_health(settings)
    assert "does not offer" in missing and "es-ES-Standard-E" in missing
    fake.fail.append(httpx.Response(403, json={"error": {"message": "Cloud Text-to-Speech API has not been used"}}))
    [refused] = deployment._speech_health(settings)
    assert "has not been used" in refused and PRIVATE_KEY_LINE not in refused
    requests = len(fake.requests)
    assert deployment._speech_health(Settings(providers=ProviderSettings(llm_routes={}))) == []
    assert len(fake.requests) == requests
