"""Application settings. Everything provider-specific comes from the environment or config files."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config.production import ProductionSettings
from app.config.providers import ProviderSettings
from app.config.routing import ConfigError
from app.config.storage import S3Settings
from app.schemas.audio import Voice, language_matches, primary_language, voices_for
from app.schemas.curriculum import CurriculumConfig, FeasibilityConfig
from app.schemas.generative_video import GeneratedVideoConfig
from app.schemas.pedagogy import (
    AdaptiveQuestioningPolicy,
    DifficultyBands,
    PedagogyConfig,
    PlannerConfig,
)
from app.schemas.assessment import AssessmentConfig
from app.schemas.teaching import TeachingConfig
from app.schemas.usage import BudgetDefaults, TaskBudget
from app.schemas.video import VideoConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
COURSES_DIR = REPO_ROOT / "courses"


def course_path(entry: str) -> Path:
    """A TA_COURSES entry: the name of a bundled course (`spanish-a1-b1` is courses/spanish-a1-b1.json), or a path
    to a course file."""
    entry = entry.strip()
    if "/" not in entry and "\\" not in entry and not entry.endswith(".json"):
        return COURSES_DIR / f"{entry}.json"
    return Path(entry)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TA_", env_file=".env", extra="ignore")

    # Deployment profile (MVP item 8, docs/deployment.md). "development" (the default) changes nothing. "production"
    # is a deployed pilot: the API and the worker refuse to start unless the deployment checks pass
    # (`deployment_problems`): PostgreSQL under schema migrations, the S3 object store, the signed identity gateway,
    # daily spending caps on, and a declared hard cap at every real vendor in use.
    deployment: Literal["development", "production"] = "development"

    data_dir: Path = REPO_ROOT / "var"
    database_url: str | None = None
    # How the schema is managed (app/storage/migrate.py): "create" makes missing tables on startup; "migrations"
    # requires the database at the newest Alembic revision. Unset: "migrations" in production, "create" otherwise.
    database_schema: Literal["create", "migrations"] | None = None
    # Where artifact bytes go: "filesystem" (TA_OBJECT_STORE_DIR, one machine) or "s3" (any S3-compatible bucket).
    object_store: Literal["filesystem", "s3"] = "filesystem"
    object_store_dir: Path | None = None
    s3_bucket: str | None = None
    s3_region: str = "us-east-1"
    s3_endpoint_url: str | None = None  # unset: AWS; set for MinIO, R2, ...
    s3_prefix: str = ""
    s3_path_style: bool | None = None  # unset: path style for a custom endpoint, virtual-hosted for AWS
    s3_allow_http: bool = False  # plain http only for a store on a private network
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None
    s3_session_token: SecretStr | None = None
    s3_timeout_seconds: float = Field(default=60.0, gt=0, le=3600)
    # Hard spending caps the operator has set in each vendor's own console, declared here as `vendor=USD per month`
    # (comma-separated, e.g. "openai=200,tavily=30"). The application cannot set them; a production deployment
    # refuses to start while a real vendor in use has none declared, so the step cannot be forgotten.
    vendor_caps: str = ""
    routing_file: Path = REPO_ROOT / "config" / "routing.toml"

    # LLM, TTS, image and search providers: unprefixed variables (LLM_PROVIDER, TTS_PROVIDER, ...), see
    # app/config/providers.py. Every capability defaults to its mock provider.
    providers: ProviderSettings = Field(default_factory=ProviderSettings)
    # Budget of a production task (MAX_LLM_REQUESTS, MAX_GENERATED_IMAGES, ...): see app/config/production.py.
    production: ProductionSettings = Field(default_factory=ProductionSettings)
    retrieval_provider: Literal["local"] = "local"
    video_composer: Literal["ffmpeg", "mock"] = "ffmpeg"  # ffmpeg: real MP4; mock: a manifest, for tests
    presentation_renderer: Literal["pptx", "mock"] = "pptx"  # pptx: local python-pptx; mock: JSON for tests
    corpus_dir: Path = REPO_ROOT / "fixtures" / "demo"
    # Authored courses (MVP item 5): comma-separated course names or files. When set, the courses ARE the knowledge
    # base (TA_CORPUS_DIR/knowledge_base.json is not read); each is validated at startup and an invalid course stops
    # the application. Unset: the fixture knowledge base in TA_CORPUS_DIR, as before.
    courses: str = ""

    max_revisions: int = Field(default=2, ge=0, le=10)
    revision_exhausted_policy: Literal["fail", "accept_with_warnings"] = "fail"
    diagnostic_max_rounds: int = Field(default=2, ge=1, le=5)
    diagnostic_memory_confidence: float = Field(default=0.6, ge=0, le=1)
    diagnostic_max_questions: int = Field(default=12, ge=1, le=50)  # adaptive questioning budget per diagnostic
    diagnostic_max_follow_ups: int = Field(default=1, ge=0, le=5)  # follow-up questions per missed concept
    # Adaptive pedagogy (see PedagogyConfig): difficulty bands, the mastery target and the lesson time budget.
    pedagogy_band_guided: float = Field(default=0.3, gt=0, lt=1)
    pedagogy_band_independent: float = Field(default=0.6, gt=0, lt=1)
    pedagogy_band_consolidation: float = Field(default=0.8, gt=0, lt=1)
    pedagogy_mastery_target: float = Field(default=0.8, gt=0, le=1)
    pedagogy_max_target_concepts: int = Field(default=2, ge=1, le=10)
    pedagogy_lesson_minutes: int | None = Field(default=None, ge=5, le=240)  # unset: the learner's session length
    curriculum_evidence_required: int = Field(default=2, ge=1, le=20)  # evidence before an objective is mastered
    curriculum_completion_rule: Literal["all_required_mastered", "targets_mastered"] = "all_required_mastered"
    curriculum_sessions_per_week: float = Field(default=3, gt=0, le=21)  # for target-date feasibility warnings
    research_requirement: Literal["mandatory", "optional"] = "mandatory"
    research_max_results: int = Field(default=5, ge=1, le=50)
    research_max_sources: int = Field(default=6, ge=1, le=50)
    research_min_reliability: float = Field(default=0.5, ge=0, le=1)
    research_cache: bool = True
    visual_failure_policy: Literal["fail", "continue"] = "fail"
    visual_max_per_lesson: int = Field(default=6, ge=0, le=20)
    visual_max_candidates: int = Field(default=3, ge=1, le=10)
    presentation_aspect_ratio: Literal["16:9", "4:3"] = "16:9"
    presentation_max_slides: int = Field(default=20, ge=2, le=30)
    audio_failure_policy: Literal["fail", "continue"] = "fail"
    audio_language: str | None = Field(default=None, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
    audio_voice: str | None = None
    audio_speaking_rate: float = Field(default=1.0, ge=0.5, le=2.0)
    audio_format: str = "wav"
    audio_sample_rate: int | None = Field(default=None, ge=8000, le=192000)
    audio_max_words_per_segment: int = Field(default=80, ge=5, le=400)
    audio_silent_slide_seconds: float = Field(default=3.0, gt=0, le=60)
    video_failure_policy: Literal["fail", "continue"] = "fail"  # fail: video is required; continue: optional
    # Output format overrides. Unset values keep the VideoConfig defaults (1920x1080, 30 fps, H.264/AAC in MP4).
    video_width: int | None = None
    video_height: int | None = None
    video_fps: int | None = None
    video_bitrate_kbps: int | None = None
    video_background: str | None = None
    video_transition: Literal["cut", "fade"] | None = None
    video_fade_seconds: float | None = None
    video_duration_tolerance: float | None = None
    video_subtitles: bool | None = None
    video_subtitle_max_chars: int | None = None
    video_font_path: Path | None = None  # a TrueType font for slide text and subtitles; default: Pillow's bundled one
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    video_timeout_seconds: float = Field(default=1200.0, gt=0)
    video_work_dir: Path | None = None  # scratch space for composition; default: <data_dir>/work
    video_keep_failed_work: bool = True  # keep a failed composition's scratch directory for diagnosis

    # Optional generated video segments (a lesson asks for them with the "video.generated_segments" capability).
    # Budgets: MAX_GENERATED_VIDEO_SEGMENTS, MAX_GENERATED_VIDEO_SECONDS, MAX_VIDEO_GENERATION_COST_USD; the
    # provider: VIDEO_GENERATION_PROVIDER (see app/config/providers.py). Unset values keep GeneratedVideoConfig's.
    generated_video_enabled: bool = True
    generated_video_min_seconds: float | None = Field(default=None, gt=0, le=60)
    generated_video_max_seconds: float | None = Field(default=None, gt=0, le=60)
    generated_video_required: bool = False
    generated_video_failure_policy: Literal["fail", "continue"] = "fail"  # for required segments
    generated_video_strategy: Literal["full_frame_replace", "inset"] = "full_frame_replace"
    generated_video_poll_interval_seconds: float | None = Field(default=None, ge=0, le=600)
    generated_video_poll_timeout_seconds: float | None = Field(default=None, gt=0, le=86400)
    generated_video_poll_max_attempts: int | None = Field(default=None, ge=1, le=10000)

    # Interactive teaching sessions (opt-in, per lesson): the deterministic policy's thresholds. Unset values keep
    # TeachingConfig's defaults; a session keeps the configuration it started with.
    teaching_start_difficulty: int | None = Field(default=None, ge=1, le=10)
    teaching_max_difficulty: int | None = Field(default=None, ge=1, le=10)
    teaching_increase_after: int | None = Field(default=None, ge=1, le=20)  # consecutive correct -> harder
    teaching_decrease_after: int | None = Field(default=None, ge=1, le=20)  # consecutive incorrect -> easier
    teaching_max_hint_level: int | None = Field(default=None, ge=0, le=3)
    teaching_reveal_answer_in_hints: bool | None = None
    teaching_demonstration_correct: int | None = Field(default=None, ge=1, le=50)
    teaching_max_incorrect: int | None = Field(default=None, ge=1, le=50)
    teaching_max_questions: int | None = Field(default=None, ge=1, le=100)
    teaching_max_turns: int | None = Field(default=None, ge=4, le=400)

    # Semantic assessment: the deterministic grade's thresholds (TA_ASSESSMENT_*). Unset values keep
    # AssessmentConfig's defaults. A model's own score or outcome never overrides them.
    assessment_correct_threshold: float | None = Field(default=None, gt=0, le=1)
    assessment_partial_threshold: float | None = Field(default=None, ge=0, lt=1)
    assessment_accept_confidence: float | None = Field(default=None, gt=0, le=1)
    assessment_min_confidence: float | None = Field(default=None, ge=0, le=1)
    assessment_mid_confidence: Literal["partial", "uncertain"] | None = None
    assessment_semantic_enabled: bool | None = None  # False: free text the rules cannot decide is UNCERTAIN
    assessment_accent_insensitive_languages: str | None = None  # comma-separated, e.g. "es,pt"

    # API authentication (see docs/security.md). Every route but /health requires an authenticated principal and
    # there is no anonymous mode. "gateway" (the default, for production): a trusted auth gateway in front of the API
    # authenticates the user and forwards the identity in HMAC-signed headers (TA_AUTH_GATEWAY_SECRET is required;
    # without it the API refuses to start). "static": bearer tokens from a local JSON file
    # (TA_AUTH_STATIC_TOKENS_FILE), for development only; tests inject their own authenticator.
    auth_mode: Literal["gateway", "static"] = "gateway"
    auth_gateway_secret: SecretStr | None = None
    auth_gateway_max_skew_seconds: int = Field(default=300, ge=1, le=3600)
    auth_static_tokens_file: Path | None = None

    # Budgets of work that carries none of its own (see BudgetDefaults and docs/configuration.md). Every task without
    # a budget in its metadata gets the production limits above (MAX_LLM_REQUESTS, ...). A teaching session's teacher
    # turns and the grading of one API assessment attempt have their own limits (TA_BUDGET_SESSION_*,
    # TA_BUDGET_ATTEMPT_*). The daily caps per learner and across all work (UTC days) are off unless set.
    budget_session_max_llm_requests: int | None = Field(default=200, ge=0)
    budget_session_max_llm_tokens: int | None = Field(default=400_000, ge=0)
    budget_session_max_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    budget_attempt_max_llm_requests: int | None = Field(default=6, ge=0)
    budget_attempt_max_llm_tokens: int | None = Field(default=100_000, ge=0)
    budget_attempt_max_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    budget_learner_daily_max_llm_requests: int | None = Field(default=None, ge=0)
    budget_learner_daily_max_llm_tokens: int | None = Field(default=None, ge=0)
    budget_learner_daily_max_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    budget_global_daily_max_llm_requests: int | None = Field(default=None, ge=0)
    budget_global_daily_max_llm_tokens: int | None = Field(default=None, ge=0)
    budget_global_daily_max_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    # The run-wide cap: one USD limit for all paid work together (tasks, sessions, grading, every learner), reserved
    # before each paid call and never reset (a temporary stack's whole run; docs/production.md, "Run-wide cap").
    # When set, every paid capability in use must have a price, and a paid call outside it is refused.
    budget_total_max_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    # The run-wide count of image-generation attempts (every attempt sent, failed ones included), reserved before each
    # like the USD cap. Unset: no run-wide count (each task keeps MAX_GENERATED_IMAGES).
    budget_total_max_generated_images: int | None = Field(default=None, ge=0)
    # The run-wide count of characters sent to speech providers, reserved before each request like the USD cap. Unset: no
    # run-wide count (each task keeps MAX_TTS_CHARACTERS).
    budget_total_max_tts_characters: int | None = Field(default=None, ge=0)
    # A reservation nobody settled this long after its attempt's timeout is presumed abandoned (crashed process): it
    # is then recorded as `unknown` and its estimate charged.
    spend_reservation_grace_seconds: float = Field(default=60.0, ge=0, le=3600)

    # The task worker (app/services/worker.py; docs/architecture.md, background worker). The API only queues task
    # work; a worker process (`python -m app.services.worker`) runs it. `worker_embedded` runs one inside the API
    # process instead, for local development with a single process.
    worker_embedded: bool = False
    # Development only (app/api/routes/dev_reload.py): serve app/api/web/ from disk and reload open pages when it
    # changes. Off by default; refused under TA_DEPLOYMENT=production.
    dev_live_reload: bool = False
    worker_poll_seconds: float = Field(default=1.0, gt=0, le=60)
    job_max_attempts: int = Field(default=3, ge=1, le=20)  # attempts of a job whose worker errors or dies
    job_retry_backoff_seconds: float = Field(default=5.0, ge=0, le=3600)  # doubled per failed attempt
    job_retry_max_backoff_seconds: float = Field(default=300.0, ge=0, le=86400)
    job_busy_retry_seconds: float = Field(default=10.0, ge=0, le=3600)  # the task's lease was held by another worker
    # How often a serving worker sweeps (app/services/sweeper.py): tasks a killed worker left mid-run, and the
    # learning sweep below; 0 turns it off (then run `python -m app.services.worker --sweep` from cron instead, and
    # declare it with TA_SWEEP_EXTERNAL in production).
    worker_sweep_seconds: float = Field(default=60.0, ge=0, le=86400)
    # The learning sweep (issue #66 PR 3, docs/deployment.md "The sweeper"): each pass of a serving worker refreshes
    # at most `sweep_batch` learners' curricula, reconciles as many cycles and publishes as many teaching outboxes,
    # resuming where the previous pass stopped (round robin: every one is reached within ceil(N / batch) passes).
    # `--sweep` (cron) walks all of them, `sweep_batch` at a time. Production refuses TA_WORKER_SWEEP_SECONDS=0 unless
    # TA_SWEEP_EXTERNAL=true declares that cron runs `--sweep` instead.
    sweep_batch: int = Field(default=100, ge=1, le=10000)
    sweep_external: bool = False

    # The progress streams (GET /tasks/{id}/stream, GET /learning-cycles/{id}/stream; app/services/progress_stream.py).
    # A stream reads the database every `stream_poll_seconds`, delivers an event only once the table's highest `seq`
    # read at least `stream_settle_seconds` earlier covers it (defence in depth: event appends already commit in `seq`
    # order, docs/architecture.md), sends a heartbeat comment after `stream_heartbeat_seconds` without a frame (well
    # inside the gateway's 300 s timeout) and asks the client to reconnect after `stream_max_seconds`. Open streams are capped per principal and per process.
    stream_max_seconds: float = Field(default=600.0, gt=0, le=86400)
    stream_poll_seconds: float = Field(default=1.0, gt=0, le=60)
    stream_settle_seconds: float = Field(default=2.0, ge=0, le=300)
    stream_heartbeat_seconds: float = Field(default=15.0, gt=0, le=290)
    stream_max_per_principal: int = Field(default=4, ge=1, le=100)
    stream_max_streams: int = Field(default=200, ge=1, le=100_000)
    # A shared stream slot's lease (TA_SHARED_STATE=database): renewed every third of it while the stream is open; a
    # slot whose API process died frees itself after at most this long.
    stream_slot_ttl_seconds: float = Field(default=60.0, ge=3, le=3600)

    # Shared state of several processes (multi-replica readiness, issue #66 PR 2; docs/deployment.md, "Shared state"):
    # the provider rate limiter and the open-stream caps (the research cache is always in the database). "database":
    # counted in the database every API process and worker shares; "memory": in each process's own memory, which holds
    # only for one process. Unset: "database" on PostgreSQL, "memory" on SQLite. The startup check refuses "memory" on
    # PostgreSQL unless TA_SINGLE_PROCESS=true declares that this is the only process using the database (with the
    # worker embedded, and WEB_CONCURRENCY not above 1), and a production deployment refuses it always.
    shared_state: Literal["memory", "database"] | None = None
    single_process: bool = False
    web_concurrency: int | None = Field(default=None, validation_alias=AliasChoices("web_concurrency",
                                                                                     "WEB_CONCURRENCY"))
    # A shared concurrency slot's lease: renewed every third of it while its provider request runs; a slot whose
    # process died frees itself after at most this long.
    rate_limit_slot_ttl_seconds: float = Field(default=30.0, ge=1, le=600)

    log_level: str = "INFO"
    log_json: bool = True

    def budget_defaults(self) -> BudgetDefaults:
        def budget(prefix: str) -> TaskBudget | None:
            limits = {f: getattr(self, f"budget_{prefix}_{f}") for f in ("max_llm_requests", "max_llm_tokens",
                                                                       "max_cost_usd")}
            return TaskBudget(**limits) if any(v is not None for v in limits.values()) else None

        # Tasks without a budget of their own get the production limits, except MAX_SEARCHED_IMAGES: it is 0 for
        # production runs only because no real image search adapter exists yet, it is not a spending limit (searched
        # images are charged by cost, there is no counter for them), and off-production the mock search works.
        task = self.production.budget().model_copy(update={"max_searched_images": None})
        total = TaskBudget(max_cost_usd=self.budget_total_max_cost_usd,
                           max_generated_images=self.budget_total_max_generated_images,
                           max_tts_characters=self.budget_total_max_tts_characters)
        from app.schemas.providers import Capability

        monthly = {}
        if "google" in self.providers.chain(Capability.TTS):
            monthly[f"{Capability.TTS.value}:google"] = TaskBudget(
                max_tts_characters=self.providers.google_tts_max_characters_per_month)
        return BudgetDefaults(task=task, session=budget("session") or TaskBudget(),
                              attempt=budget("attempt") or TaskBudget(), learner_daily=budget("learner_daily"),
                              global_daily=budget("global_daily"),
                              total=total if total != TaskBudget() else None, provider_monthly=monthly,
                              reservation_grace_seconds=self.spend_reservation_grace_seconds)

    @property
    def resolved_database_schema(self) -> Literal["create", "migrations"]:
        if self.database_schema is not None:
            return self.database_schema
        return "migrations" if self.deployment == "production" else "create"

    def s3_config(self) -> S3Settings:
        def secret(value: SecretStr | None) -> str:
            return value.get_secret_value() if value is not None else ""

        if not self.s3_bucket:
            raise ConfigError("TA_OBJECT_STORE=s3 needs TA_S3_BUCKET")
        return S3Settings(bucket=self.s3_bucket, region=self.s3_region, endpoint_url=self.s3_endpoint_url or None,
                          prefix=self.s3_prefix, path_style=self.s3_path_style, allow_http=self.s3_allow_http,
                          access_key_id=secret(self.s3_access_key_id),
                          secret_access_key=secret(self.s3_secret_access_key),
                          session_token=secret(self.s3_session_token) or None,
                          timeout_seconds=self.s3_timeout_seconds)

    def declared_vendor_caps(self) -> dict[str, float]:
        caps: dict[str, float] = {}
        for entry in (e.strip() for e in self.vendor_caps.split(",")):
            if not entry:
                continue
            vendor, sep, amount = entry.partition("=")
            try:
                value = float(amount)
            except ValueError:
                value = -1.0
            if not sep or not vendor.strip() or value <= 0:
                raise ConfigError(f"TA_VENDOR_CAPS: {entry!r} is not vendor=USD (a positive monthly amount)")
            caps[vendor.strip().lower()] = value
        return caps

    def real_vendors(self) -> list[str]:
        """The real (paid) vendors this configuration can call: every capability's provider and fallback, and the
        per-role LLM routes. Mock providers are not vendors. Empty in offline mode, where none can be called."""
        if self.providers.offline:
            return []
        from app.schemas.providers import Capability

        used = {p for c in Capability for p in self.providers.chain(c)}
        used |= {provider for provider, _model in (self.providers.llm_routes or {}).values() if provider}
        return sorted(p.lower() for p in used if p and p.lower() != "mock")

    def pricing_gaps(self) -> list[str]:
        """Every paid capability in use that has no price, naming the variable that sets it. Mock providers are not
        paid; in offline mode nothing is. An LLM model on a real provider is priced by LLM_INPUT/OUTPUT_PRICE_PER_MTOK
        (LLM_MODEL only) or a [pricing] entry of the routing file; a fallback or per-role model needs its own."""
        if self.providers.offline:
            return []
        from app.config.providers import MOCK, apply_llm_overrides
        from app.config.routing import load_routing
        from app.schemas.providers import Capability

        p = self.providers
        gaps = []
        prices = ((Capability.TTS, *p.tts_price(p.tts_provider)),
                  (Capability.IMAGE, "IMAGE_PRICE_PER_IMAGE", p.image_price_per_image),
                  (Capability.SEARCH, "SEARCH_PRICE_PER_REQUEST", p.search_price_per_request),
                  (Capability.VIDEO_GENERATION, "VIDEO_GENERATION_PRICE_PER_SECOND",
                   p.video_generation_price_per_second),
                  (Capability.IMAGE_SEARCH, "an image search price (none can be configured)", None))
        for capability, variable, price in prices:
            real = [x for x in p.chain(capability) if x != MOCK]
            if real and price is None:
                gaps.append(f"{variable} (the {capability.value} provider {', '.join(real)} has no price)")
        routing = apply_llm_overrides(load_routing(self.routing_file), p)
        for target in routing.all_targets():
            if target.provider != MOCK and target.model not in routing.pricing:
                gaps.append(f"a price for the LLM model '{target.model}' ({target.provider}): "
                            "LLM_INPUT_PRICE_PER_MTOK and LLM_OUTPUT_PRICE_PER_MTOK price LLM_MODEL only")
        return gaps

    def cost_cap_problems(self) -> list[str]:
        """Why the run-wide cap (TA_BUDGET_TOTAL_MAX_COST_USD) cannot bind: a paid capability in use without a price
        would be reserved at $0 and slip past it. Empty when the cap is off or every paid capability is priced."""
        if self.budget_total_max_cost_usd is None:
            return []
        try:
            gaps = self.pricing_gaps()
        except ConfigError as exc:
            return [f"TA_BUDGET_TOTAL_MAX_COST_USD: the prices cannot be checked: {exc}"]
        from app.config.billing import billing_problems
        from app.schemas.providers import Capability

        p = self.providers
        unbounded = [] if p.offline else billing_problems(
            tts_chain=p.chain(Capability.TTS), tts_model=p.tts_model, image_chain=p.chain(Capability.IMAGE),
            image_model=p.image_model, image_quality=p.image_quality, image_size=p.image_size,
            image_input_price_per_mtok=p.image_input_price_per_mtok,
            image_output_price_per_mtok=p.image_output_price_per_mtok, image_price_per_image=p.image_price_per_image)
        return ([f"TA_BUDGET_TOTAL_MAX_COST_USD needs a price for every paid capability in use; set {gap}"
                 for gap in gaps]
                + [f"TA_BUDGET_TOTAL_MAX_COST_USD cannot bound this request before it is sent: {problem}"
                   for problem in unbounded])

    @property
    def on_postgresql(self) -> bool:
        return self.resolved_database_url.startswith(("postgresql://", "postgresql+"))

    @property
    def resolved_shared_state(self) -> Literal["memory", "database"]:
        if self.shared_state is not None:
            return self.shared_state
        return "database" if self.on_postgresql else "memory"

    def shared_state_problems(self) -> list[str]:
        """Why the shared state would be decided in one process's memory while several processes share the database
        (an empty list: it is not). Checked at every startup (issue #66 PR 2)."""
        if self.resolved_shared_state != "memory" or not self.on_postgresql:
            return []
        what = "TA_SHARED_STATE=memory keeps the provider rate limiter and the progress-stream caps in each process's memory"
        if not self.single_process:
            return [f"{what}, so several API processes and workers on one PostgreSQL database would each apply their "
                    "own limits: unset TA_SHARED_STATE (on PostgreSQL the default is 'database'), or set "
                    "TA_SINGLE_PROCESS=true if this process is the only one using the database"]
        if not self.worker_embedded:
            return [f"{what}, but TA_SINGLE_PROCESS=true with TA_WORKER_EMBEDDED=false: the worker is a second process "
                    "on the database. Unset TA_SHARED_STATE (on PostgreSQL the default is 'database')"]
        if (self.web_concurrency or 1) > 1:
            return [f"{what}, but WEB_CONCURRENCY={self.web_concurrency} starts several processes: unset "
                    "TA_SHARED_STATE (on PostgreSQL the default is 'database')"]
        return []

    def deployment_problems(self) -> list[str]:
        """Why this configuration is not a production deployment (an empty list: it is). Never shows a secret."""
        problems = []
        if self.shared_state == "memory":  # unset is 'database' on PostgreSQL (SQLite is refused below)
            problems.append("TA_SHARED_STATE must be 'database' (the default on PostgreSQL): the API and the worker are "
                            "separate processes, and the rate limiter and stream caps must be shared by all of them")
        url = self.resolved_database_url
        if not url.startswith(("postgresql://", "postgresql+")):
            problems.append("TA_DATABASE_URL must be a PostgreSQL URL (postgresql+psycopg://...); SQLite is for one "
                            "machine and development")
        if self.resolved_database_schema != "migrations":
            problems.append("TA_DATABASE_SCHEMA must be 'migrations' (the schema is versioned; run "
                            "`python -m app.storage.migrate upgrade` before starting a new version)")
        if self.object_store != "s3":
            problems.append("TA_OBJECT_STORE must be 's3': the filesystem store is not shared between machines")
        else:
            try:
                self.s3_config()
            except ConfigError as exc:
                problems.append(str(exc))
        if self.auth_mode != "gateway":
            problems.append("TA_AUTH_MODE must be 'gateway' (static development tokens never expire)")
        elif self.auth_gateway_secret is None or len(self.auth_gateway_secret.get_secret_value()) < 32:
            problems.append("TA_AUTH_GATEWAY_SECRET (or TA_AUTH_GATEWAY_SECRET_FILE) must be set, at least 32 "
                            "characters")
        if self.worker_embedded:
            problems.append("TA_WORKER_EMBEDDED must be false: the worker runs as its own process")
        if self.dev_live_reload:
            problems.append("TA_DEV_LIVE_RELOAD must be false: live reload is for local development only")
        if self.worker_sweep_seconds == 0 and not self.sweep_external:
            problems.append("TA_WORKER_SWEEP_SECONDS=0 turns the worker's sweeper off; the sweeper is required (it "
                            "recovers stranded tasks and refreshes curricula, cycles and teaching outboxes): keep it "
                            "on, or run `python -m app.services.worker --sweep` from cron and set "
                            "TA_SWEEP_EXTERNAL=true")
        priced = (self.providers.llm_input_price_per_mtok is not None
                  and self.providers.llm_output_price_per_mtok is not None)
        for scope in ("learner_daily", "global_daily"):
            label = f"TA_BUDGET_{scope.upper()}_"
            units = all(getattr(self, f"budget_{scope}_{f}") is not None
                        for f in ("max_llm_requests", "max_llm_tokens"))
            cost = getattr(self, f"budget_{scope}_max_cost_usd") is not None and (priced or self.providers.offline)
            if not (units or cost):
                problems.append(f"daily caps must be on: set {label}MAX_LLM_REQUESTS and {label}MAX_LLM_TOKENS, or "
                                f"{label}MAX_COST_USD with LLM pricing (LLM_INPUT_PRICE_PER_MTOK and "
                                f"LLM_OUTPUT_PRICE_PER_MTOK; without a price a cost cap does not bind)")
        try:
            caps = self.declared_vendor_caps()
        except ConfigError as exc:
            problems.append(str(exc))
            caps = {}
        missing = [v for v in self.real_vendors() if v not in caps]
        if missing:
            problems.append("TA_VENDOR_CAPS must declare the hard spending cap set in the console of "
                            f"{', '.join(missing)} (vendor=USD per month)")
        return problems

    def google_voice_for(self, language: str) -> str | None:
        """The voice of GOOGLE_TTS_VOICES that narrates a lesson taught in `language` when TA_AUDIO_VOICE names none
        (the choice of app/agents/audio/agent.py)."""
        from app.config.google import voice_language

        voices = [Voice(voice_id=v, language=spoken, display_name=v, provider="google")
                  for v in self.providers.google_voices() if (spoken := voice_language(v))]
        wanted = self.audio_language or language
        found = voices_for(wanted, voices)
        if not found and self.audio_language is None:
            found = voices_for(primary_language(wanted), voices)
        return found[0].voice_id if found else None

    def narration_problems(self, languages: Sequence[str] = ("en", "es")) -> list[str]:
        """What would stop Google from narrating lessons taught in `languages` (the teaching languages). Narration
        starts only after a lesson's text was written and paid for, so this is checked before."""
        from app.config.google import GOOGLE_SAMPLE_RATES, voice_language

        if self.providers.tts_provider != "google":
            return []
        problems = []
        if self.audio_sample_rate is not None and self.audio_sample_rate not in GOOGLE_SAMPLE_RATES:
            problems.append(f"TA_AUDIO_SAMPLE_RATE={self.audio_sample_rate} is not a rate of Google speech (one of "
                            f"{', '.join(map(str, GOOGLE_SAMPLE_RATES))})")
        # A lesson's regional language falls back to any voice of the language (es-MX: es-ES); a configured one does not.
        needed = [self.audio_language] if self.audio_language else [primary_language(x) for x in languages]
        voices = self.providers.google_voices()
        if self.audio_voice is not None and self.audio_voice not in voices:
            return [*problems, f"TA_AUDIO_VOICE='{self.audio_voice}' is not one of GOOGLE_TTS_VOICES"]
        used = [self.audio_voice] if self.audio_voice is not None else voices
        spoken = [x for x in map(voice_language, used) if x]
        silent = [n for n in needed if not any(language_matches(n, s) for s in spoken)]
        if silent and self.audio_voice is not None:
            problems.append(f"TA_AUDIO_VOICE='{self.audio_voice}' cannot narrate lessons taught in "
                            f"{', '.join(silent)}: unset it, or set TA_AUDIO_LANGUAGE to its language")
        elif silent:
            problems.append(f"GOOGLE_TTS_VOICES has no voice for lessons taught in {', '.join(silent)}: add a Standard "
                            "voice of that language (en-US-Standard-C, for example), or set TA_AUDIO_LANGUAGE to "
                            "narrate every lesson in one language")
        return problems

    @property
    def resolved_database_url(self) -> str:
        return self.database_url or f"sqlite:///{self.data_dir / 'teaching_agent.db'}"

    @property
    def resolved_object_store_dir(self) -> Path:
        return self.object_store_dir or self.data_dir / "objects"

    @property
    def resolved_video_work_dir(self) -> Path:
        return self.video_work_dir or self.data_dir / "work"

    def questioning_policy(self) -> AdaptiveQuestioningPolicy:
        return AdaptiveQuestioningPolicy(max_questions=self.diagnostic_max_questions,
                                         max_follow_ups_per_concept=self.diagnostic_max_follow_ups)

    def pedagogy_config(self) -> PedagogyConfig:
        """PedagogyConfig with the configured overrides; everything else keeps its single default."""
        return PedagogyConfig(
            bands=DifficultyBands(guided=self.pedagogy_band_guided, independent=self.pedagogy_band_independent,
                                  consolidation=self.pedagogy_band_consolidation),
            mastery_target=self.pedagogy_mastery_target,
            planner=PlannerConfig(max_target_concepts=self.pedagogy_max_target_concepts),
            questioning=self.questioning_policy())

    def curriculum_config(self) -> CurriculumConfig:
        """CurriculumConfig sharing the adaptive engine's thresholds (mastery target, prerequisite threshold,
        practice band, repeated failure), so a curriculum and the lessons it starts never disagree."""
        pedagogy = self.pedagogy_config()
        return CurriculumConfig(
            mastery_target=pedagogy.mastery_target, prerequisite_threshold=pedagogy.prerequisite_threshold,
            practice_from=min(pedagogy.bands.independent, pedagogy.mastery_target),
            repeated_failure_streak=pedagogy.repeated_failure_streak,
            evidence_required=self.curriculum_evidence_required, completion_rule=self.curriculum_completion_rule,
            feasibility=FeasibilityConfig(sessions_per_week=self.curriculum_sessions_per_week))

    def teaching_config(self) -> TeachingConfig:
        """TeachingConfig with the configured overrides; everything unset keeps its single default."""
        fields = {"start_difficulty": self.teaching_start_difficulty, "max_difficulty": self.teaching_max_difficulty,
                  "increase_after_successes": self.teaching_increase_after,
                  "decrease_after_failures": self.teaching_decrease_after,
                  "max_hint_level": self.teaching_max_hint_level,
                  "reveal_answer_in_hints": self.teaching_reveal_answer_in_hints,
                  "demonstration_correct": self.teaching_demonstration_correct,
                  "max_incorrect": self.teaching_max_incorrect, "max_questions": self.teaching_max_questions,
                  "max_turns": self.teaching_max_turns}
        try:
            return TeachingConfig(**{k: v for k, v in fields.items() if v is not None})
        except ValueError as exc:
            raise ConfigError(f"invalid teaching configuration: {exc}") from exc

    def assessment_config(self) -> AssessmentConfig:
        """AssessmentConfig with the configured overrides; everything unset keeps its single default."""
        languages = self.assessment_accent_insensitive_languages
        fields = {"correct_threshold": self.assessment_correct_threshold,
                  "partial_threshold": self.assessment_partial_threshold,
                  "accept_confidence": self.assessment_accept_confidence,
                  "min_confidence": self.assessment_min_confidence, "mid_confidence": self.assessment_mid_confidence,
                  "semantic_enabled": self.assessment_semantic_enabled,
                  "accent_insensitive_languages": [x.strip() for x in languages.split(",") if x.strip()]
                  if languages is not None else None}
        try:
            return AssessmentConfig(**{k: v for k, v in fields.items() if v is not None})
        except ValueError as exc:
            raise ConfigError(f"invalid assessment configuration: {exc}") from exc

    def video_config(self) -> VideoConfig:
        """VideoConfig with the configured overrides; everything unset keeps its single default in VideoConfig."""
        overrides = {"width": self.video_width, "height": self.video_height, "fps": self.video_fps,
                     "bitrate_kbps": self.video_bitrate_kbps, "background": self.video_background,
                     "transition": self.video_transition, "fade_seconds": self.video_fade_seconds,
                     "duration_tolerance": self.video_duration_tolerance}
        config = VideoConfig(**{k: v for k, v in overrides.items() if v is not None})
        subtitles = {"enabled": self.video_subtitles, "max_chars_per_line": self.video_subtitle_max_chars}
        subtitles = {k: v for k, v in subtitles.items() if v is not None}
        if subtitles:
            config = VideoConfig.model_validate({**config.model_dump(),
                                                 "subtitles": {**config.subtitles.model_dump(), **subtitles}})
        return config

    def generated_video_config(self) -> GeneratedVideoConfig:
        """GeneratedVideoConfig: the production budget, the provider's configured price, then the overrides."""
        budget = self.production
        overrides = {
            "min_segment_seconds": self.generated_video_min_seconds,
            "max_segment_seconds": self.generated_video_max_seconds,
            "poll_interval_seconds": self.generated_video_poll_interval_seconds,
            "poll_timeout_seconds": self.generated_video_poll_timeout_seconds,
            "poll_max_attempts": self.generated_video_poll_max_attempts,
        }
        return GeneratedVideoConfig(
            max_segments=budget.max_generated_video_segments, max_total_seconds=budget.max_generated_video_seconds,
            max_cost_usd=budget.max_video_generation_cost_usd,
            price_per_second_usd=self.providers.video_generation_price_per_second,
            required=self.generated_video_required, failure_policy=self.generated_video_failure_policy,
            strategy=self.generated_video_strategy, **{k: v for k, v in overrides.items() if v is not None})

    def course_paths(self) -> list[Path]:
        return [course_path(e) for e in self.courses.split(",") if e.strip()]

    def knowledge_source(self) -> str:
        """Where the knowledge base comes from, for messages."""
        paths = self.course_paths()
        if paths:
            return "the courses " + ", ".join(str(p) for p in paths) + " (TA_COURSES)"
        return str(self.corpus_dir / "knowledge_base.json")

    def validate_runtime(self) -> None:
        """Startup validation: provider configuration first (every problem at once, secrets never shown), then the
        local corpora the mock and local providers read."""
        self.providers.validate_startup()
        problems = self.cost_cap_problems()  # fail closed: a cap that an unpriced capability could bypass
        if problems:
            raise ConfigError("the run-wide spending cap cannot bind:\n  - " + "\n  - ".join(problems))
        missing = [str(p) for p in self.course_paths() if not p.is_file()]
        if missing:
            raise ConfigError(f"TA_COURSES names course files that do not exist: {missing}")
        silent = self.narration_problems()
        if silent:
            raise ConfigError("Google speech cannot narrate every lesson:\n  - " + "\n  - ".join(silent))
        needed = {"knowledge_base.json"} if self.retrieval_provider == "local" and not self.course_paths() else set()
        if self.providers.search_provider == "mock":
            needed.add("web_corpus.json")
        if self.providers.image_search_provider == "mock":
            needed.add("image_catalog.json")
        for name in sorted(needed):
            if not (self.corpus_dir / name).exists():
                raise ConfigError(f"TA_CORPUS_DIR={self.corpus_dir} is missing {name}")
