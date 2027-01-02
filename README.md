# Teaching Agent

An agentic, personalised education platform. It assesses what a learner knows, researches the topic
with traceable sources, plans a lesson for that learner, writes and reviews the lesson, turns it into a
PowerPoint presentation, narrates it with a timeline per slide, composes it into an MP4 video with subtitles,
stores versioned artifacts, and updates long-term learner memory, so the next lesson adapts.

This release is the **text-lesson vertical slice** with research, visuals, a presentation, its narration and the
lesson video, fully deterministic on mock providers (the video is composed locally with FFmpeg):

```
Request → Task → Request Interpreter → Learner Snapshot → Concept Graph → Learning Goal
→ Diagnostic (adaptive, only what memory does not know; can WAIT for answers) → Learning Evidence → Learner Model
→ Knowledge Gaps → Pedagogical Plan (deterministic) → Research (queries → search → dedup/rank → evidence → cited ResearchBundle) → Curriculum Plan → Teacher ⇄ Reviewer (revision loop)
→ Visual (approved lessons only: visual plan → image search / generation → selection → validation → IMAGE_ASSET) → Artifact Storage
→ Slide Planning → SlideDeckPlan validation → Presentation Build → Presentation Render (approved lessons only: PPTX → PRESENTATION)
→ Audio Planning → AudioPlan validation → TTS → audio validation → AUDIO_ASSET → PresentationTimeline (rendered presentations only)
→ Video Planning → VideoPlan validation → Video Composition (FFmpeg) → MP4 validation (ffprobe) → VIDEO
→ Learner Memory → COMPLETED
```

A completed lesson can then be evaluated (the post-lesson learning loop):

```
Completed lesson → Learner Evaluation (assessment) → WAITING for answers → Learner Evaluation (grading)
→ Learning Evidence → deterministic mastery update → Learner Model → next-lesson recommendation (re-planned from the
new state) + feedback → LEARNER_EVALUATION, LEARNING_EVIDENCE, LEARNER_MODEL, LEARNING_RECOMMENDATION → COMPLETED
```

