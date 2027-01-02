"""A whole lesson taught in Spanish and narrated by the Google speech adapter on a fake Google: what is spoken is exactly
the planned text, the subtitles say the same words, and the timeline and the subtitles follow the measured audio."""

from __future__ import annotations

import json

import httpx
import pytest

from app.config.settings import Settings
from app.providers.core.http import HttpClient
from app.providers.tts.openai import OpenAITTSProvider
from app.schemas.artifact import ArtifactType
from app.schemas.audio import AudioPlan, PresentationTimeline
from app.schemas.learner import LearnerProfileInput
from app.schemas.learning_cycle import CycleStep, StepKind
from app.schemas.task import TaskStatus
from app.schemas.video import VideoPlan
from app.schemas.workflow import NodeStatus
from app.services.container import build_container
from app.utils.audio import probe_audio
from tests.conftest import LEARNER, answers_for
from tests.fake_vendors import FakeGoogleSpeech, google_credentials, google_tts


async def spanish_lesson(c, language="es"):
    profile = json.loads(json.dumps(LEARNER["profile"]))
    profile["preferences"]["language_of_instruction"] = language
    c.learner_service.upsert("l1", LearnerProfileInput.model_validate(profile))
    task = await c.task_service.create_and_run(request=LEARNER["request"], learner_id="l1", user_id="u1")
    while task.status == TaskStatus.WAITING:
        task = await c.task_service.submit_assessment(task.task_id, answers_for(task))
    return task


@pytest.fixture
def online(monkeypatch) -> None:
    monkeypatch.delenv("TEACHING_AGENT_OFFLINE", raising=False)


def container(tmp_path, mock_llm, fake=None, **provider):
    settings = Settings(data_dir=tmp_path / "data", log_json=False, providers={
        "teaching_agent_mode": "production", "teaching_agent_offline": False, "llm_routes": {}, **provider})
    return build_container(settings, llm_providers={"mock": mock_llm}, tts_provider=google_tts(fake) if fake else None)


async def test_speech_subtitles_and_timeline_agree(tmp_path, online, mock_llm) -> None:
    fake = FakeGoogleSpeech()
    c = container(tmp_path, mock_llm, fake)
    try:
        task = await spanish_lesson(c)
        assert task.status == TaskStatus.COMPLETED, task.errors
        arts = c.task_service.artifacts(task.task_id)
        read = {a.type: c.artifacts.read(a.artifact_id) for a in arts if a.type != ArtifactType.AUDIO_ASSET}
        plan = AudioPlan.model_validate_json(read[ArtifactType.AUDIO_PLAN])
        timeline = PresentationTimeline.model_validate_json(read[ArtifactType.PRESENTATION_TIMELINE])
        video = VideoPlan.model_validate_json(read[ArtifactType.VIDEO_PLAN])

        assert plan.voice == "es-ES-Standard-E" and plan.segments
        assert set(fake.texts()) == {s.text for s in plan.segments}  # the planned text, unchanged
        assert all(b["voice"] == {"languageCode": "es-ES", "name": "es-ES-Standard-E"} for b in fake.bodies())

        audio = {a.artifact_id: c.artifacts.read(a.artifact_id) for a in arts if a.type == ArtifactType.AUDIO_ASSET}
        cues = video.subtitle_track.subtitles
        texts = {s.segment_id: s.text for s in plan.segments}
        assert len(timeline.segments) == len(plan.segments)
        for segment in timeline.segments:
            measured = probe_audio(audio[segment.audio_artifact_id]).duration
            assert segment.duration == pytest.approx(measured, abs=0.001)
            own = [q for q in cues if segment.start_time - 0.001 <= q.start_time < segment.end_time]
            assert " ".join(" ".join(q.text for q in own).split()) == " ".join(texts[segment.segment_id].split())
            assert own[-1].end_time <= segment.end_time + 0.001

        spoken = [e for e in c.task_service.events(task.task_id) if e.type == "provider.request_completed"
                  and e.data["capability"] == "tts" and e.data["operation"] == "synthesize"]
        assert {e.data["provider"] for e in spoken} == {"google"}
        assert sum(e.data["usage"]["characters"] for e in spoken) == sum(map(len, fake.texts()))
    finally:
        c.close()


async def test_a_learners_regional_spanish_is_narrated_by_a_spanish_voice(tmp_path, online, mock_llm) -> None:
    fake = FakeGoogleSpeech()
    c = container(tmp_path, mock_llm, fake)
    try:
        task = await spanish_lesson(c, "es-MX")
        assert task.status == TaskStatus.COMPLETED, task.errors
        assert {b["voice"]["name"] for b in fake.bodies()} == {"es-ES-Standard-E"}
    finally:
        c.close()


@pytest.mark.parametrize("left", [TaskStatus.FAILED, TaskStatus.RUNNING])  # RUNNING: its worker was stopped
async def test_a_lesson_planned_with_a_voice_that_is_gone_finishes_on_google(tmp_path, online, mock_llm, left) -> None:
    """OpenAI speech ends while a lesson is unfinished: after the switch, resuming it plans only the narration again."""
    def gone(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "the model does not exist"}})

    http = HttpClient(provider="openai", base_url="https://api.openai.com/v1", timeout_seconds=5.0,
                      transport=httpx.MockTransport(gone))
    settings = Settings(data_dir=tmp_path / "data", log_json=False, providers={
        "teaching_agent_mode": "production", "teaching_agent_offline": False, "llm_routes": {}})
    c = build_container(settings, llm_providers={"mock": mock_llm}, tts_provider=OpenAITTSProvider(http, languages=["es-ES"]))
    task = await spanish_lesson(c)
    assert task.status == TaskStatus.FAILED and task.errors[-1].node_id == "audio_policy"  # no segment was voiced
    if left == TaskStatus.RUNNING:
        task.status = left
        task.workflow.node_states["audio_policy"].status = NodeStatus.PENDING
        task.workflow.node_states["synthesize_audio"].status = NodeStatus.RUNNING
        c.task_service.save(task)
    lesson = task.workflow.node_states["render_presentation"].finished_at
    c.close()

    fake = FakeGoogleSpeech()
    c = container(tmp_path, mock_llm, fake)
    try:
        again = c.task_service.run if left == TaskStatus.RUNNING else c.task_service.resume
        task = await again(task.task_id)
        assert task.status == TaskStatus.COMPLETED, task.errors
        assert {b["voice"]["name"] for b in fake.bodies()} == {"es-ES-Standard-E"}
        assert task.workflow.node_states["render_presentation"].finished_at == lesson  # kept, not paid for again
    finally:
        c.close()


async def test_a_used_up_month_leaves_the_learning_cycle_resumable(tmp_path, online, mock_llm) -> None:
    fake = FakeGoogleSpeech()
    google = {"tts_provider": "google", "google_tts_credentials": google_credentials()}
    c = container(tmp_path, mock_llm, fake, **google, google_tts_max_characters_per_month=1)
    step = CycleStep(step_id="s1", index=0, kind=StepKind.LESSON, child_key="k")
    try:
        task = await spanish_lesson(c)
        assert task.status == TaskStatus.FAILED and fake.texts() == []
        seen = c.learning_cycle_service._task_observation(task, step)
        assert seen.failure.retryable and "monthly limit resets" in seen.failure.message
    finally:
        c.close()
    c = container(tmp_path, mock_llm, fake, **google)  # the limit has room again
    try:
        task = await c.task_service.resume(task.task_id)
        assert task.status == TaskStatus.COMPLETED, task.errors
    finally:
        c.close()
