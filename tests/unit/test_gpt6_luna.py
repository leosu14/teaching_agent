"""GPT-6 Luna on the OpenAI adapter, and the safeguard for models OpenAI shuts down. Everything runs on fakes; whether
Luna teaches as well as the model it replaces is a paid evaluation, not something these tests show."""

from __future__ import annotations

import json
import logging
from datetime import date

import httpx
import pytest

from app.config.providers import ProviderSettings, apply_llm_overrides
from app.config.routing import ConfigError, ModelProfile, RoutingTarget, load_routing
from app.config.settings import REPO_ROOT, Settings
from app.providers.llm.base import LLMMessage, LLMRequest
from app.providers.llm.mock_responders import default_responders
from app.providers.llm.openai_compatible import OpenAICompatibleLLMProvider
from app.providers.managed import llm_estimate
from app.schemas.common import TokenUsage
from app.schemas.task import TaskStatus
from app.schemas.teaching import LearnerInput, StartTeachingSession, TeachingSessionStatus
from app.services.container import build_container, build_llm_providers
from tests.conftest import EVALUATION_ANSWERS, evaluation_answers_for, run_lesson
from tests.fake_vendors import FAKE_KEY, FakeChatModel, FakeOpenAI, http_client
from tests.teaching_fixtures import KEY, _copy, answer_for, scenario, settings_for

LUNA = "gpt-6-luna"
ROUTING = REPO_ROOT / "config" / "routing.toml"
LUNA_PARAMS = {"reasoning_effort": "none", "service_tier": "default", "prompt_cache_options": {"mode": "explicit"}}
BEFORE, SHUTDOWN = date(2027, 1, 13), date(2027, 1, 14)


def providers(**overrides) -> ProviderSettings:
    values = dict(teaching_agent_mode="production", teaching_agent_offline=False, llm_routes={}, llm_provider="openai",
                  llm_model=LUNA, openai_api_key=FAKE_KEY)
    return ProviderSettings(**{**values, **overrides})


def routed(**overrides):
    return apply_llm_overrides(load_routing(ROUTING), providers(**overrides))