The **adaptive pedagogical engine** (`app/pedagogy/`) decides what to teach from the learner's state, not from
the request alone: evidence updates mastery by code (never by a model), knowledge gaps are prioritised by
deterministic rules over the concept prerequisite graph, and a `PedagogicalPlan` fixes the target concepts,
prerequisite review, introduction vs reinforcement, activities, difficulty and timing. Models only word the plan
and the lesson. See [architecture](docs/architecture.md#adaptive-pedagogy).

**Goals and curricula** (`app/curriculum/`) turn single lessons into long-term learning: a learner's goal becomes a
validated, versioned curriculum of objectives over the knowledge base's prerequisite graph; the next learning action
(LEARN, REVIEW, PRACTICE, EVALUATE, WAIT or COMPLETE) is chosen by a documented priority model; lessons are planned
around that objective; evaluations update the curriculum's progress and complete the goal by rule. See
[architecture](docs/architecture.md#goals-and-curricula).

**Interactive teaching sessions** (`app/teaching/`) turn a generated lesson into a persistent, resumable, multi-turn
conversation: the teacher explains and asks, the learner answers or asks, and a deterministic policy grades the answer,
adapts the difficulty, gives graded hints and decides when the session completes. Models only word the turns and
answer learner questions from the lesson's grounded material. A completed session's answers reach mastery through
learner memory's existing updater, and the curriculum selects the next action. See
[architecture](docs/architecture.md#interactive-teaching-sessions).

**Semantic assessment** (`app/assessment/`, `AssessmentService`) grades every answer, in sessions, evaluations and
the assessment API: deterministic normalisation and matching first, then known-error rules and deterministic rubrics,
and a validated semantic grader only for free text. Rubric scores aggregate by weight, outcomes (CORRECT, PARTIAL,
INCORRECT, UNCERTAIN) are classified by code against configurable thresholds, and an ungradable answer is UNCERTAIN,
never INCORRECT. See [architecture](docs/architecture.md#semantic-assessment).

**Learning cycles** (`LearningCycleService`) execute the curriculum's next learning action end to end: the cycle
records the action, runs the existing lesson workflow, interactive session or evaluation for it, stops in WAITING when
the learner is needed, folds the evidence into mastery through learner memory's updater and asks the curriculum for
the next action. It is resumable, idempotent and auditable, and it is opt-in: lessons, sessions and evaluations work
as before without one. See [architecture](docs/architecture.md#learning-cycles).

## Run it

```bash
pip install -e ".[dev]"                # plus ffmpeg + ffprobe on PATH (apt-get install ffmpeg / brew install ffmpeg)
python scripts/run_demo.py          # one command that proves the slice works
python scripts/run_evaluation_demo.py  # lesson, then its evaluation, mastery before/after, recommendation
python scripts/run_adaptive_demo.py    # learner model -> gaps -> plan -> lesson -> evaluation -> new recommendation
python scripts/run_curriculum_demo.py  # goal -> curriculum -> next action -> lesson -> evaluation -> progress -> done
python scripts/run_interactive_demo.py # interactive session: adaptive turns, hints, grounded questions, restart, mastery
python scripts/run_assessment_demo.py  # exact, rule, rubric and semantic grading, partial, uncertain, mastery, next action
python scripts/run_learning_cycle_demo.py  # next action -> lesson -> WAITING -> restart -> session -> mastery -> COMPLETE
python scripts/run_research_demo.py    # the lesson's research: queries, results, sources, evidence, citations
python scripts/run_visual_demo.py      # the lesson's visuals: plan, search, selection, generation, validation, assets
python scripts/run_presentation_demo.py --out lesson.pptx  # slide plan, validation, build, real .pptx with the images
python scripts/run_audio_demo.py --out-dir narration/      # audio plan, mock TTS, real WAV assets, slide timings
python scripts/run_video_demo.py --out-dir video/          # video plan, FFmpeg composition, a real playable MP4
python scripts/run_generative_video_demo.py --out-dir video/  # generated clips: plan, jobs, validation, MP4
python scripts/run_provider_demo.py    # provider registry, selection, health, usage, retry, fallback (offline)
python scripts/run_production_demo.py --dry-run  # a production lesson's plan: providers, budget, stages
python -m pytest                    # unit, integration, e2e and architecture-lint tests
uvicorn app.api.main:app --reload   # the same services over HTTP (authenticated: see docs/security.md)
                                    # and the student web app at http://localhost:8000/app/
python -m app.services.worker       # the task worker: runs the lessons and evaluations the API queues
```

`run_demo.py` prints the task id, final status, every workflow step, the generated artifacts and their
parents, the learner's mastery changes, token usage, and estimated vs actual cost. `run_evaluation_demo.py`
runs that lesson, generates the assessment, shows the task WAITING, submits the fixture learner's answers and
prints the evaluation, mastery before and after, remaining gaps and the next recommendation.
`run_adaptive_demo.py` starts from a B1 Spanish learner with a placement (preterite 0.52, opinions 0.20, imperfect
0.78; `fixtures/adaptive/`) and the goal "Improve conversational Spanish": it prints the learner model and the first
recommendation, runs an adaptive lesson (the diagnostic asks only about the unknown concepts), prints the knowledge
gaps, the pedagogical plan, the lesson objectives and section purposes, evaluates the lesson, prints mastery before
and after, the feedback and the next recommendation, and exits 1 unless the recommendation changed.
`run_curriculum_demo.py` (`fixtures/curriculum/`) creates a Spanish learner (present 0.90, preterite 0.35, past
contrast 0.10, subjunctive 0.20), the goal "Reach B1 Spanish", builds its curriculum, prints the objectives,
prerequisites and mastery, selects the next action (LEARN the preterite; the concepts that need it are blocked),
runs the lesson for that objective and its evaluation, prints the mastery update, the recalculated progress and the
new next action (now one of the blocked concepts), changes the goal to B2 (version 2, version 1 kept), adds a maths
goal with an unreachable target date (a structured warning), selects across both goals, and completes the Spanish goal
by its completion rule. It exits 1 unless every check passes.
`run_interactive_demo.py` (`fixtures/interactive/`) takes the same learner with the preterite secured, generates the
lesson for the next objective (the preterite/imperfect contrast) and runs an interactive session with a scripted
learner: a missed medium question (difficulty 2 → 1, a hint, a misconception recorded), a correct answer after the
hint, a correct easier one (1 → 2), a pause and a process restart, a grounded learner question and an off-topic one
(a structured limitation), and a final correct check that completes the session. It prints the summary, the mastery
update, objective progress, the next action, the artifact lineage and the session's events, and exits 1 unless every
check passes.
`run_learning_cycle_demo.py` (`fixtures/learning_cycle/`) takes the curriculum learner and goal without a curriculum,
starts a cycle (the curriculum is built and selects LEARN the preterite), stops WAITING on the lesson's diagnostic,
answers it and stops on the session's first question, restarts the process and reads the cycle back, answers the
session to completion (one missed answer), prints the evidence, the mastery update and the next action, replays the
start and the last response (nothing runs twice), prints the artifact lineage from the goal to the evidence, and
finally secures every objective and runs a COMPLETE cycle (no lesson, the goal completed by rule). It runs twice and
exits 1 unless every check passes and both runs match.
`run_assessment_demo.py` (`fixtures/assessment/`) registers three items on that lesson and grades a scripted
learner: an exact-match miss, a free-text answer showing a misconception and a known wrong form (three misses in a row
switch the next action to reteaching), an exact-match hit, "Porque la acción ya terminó." credited semantically for
"The action is completed.", a partial answer (0.4), an ungradable answer (UNCERTAIN, no mastery change, retried),
a deterministic rubric (Σ score × weight), the mastery updates, a replayed and a conflicting attempt, the lineage and
the events. It runs twice and exits 1 unless every check passes and the grades are identical.
`run_research_demo.py` runs the lesson and shows its research: the request, generated queries, mock search
results (with duplicates), selected and rejected sources, extracted evidence, citations, the stored
ResearchBundle, and how each lesson section's citations resolve to evidence and sources.
`run_visual_demo.py` runs the lesson and shows its visuals: the visual plan and requirements, each image search with
its selected and rejected candidates (one rejected by validation for misreporting its size), generated images, the
validation checks, attribution, the IMAGE_ASSET artifacts with checksums, and image usage.
`run_presentation_demo.py` runs the lesson and shows its presentation: the SlideDeckPlan slide by slide, its
validation, the built presentation with its numbered references, the render events, the stored PRESENTATION artifact
(MIME type, checksum, object key, parents) and the .pptx opened again with python-pptx, with the images on each slide.
`run_audio_demo.py` runs the lesson and shows its narration: the AudioPlan segment by segment, its validation, each
mock TTS call, the audio validation, the AUDIO_ASSET artifacts (each WAV opened with Python's `wave` module), the
PresentationTimeline with every slide's start and end time, the total audio duration and the artifact references.
`run_video_demo.py` runs the lesson through the video stages and shows the PRESENTATION, IMAGE_ASSET and AUDIO_ASSET
artifacts and the PresentationTimeline it starts from, the VideoPlan slide by slide (visual, narration or silence,
subtitles), its validation, the FFmpeg composition, the MP4 validation and the VIDEO artifact, then re-reads the MP4
from the object store and prints its duration (against the timeline), resolution, frame rate, audio stream,
subtitle status and checksum. `--width 1280 --height 720` and `--transition fade` change the output.
`run_generative_video_demo.py` runs a science lesson (the water cycle, `fixtures/generative_video/`) that asks for
generated video segments (`video.generated_segments`): it prints the video segment plan, why each section did or did
not get a clip, the jobs at the mock video generation provider, the GENERATED_VIDEO_ASSET artifacts and their
validation from the bytes, where each clip sits in the composition, and the final MP4 (duration, checksum, timeline).
It then runs the same lesson as a new task and checks that every clip is reused from the generation ledger.
Generated clips are optional: lessons that do not ask for them run exactly as before. See
[architecture](docs/architecture.md#generated-video-segments).

`run_provider_demo.py` forces offline mode and the mock providers, then prints the provider configuration
(credentials only as set/missing), every registered provider with its capabilities and health, the selected provider
per capability and per agent, the fallback configuration, one call per capability with its request id and usage, a
retry after rate limiting and an explicit fallback with their `provider.*` events, and a redaction check.

Real providers are opt-in: install the `providers` extra (`pip install -e ".[providers]"`), set
`TEACHING_AGENT_MODE=production` and e.g. `LLM_PROVIDER=anthropic LLM_MODEL=... ANTHROPIC_API_KEY=...`, `TTS_PROVIDER=openai`, `IMAGE_PROVIDER=openai`,
`SEARCH_PROVIDER=tavily`, `VIDEO_GENERATION_PROVIDER=minimax` (see [configuration](docs/configuration.md#providers)). The same agents and workflows then
run on them; `run_provider_demo.py --smoke` sends each configured real provider one minimal request.

`run_production_demo.py` runs one complete lesson (B1 Spanish, "Climate change" by default; any level, topic and
language the knowledge base covers) on the real providers: preflight validation and a `--dry-run` that calls nothing,
explicit `--confirm`, provider health checks, a per-task budget enforced before every billable request, resume from
the last checkpoint without regenerating intact artifacts, and a `production_run.json` report with the artifact
graph, per-request traceability, usage and cost. `--mock` rehearses the same path offline. See
[docs/production.md](docs/production.md).

Deploying the pilot (MVP item 8): one image (`Dockerfile`) runs the API, the worker, the identity gateway and the
schema migrations; `deploy/compose.yaml` is a complete stack on PostgreSQL and an S3-compatible bucket, and
`TA_DEPLOYMENT=production` refuses to start without migrations, the bucket, the signed gateway, daily caps and a
declared cap at each vendor. See [docs/deployment.md](docs/deployment.md).

Learner data and privacy (MVP item 9): a learner deletes everything stored about them from the student app's Progress
page (`DELETE /learners/{id}`), and both apps link a privacy notice (`/app/privacy.html`) that says what is kept, who
sees it and how to delete it. See [docs/privacy.md](docs/privacy.md).

Course content is authored as JSON files in [courses/](courses/README.md). `TA_COURSES=spanish-a1-b1` makes the
bundled Spanish A1 to B1 course (18 units, 46 concepts) the knowledge base; `python -m app.content validate <course>`
checks a course with the same rules as startup and lists every problem with its field path.

## API

Task work runs in the background: the routes that would run a lesson or an evaluation validate the request, queue a
job and answer `202 Accepted` at once (`Location: /tasks/{id}`), and the client polls `GET /tasks/{id}` until
`job.status` is DONE (then the task's `status` says whether it is WAITING for answers, COMPLETED or FAILED). Run a
worker next to the API (`python -m app.services.worker`), or set `TA_WORKER_EMBEDDED=true` to run one inside the API
process for development. The worker also sweeps for tasks a killed process left mid-run and queues their continuation
(`--sweep` runs one pass, for cron). See [architecture](docs/architecture.md#background-worker).

The student web app is served at `/app/` (see [architecture](docs/architecture.md#student-web-app)). For a local
run, use development tokens (`TA_AUTH_MODE=static`, [docs/security.md](docs/security.md#development)), set
`TA_WORKER_EMBEDDED=true`, open `http://localhost:8000/app/` and paste a token whose principal has one learner id.
Teachers use the dashboard at `/app/teacher.html` with a token whose principal has the `teacher` role (see
[architecture](docs/architecture.md#teacher-dashboard)).
Both apps speak English, Spanish and Simplified Chinese (see
[interface languages](docs/architecture.md#interface-languages)).
For a live preview while editing the apps (the page reloads itself after each edit to `app/api/web/`), see
[docs/development-macos.md](docs/development-macos.md).

Every route except `/health` and the app's static files requires authentication, and every learner-owned resource is checked against the
caller's learner scope (another learner's resource is a 404, exactly like a missing one). Learner-facing responses
never carry answer keys or internal workflow state. See [docs/security.md](docs/security.md) for the gateway contract,
development tokens and the test mechanism.

| Method | Path | Purpose |
|---|---|---|
| POST | `/tasks` | Create a task (`{"request", "learner_id"}`) and queue it: **202** with the task and its `job`; optional `Idempotency-Key` header |
| POST | `/tasks/{id}/answers` | Validate answers (`{"answers": [{"question_id", "answer"}]}`) for whatever a WAITING task is waiting on (422 if they do not fit) and queue its continuation: 202 |
| POST | `/tasks/{id}/evaluation` | Create the post-lesson evaluation of a COMPLETED lesson task and queue it: 202 with the new task |
| GET | `/tasks/{id}` | Poll here: task state, its latest `job` (QUEUED, RUNNING, DONE, FAILED, CANCELLED), what it is waiting for, cost totals, result (never the workflow state or answer keys) |
| POST | `/tasks/{id}/pause` · `/resume` · `/cancel` | Task control; resume (202, queued) also recovers crashed or failed tasks; cancel also cancels queued work |
| GET | `/tasks/{id}/artifacts` · `/events` | Artifacts with parent links; the event log as learner events (type, status, fixed message) |
| PUT/GET | `/learners/{id}` | Learner profile (subjects with a level framework, preferences) |
| DELETE | `/learners/{id}` | Delete everything stored about the learner (their own scope only; 409 while a lesson is queued or running): a receipt of counts. The spend ledger is kept. See [docs/privacy.md](docs/privacy.md) |
| GET | `/learners/{id}/progress` | Mastery, weak concepts, due reviews |
| POST | `/learners/{id}/assessment` | Submit diagnostic answers for a WAITING task (queued like `/tasks/{id}/answers`: 202) |
| POST/GET | `/learners/{id}/goals` | Create a learning goal (idempotent per `idempotency_key`) / list the learner's goals |
| GET/PATCH | `/goals/{id}` | A goal / change it (a changed definition or target date replans its curriculum) |
| POST/GET | `/goals/{id}/curriculum` | Build (or rebuild) the goal's curriculum / the current version with its progress |
| GET | `/goals/{id}/curriculum/versions` | Every version of the curriculum, oldest first |
| POST | `/lessons/{lesson_id}/teaching-session` | Start an interactive session on a lesson (the LESSON artifact or the completed lesson task; idempotent per `idempotency_key`) |
| GET | `/teaching-sessions/{id}` | Session state, turns, objective progress, next action; summary and outcome once completed |
| POST | `/teaching-sessions/{id}/answers` | The learner's answer, question or stop (`{"answer", "client_turn_id", "kind"}`); idempotent per `client_turn_id` |
| POST | `/teaching-sessions/{id}/pause` · `/resume` · `/cancel` | Session control (cancel is idempotent and keeps the history) |
| POST | `/assessment-items` | Register an assessment item on a lesson, with its rubric (`author` role; immutable; the same item again is a no-op) |
| POST | `/assessment-items/{id}/attempts` | Grade an answer (`{"learner_id", "answer", "attempt_id"}`); idempotent per `attempt_id`; updates mastery unless UNCERTAIN |
| GET | `/assessment-items/{id}/attempts?learner_id=` | Every attempt of a learner on the item, in order |
| GET | `/assessment-attempts/{id}` · `/grade` | An attempt / its grade (outcome, score, criteria, misconceptions, feedback) |
| POST/GET | `/learners/{id}/learning-cycles` | Start the learner's next learning cycle (idempotent per `idempotency_key`; 409 while another is active) / list them |
| GET | `/learning-cycles/{id}` | Cycle state, steps, the prompt when WAITING, the outcome once completed |
| POST | `/learning-cycles/{id}/responses` | The learner's response (`{"client_response_id", "answers"}` for a sheet or `{"client_response_id", "answer", "kind"}` for a session question); idempotent per `client_response_id` |
| POST | `/learning-cycles/{id}/resume` · `/cancel` | Retry a BLOCKED cycle's step / cancel the cycle and its running step |
| GET | `/learning-cycles/{id}/events` · `/artifacts` | The cycle's event stream as learner events / its LEARNING_CYCLE artifacts |
| GET | `/learners/{id}/next-action` | The next learning action across the learner's goals (`?as_of=` for a given time) |
| GET | `/lessons/{lesson_id}/reading` | The lesson's teaching text for the learner: no exercise, check question or narration, and no sentence that states an answer they are graded on or the answer of a question open for them (409 until the lesson is complete) |
| GET | `/me` | The caller: user id, learner ids, roles |
| GET | `/courses` | The courses `TA_COURSES` loads (subject, framework, levels, topics; no probes or answers) |
| GET | `/plans`, `/me/plan`, `/me/usage/history`, `/me/workspace/usage` | What each plan includes, the caller's own plan, allowances and monthly usage, and for a teacher what each student used (404 unless `TA_PLANS_ENABLED`, which production refuses) |
| POST/GET | `/classes` | Create a class with its join code / the caller's classes and rosters (`teacher` role) |
| GET | `/classes/{id}` | A class of the caller and its roster |
| POST | `/classes/{id}/join-code` | A new join code (the old one stops working; the roster stays) |
| DELETE | `/classes/{id}/learners/{learner_id}` | Take a learner off the roster (the teacher) or leave (the learner) |
| POST/GET | `/learners/{id}/classes` | Join a class with its code / the learner's classes |
| GET | `/classes/{id}/dashboard` | The teacher dashboard: each learner on the roster with mastery, goal and curriculum progress, cycle state and open UNCERTAIN grades (read-only) |
| GET | `/classes/{id}/uncertain-grades` | The roster's answers the grader could not decide, newest first: question and answer, never the answer key (`?include_resolved=true` adds those a later graded attempt settled) |
| PATCH | `/classes/{id}` | The class's settings: `lesson_approval` (lessons wait for the teacher's approval before learners see them) |
| GET | `/classes/{id}/lessons` · `/classes/{id}/lessons/{task_id}` · `.../preview` | The lessons held for the teacher's release, one of them, and its preview (the learner's answer-isolated reading) |
| POST | `/classes/{id}/lessons/{task_id}/approve` · `.../reject` | Release a lesson to its learner, or not (final) |
| POST | `/classes/{id}/attempts/{attempt_id}/override` | The teacher's outcome for an UNCERTAIN grade: one piece of evidence through the MasteryUpdater, once |
| POST/GET | `/classes/{id}/assignments` | Assign a goal (a level) or course topics with a deadline, and the language to teach it in, to the whole class / the class's assignments with totals |
| GET/PATCH | `/classes/{id}/assignments/{assignment_id}` | One assignment with each learner's progress / change its title, description or deadline (no replanning; targets cannot change) |
| POST | `/classes/{id}/assignments/{assignment_id}/cancel` | Cancel it: the learners' open goals for it are cancelled |
| GET | `/learners/{id}/assignments` | The learner's assignments in their classes, with their progress |
| GET | `/app/` · `/app/teacher.html` · `/app/privacy.html` | The student web app, the teacher dashboard and the privacy notice (static, public; the apps' data comes from the routes above) |
| GET | `/health` · `/agents` · `/tools` · `/providers` | Introspection |

See [docs/architecture.md](docs/architecture.md) for the design and [docs/configuration.md](docs/configuration.md)
for settings.
