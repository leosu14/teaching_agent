# Configuration

Settings come from environment variables with the `TA_` prefix (or a `.env` file; see `.env.example`).
They are validated when the container is built; errors say what to fix.

| Variable | Default | Meaning |
|---|---|---|
| `TA_DATA_DIR` | `var` | Root for the SQLite database and object store |
| `TA_DATABASE_URL` | `sqlite:///$TA_DATA_DIR/teaching_agent.db` | Metadata database |
| `TA_OBJECT_STORE_DIR` | `$TA_DATA_DIR/objects` | Artifact blobs |
| `TA_ROUTING_FILE` | `config/routing.toml` | Model tiers, fallback chains, pricing, output limits |
| `TA_PLANS_ENABLED` | `false` | Plans and monthly allowances ([below](#plans-and-monthly-allowances)). Refused with `TA_DEPLOYMENT=production` |
| `TA_PLANS_FILE` | `config/plans.toml` | What each plan includes: limits per month and features |
| `TA_ACCOUNT_ISSUER` | `gateway` | The name of whoever signs the callers in, stored with each account's sign-in |
| `TA_AUTH_MODE` | `gateway` | API authentication: `gateway` (production: identity in HMAC-signed headers from a trusted auth gateway) or `static` (development: bearer tokens from a file). No anonymous mode; see [security.md](security.md) |
| `TA_AUTH_GATEWAY_SECRET` | unset | `gateway` mode: the secret shared with the gateway (32+ characters). Unset: the API refuses to start |
| `TA_AUTH_GATEWAY_MAX_SKEW_SECONDS` | `300` | `gateway` mode: how old a signed identity may be |
| `TA_AUTH_STATIC_TOKENS_FILE` | unset | `static` mode: JSON `{token: {user_id, learner_ids, roles}}`, kept outside the repository |
| `TA_WORKER_EMBEDDED` | `false` | Run the task worker inside the API process (development). Otherwise run `python -m app.services.worker` next to the API |
| `TA_DEV_LIVE_RELOAD` | `false` | Development only: serve `app/api/web/` from disk and reload open pages of the student app and the teacher dashboard when their HTML, CSS or JS changes (see [development-macos.md](development-macos.md)). Refused under `TA_DEPLOYMENT=production` |
| `TA_WORKER_POLL_SECONDS` | `1.0` | How often an idle worker looks for queued jobs |
| `TA_JOB_MAX_ATTEMPTS` | `3` | Attempts of a task job whose worker errors or dies before the job is FAILED |
| `TA_JOB_RETRY_BACKOFF_SECONDS` | `5` | Delay before a failed job's next attempt, doubled per attempt |
| `TA_JOB_RETRY_MAX_BACKOFF_SECONDS` | `300` | Longest delay between attempts |
| `TA_JOB_BUSY_RETRY_SECONDS` | `10` | Delay before retrying a job whose task was being executed by someone else (no attempt used) |
| `TA_WORKER_SWEEP_SECONDS` | `60` | How often a serving worker sweeps: queues the continuation of tasks a killed worker left mid-run, refreshes curricula, reconciles learning cycles and publishes owed outboxes (`0`: off; production then needs `TA_SWEEP_EXTERNAL=true` and `python -m app.services.worker --sweep` from cron; docs/deployment.md "The sweeper") |
| `TA_SWEEP_BATCH` | `100` | Learners, cycles and outboxes each pass of the learning sweep handles (round robin: each is reached within ceil(N / batch) passes); `--sweep` walks all, a batch at a time |
| `TA_SWEEP_EXTERNAL` | `false` | Declares that cron runs `--sweep`, so production accepts `TA_WORKER_SWEEP_SECONDS=0` |
| `TA_STREAM_MAX_SECONDS` | `600` | Progress streams: the most a stream stays open before it sends `reconnect` (the client reconnects and is authenticated again) |
| `TA_STREAM_POLL_SECONDS` | `1.0` | Progress streams: how often an open stream reads the database |
| `TA_STREAM_SETTLE_SECONDS` | `2.0` | Progress streams: an event is delivered once the highest event `seq` read at least this long ago covers it (defence in depth: event appends commit in `seq` order; see architecture, Progress streams) |
| `TA_STREAM_HEARTBEAT_SECONDS` | `15` | Progress streams: a keepalive comment after this long without a frame (below every proxy read timeout) |
| `TA_STREAM_MAX_PER_PRINCIPAL` | `4` | Progress streams: open streams per principal, across every API process on PostgreSQL (429 above) |
| `TA_STREAM_MAX_STREAMS` | `200` | Progress streams: open streams in total, across every API process on PostgreSQL (429 above) |
| `TA_STREAM_SLOT_TTL_SECONDS` | `60` | A shared stream slot's lease: a dead API process's slots are reusable after it |
| `TA_SHARED_STATE` | `database` on PostgreSQL, `memory` on SQLite | Where the rate limiter and stream caps are counted (the research cache is always in the database) (docs/deployment.md, "Shared state"); `memory` on PostgreSQL is refused unless `TA_SINGLE_PROCESS=true` |
| `TA_SINGLE_PROCESS` | `false` | Declares that this process is the only one using the database (allows `TA_SHARED_STATE=memory` on PostgreSQL with `TA_WORKER_EMBEDDED=true`; refused with `WEB_CONCURRENCY` above 1) |
| `TA_RATE_LIMIT_SLOT_TTL_SECONDS` | `30` | A shared concurrency slot's lease: a dead process's slots free themselves after it |
| `TA_RETRIEVAL_PROVIDER` | `local` | Knowledge-base retrieval |
| `TA_VIDEO_COMPOSER` | `ffmpeg` | `ffmpeg` composes a real MP4 (needs `ffmpeg` and `ffprobe`); `mock` writes a manifest-only file for tests |
| `TA_CORPUS_DIR` | `fixtures/demo` | Corpus for the mock search, mock image search (`image_catalog.json`) and local knowledge base |
| `TA_COURSES` | unset | Authored courses that form the knowledge base instead of `TA_CORPUS_DIR/knowledge_base.json`: comma-separated bundled names (`spanish-a1-b1`) or course files; validated at startup (see [courses](../courses/README.md)) |
| `TA_MAX_REVISIONS` | `2` | Revision budget of the review loop |
| `TA_REVISION_EXHAUSTED_POLICY` | `fail` | `fail` or `accept_with_warnings` when the budget is used |
| `TA_DIAGNOSTIC_MAX_ROUNDS` | `2` | Adaptive diagnostic question rounds |
| `TA_DIAGNOSTIC_MEMORY_CONFIDENCE` | `0.6` | Confidence above which the diagnostic trusts memory instead of asking |
| `TA_DIAGNOSTIC_MAX_QUESTIONS` | `12` | Adaptive questioning: most diagnostic questions in total |
| `TA_DIAGNOSTIC_MAX_FOLLOW_UPS` | `1` | Adaptive questioning: follow-up questions per missed concept |
| `TA_PEDAGOGY_BAND_GUIDED` | `0.3` | Difficulty bands: mastery from which a concept is `guided` (below: `foundational`) |
| `TA_PEDAGOGY_BAND_INDEPENDENT` | `0.6` | Mastery from which a concept is `independent` |
| `TA_PEDAGOGY_BAND_CONSOLIDATION` | `0.8` | Mastery from which a concept is `consolidation` |
| `TA_PEDAGOGY_MASTERY_TARGET` | `0.8` | Mastery at which a concept counts as mastered (no longer a gap; spaced review only) |
| `TA_PEDAGOGY_MAX_TARGET_CONCEPTS` | `2` | Most new target concepts per lesson |
| `TA_PEDAGOGY_LESSON_MINUTES` | unset | Time a lesson is planned for; unset uses the learner's `session_minutes` (else 30) |
| `TA_CURRICULUM_EVIDENCE_REQUIRED` | `2` | Evidence items before a curriculum objective counts as mastered (its mastery target is `TA_PEDAGOGY_MASTERY_TARGET`) |
| `TA_CURRICULUM_COMPLETION_RULE` | `all_required_mastered` | When a goal is complete: every required objective mastered, or `targets_mastered` (only the goal's target concepts) |
| `TA_CURRICULUM_SESSIONS_PER_WEEK` | `3` | Pace assumed for target-date feasibility warnings (the plan is never compressed) |
| `TA_TEACHING_START_DIFFICULTY` | `2` | Interactive sessions: the difficulty (1..max) a session starts at |
| `TA_TEACHING_MAX_DIFFICULTY` | `3` | Highest difficulty level |
| `TA_TEACHING_INCREASE_AFTER` | `3` | Consecutive correct answers before the difficulty goes up |
| `TA_TEACHING_DECREASE_AFTER` | `2` | Consecutive incorrect answers before the difficulty goes down |
| `TA_TEACHING_MAX_HINT_LEVEL` | `3` | Hint levels per question (0 disables hints; 1 conceptual, 2 targeted, 3 worked step) |
| `TA_TEACHING_REVEAL_ANSWER_IN_HINTS` | `false` | Whether the last hint may give the answer away |
| `TA_TEACHING_DEMONSTRATION_CORRECT` | `3` | Correct answers (the last at medium difficulty or above) that demonstrate the objective |
| `TA_TEACHING_MAX_INCORRECT` | `5` | Incorrect answers after which the session completes as repeated failure |
| `TA_TEACHING_MAX_QUESTIONS` | `10` | Questions per session |
| `TA_TEACHING_MAX_TURNS` | `40` | Turns per session (the turn budget) |
| `TA_ASSESSMENT_CORRECT_THRESHOLD` | `0.8` | Score at or above which a grade is CORRECT (a rubric's `passing_threshold` takes precedence) |
| `TA_ASSESSMENT_PARTIAL_THRESHOLD` | `0.4` | Score at or above which a grade is PARTIAL |
| `TA_ASSESSMENT_ACCEPT_CONFIDENCE` | `0.85` | Semantic grader confidence at or above which its grade stands |
| `TA_ASSESSMENT_MIN_CONFIDENCE` | `0.6` | Below this the grade is UNCERTAIN |
| `TA_ASSESSMENT_MID_CONFIDENCE` | `partial` | Between the two: `partial` caps CORRECT at PARTIAL (INCORRECT becomes UNCERTAIN); `uncertain` makes every such grade UNCERTAIN |
| `TA_ASSESSMENT_SEMANTIC_ENABLED` | `true` | `false`: free text the deterministic steps cannot decide is UNCERTAIN (no model call) |
| `TA_ASSESSMENT_ACCENT_INSENSITIVE_LANGUAGES` | (none) | Comma-separated languages whose answers match without accents, e.g. `es,pt` |
| `TA_RESEARCH_REQUIREMENT` | `mandatory` | `mandatory`: a failed research fails the lesson task; `optional`: continue with an empty bundle and a warning |
| `TA_RESEARCH_MAX_RESULTS` | `5` | Results requested per search query |
| `TA_RESEARCH_MAX_SOURCES` | `6` | Sources kept after ranking |
| `TA_RESEARCH_MIN_RELIABILITY` | `0.5` | Sources rated below this are rejected (the reason is kept in the bundle) |
| `TA_RESEARCH_CACHE` | `true` | Cache of search results, per learner, 7 days (shared by every process on PostgreSQL) |
| `TA_VISUAL_FAILURE_POLICY` | `fail` | When a required visual cannot be produced: `fail` the lesson task, or `continue` with a warning. Optional visuals never stop a lesson |
| `TA_VISUAL_MAX_PER_LESSON` | `6` | Most visuals the visual planner may propose (`0` disables visuals) |
| `TA_VISUAL_MAX_CANDIDATES` | `3` | Searched candidates fetched and validated per visual before falling back or giving up |
| `TA_PRESENTATION_RENDERER` | `pptx` | `pptx` renders a real PowerPoint file locally with python-pptx; `mock` writes a deterministic JSON description (tests) |
| `TA_PRESENTATION_ASPECT_RATIO` | `16:9` | Slide size: `16:9` (13.33 x 7.5 in) or `4:3` (10 x 7.5 in) |
| `TA_PRESENTATION_MAX_SLIDES` | `20` | Most slides the slide planner may plan; a longer deck fails validation |
| `TA_AUDIO_FAILURE_POLICY` | `fail` | When a required narration segment cannot be voiced: `fail` the lesson task, or `continue` with a warning. Optional segments never stop a lesson |
| `TA_AUDIO_LANGUAGE` | lesson language | BCP 47 tag of the narration (`es-ES`, `en-US`, `zh-CN`, ...); by default the lesson's language of instruction |
| `TA_AUDIO_VOICE` | provider's first voice | A voice id from the TTS provider's catalog; it must speak the narration language |
| `TA_AUDIO_SPEAKING_RATE` | `1.0` | Speaking rate (0.5 to 2.0), where the provider supports it |
| `TA_AUDIO_FORMAT` | `wav` | Audio format requested from the provider (the mock produces WAV) |
| `TA_AUDIO_SAMPLE_RATE` | provider default | Requested sample rate in Hz; the validator checks the audio has it |
| `TA_AUDIO_MAX_WORDS_PER_SEGMENT` | `80` | Longest narration segment the planner may propose |
| `TA_AUDIO_SILENT_SLIDE_SECONDS` | `3.0` | How long the timeline shows a slide that has no narration |
| `TA_VIDEO_FAILURE_POLICY` | `fail` | Video is required by default: a composition or validation failure fails the task. `continue` makes it optional (the task completes with a warning and no VIDEO artifact) |
| `TA_VIDEO_WIDTH` / `TA_VIDEO_HEIGHT` / `TA_VIDEO_FPS` | `1920` / `1080` / `30` | Output resolution (even numbers) and frame rate |
| `TA_VIDEO_BITRATE_KBPS` | constant quality | Target video bitrate; unset uses constant-quality encoding |
| `TA_VIDEO_BACKGROUND` | `F4F6F8` | Slide card background colour (hex) |
| `TA_VIDEO_TRANSITION` / `TA_VIDEO_FADE_SECONDS` | `cut` / `0.5` | Slide transition (`cut` or `fade` through the background) |
| `TA_VIDEO_DURATION_TOLERANCE` | `0.1` | Allowed difference in seconds between the MP4 and the PresentationTimeline |
| `TA_VIDEO_SUBTITLES` / `TA_VIDEO_SUBTITLE_MAX_CHARS` | `true` / `42` | Burn in subtitles from the narration text; characters per line |
| `TA_VIDEO_FONT_PATH` | first of DejaVu Sans, Liberation Sans, Noto Sans, Arial | TrueType font for slide text and subtitles |
| `TA_FFMPEG_PATH` / `TA_FFPROBE_PATH` | `ffmpeg` / `ffprobe` | The FFmpeg binaries |
| `TA_VIDEO_TIMEOUT_SECONDS` | `1200` | Longest an FFmpeg run may take |
| `TA_VIDEO_WORK_DIR` / `TA_VIDEO_KEEP_FAILED_WORK` | `$TA_DATA_DIR/work` / `true` | Scratch space for composition; a failed job's directory is kept under `failed/` for diagnosis |

| `TA_GENERATED_VIDEO_ENABLED` | `true` | Master switch for generated video segments. Only lessons that ask for the `video.generated_segments` capability get them either way; `false` drops the stage even for those |
| `TA_GENERATED_VIDEO_MIN_SECONDS` / `TA_GENERATED_VIDEO_MAX_SECONDS` | `3` / `10` | Length range of one generated clip; the clip follows its slide's narration inside it, snapped to a duration the provider offers |
| `TA_GENERATED_VIDEO_STRATEGY` | `full_frame_replace` | How a clip is shown: `full_frame_replace` (the clip fills the frame, subtitles on top) or `inset` (inside the slide card's media box). Pronunciation clips always use `inset` |
| `TA_GENERATED_VIDEO_REQUIRED` / `TA_GENERATED_VIDEO_FAILURE_POLICY` | `false` / `fail` | Planned clips are optional by default: a failure falls back to the slide's image or the slide. With `REQUIRED=true`, `fail` fails the task and `continue` falls back with a warning |
| `TA_GENERATED_VIDEO_POLL_INTERVAL_SECONDS` / `_POLL_TIMEOUT_SECONDS` / `_POLL_MAX_ATTEMPTS` | `5` / `600` / `120` | Generic job polling. After the timeout the task WAITs (kind `video_generation`) and resuming it polls the same jobs; a job that used every attempt fails |

Defaults for the video format live only in `VideoConfig` (`app/schemas/video.py`); an unset `TA_VIDEO_*` variable keeps
the default. FFmpeg: `apt-get install ffmpeg` (Debian/Ubuntu; CI does this), `brew install ffmpeg` (macOS).
| `TA_LOG_LEVEL` / `TA_LOG_JSON` | `INFO` / `true` | Structured logging |

## Providers

Provider settings have no `TA_` prefix (they use the standard vendor variable names). They are validated when the
container is built: a missing key, an unknown provider, a fallback equal to its primary or a real provider in
offline mode (the default; set `TEACHING_AGENT_MODE=production` to use real providers) stops startup with one message listing every problem by variable name, never by value. The old
`TA_LLM_PROVIDERS`, `TA_SEARCH_PROVIDER`, `TA_IMAGE_PROVIDER`, `TA_IMAGE_SEARCH_PROVIDER` and `TA_TTS_PROVIDER`
are no longer read (they only ever accepted the mocks).

| Variable | Default | Meaning |
|---|---|---|
| `TEACHING_AGENT_MODE` | `offline` | `offline`: only mock providers; any network provider is refused at startup and at request time. `production`: the configured providers run. Never inferred from the presence of a key |
| `TEACHING_AGENT_OFFLINE` | `false` | `true` forces offline mode whatever `TEACHING_AGENT_MODE` says (the test suite sets it); with `TEACHING_AGENT_MODE=production` it is reported as a contradiction |
| `LLM_PROVIDER` / `LLM_MODEL` | routing file (mock) | `mock`, `openai` (any OpenAI-compatible endpoint) or `anthropic`, and the model for every tier |
| `LLM_FALLBACK_PROVIDER` / `LLM_FALLBACK_MODEL` | none | Explicit fallback target, tried only after a transient failure (timeout, 429, 5xx, connection) |
| `LLM_<ROLE>_PROVIDER` / `LLM_<ROLE>_MODEL` | none | Per-role route without touching the agent. `<ROLE>` is an agent id (`TEACHER`, `SLIDE_PLANNER`, ...) or an alias (`REVIEWER` = content_reviewer, `PLANNER` = curriculum_planner, `EVALUATOR`, ...); `DEFAULT` is `LLM_PROVIDER`/`LLM_MODEL` |
| `LLM_TEMPERATURE` | provider default | Sent only when set |
| `LLM_INPUT_PRICE_PER_MTOK` / `LLM_OUTPUT_PRICE_PER_MTOK` | none | USD per million tokens for `LLM_MODEL` (set both, and only with `LLM_MODEL`); cached input is charged at the input price. Without them the cost is reported as unknown (`null`), never guessed. A reply naming a dated snapshot of `LLM_MODEL` (e.g. `-2024-07-18`) is priced as it. A fallback or per-role model is priced in the routing file's `[pricing]` |
| `LLM_NATIVE_STRUCTURED_OUTPUT` | `true` | Use the vendor's JSON-schema mode when the schema fits it; output is validated either way |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_ORGANIZATION` | — / `https://api.openai.com/v1` / — | OpenAI or a compatible server (https required except on localhost) |
| `OPENAI_MAX_TOKENS_PARAM` | `max_completion_tokens` | `max_tokens` for older OpenAI-compatible servers |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` | — / `https://api.anthropic.com` | Anthropic Messages API |
| `TTS_PROVIDER` / `TTS_FALLBACK_PROVIDER` | `mock` / none | `mock` or `openai` (`/audio/speech`, returned as WAV) |
| `TTS_API_KEY` / `TTS_MODEL` / `TTS_BASE_URL` | `OPENAI_API_KEY` / `gpt-4o-mini-tts` / OpenAI | Speech credentials, model and endpoint |
| `TTS_LANGUAGES` | `en-US,en-GB,es-ES,es-MX,fr-FR,de-DE,zh-CN` | Languages the real TTS voices are offered in |
| `TTS_PRICE_PER_MCHAR` | none | USD per million characters synthesized (any provider of the chain); reserved before each request from its characters. Under the run-wide cap only a model billed per character is accepted (OpenAI `tts-1`, `tts-1-hd`). Without it the cost is unknown |
| `IMAGE_PROVIDER` / `IMAGE_FALLBACK_PROVIDER` | `mock` / none | `mock` or `openai` (`/images/generations`). Only generated visuals use it: the VisualAgent policy keeps photos and maps searched |
| `IMAGE_API_KEY` / `IMAGE_MODEL` / `IMAGE_BASE_URL` | `OPENAI_API_KEY` / `gpt-image-1` / OpenAI | Image generation credentials, model and endpoint. The default `gpt-image-1` was shut down by OpenAI on 2026-10-23 (and `gpt-image-1-mini` on 2026-12-01; https://developers.openai.com/api/docs/deprecations): set `IMAGE_MODEL` explicitly to a current `gpt-image*` model, e.g. `gpt-image-2.6-sunburst` |
| `IMAGE_QUALITY` / `IMAGE_SIZE` | none | The quality (`low`/`medium`/`high` for GPT image models, `standard`/`hd` for DALL·E 3) and size (`WxH`, one the model generates) every OpenAI image is generated at, then cropped and resized; unset: the vendor's default quality and the size closest to each image's aspect ratio. Both required under the run-wide cap |
| `IMAGE_PRICE_PER_IMAGE` | none | USD per generated image at `IMAGE_QUALITY` and `IMAGE_SIZE` (any provider of the chain); reserved before each generation. Without it the cost is unknown. With `IMAGE_OUTPUT_PRICE_PER_MTOK` (GPT image models) it is only the pre-call reservation of one image's output, an estimate |
| `IMAGE_INPUT_PRICE_PER_MTOK` | none | USD per million prompt text input tokens (GPT image models bill the prompt too; required for them under the run-wide cap), reserved at the prompt's UTF-8 bytes |
| `IMAGE_OUTPUT_PRICE_PER_MTOK` | none | USD per million image output tokens (GPT image models; required for them under the run-wide cap). Each image is charged the greater of its reservation and its reported output and input tokens at these prices; usage without a valid `output_tokens` is charged the whole reservation (`spend.usage_missing`), a cost above the reservation in full (`spend.overrun`) |
| `IMAGE_SEARCH_PROVIDER` | `mock` | Image search (only the mock catalogue in this release) |
| `SEARCH_PROVIDER` / `SEARCH_FALLBACK_PROVIDER` | `mock` / none | `mock` or `tavily` |
| `SEARCH_API_KEY` / `SEARCH_BASE_URL` | `TAVILY_API_KEY` / `https://api.tavily.com` | Web search credentials and endpoint |
| `SEARCH_DEPTH` / `SEARCH_INCLUDE_RAW_CONTENT` | `basic` / `true` | Tavily search depth; fetch page text so evidence quotes can be checked against it |
| `SEARCH_INCLUDE_DOMAINS` / `SEARCH_EXCLUDE_DOMAINS` | none | Comma-separated website restrictions applied to every research query |
| `SEARCH_PRICE_PER_REQUEST` | none | USD per search request (any provider of the chain; for Tavily the price of the credits one request uses at `SEARCH_DEPTH`); reserved before each search. Without it the cost is unknown |
| `VIDEO_GENERATION_PROVIDER` / `VIDEO_GENERATION_FALLBACK_PROVIDER` | `mock` / none | `mock` or `minimax` (MiniMax Hailuo, plain HTTP). A key alone never selects MiniMax: it needs this variable and `TEACHING_AGENT_MODE=production`. The fallback applies to submission only |
| `VIDEO_GENERATION_API_KEY` / `VIDEO_GENERATION_MODEL` / `VIDEO_GENERATION_BASE_URL` | `MINIMAX_API_KEY` / `MiniMax-Hailuo-02` / `https://api.minimax.io/v1` | Video generation credentials, model and endpoint |
| `VIDEO_GENERATION_PRICE_PER_SECOND` | none | USD per generated second; without it the cost is unknown and the segment and seconds limits bound spending |
| `VIDEO_GENERATION_MAX_DOWNLOAD_BYTES` | 200 MB | Largest clip file accepted from the provider |
| `<CAP>_TIMEOUT_SECONDS` | LLM 120, TTS 90, IMAGE 110, SEARCH 15, IMAGE_SEARCH 15, VIDEO_GENERATION 60 (per request; jobs are polled) | Per-attempt timeout; every call has one |
| `<CAP>_MAX_ATTEMPTS` | 3 (IMAGE 2) | Attempts for transient failures only |
| `<CAP>_REQUESTS_PER_MINUTE` / `<CAP>_MAX_CONCURRENCY` | unlimited | Rate limit per capability and provider, shared by every process on PostgreSQL (`TA_SHARED_STATE`); waiting emits `provider.rate_limited` |
| `PROVIDER_BACKOFF_SECONDS` / `_MULTIPLIER` / `PROVIDER_MAX_BACKOFF_SECONDS` | `0.5` / `2.0` / `8.0` | Bounded exponential backoff; a vendor `Retry-After` is honoured up to the cap |
| `PROVIDER_MAX_REQUEST_BYTES` / `PROVIDER_MAX_RESPONSE_BYTES` | 4 MB / 32 MB | Size limits on provider HTTP bodies |

The real adapters use plain HTTP through `httpx`, an optional extra: `pip install -e ".[providers]"`. No vendor SDK is
needed. `python scripts/run_provider_demo.py` shows the resolved configuration (keys only as set/missing);
`--smoke` sends one minimal request to each configured real provider. `RUN_PROVIDER_SMOKE_TESTS=true pytest
tests/smoke` does the same as tests; without credentials they are skipped.

## Production runs

`scripts/run_production_demo.py` runs a whole lesson on the real providers within a per-task budget
(`MAX_LLM_REQUESTS`, `MAX_LLM_TOKENS`, `MAX_SEARCH_REQUESTS`, `MAX_GENERATED_IMAGES`, `MAX_SEARCHED_IMAGES`,
`MAX_TTS_CHARACTERS`, `MAX_TTS_SECONDS`, `MAX_COST_USD`, `PRODUCTION_HEALTH_TIMEOUT_SECONDS`; no `TA_` prefix).
`MAX_GENERATED_VIDEO_SEGMENTS` (`2`), `MAX_GENERATED_VIDEO_SECONDS` (`20`) and `MAX_VIDEO_GENERATION_COST_USD` (none)
bound generated video segments in every lesson that asks for them: the video strategy plans within them, and
production tasks also enforce them before each submission. See
[production](production.md) for the variables, defaults, the dry run, confirmation, resume and the run report.

## Plans and monthly allowances

Off by default. With `TA_PLANS_ENABLED=true` every signed-in person has a plan, and their account's use is limited per
calendar month. Plans are separate from the budgets below: a budget bounds one run, session or day, a plan what an
account may use in a month, and both apply. Neither is a guaranteed maximum bill: see [Budgets](#budgets).

`config/plans.toml` is the only place where plans are defined (pilot values):

| Per month | Free | Pro |
|---|---|---|
| Lessons | 5 | 40 |
| Tutoring and evaluation actions (one shared allowance) | 20 | 300 |
| Speech characters | 10,000 | 100,000 |
| Web searches | 50 | 400 |
| One student's share of a teacher's tutoring and evaluation actions | 10 | 60 |
| One student's share of a teacher's lessons | 4 | 20 |

A limit that is left out is not limited. `max_llm_tokens` and `max_provider_cost_usd` may be set too, for
an account and for one student, and `max_class_copies_cost_usd` for an account: monthly ceilings that no response shows
(a cost ceiling binds only for requests with a configured price). A feature marked `planned` is
granted by no plan. The School plan is `planned`, and a file that makes it available stops startup.

How it counts:

- **Assigned work is the teacher's**: work on a goal that an active class assignment gave to a student, who is on that
  class's roster, uses the allowance of the class's teacher. All classes of the teacher share it. The application finds
  the teacher in its own records; a request cannot name one.
- **Everything else is the person's own**: a student's independent practice, a teacher's own lessons, and work that a
  student goes on with after leaving the class. An evaluation belongs to the person who asks for it, other work on a
  lesson to the one who asked for the lesson.
- **One assigned lesson is one lesson for the whole class.** Each student gets their own version of it, made when they
  reach it. The first takes the place; the others join it, also in a later month, and use none of the teacher's speech
  and searches. The operator still pays for every version: what the others cost is in `report` under `class_copies`,
  and `max_class_copies_cost_usd` can bound it. When a student needs the same lesson again, that takes another place,
  shared the same way. A lesson on something the assigned topic builds on is a lesson too: a student who lacks it gets
  it first, and it takes a place.
- **Tutoring and evaluation count per student and action**, also in assigned work.
- **Fair use** covers actions and the lesson places that one student's lessons take (those they join are not
  counted). Speech and searches follow the places. A student past their share of the teacher's allowance, or in a class whose allowance is used up, stops
  there until the next month. Assigned work never moves to the student's own allowance.
- **Month**: the calendar month in UTC, by the database's clock. Allowances reset on the 1st at 00:00 UTC; nothing
  carries over. Work counts in the month it was started in.
- **A lesson** takes its place when it is created and uses it when it completes. A failed lesson gives it back, and
  resuming it takes one again. A cancelled lesson gives it back only if no provider was asked yet.
- **A tutoring action** is starting a teaching session, or an answer or question in it. **An evaluation** is an
  end-of-lesson evaluation or a graded answer to an assessment item. Stopping a session is free, work that stored
  nothing is given back, and a repeated request counts once.
- **Speech and searches** count provider requests, retries included when they were or may have been billed. What a
  failed lesson used stays counted. When the speech allowance runs out, the lesson completes and the remaining slides
  have no narration.
- **AI images and generated video** are off in every plan.
- **A change of plan** applies to the next request. This month's usage stays; no lesson is deleted.

The operator gives an account a plan with `python -m app.services.plan_admin assign USER_ID free|pro`, with
`--new` for a person who has not used the application yet (`show USER_ID`
and `report [YYYY-MM]` read). No API route changes a plan, and no payment is involved.

`python -m scripts.simulate_class_usage` shows how far each plan goes for classes of 5, 10, 20 and 30 students, with the
application's own counting and no provider call. Its options set what a student does in a month and the plans file.

## Budgets

Every billable provider attempt is reserved against its work's budgets before it is sent (see
[production](production.md#budgets) for the ledger and its crash-recovery policy). Tasks without a budget of their
own use the production limits (`MAX_LLM_REQUESTS`, `MAX_LLM_TOKENS`, ...). Interactive work has its own limits; an
exhausted one answers HTTP 429.

| Variable | Default | Budget |
|---|---|---|
| `TA_BUDGET_SESSION_MAX_LLM_REQUESTS` / `_MAX_LLM_TOKENS` / `_MAX_COST_USD` | `200` / `400000` / none | All teacher turns of one teaching session (and the grading of the answers it submits) |
| `TA_BUDGET_ATTEMPT_MAX_LLM_REQUESTS` / `_MAX_LLM_TOKENS` / `_MAX_COST_USD` | `6` / `100000` / none | Grading one assessment attempt outside a task |
| `TA_BUDGET_LEARNER_DAILY_MAX_LLM_REQUESTS` / `_MAX_LLM_TOKENS` / `_MAX_COST_USD` | none | All of one learner's work per UTC day (off unless set) |
| `TA_BUDGET_GLOBAL_DAILY_MAX_LLM_REQUESTS` / `_MAX_LLM_TOKENS` / `_MAX_COST_USD` | none | All work per UTC day (off unless set) |
| `TA_BUDGET_TOTAL_MAX_COST_USD` | none | The run-wide cap: all paid work together (tasks, sessions, grading, every learner), never reset. When set, every paid capability in use must be priced, and a paid call outside it is refused ([production](production.md#the-run-wide-cap)) |
| `TA_BUDGET_TOTAL_MAX_GENERATED_IMAGES` | none | The run-wide count of image-generation attempts (all work together, failed attempts included), reserved before each like the USD cap |
| `TA_SPEND_RESERVATION_GRACE_SECONDS` | `60` | How long after its timeout an unsettled reservation is presumed abandoned and charged its estimate |

## Model routing (`config/routing.toml`)

```toml
[tiers]
reasoning = [{ provider = "mock", model = "mock-reasoning" }]   # ordered fallback chain
[agent_tiers]
teacher = "standard"                                             # optional per-agent override
[pricing.mock-reasoning]
input_per_mtok = 3.0
output_per_mtok = 15.0
```

Every model referenced by a tier needs a pricing entry, except a model configured through `LLM_*` variables
without a price (its cost is reported as unknown). `LLM_PROVIDER`/`LLM_MODEL` replace every tier's chain
(with `LLM_FALLBACK_*` as its second target), and `LLM_<ROLE>_*` add per-agent routes; the agents never change. API keys,
model names and URLs never live in code.
