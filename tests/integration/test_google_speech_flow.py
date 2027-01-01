"""A whole lesson taught in Spanish and narrated by the Google speech adapter on a fake Google: what is spoken is exactly
the planned text, the subtitles say the same words, and the timeline and the subtitles follow the measured audio."""

from __future__ import annotations

import json

import pytest

from app.config.settings import Settings
from app.schemas.artifact import ArtifactType
from app.schemas.audio import AudioPlan, PresentationTimeline
from app.schemas.learner import LearnerProfileInput
from app.schemas.task import TaskStatus
from app.schemas.video import VideoPlan
from app.services.container import build_container
from app.utils.audio import probe_audio
from tests.conftest import LEARNER, answers_for
from tests.fake_vendors import FakeGoogleSpeech, google_tts


async def spanish_lesson(c):
    profile = json.loads(json.dumps(LEARNER["profile"]))
    profile["preferences"]["language_of_instruction"] = "es"
    c.learner_service.upsert("l1", LearnerProfileInput.model_validate(profile))
    task = await c.task_service.create_and_run(request=LEARNER["request"], learner_id="l1", user_id="u1")
    while task.status == TaskStatus.WAITING:
        task = await c.task_service.submit_assessment(task.task_id, answers_for(task))
    return task


@pytest.fixture
def online(monkeypatch) -> None:
    monkeypatch.delenv("TEACHING_AGENT_OFFLINE", raising=False)


async def test_speech_subtitles_and_timeline_agree(tmp_path, online, mock_llm) -> None:
    fake = FakeGoogleSpeech()
    settings = Settings(data_dir=tmp_path / "data", log_json=False, providers={
        "teaching_agent_mode": "production", "teaching_agent_offline": False, "llm_routes": {}})
    c = build_container(settings, llm_providers={"mock": mock_llm}, tts_provider=google_tts(fake))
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