class FakeLuna(FakeOpenAI):
    """Refuses, as OpenAI documents for Luna, sampling parameters and Chat Completions tools beside any reasoning
    effort but `none` (an unset one is `medium`)."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content)
            bad = [k for k in ("temperature", "top_p", "tools") if k in body]
            if body["model"] != LUNA or "max_tokens" in body or (bad and body.get("reasoning_effort") != "none"):
                self.requests.append(request)
                return httpx.Response(400, json={"error": {"message": f"unsupported: {bad}"}})
        return super().__call__(request)


def adapter(fake: FakeLuna, **overrides) -> OpenAICompatibleLLMProvider:
    return OpenAICompatibleLLMProvider(http_client("openai", "https://api.openai.example/v1", fake),
                                       model_params=routed(**overrides).request_params("openai"))


def request(**overrides) -> LLMRequest:
    values = dict(model=LUNA, system="Eres un profesor.", messages=[LLMMessage(role="user", content="Hola")],
                  max_output_tokens=1000, agent_id="teacher")
    return LLMRequest(**{**values, **overrides})


@pytest.fixture
def online(monkeypatch):
    monkeypatch.delenv("TEACHING_AGENT_OFFLINE", raising=False)


# --- requests ------------------------------------------------------------------------------------------------


def test_the_configured_adapter_sends_lunas_parameters_and_only_to_luna(tmp_path) -> None:
    settings = Settings(data_dir=tmp_path, providers=providers())
    llm = build_llm_providers(settings, routed())["openai"]
    body, _ = llm.build_body(request(temperature=0.3))
    assert {k: body[k] for k in LUNA_PARAMS} == LUNA_PARAMS
    assert body["model"] == LUNA and body["max_completion_tokens"] == 1000 and body["temperature"] == 0.3
    other, _ = llm.build_body(request(model="gpt-4.1-mini"))
    assert not LUNA_PARAMS.keys() & other.keys()


def test_reasoning_effort_is_configurable_and_checked() -> None:
    params = routed(llm_reasoning_effort="low").request_params("openai")[LUNA]
    assert params == {**LUNA_PARAMS, "reasoning_effort": "low"}
    assert routed(llm_model="gpt-x", llm_reasoning_effort="low").request_params("openai") == {
        "gpt-x": {"reasoning_effort": "low"}}
    assert providers(llm_reasoning_effort="none", llm_temperature=0.2).problems() == []
    [clash] = providers(llm_reasoning_effort="low", llm_temperature=0.2).problems()
    assert "LLM_TEMPERATURE is not accepted" in clash
    [other] = providers(llm_provider="anthropic", anthropic_api_key="k", llm_reasoning_effort="low").problems()
    assert "LLM_REASONING_EFFORT applies to" in other


def test_a_temperature_is_refused_for_any_routed_model_that_reasons() -> None:
    base = load_routing(ROUTING)
    with_temperature = base.model_copy(update={"temperature": 0.2})
    assert apply_llm_overrides(with_temperature, providers()).temperature == 0.2  # effort none accepts it
    with pytest.raises(ConfigError, match="reasoning effort 'low'"):
        apply_llm_overrides(with_temperature, providers(llm_reasoning_effort="low"))
    base.models[LUNA].request_params["reasoning_effort"] = "high"
    with pytest.raises(ConfigError, match="reasoning effort 'high'"):
        apply_llm_overrides(base, providers(llm_model="gpt-x", llm_fallback_provider="openai", llm_fallback_model=LUNA,
                                            llm_temperature=0.3))


def test_a_profile_cannot_replace_what_the_application_sends() -> None:
    with pytest.raises(ValueError, match="max_completion_tokens"):
        ModelProfile(provider="openai", request_params={"max_completion_tokens": 128000})


async def test_reported_cache_writes_are_not_silent(online, caplog) -> None:
    def reply(_request):
        return httpx.Response(200, json={"model": LUNA, "choices": [{"message": {"content": "Hola"}}],
                                         "usage": {"prompt_tokens": 2000, "completion_tokens": 5,
                                                   "prompt_tokens_details": {"cache_write_tokens": 1500}}})

    await OpenAICompatibleLLMProvider(http_client("openai", "https://a.example/v1", reply)).generate(request())
    assert "1500 cache write tokens" in caplog.text


# --- prices --------------------------------------------------------------------------------------------------


def test_luna_is_priced_by_the_routing_file_and_the_environment_overrides_it() -> None:
    usage = TokenUsage(input_tokens=100_000, output_tokens=100_000)
    listed = load_routing(ROUTING).pricing[LUNA]
    assert routed().cost(LUNA, usage) == pytest.approx((listed.input_per_mtok + listed.output_per_mtok) / 10)
    assert routed().unpriced_models == []
    override = routed(llm_input_price_per_mtok=3.0, llm_output_price_per_mtok=7.0)
    assert override.cost(LUNA, usage) == pytest.approx(1.0)
    assert override.cost(LUNA, TokenUsage(input_tokens=1_000_000, cached_input_tokens=1_000_000)) == pytest.approx(
        3.0 * listed.long_context_input_factor)  # the long-context factors survive the override
    dated = routed(llm_model=f"{LUNA}-2027-03-01", llm_input_price_per_mtok=3.0, llm_output_price_per_mtok=7.0)
    assert dated.pricing[f"{LUNA}-2027-03-01"].long_context_above_tokens == listed.long_context_above_tokens


def test_a_long_prompt_is_priced_in_full_at_the_long_context_rate() -> None:
    config = routed()
    p = config.pricing[LUNA]
    edge = p.long_context_above_tokens
    assert config.cost(LUNA, TokenUsage(input_tokens=edge, output_tokens=1000)) == pytest.approx(
        (edge * p.input_per_mtok + 1000 * p.output_per_mtok) / 1e6)
    assert config.cost(LUNA, TokenUsage(input_tokens=edge + 1, output_tokens=1000)) == pytest.approx(
        ((edge + 1) * p.input_per_mtok * 2 + 1000 * p.output_per_mtok * 1.5) / 1e6)
    reserved = llm_estimate(request(system="ñ" * edge), config.cost).cost_usd
    assert reserved >= config.cost(LUNA, TokenUsage(input_tokens=edge + 1, output_tokens=1000))


# --- shutdown dates ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["gpt-4.1-mini", "gpt-4.1-mini-2025-04-14"])
def test_a_model_warns_before_its_shutdown_and_is_refused_from_that_day(model) -> None:
    settings = Settings(providers=providers(llm_model=model))
    problems, [warning] = settings.model_shutdowns(BEFORE)
    assert problems == [] and "(days left: 1); move to 'gpt-6-luna'" in warning
    [problem], warnings = settings.model_shutdowns(SHUTDOWN)
    assert warnings == [] and f"'{model}'" in problem and "gpt-6-luna" in problem


def test_every_routed_model_is_checked_but_not_other_endpoints_offline_or_luna() -> None:
    def gone(**overrides) -> list[str]:
        return Settings(providers=providers(**overrides)).model_shutdowns(SHUTDOWN)[0]

    assert gone() == [] and Settings(providers=providers()).model_shutdowns(BEFORE) == ([], [])
    assert len(gone(llm_fallback_provider="openai", llm_fallback_model="gpt-4.1-mini")) == 1
    assert len(gone(llm_routes={"teacher": ("openai", "gpt-4.1-mini")})) == 1
    assert gone(llm_model="gpt-4.1-mini", openai_base_url="https://x.openai.azure.com/openai/v1") == []
    assert gone(llm_model="gpt-4.1-mini", teaching_agent_mode="offline") == []


def test_startup_refuses_a_shut_down_model_and_logs_a_leaving_one(monkeypatch, caplog) -> None:
    settings = Settings(providers=providers(llm_model="gpt-4.1-mini"))
    with pytest.raises(ConfigError, match="'gpt-5-mini' .openai. was shut down"):  # 2026-12-11
        Settings(providers=providers(llm_model="gpt-5-mini")).validate_runtime()
    monkeypatch.setattr(Settings, "model_shutdowns", lambda self: ([], ["leaves soon"]))
    with caplog.at_level(logging.WARNING):
        settings.validate_runtime()
    assert "leaves soon" in caplog.text


def test_the_replacement_profiles_name_their_provider() -> None:
    config = load_routing(ROUTING)
    assert config.profile(RoutingTarget(provider="anthropic", model=LUNA)) is None
    assert config.models["gpt-4.1-mini"].shutdown == SHUTDOWN


# --- every workflow on Luna's request contract -----------------------------------------------------------------


def luna_container(settings: Settings, fake: FakeLuna, **overrides):
    c = build_container(settings, llm_providers={"openai": adapter(fake, **overrides)})
    fake.chat.prompts.update({c.agents.get(a.id).system_prompt: a.id for a in c.agents.describe()})
    return c


def check_bodies(fake: FakeLuna) -> None:
    bodies = fake.bodies("/v1/chat/completions")
    assert bodies and all({k: b[k] for k in LUNA_PARAMS} == LUNA_PARAMS for b in bodies)
    assert all(b["response_format"]["type"] in ("json_schema", "json_object") for b in bodies)
    assert not any("tools" in b or "functions" in b for b in bodies)  # the application calls its tools itself


async def test_a_lesson_and_its_evaluation_run_on_luna(online, tmp_path) -> None:
    fake = FakeLuna(FakeChatModel(default_responders()))
    c = luna_container(Settings(data_dir=tmp_path / "data", log_json=False, providers=providers()), fake)
    try:
        lesson = await run_lesson(c)
        assert lesson.status == TaskStatus.COMPLETED, lesson.errors
        evaluation = await c.task_service.start_evaluation(lesson.task_id, user_id="u1")
        done = await c.task_service.submit_answers(evaluation.task_id,
                                                   evaluation_answers_for(evaluation, EVALUATION_ANSWERS))
        assert done.status == TaskStatus.COMPLETED, done.errors
        assert lesson.cost.actual_cost_usd > 0
        check_bodies(fake)
    finally:
        c.close()


async def test_a_tutoring_session_runs_on_luna(online, teaching_lesson, tmp_path) -> None:
    source, lesson_task = teaching_lesson
    _copy(source, tmp_path / "data")
    fake = FakeLuna(FakeChatModel(default_responders()))
    c = luna_container(settings_for(tmp_path / "data", providers=providers()), fake)
    try:
        view = await c.teaching_service.start(lesson_task, StartTeachingSession(idempotency_key="k1"))
        for i, item in enumerate(scenario()["script"]):
            text = item["say"]
            if item["kind"] != "question":
                state = (await c.teaching_service.view(view.session_id)).state
                text = answer_for(state.waiting_question, KEY, item["say"])
            await c.teaching_service.submit(view.session_id, LearnerInput(
                answer=text, client_turn_id=f"c{i}", **({"kind": "question"} if item["kind"] == "question" else {})))
        assert (await c.teaching_service.view(view.session_id)).status == TeachingSessionStatus.COMPLETED
        check_bodies(fake)
    finally:
        c.close()
