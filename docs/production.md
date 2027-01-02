# Production runs

A production run takes one request (level, topic, language, learner) through the whole lesson pipeline on real
providers and produces a narrated MP4 lesson:

```
Task → Diagnostic → Research/RAG → Planning → Teacher ⇄ Reviewer → Visual planning → IMAGE_ASSET
→ Slide planning → PRESENTATION (.pptx) → Audio planning → TTS → AUDIO_ASSET → PresentationTimeline
→ VideoPlan → FFmpeg → video validation → VIDEO → (learner evaluation) → learner memory
```

It is the same workflow, agents and tools as the offline demos. Only the providers differ, and only because the
configuration says so: nothing switches to a real provider because an API key happens to be set.

## Installation

```bash
pip install -e ".[providers]"          # httpx for the real adapters (no vendor SDKs)
apt-get install ffmpeg fonts-dejavu-core   # or: brew install ffmpeg
```

Video is always composed locally with FFmpeg (`ffmpeg` and `ffprobe` on `PATH`, or `TA_FFMPEG_PATH` /
`TA_FFPROBE_PATH`).

## Modes

| `TEACHING_AGENT_MODE` | What runs |
|---|---|
| `offline` (default) | Mock providers only. Any real provider is refused at startup and again at request time. |
| `production` | The providers you configure. A production run additionally requires a real provider for every capability the workflow uses. |

`TEACHING_AGENT_OFFLINE=true` still forces offline mode (the test suite sets it); combined with
`TEACHING_AGENT_MODE=production` it is reported as a contradiction instead of silently picking one.

## Configuration

Put these in the environment or in `.env` (placeholders; never commit real keys):

```bash
TEACHING_AGENT_MODE=production

# LLM (every agent goes through StructuredLLM and the model router)
LLM_PROVIDER=openai                # openai (or any OpenAI-compatible endpoint) | anthropic
LLM_MODEL=<model-name>
OPENAI_API_KEY=<your-openai-key>
LLM_INPUT_PRICE_PER_MTOK=<usd>     # optional: without a price the cost is reported as unknown, never guessed
LLM_OUTPUT_PRICE_PER_MTOK=<usd>

# Web search (research)
SEARCH_PROVIDER=tavily
TAVILY_API_KEY=<your-tavily-key>   # or SEARCH_API_KEY

# Image generation (visuals)
IMAGE_PROVIDER=openai              # IMAGE_API_KEY, or OPENAI_API_KEY

# Text to speech (narration)
TTS_PROVIDER=google
GOOGLE_TTS_CREDENTIALS=<json>      # the service account's JSON key on one line, or export GOOGLE_TTS_CREDENTIALS_FILE=<path> (not read from .env)
GOOGLE_TTS_VOICES=es-ES-Standard-E,es-ES-Standard-F,es-ES-Standard-G,es-ES-Standard-H,en-US-Standard-C
GOOGLE_TTS_PRICE_PER_MCHAR=<usd>   # https://cloud.google.com/text-to-speech/pricing, Standard voices

# Video: local FFmpeg (TA_VIDEO_COMPOSER=ffmpeg is the default)

# Generated video segments (only with --generated-video; optional short clips inside the lesson video)
VIDEO_GENERATION_PROVIDER=minimax  # MINIMAX_API_KEY (or VIDEO_GENERATION_API_KEY)
VIDEO_GENERATION_PRICE_PER_SECOND=0.05  # optional; without it the cost is shown as unknown
```

Every other provider variable (fallbacks, per-role LLM routes, timeouts, retries, rate limits) is documented in
[configuration](configuration.md#providers).

Required capabilities are derived from the workflow and the budget: the lesson workflow uses `llm`, `search`, `image`
and `tts`. Image search is required only if `MAX_SEARCHED_IMAGES` is above 0, and image generation only if
`MAX_GENERATED_IMAGES` is above 0. A capability nobody uses is neither required nor health-checked.

Startup validation names each missing piece by variable, for example:

```
PROBLEM: production mode is not configured: set TEACHING_AGENT_MODE=production (the mode is 'offline', ...)
PROBLEM: the workflow needs a provider for search: set SEARCH_PROVIDER (one of ['tavily'])
PROBLEM: SEARCH_PROVIDER='tavily' needs a credential: set SEARCH_API_KEY or TAVILY_API_KEY
PROBLEM: TTS_PROVIDER='mock' is a mock: production mode needs a real tts provider (one of ['google', 'openai'])
```

Credentials are only ever reported as set or missing.

### Knowledge base

The diagnostic needs the concepts of the lesson's subject and topic from the knowledge base. The preflight counts them
and refuses the run if there are none.

For a pilot, set `TA_COURSES=spanish-a1-b1`: the bundled Spanish A1 to B1 course (18 units, one lesson topic each,
46 concepts) becomes the knowledge base, validated at startup. A lesson's topic is a unit's topic, for example
`--level A2 --topic "daily routine"`; `python -m app.content validate spanish-a1-b1` lists them. Other courses are
authored in the same format ([courses](../courses/README.md)); nothing in the pipeline is specific to Spanish.

Without `TA_COURSES` the fixture knowledge base `TA_CORPUS_DIR/knowledge_base.json` is used: Spanish B1 "Climate
change" (the documented example) and Spanish A2 "football".

## Budgets

Every task carries a budget: the one in its metadata (`task.metadata["budget"]`, set by a production run and visible
with the task), otherwise these production limits (except `MAX_SEARCHED_IMAGES`, which only production runs apply:
it is not a spending limit). The visual and video planners plan within that same effective budget. Each billable
provider attempt reserves its estimate against the budget before it is sent, and the task stops with `BudgetExceededError` when the attempt does not fit, so a request
that would exceed a limit is never sent. A budget stop is never retried and never falls back to another provider.

| Variable | Default | Checked |
|---|---|---|
| `MAX_LLM_REQUESTS` | `80` | before each LLM request (failed attempts count) |
| `MAX_LLM_TOKENS` | `600000` | before each request, with its estimate (input characters / 3 + the request's output limit); the reported tokens replace the estimate after the response |
| `MAX_SEARCH_REQUESTS` | `20` | before each search request (failed attempts count) |
| `MAX_GENERATED_IMAGES` | `4` | in the visual plan (a plan over budget is sent back for revision) and before each generation (failed attempts count; a refused generation fails that visual, and `TA_VISUAL_FAILURE_POLICY` decides) |
| `MAX_SEARCHED_IMAGES` | `0` | in the visual plan (there is no real image search adapter yet; see limitations) |
| `MAX_TTS_CHARACTERS` | `30000` | before each synthesis, with that segment's characters |
| `MAX_TTS_SECONDS` | `1800` | before each synthesis, with an estimate (12 characters per second), then the reported seconds |
| `MAX_COST_USD` | none | before each request with its priced estimate, then the known cost after the response |
| `MAX_GENERATED_VIDEO_SEGMENTS` | `2` | in the video segment plan and before each video generation job |
| `MAX_GENERATED_VIDEO_SECONDS` | `20` | in the video segment plan and before each job, with that clip's seconds |
| `MAX_VIDEO_GENERATION_COST_USD` | none | in the video segment plan, when `VIDEO_GENERATION_PRICE_PER_SECOND` is set, and before each job |
| `PRODUCTION_HEALTH_TIMEOUT_SECONDS` | `20` | per provider health check |

Estimated limits (tokens, audio seconds, cost) need at least one unit of room: a limit that is used up stops the next
request even when its estimate is zero. A response that reports more than its estimate (more input tokens than the
character estimate allowed for) can take a limit past its value by that difference; the task then stops at that
response. `MAX_COST_USD` only counts costs that are known: vendor-reported costs, configured LLM pricing, or, for an
attempt whose outcome is unknown, configured pricing applied to its estimate. When a provider's price is unknown the
report says so (`cost_complete: false`, `unpriced: [...]`) and the unit limits are what bounds the spending. A
budget-stopped task can be resumed after raising the limit; the new limits are applied on resume.

A refused image generation or generated video job is different: it fails only that visual or clip (the reason reads
`the image generation was not sent: the task budget is used up (MAX_GENERATED_IMAGES=1)`), and the visual or video
failure policy decides whether the lesson continues. The node's result, failure included, is checkpointed, so raising
the limit and resuming alone fails the same way. After raising the limit, invalidate the `visual` node (and
`generate_video_segments` for a generated clip) before resuming, for example
`TaskService.invalidate(task_id, ["visual"])`; the nodes after it run again too. A lesson that completed without the
visual (policy `continue`) cannot be resumed: start a new run (`--fresh`).

Interactive work has its own budgets (see [configuration](configuration.md#budgets)): the teacher turns of a teaching
session, and the grading of one assessment attempt submitted through the API. When one is used up the route answers
**429** with fixed text (`BudgetExhausted`: "The spending limit for this work has been reached. Try again later.");
nothing is sent to the provider, the learner's answer stays stored where it already was, and 503 keeps meaning that the
teacher or a provider is unavailable. Daily caps per learner and across all work are off by default; when set, each
attempt counts against the UTC day it was reserved on, even when it is settled after midnight.

### Speech

**Why Google.** OpenAI ends `tts-1`, `tts-1-hd` and `gpt-4o-mini-tts` on 2027-01-06
([deprecations](https://developers.openai.com/api/docs/deprecations)). With one of them as `TTS_MODEL`, or with none set
(the default is `gpt-4o-mini-tts`), the deployment check fails and the API, the worker and a production run do not start,
also when it is only the fallback and also before that day. Nothing falls back from Google to OpenAI speech. OpenAI's
named replacement uses another API and may not speak the text word for word.

**Characters.** Each speech request reserves its exact characters before it is sent, and so does each retry. A try that
may have been billed (a timeout, a 500, unusable audio) keeps its characters; one that Google refused (429, 503) gives
them back. They are counted against up to three limits, each shared by every process:

| Limit | Covers |
|---|---|
| `MAX_TTS_CHARACTERS` | one lesson |
| `TA_BUDGET_TOTAL_MAX_TTS_CHARACTERS` | everything the deployment ever sends, with any provider; never resets (for a temporary stack) |
| `GOOGLE_TTS_MAX_CHARACTERS_PER_MONTH` | everything sent to Google in a UTC month |

**Google's own ledger.** The ledger scope `provider:tts:google:YYYY-MM` holds the month's characters, audio and cost,
with or without a limit:

```sql
SELECT metric, settled, reserved FROM spend_counters WHERE scope_key = 'provider:tts:google:2027-01';
```

Costs there are at the full price. Google's invoice is lower while the billing account has free characters left, and
Google may start its month in another time zone.

**The service account.** The steps, and the free health check, are in [deployment](deployment.md#live-smoke-run)
("Setting up Google speech"). The application gets the JSON key as a secret file. The key never leaves the
application: it signs a one-hour token for this API only.

**Text.** What is spoken is the planned text, unchanged, and the subtitles are the same text timed to the measured
audio. A segment over Google's 5,000-byte limit is refused, never shortened.

**Switching provider.** The start and the preflight refuse a `TA_AUDIO_VOICE` or `TA_AUDIO_SAMPLE_RATE` that Google does
not have. A learner's regional language (`es-MX`) is spoken by a voice of the same language when none of that region is
configured. A failed or paused lesson that was planned with a voice the new provider lacks plans its narration again
when it is resumed; its text and images are kept.

### The run-wide cap

`TA_BUDGET_TOTAL_MAX_COST_USD` is one USD limit for everything a deployment pays for together: every lesson task,
teaching session and graded answer, of every learner. It is one scope of the spend ledger (`total:all`) that every
paid attempt is reserved against, atomically with its other budgets, and it never resets (the daily caps do, at
midnight UTC). The live smoke run uses it as its ceiling ([deployment](deployment.md#live-smoke-run)); a temporary
stack's database is fresh, so the scope covers exactly that run.

- **Before each paid call** the attempt reserves its priced estimate. If the cap's settled and reserved amounts plus
  this estimate would pass the cap, nothing is sent and the work stops with `BudgetExceededError` (scope `total`,
  event `budget.exhausted`). Each retry attempt is reserved on its own, so retries cannot pass the cap either, and
  concurrent reservations (the API and the worker) are serialized by the counter's conditional update.
- **Every paid capability is priced in its own billing units** (`app/config/billing.py`). TTS is priced per
  character (`GOOGLE_TTS_PRICE_PER_MCHAR`, or `TTS_PRICE_PER_MCHAR` for OpenAI), so only a model billed per character
  is accepted under the cap (Google's Standard voices, OpenAI `tts-1`, `tts-1-hd`); a `gpt-4o*-tts` model, billed by audio output tokens whose number depends on the voice and speed, is
  refused at startup. An image is generated at a pinned `IMAGE_QUALITY` and `IMAGE_SIZE` (both required under the
  cap; never the vendor's `auto`) and reserved at `IMAGE_PRICE_PER_IMAGE`, the price of one image at that quality and
  size, plus, for GPT image models, the prompt's text input tokens at `IMAGE_INPUT_PRICE_PER_MTOK` (reserved at its
  UTF-8 bytes, settled at the input tokens the vendor reports). For GPT image models `IMAGE_OUTPUT_PRICE_PER_MTOK`
  is required too: OpenAI does not publish every model's output tokens per image, so `IMAGE_PRICE_PER_IMAGE` is only
  the reservation, and the image is settled at the greater of it and its reported output and input tokens at these
  prices (usage without a valid `output_tokens` is charged the whole reservation, event `spend.usage_missing`; a
  higher cost is charged in full, event `spend.overrun`). `TA_BUDGET_TOTAL_MAX_GENERATED_IMAGES` caps the image
  attempts of the whole run the same way, before each is sent. Search is priced per request
  (`SEARCH_PRICE_PER_REQUEST`). An LLM request is reserved at a strict upper bound: the UTF-8 bytes of its system prompt,
  messages and response schema (a byte-level tokenizer never makes more tokens than bytes) plus framing tokens, and
  its own output limit, at the configured price (cached input at the input price). A configured price is an upper
  bound by contract: a lower provider-reported cost is not charged below it.
- **After each call** the reservation is replaced by what the provider reported, priced (`cost_source` `priced`).
  An LLM reply is priced as the requested model, also when it names a dated snapshot of it (OpenAI answers
  `gpt-4o-mini` with `gpt-4o-mini-2024-07-18`); a reply naming another model, or no usage at all, keeps the
  upper-bound reservation (`estimate`). For an LLM, TTS or search request, within the request's limits, this never
  exceeds the reservation. A GPT image's reservation is only an estimate and can be exceeded: the higher cost is
  charged (`spend.overrun`). Whenever a provider reports more than was reserved, the spend is recorded as it is and
  all further work against the cap stops at that response once it is past the cap. The calls already in flight were
  sent, so the total can end above the cap by their overruns: the cap bounds the application's accounting, and the
  spending limit set in each vendor's console stays the backstop for the vendor's invoice.
- **Fail closed.** With the cap set, the API and the worker do not start while any paid capability in use (every
  capability's provider and fallback, every routed LLM model) has no price, or uses a model or parameter its price
  cannot bound before the request (above), naming each one; a non-finite or
  negative price or cap is invalid, and a price for no model is a problem. A paid call that would not be charged to
  the cap (made outside any work's account) is refused.

The cap is only as accurate as the prices: set them at or above the vendors' list prices, and keep the hard caps in
each vendor's console (`TA_VENDOR_CAPS`) as the last line of defence.

### The spend ledger

Every billable attempt has one entry in `spend_entries`, keyed by our own request id (`preq_...`, generated before the
reservation; a provider's request id is stored alongside when it returns one, and never relied on). Retries are
separate attempts of the same operation (`pop_...`). Each entry ends in one state:

| State | Meaning | Charged to the budget |
|---|---|---|
| `reserved` | sent or about to be; outcome not yet recorded | the estimate (as reserved, not settled) |
| `settled` | the provider answered | what it reported (`usage_source: reported`), or the estimate for what it did not report (`partial` / `estimate`) |
| `failed` | the provider refused it or never received it (authentication, invalid request, rate limit, a 503/529 overload answer, a connection that could not be established) | the request count only |
| `unknown` | it may have been billed: a timeout, a cancellation after sending, an unusable answer, a response cut off after its headers arrived, a server or gateway error (500, 502, 504, ...), or an abandoned reservation | the estimate |
| `released` | never sent (cancelled while waiting for a rate-limit slot, or refused before sending) | nothing |

Usage and cost carry their source (`usage_source`, `cost_source`: `reported`, `priced`, `estimate`, `unpriced`), so
an estimate is never presented as provider-reported spend. Entries hold ids and numbers only: no prompt, answer,
learner text or provider payload.

**Atomicity.** A reservation is one transaction: the task lease check (task workers only), then the entry, then one
conditional increment per counter in sorted order (`settled + reserved + estimate <= limit` in the UPDATE's WHERE). Two concurrent reservations cannot both pass on the same old value. Settlement is one transaction too: a
conditional state change of the entry (from `reserved`, or from `unknown` to `settled` once) and the counter
adjustments; a repeated settlement matches no row and changes nothing (`duplicate`), a different one is refused
(`conflict`; the first stands). Reserving the same entry id again is a no-op. A generated clip's key allows one
accepted submission, ever and for all lessons: a reservation is refused, in its own transaction, once another attempt
under the key is `reserved`, `unknown` or `settled`.

**Generated video.** A submission is retried, or sent to the fallback provider, only after a clear refusal: a rate
limit, or a connection that was never made (a connect timeout included). After anything else that may have made a job (a timeout, a lost
connection, HTTP 408 or any 5xx including 503, a vendor error code we do not know) it is `unknown` with its estimate
charged, and no lesson submits that clip again: the slide is shown instead. MiniMax offers neither idempotent
submission nor a lookup by our own id, so such a clip may be paid for and lost. The entry of an accepted submission
holds the provider's job id (`vendor_request_id`), from which a lesson finds the job again if its record is lost.
Changing the clip's prompt, settings, provider or model makes a new key. Stop old workers before starting new ones:
an old worker still sends unclear submissions again.

**Lease loss.** A task worker that lost its lease cannot reserve (the reservation is fenced like its other writes),
but an attempt it already sent is settled and kept: settlement is never fenced and does not depend on the task's state
being saved. Such a late settlement emits `spend.after_lease_loss`; the new lease holder's next reservation sees it in
the counters.

**Crash recovery, without a background worker.** A reservation is valid until `reserved_until` (the attempt's timeout
plus `TA_SPEND_RESERVATION_GRACE_SECONDS`, 60 by default). The next reservation anyone makes after that, and every
production report, first sweeps the expired ones: each becomes `unknown` with its estimate charged (`error_type:
Abandoned`, `usage_source: estimate`) and emits `spend.abandoned`. This is deliberately conservative: a call that may
have been billed is charged its upper-bound estimate rather than nothing. If the original process does record the real
outcome later, the reported usage replaces the estimate once (`unknown` to `settled`); a late failure or release
cannot undo the charge. A storage error while settling is retried a bounded number of times; if it persists the entry
stays reserved and the sweep charges it. The sweep itself is best-effort: each expired entry is settled in its own
transaction, so one that cannot be settled stays reserved for the next sweep without stopping the others, and a sweep
that fails is logged (`the abandoned-reservation sweep failed`) while the new reservation goes ahead. Only the
reservation's own transaction decides whether a paid call may be sent.

**Tested with.** The atomicity, idempotency and fencing guarantees are tested on SQLite (threads and separate
processes on one database file; SQLite's single writer serializes the transactions). `tests/postgres` runs the same
races, the lease fence, the in-flight key and the sweep on PostgreSQL, where row locks serialize the conditional
increments. CI runs it in its own job against a `postgres:16` service; locally it is skipped unless
`TA_TEST_POSTGRES_URL` is set (`pip install -e ".[postgres]"` installs the driver). Only the PostgreSQL job can catch a
regression to check-then-write: SQLite serializes it anyway.

**Earlier spend.** A task that ran before the ledger existed is seeded once from its checkpointed usage when it runs
again, so its earlier spend still counts against its budget. The tables are created on startup; nothing else migrates.

## Running

The default example is a B1 Spanish lesson about climate change.

```bash
# 1. Dry run: configuration, providers, budget, knowledge base and the workflow's stages. No provider is called.
python scripts/run_production_demo.py --dry-run

# 2. Without confirmation nothing runs: the plan is shown and the command exits.
python scripts/run_production_demo.py --level B1 --topic "Climate change" --language es --learner-id demo-user

# 3. Confirmed: health checks of the required providers, then the run.
python scripts/run_production_demo.py --level B1 --topic "Climate change" --language es --learner-id demo-user \
    --output output --confirm --export
```

| Option | Meaning |
|---|---|
| `--level`, `--topic`, `--language`, `--learner-id` | The lesson (defaults `B1`, `Climate change`, `es`, `demo-user`) |
| `--subject` | Subject of the level framework; defaults to the language for CEFR levels (`es` → `spanish`) |
| `--output DIR` | Where `production_run.json` (and exported files) go; default `output` |
| `--dry-run` | Check everything, call nothing; exit 0 when offline (and say a production run is not possible) |
| `--confirm` / `--yes` | Required before any real provider is called |
| `--skip-evaluation` | Do not start the post-lesson evaluation |
| `--evaluate LESSON_TASK_ID --answers FILE` | Evaluation mode: grade the learner's answers (JSON: `{"question_id": "answer"}`) |
| `--diagnostic-answers FILE` | Diagnostic answers (`{"concept_or_question_id": "answer"}`); default: ask on a terminal, else unanswered |
| `--resume TASK_ID` | Continue a specific task |
| `--fresh` | Start a new task even if an identical run exists |
| `--export` | Copy `lesson.mp4`, `lesson.pptx` and `lesson.vtt` into `--output` |
| `--log-file FILE` | Structured production log (JSON lines); default stderr |
| `--mock` | Rehearse the identical path on the offline mock providers (no confirmation needed: nothing is paid) |
| `--generated-video` | Ask for generated video segments (`video.generated_segments`). The dry run then prints a `Video generation:` block (provider, segments, estimated seconds and cost, fallback policy) and still calls nothing; `VIDEO_GENERATION_PROVIDER` becomes a required capability |

Exit codes: `0` success (or nothing to do), `1` the task failed, `2` configuration problem, `3` a required provider
is unhealthy (nothing was generated).

### Output

- `production_run.json`: task id, run key, level, topic, language, subject, learner, start and end time, status,
  providers and models, LLM routes, budget, health, the artifact graph (every artifact with its parents, the node
  that created it and that node's provider request ids), the graph check, a per-node trace, usage, estimated cost
  (and whether it is complete), warnings, errors (with their category and stage), the final video reference and
  per-stage counts, and `spend`: the task's budget counters from the spend ledger (`settled` and still `reserved`,
  per metric, in counter units: tokens, milliseconds, micro-USD), its attempts, how many are `unknown` and how many
  were settled with (part of) an estimate, and how many task workers spent (more than one after a takeover or a
  resume). It never contains a credential.
- A human-readable summary on stdout (research, lesson, visuals, presentation, audio, video, usage, artifacts).
- With `--export`, copies of the video, presentation and subtitles. The canonical artifacts stay in the object store
  (`TA_DATA_DIR/objects`); nothing else is written to `--output`.

### Traceability

Every provider request has a request id (`preq_...`, sent to the vendor where the API accepts one, e.g.
`X-Client-Request-Id`), and is recorded with the task, workflow node and agent that made it, its attempt number,
status, latency, units and cost. The artifact graph links each artifact to its node, so a VIDEO traces back through
PresentationTimeline, AUDIO_ASSET, PRESENTATION, IMAGE_ASSET, LESSON and LESSON_PLAN to the RESEARCH_BUNDLE, and each
of those to the provider requests that produced it.

### Logs

Production logs are JSON lines with `ts`, `event`, `task_id`, `node`, `agent`, `provider`, `capability`, `model`,
`request_id`, `attempt`, `duration_ms`, `status` and, on failure, `error_type`, `category` and a shortened `error`.
Prompts, responses, binary data, headers and credentials are never logged; known secrets and credential-shaped
strings are redacted from every message.

## Resume and idempotency

A run is identified by a run key: a hash of the request, the learner, the providers and models, and the settings
that change the output. Running the same command again:

- reuses a completed identical run whose artifacts are all intact (no provider call; `reused: true`);
- continues an identical unfinished run (crashed, failed or paused) from its last checkpoint;
- starts a new run when anything relevant changed (a provider, model, voice or workflow setting), or with `--fresh`.
  Budgets are not part of the key, so raising a limit and running the same command again resumes the run.

On resume every artifact of the task is verified against its checksum. Only the nodes whose artifacts are missing or
corrupt (and the nodes depending on them) run again; research, the lesson, images and the presentation are not
regenerated when they are intact. A completed run with a corrupt artifact is not patched in place: a new run starts
and the report says why.

## Failures

Each failed task records a category and the stage it happened in:

| Category | Meaning |
|---|---|
| `ConfigurationError` | A setting is wrong or missing |
| `BudgetExceededError` | A budget limit stopped the task (raise it and resume) |
| `ProviderError` | A provider failed after retries and fallbacks (authentication, rate limits, outages, bad responses) |
| `PlanningError`, `ResearchError`, `TeachingError`, `ReviewError`, `VisualError`, `PresentationError`, `AudioError`, `VideoError`, `LearnerMemoryError`, `EvaluationError` | The stage that failed |

Research keeps its policy (`TA_RESEARCH_REQUIREMENT`): a `mandatory` research that produces nothing fails the task;
a web search outage that still leaves knowledge-base sources continues with the failure named in the warnings.

## Evaluation

By default the run starts the lesson's evaluation and leaves it waiting for the learner's answers. Grade it later:

```bash
python scripts/run_production_demo.py --evaluate <lesson_task_id> --answers answers.json
```

`--skip-evaluation` leaves the lesson without an evaluation. Grading updates learner memory (mastery, weak concepts,
reviews).

## Provider health and smoke tests

```bash
python scripts/run_provider_demo.py --smoke   # one minimal request per configured real provider, and readiness
RUN_PROVIDER_SMOKE_TESTS=true pytest tests/smoke
```

The production run checks the health of the required providers only, before generating anything.

## Live end-to-end test

For the deployed stack on real providers (gateway, API, worker, PostgreSQL, S3) under one run-wide ceiling, use the
manual `live-smoke` workflow instead ([deployment](deployment.md#live-smoke-run)). This test is the quick in-process
variant.

CI never calls a real provider. The live test runs one small lesson (1 generated image, tight unit limits) on your
configured providers and aborts once the known cost exceeds `LIVE_E2E_MAX_COST` (USD, default `1.00`):

```bash
RUN_LIVE_E2E=true LIVE_E2E_MAX_COST=0.50 TEACHING_AGENT_MODE=production ... pytest tests/live -s
```

Without `RUN_LIVE_E2E=true`, or in offline mode, it is skipped.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `production mode is not configured` | `TEACHING_AGENT_MODE=production` |
| `contradicts TEACHING_AGENT_MODE=production` | Unset `TEACHING_AGENT_OFFLINE` |
| `the workflow needs a provider for X: set X_PROVIDER` | Configure that capability, or set its budget to 0 if it is optional (images) |
| `needs a credential: set ...` | Set the named key variable |
| `the knowledge base (...) has no concepts ...` | Add concept documents for the subject and topic to the knowledge base, or pass `--subject` |
| `UNHEALTHY: ...` (exit 3) | The provider's key, endpoint or network; nothing was generated |
| `budget exceeded: ...` | Raise the named limit and run the same command again (it resumes) |
| `voice ... does not speak ...` | Add a voice of the lesson language to `GOOGLE_TTS_VOICES` (OpenAI: the language to `TTS_LANGUAGES`), or set `TA_AUDIO_VOICE` |
| FFmpeg errors | Install `ffmpeg`; the failed job's work directory is kept under `TA_DATA_DIR/work/failed/` |

## Security

- Keys are read from the environment only, registered for redaction, and reported only as set or missing.
- Authorization headers are built inside the HTTP client and never logged, stored, or put in events, task state,
  artifacts or reports.
- Provider error messages are sanitized before they reach task errors, events and reports.
- Network access exists only in the provider layer (enforced by the architecture tests); scripts go through services.

## Upgrading an existing database

A deployed database is under schema migrations (`TA_DEPLOYMENT=production`, see [deployment](deployment.md)): run
`python -m app.storage.migrate upgrade` (the image's `migrate` command) before starting a new version. It also
adopts a database an earlier version created on startup, adding the columns that version lacked (for example the
versioned learner profile and curriculum pointer of MVP item 2) and stamping it, so no manual SQL is needed.

In development (`create` mode, the default) tables are created on startup, and on SQLite the columns of
`ADDED_COLUMNS` (`app/storage/db.py`) are added automatically.

## Known limitations

- Image search has no real adapter yet: searched images come from the local catalog, so production plans use
  generated visuals only (`MAX_SEARCHED_IMAGES=0`).
- Concept maps come from the local knowledge base (the courses of `TA_COURSES`, or the fixture); topics it does not
  cover are refused at preflight. Courses are files: there is no authoring API or UI, and a changed course takes
  effect when the application restarts.
- The cost limit covers known costs only; unpriced models are bounded by the unit limits.
- Trace linkage is per workflow node: a node's artifacts are linked to all of that node's provider requests.
- The real adapters are tested against faithful in-process fakes of the vendor APIs; the live test is opt-in.
- Generated video segments: only MiniMax (16:9, 6 or 10 second clips) is implemented, and it has no cancel endpoint,
  so a cancelled job is recorded as cancelled locally and may still finish (and bill) at MiniMax; a later lesson with
  the same clip then submits it again. Only the
  `full_frame_replace` and `inset` strategies exist. `RUN_VIDEO_PROVIDER_SMOKE_TESTS=true pytest
  tests/smoke/test_video_provider_smoke.py` generates one real clip.
