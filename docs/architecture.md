# Architecture

## Layers

Imports only go downward. `tests/unit/test_architecture.py` fails the build on any upward import.

```
api          FastAPI routes: validate input, call a service, return the result; the student web app's static
             files (app/api/web/, served at /app/)
services     application services + the composition root (container.py); the CLI uses the same services
runtime      orchestrator (task lifecycle), workflow engine + node types, task state machine, workflow templates
agents       decide WHAT to do; reach models only via ModelRouter and tools only via ToolManager
tools        do the HOW (search, retrieval, dedup + ranking, research cache, image search / fetch / generation /
             selection / validation / assets, slide plan validation, presentation build and render, TTS, audio
             plan and audio validation, audio assets, presentation timeline, video plan validation, video
             composition / validation / artifact (VideoService), learner memory, artifacts);
             no educational strategy
providers    replaceable adapters: LLM, search, retrieval, ranking, image generation, image search, presentation
             renderer (python-pptx), TTS, video composer + prober (FFmpeg adapter, mock); the provider core
             (registry, selector, invoker, typed errors, rate limiter, HTTP client) and the managed wrappers
learner      level frameworks, MasteryUpdater + review scheduler, evidence / learning-event / goal stores,
             learner-model builder, LearnerMemoryService (long-term memory)
pedagogy     the adaptive engine: ConceptGraph, KnowledgeBase interface, KnowledgeGapAnalyzer, PedagogicalPlanner,
             PedagogicalStrategy (GenericStrategy), NextLessonRecommender; pure, deterministic, no I/O
curriculum   long-term learning: CurriculumPlanner, validation, CurriculumEngine (versions, progress, completion,
             replanning), priority model, NextActionEngine, review policy, CurriculumTracker; reads the learner
             model and the concept graph, never providers, tools or storage
teaching     interactive sessions: TeachingPolicy, DifficultyController, grading, the session engine (pure
             transitions with a transactional outbox), summaries, the TeachingRepository interface; no providers,
             tools or storage
assessment   grading: normalisation, matching, rubrics (validation, aggregation), outcome classification, validation
             of a semantic grader's output, the grading pipeline (AssessmentEngine), the AssessmentRepository
             interface; pure, reaches a model only through the SemanticGrader interface its caller supplies
content      authored courses: the course loader and validator, compiled to knowledge-base documents
             (`python -m app.content validate`); reads level frameworks and the concept graph
artifacts    ArtifactService: versioning, content-hash dedup, dependency graph, content-addressed media objects
storage      SQLAlchemy/SQLite metadata repositories + filesystem object store (no business rules)
schemas / config / observability / utils   shared foundation
```

Extra rules enforced by the lint test: only `storage` imports SQLAlchemy; vendor SDKs (python-pptx included) only in
`providers`; audio libraries (`wave`, pydub, ffmpeg, ...) only in `providers` and `utils`; `subprocess`, Pillow and
video libraries only in `providers` (FFmpeg runs only through `app/providers/video/ffmpeg.py`);
agents may import only `providers.llm.base`/`router`/`structured` from providers; outside `providers`, only the
interface modules (`*.base`, the LLM router and StructuredLLM, `core.errors`/`registry`/`selector`) may be imported,
except by the composition root (`services/container.py`), which builds the concrete adapters; HTTP clients
(`httpx`, `requests`, ...) and vendor SDKs (`openai`, `anthropic`, ...) only in `providers`; the API imports only
services, schemas and a few exception types.

## Task lifecycle

`CREATED → PLANNING → RUNNING ⇄ REVIEWING / WAITING → COMPLETED`, plus `PAUSED` (a queued task can be paused before
its worker starts it), `CANCELLED`, `FAILED`
(`app/runtime/tasks/state_machine.py`). Planning runs the Request Interpreter agent and picks a workflow
template by required capabilities. The orchestrator itself holds no educational logic.

## Execution leases, fencing and versioned writes

One worker at a time executes a task, and a worker that lost the right to do so cannot commit task state, events,
artifacts, results, grades, learner memory or curricula (`app/schemas/lease.py`, `SqlTaskRepository`,
`Orchestrator._held`).

- **Lease.** `run`, `resume`, `submit_input`, `invalidate` and the cancel-time `release` each claim the task's lease
  first: one conditional `UPDATE` that succeeds only when no live lease exists and raises the task's fencing
  generation `lease_fence` by one. While another worker's lease is live the request executes nothing and gets
  `TaskBusy` (409). A RUNNING or REVIEWING task can therefore be resumed only after its worker died or hung (its
  lease ran out), which is what resume of a running task was for. The lease lasts `TASK_LEASE` (5 minutes); a live
  worker renews it every third of that (a heartbeat), and gives it back when the request ends, however it ends.
- **Fencing.** These writes of a task worker carry its lease and check it in the same transaction as the write
  (the task's `lease_fence` and owner are still the worker's and the lease has not expired): the task record
  (`save(task, lease=...)`), its events (the event store is a fenced subscriber of the bus), its artifact rows
  (`SqlArtifactRepository.add`), and its assessment attempts and grades (`SqlAssessmentRepository.add_attempt` and
  `complete`, where the check is the first statement of the transaction that inserts the attempt and its grade, so
  a refused write stores neither and the next holder grades the answer itself). Expiry alone is enough to stop a
  worker; reclaiming makes every earlier holder stale. A refused write raises `LeaseLost` (fixed text, 409 at the
  API): the stale worker stops, and its result and its success event are never published. Learning-cycle driver
  commits are fenced by the cycle's own lease (below).
- **Learner-memory and curriculum writes** (`learner.record_*`, `curriculum.save`, `curriculum.track`, the implicit
  goal a lesson stores, a goal the completion rule completes) are made by services several layers below the task, so
  they do not take the lease as an argument. `Orchestrator._held` names it for everything that runs under it
  (`fenced_writes`, a context variable copied into the tasks and threads the work starts), and the learner, evidence,
  learning-event, goal and curriculum repositories run the same `_require_fence` check as the first statement of each
  write's transaction (`write_fence()`). Outside a task's execution (API requests, teaching sessions) nothing is
  fenced. The tool manager still checks the lease before a `:write` tool runs, as an early exit only. Each of these
  writes commits on its own, so a worker that loses its lease mid-tool can leave the writes before the loss (evidence,
  learning events, a progress snapshot), never the ones after; all of them are idempotent per task or evidence id,
  and the profile's lesson or assessment record, the change's idempotency marker, is saved last, so the next holder
  completes the change exactly once.

  Not fenced at commit:
  - **Assessment items and rubrics** (`save_item`, `save_rubric`): immutable and idempotent by content hash, so a
    stale copy is the same row.
  - **Object-store bytes** of an artifact are written (create-if-absent) before its fenced row; a refused worker
    leaves an unreferenced object, never a recorded or overwritten one (below).
  - **The `task.lease_lost` diagnostic event** is unfenced on purpose: it records the stale generation and owner
    after the refusal, next to a log line.
- **Artifact objects.** A versioned object (`{task}/{name}/v{n}`) is created only if absent (atomically); when the
  key exists, the artifact gets its own key (`v{n}-{artifact_id}`). A stale worker's upload therefore never
  overwrites the object of the version another worker recorded, and `(task_id, name, version)` is unique.
- **Versioned writes.** `tasks.version` rises with every write of the body. An unleased write (`save(task)`, e.g.
  a production run updating a budget) applies only to the version it read and only while no worker holds a live
  lease, else `WriteConflict` (409); callers reload and retry where that is safe. Pause and cancel requests are
  their own columns, set in one statement, so the executing worker's checkpoints never overwrite them.
- **Versioned learner profiles and curriculum pointers.** A learner profile is one JSON document that a lesson in
  the worker, a teaching session and a profile edit in the API all rewrite, and a curriculum's current-version
  pointer is rewritten by a replan and by a status change. Both rows carry a `version`: the repository remembers the
  version a profile or record was read at and saves only at that version (`ProfileConflict`, `RecordConflict`), so a
  write made from a stale read is refused instead of silently dropping the other writer's change. Learner memory then
  redoes the whole change on a fresh read (`LearnerMemoryService._changing`; every change is idempotent, so redoing
  is safe); a curriculum status change is redone the same way, and a commit whose base version moved meanwhile is a
  `CurriculumConflict` (rebuild the plan), as when the base had already moved at planning time. The progress
  snapshot only decides which transitions are reported, so it is stored only over the snapshot its refresh read
  (a compare-and-set; issue #66 PR 3): of two refreshes that read the same one (sweepers on two workers, an evidence
  write racing a sweep), the first store reports the transitions and the other none. `goal.completed` is reported by
  the refresh whose update stored the completion (under the goal's row lock), so once too.
- **A curriculum's status follows its goal (#65).** ACTIVE for an active or paused goal, COMPLETED for a completed
  one, ARCHIVED for a cancelled one (`curriculum_status_for`). It is never derived from a copy of the goal: every
  writer that changes a goal's status (a PATCH, an assignment's cancellation, a refresh completing it) then calls
  `CurriculumEngine.follow_goal`, which locks the goal's row (as every goal change does), reads its status and saves
  the record's status in that one transaction. Whatever order racing writers commit in, the last status written is
  the latest goal's.
- **Shared planning tasks.** `build_curriculum` derives the planning task's id from its build key, so concurrent
  callers share one task and its lease lets one of them run it; a caller that finds it finished uses the result.
- **Learning cycles** keep their own drive lease in the cycle record (below), with the same rules: each claim raises
  `lease_generation` and draws a random token, every driver commit of the cycle record checks the token and expiry
  in the same statement as its version check (`CycleLeaseLost`), the driver renews its lease between steps, and a
  child task run by a stale driver is fenced by the task's own lease. The cycle's own artifacts
  (`learning_cycle`, `learning_cycle_outcome`) are stored before and outside that commit, with no fence: a driver
  that lost its lease can leave an unreferenced artifact row (its content is deterministic, so the next driver
  reuses it by content hash).
- **Teaching sessions** keep a teaching-turn lease on the session row (`turn_lease_token`, `turn_lease_expires_ms`,
  migration `0005`): producing the teacher turns a session owes is single-flight (below, Interactive teaching
  sessions).
- **Time** (issue #66 PR 1). Every lease and fence decision is made against one clock, `DbClock`
  (`app/storage/dbclock.py`): on PostgreSQL the database's `clock_timestamp()`, read inside the transaction of the
  conditional statement it guards (a claim, a renew, a fenced write, the sweeper's and the learner deletion's
  "is anything still leased" queries, a job's claim and backoff); on SQLite (one machine) and in the in-memory stores
  of unit tests, the injected clock (`build_container(clock=...)`), which tests move. That covers the task lease, the
  task-job lease, the learning cycle's drive lease (the service judges it by `database_now()` and the cycle write
  re-checks it in its own statement), artifact holds, the sweeper, the teaching-turn lease, and in the spend ledger
  the abandoned-reservation cutoff and the daily-cap day (below, Cost and observability). New leases end at database
  time plus their TTL. The fencing token (`lease_fence`, the cycle's and the session's lease token) stays the safety
  mechanism: a protected write checks the token and expiry in the same statement as before, so a reading taken a
  moment before a statement that then waited on a row lock can only accept a lease that expired while it waited and
  that nobody had claimed (a claim changes the token, and the write is refused). Several machines whose clocks drift
  therefore agree on when a lease ended, and one whose clock runs ahead cannot take over early. What stays on process
  clocks: monotonic timers that decide *when* to renew, and timestamps that are only recorded. A static test
  (`tests/unit/test_database_time.py`) refuses a process-clock read in a lease, fence or expiry decision.

## Background worker

Lessons and evaluations run outside the HTTP request (`app/schemas/job.py`, `SqlTaskJobRepository`,
`app/services/worker.py`). The routes that would run a task's workflow (`POST /tasks`, `POST /tasks/{id}/answers`,
`POST /learners/{id}/assessment`, `POST /tasks/{id}/evaluation`, `POST /tasks/{id}/resume`) do only the cheap, synchronous
part: authorization, creating the task, checking its state (409) and validating the answers against the waiting node
(422, `Orchestrator.check_input`, which changes nothing). Then they insert a `task_jobs` row (kind RUN, SUBMIT_INPUT
or RESUME) and answer 202 with the task and its job. The client polls `GET /tasks/{id}`.

A worker process (`python -m app.services.worker`, or `TA_WORKER_EMBEDDED=true` in the API for development) claims
one job at a time and runs it through the same `TaskService`/orchestrator calls the CLI uses, so the task lease,
fencing and checkpoints above still apply unchanged.

- **Job states.** `QUEUED → RUNNING → DONE | FAILED | CANCELLED`, and `RUNNING → QUEUED` for a retry. DONE means the
  worker ran the task to a stop; the task's own status says how it ended (WAITING for answers, COMPLETED, or FAILED
  with its classified error). FAILED means the worker could not run it; the task stays at its last checkpoint and
  `POST /tasks/{id}/resume` queues a RESUME. Clients see `TaskJobView`: kind, status, attempts, timestamps and a fixed
  message per failure category; never the payload, the worker's identity or exception text.
- **One worker per job.** A claim is one conditional `UPDATE` (QUEUED and past its backoff, or RUNNING with an expired
  job lease) that sets the owner and the lease and counts the attempt. The worker renews it every third of
  `JOB_LEASE` (5 minutes, like the task lease); renew, finish and retry match only the owner's own RUNNING row, so a
  worker whose job was reclaimed cannot record an outcome over the new claim's.
- **No duplicate work.** A partial unique index allows one active (QUEUED or RUNNING) job per task. Submitting the
  same work again (same kind and payload hash) returns that job; different work is `JobConflict` (409). `POST /tasks`
  takes an optional `Idempotency-Key`: the task id is derived from the user and the key, so a retried request returns
  the same task and job (409 if the key was used for another request). A cancel also cancels the task's queued job.
  A lesson whose release was already withdrawn when its job would be stored is not queued: `POST /tasks` answers with
  the task CANCELLED and `job: null`, also when replayed under its key (issue #99). `POST /tasks/{id}/resume` refuses
  such a lesson with `409 LessonHeld` and queues nothing (issue #96).
  Execution itself is still single-flight through the task lease (`TaskBusy`), and artifacts are fenced and unique
  per `(task_id, name, version)`, so even two workers on one task produce each artifact once.
- **Withdrawn lessons never run in the worker** (issue #96). Whatever kind of job it claimed, the worker reads the
  lesson's release first; WITHDRAWN, it cancels the task (from any unfinished state, under the task lease) and the job
  ends CANCELLED, with no model call and no spend entry (a lesson that had already COMPLETED stays so). The release is
  read again under the task lease before anything runs (after a resume cleared earlier cancel requests), at every step
  boundary and once the run has stopped, so a later departure stops the task too, whether or not its own cleanup
  worked. One that commits after the check before a step cancels the task after that step, like any cancel.
  The last of these reads comes after the run's result is stored: when it fails it is made once more, then given up, and
  the job still ends with the run's outcome instead of being retried. Each failure is logged, and one that was given up
  stays in the DONE job's `error` for operators.
  In-process runs (a learning cycle's own lesson) do not use this check.
- **Recovery.** A worker that dies leaves its job RUNNING; once the job lease runs out, the next claim takes it as a
  new attempt and continues the task from its checkpoint (a RUN or RESUME runs the task again, which skips completed
  nodes). A job whose worker dies on its last allowed attempt (`TA_JOB_MAX_ATTEMPTS`) is not claimed
  again: the next claim marks it FAILED (`worker_error`), so a job that kills its worker every time cannot loop. A SUBMIT_INPUT job carries the task version its answers were validated against: they are applied only while
  the task is still at that version and waiting at that node; if an earlier attempt already stored them, the job just
  continues the task, so answers are never applied twice or to a later diagnostic round.
- **A retried RESUME never repeats a run that ended** (issue #96). The task's status cannot tell: a run that has just
  failed or paused looks like one still to be resumed. So the task record names the RESUME job and whether its run
  ended (`metadata["resume_run"]`), in the same fenced writes as the resumed task and as the state the run ended in.
  Whatever fails after that last write (giving the lease back, storing the job's result, the process itself), the
  retry returns the stored outcome and runs nothing, even while the lease is still live. A run interrupted before it
  continues from the checkpoint without resuming anew, so a pause or cancel asked for meanwhile still holds. A
  resume requested once that job has ended is a new job and resumes the task again; one requested while the job still
  waits for its retry gets that same job, which then only records the outcome, so it must be requested again. A provider
  result whose own checkpoint could not be stored is covered by the next point.
- **A paid answer outlives a lost checkpoint** (issue #96; `app/providers/core/results.py`). A checkpoint that cannot
  be stored is tried again (three more times within about 1.5 s), then stops the run (`CheckpointFailed`) without
  marking the step FAILED: the job's retry continues from the last checkpoint. The answers the step paid for are not
  lost with it. Each text, image and speech answer to a task worker is stored in the object store as soon as it
  arrives, before it is settled, parsed or validated, under a key made of the task, the step, the provider chain with
  its configuration and the whole request (`provider-results/<task>/...`). The same request made again by the same
  step gets that answer (`provider.result_reused`): nothing is sent, reserved or charged. Identical requests a step
  makes at the same time wait for the first one's answer. The answers are deleted once the step's checkpoint commits,
  or when its output was rejected or a provider refused for good a request made from it (a retry then asks for a new
  one); the sweeper deletes those of finished tasks and those older than a week. The one write that is not tried again
  in place is one that clears a pause or cancel request: the learner may have made a new one meanwhile.
  What stays possible, because no provider used here offers idempotent requests: a worker that dies between the
  provider accepting a request and the answer being stored, a worker that is taken over while its request is on its
  way, a lost response, or an object store that refuses the write together with a lost checkpoint. The request is then sent again, within the attempt limits and the budget, and
  may be paid for twice. Generated video, teaching turns and answers graded outside a task do not use this store.
- **Failure handling.** `TaskBusy` (another worker's live task lease, e.g. the dead worker's, still running out)
  re-queues the job after `TA_JOB_BUSY_RETRY_SECONDS` without using an attempt. Work that no longer applies (the task
  moved on, was cancelled, or refuses the answers under its lease) ends at once. Any other exception, `LeaseLost`
  included, is retried with exponential backoff (`TA_JOB_RETRY_BACKOFF_SECONDS`, doubled, capped) up to
  `TA_JOB_MAX_ATTEMPTS`, then FAILED; the redacted exception text stays in the job row for operators.
- **Sweeper** (`app/services/sweeper.py`; every `TA_WORKER_SWEEP_SECONDS` in a serving worker, or
  `python -m app.services.worker --sweep` from cron). A task run in-process (a learning cycle's child task, a CLI
  demo) by a process that was killed has no job to reclaim: it stays PLANNING, RUNNING or REVIEWING and looks stuck.
  The sweeper finds such tasks (lease expired, or no lease and unchanged for a lease's length, and no active job) and
  queues a RECOVER job, which resumes the task from its checkpoint if it is still stranded when a worker claims it.
  A task with a live lease is never touched, so the sweeper cannot start a second execution; a task whose latest job
  FAILED is left for a manual resume; a withdrawn lesson is CANCELLED instead of recovered, whatever its latest job
  did, so no later pass finds it again (issue #96); one active job per task makes concurrent sweepers harmless. Each
  pass also fails exhausted jobs whose worker died. Recovery still waits for the killed worker's lease to run out (up to
  `TASK_LEASE`): telling a dead worker from a slow one sooner needs worker liveness, a later item.
- **Learning sweeper** (`LearningSweeper`, same file; issue #66 PR 3). It runs with every sweep and owns the writes
  GET routes used to make (below, "GET routes write nothing"): it refreshes the curricula of every learner with a
  curriculum (progress, transitions, completion with D11's `completed_at`, the curriculum following
  the goal: what time alone changes, such as reviews falling due, and an evidence write's refresh a crash lost),
  reconciles every active learning cycle with its children (and publishes any cycle's events a crash left), and
  publishes every teaching outbox a crash left. Each kind takes at most `TA_SWEEP_BATCH` ids per pass, round robin
  from a cursor kept in the process, so a pass is bounded and every id is reached within ceil(N / batch) passes;
  `--sweep` walks every id, a batch at a time. Every action is idempotent (stable ids, version-checked or fenced
  writes, transitions reported once), so concurrent sweepers on several workers change nothing twice; one id's
  failure is logged (its exception type, never a learner id) and counted and never stops the pass, an id deleted
  meanwhile is skipped, and each pass logs one summary line. The curricula pass visits every learner with a
  curriculum, so a follow a crash lost is repaired even when the learner has no active goal left. A failed refresh
  in a lesson task's evidence step is logged and left to the sweeper: the evidence itself is stored. Production refuses to start without it (docs/deployment.md, "The sweeper").
- **The cycle hook.** After each job the worker calls `LearningCycleService.child_settled(task_id)`: when the task is
  a learning cycle's child, the cycle stores what the child did (`reconcile`, under the learner's deletion lock), so
  a lesson answered through the task API moves its cycle on without anyone reading it. A failed or lost hook (the
  worker died after the job) is only logged; the sweeper reconciles the cycle.
- **Scope.** This is the pilot setup: one API replica and one worker. Learner-memory and curriculum writes are fenced
  and versioned (above), so the worker and the API can write the same learner safely, and more worker processes on
  one database are correct, with leases judged by the database's clock (above, "Time"); learning cycles still run
  their child tasks inline in the request. Rate limits, the research cache and the stream caps are shared by every
  process on PostgreSQL (issue #66 PR 2; "Shared state" in docs/deployment.md), and GET routes write nothing but
  that bookkeeping (PR 3, below).

### GET routes write nothing (issue #66 PR 3)

No GET route writes a domain table or emits an event, on any replica; the only writes a GET makes are decision A3's
bookkeeping (rate-limit rows, stream slots). `tests/e2e/test_get_purity.py` sends every GET of the API, as the learner
and as the teacher, both streams included, in a state with work owed, and fails on any other INSERT, UPDATE or
DELETE. Where each write the reads used to make happens now:

| Was written by | Now |
| --- | --- |
| `GET /learners/{id}/next-action`: the curricula's progress snapshot, objective transitions, a replan, a goal's completion, the curriculum following it, `learning_action.selected` | Computed in memory (`CurriculumService.peek_next_action`, `CurriculumTracker.peek`), stored by nothing. The refresh runs in the evidence writers instead: an assessment attempt and a teaching session's integration (`next_action`, as before), a teacher's grade override, the lesson workflow's diagnostic and lesson evidence (`learner.record_lesson`, `learner.record_diagnostic`), the evaluation's `curriculum.track`; and in the sweeper, for what time alone changes. `CurriculumService.next_action` (writing) is what those POST paths call. |
| `?as_of=` on it (a learner's): a snapshot as of that time | A1: a what-if. It answers for that time and stores nothing. A teacher's `as_of` is still refused (403). |
| `GET /learning-cycles/{id}` and its stream: the observation of the cycle's children, the events it implies, a crash's unpublished cycle events | Folded into the view only (`read` returns the stored `version`); stored by the cycle's own POSTs (responses, resume, cancel, start), the worker's cycle hook and the sweeper. |
| `GET /teaching-sessions/{id}` and the cycle's read of its session: a crash's unpublished outbox (events, artifacts, the finalize that integrates the session into learner memory and curricula) | Left owed; published by the session's next write (an answer, pause, resume, cancel) and by the sweeper. |

A goal whose completion rule holds but that no write has completed shows as complete in the next action (COMPLETE)
and in the assignment views (COMPLETED, with D11's time computed read-only) until a writer stores it; the goal
routes show it as stored (ACTIVE) until then. A read never stores a learner profile either: a learner model for a
read is built from a blank profile when there is none (never sent, or deleted while the request ran).
`goal.completed` is emitted just after the completion is stored; a crash between the two loses that event (the goal
is no longer active, so no later refresh reports it), where before this change a crash could report a completion
that was never stored.
`LearnerService.record_evidence` (used by scripts and tests; no route) records evidence without a refresh: the
sweeper refreshes after it.

## Workflow engine

Node types: `AgentNode`, `ToolNode`, `TransformNode`, `ConditionalNode`, `ParallelNode`, `ReviewNode`,
`HumanApprovalNode`, and the lesson workflow's `NarrationNode` (one tool sequence per audio segment). Nodes declare hard dependencies (`depends_on`, a skipped dependency skips the node) and
ordering-only dependencies (`after`). The engine applies per-node retry and timeout policies, persists a
checkpoint after every node (and inside the review loop), honours pause/cancel between nodes, and resumes
from the checkpoint: completed nodes never run again.

`ReviewNode` is the generate → review → revise mechanism: it records every round's verdict and issues,
passes the issues and the previous candidate to the generator, stops at `max_revisions`, then fails or
accepts with warnings according to `RevisionPolicy`.

`HumanApprovalNode` puts the task in `WAITING` with a prompt (for the diagnostic: questions without answer
keys) and continues when valid input is submitted. A node can also validate input against earlier outputs
(`validate_input`, e.g. every assessment question answered) and name events to emit when it starts waiting
and when input arrives. Answers may arrive in a later request or another process: the WAITING checkpoint is
all that is needed.

## Workflows

- `lesson_generation`: the lesson slice above. Before the diagnostic, `knowledge_graph` (`knowledge.concepts`) loads
  the domain's concept graph and `load_goal` (`learning_goal.resolve`) the learning goal the lesson is planned
  against. After it, `record_diagnostic` turns the graded answers into evidence, `learner_model`, `knowledge_gaps`
  and `pedagogical_plan` compute the adaptive state, and `store_pedagogy` stores `learning_evidence` → `learner_model`
  → `knowledge_gaps` → `pedagogical_plan` (each the parent of the next). Research runs between the diagnostic and the planner
  (`research` → `research_policy` → `store_research` → `plan`); visuals run after review
  (`teach_review` → `visual_gate` → `visual` → `visual_policy`), then the lesson artifacts are stored and the
  presentation is made (`presentation_gate` → `slide_plan` → `validate_slide_plan` → `store_slide_plan` →
  `build_presentation` → `render_presentation`), then narrated (`audio_plan` → `validate_audio_plan` →
  `store_audio_plan` → `synthesize_audio` → `audio_policy` → `audio_timeline`) and turned into a video (`video_plan`
  → `validate_video_plan` → `store_video_plan` → `compose_video`) before `update_learner`. It stores `research_bundle` first,
  then `visual_plan` (parent: research_bundle) and one `image_<visual_id>` IMAGE_ASSET per visual (parent:
  visual_plan), then `lesson_plan` (parents: research_bundle, pedagogical_plan), `lesson` (parents: lesson_plan, research_bundle and
  its image assets), `narration_script` and `review_report`, then `slide_plan` (parent: lesson) and `presentation`
  (parents: slide_plan, lesson and the image assets it places), then `audio_plan` (parents: presentation,
  slide_plan, lesson), one `audio_<segment_id>` AUDIO_ASSET per voiced segment (parent: audio_plan) and
  `presentation_timeline` (parents: presentation, audio_plan and the audio assets), then `video_plan` (parents:
  presentation_timeline, presentation and the image assets it shows), `subtitles` (WebVTT, parent: video_plan) and
  `video` (the MP4; parents: video_plan, presentation_timeline, presentation).
- `lesson_evaluation`: started for a completed lesson task (`TaskService.start_evaluation`), with the lesson
  task id in `plan.inputs`. It reads the lesson and lesson plan artifacts (`artifact.read`), takes a learner
  snapshot, asks `LearnerEvaluationAgent` for an assessment sized by objectives, taught concepts, level and
  mastery, WAITS for answers, grades each through the AssessmentService (`assessment.grade` tool node; see
  [semantic assessment](#semantic-assessment)), asks the agent to report on those grades and recommend what's next
  (an evaluation that disagrees with them is rejected), records the evidence
  through `learner.record_evaluation` (idempotent per task), rebuilds the learner model, asks the pedagogical
  engine for the next recommendation (`pedagogy.recommend`) and the feedback (`pedagogy.evaluation_feedback`), and
  stores a `LEARNER_EVALUATION` artifact whose parent is the lesson, then `learning_evidence` (parent: the
  evaluation), `learner_model` and `next_recommendation` (LEARNING_RECOMMENDATION). Events: `assessment.created`, `assessment.waiting`, `assessment.submitted`,
  `evaluation.started`, `evaluation.completed`, `recommendation.created`, `learner.mastery_updated`.

## Research

`ResearchAgent` (`app/agents/research/`) decides what the lesson needs researched (diagnosed gaps first, then
concepts not yet known, then known ones), plans one broad query plus one per concept, and calls three tools
through the ToolManager:

- `search.web` (`SearchTool`): provider-independent search. Input `SearchQuery` (text, language, subject,
  domain, max results); output `SearchResult`s, each with a stable `source_id` derived from the canonical URL
  and a `Source` carrying only what the provider supplied (publisher, author, date, language, type) plus the
  retrieval time. `SearchProvider` is the adapter interface (Tavily, Serper, Bing, Google, ... later);
  `MockSearchProvider` is deterministic over `fixtures/demo/web_corpus.json`. An optional `ResearchCache`
  (`get` / `set` / `invalidate`) stores complete results, so a cache hit keeps the original sources and retrieval
  times. It is per learner (decision A2 of issue #66: an entry is found only under the learner whose lesson task
  searched; a search for no learner is not cached), entries live 7 days, and the key is a SHA-256 of the normalised
  query (NFKC, case and whitespace folded; language, subject, domain, result count) and of the configuration that
  shapes the results (the search providers in order with each one's non-secret settings from `configuration()`, the
  include and exclude domain lists, a format version). `SharedResearchCache` keeps it in the database
  (`research_cache`, erased with the learner), on SQLite too, where the API and the worker are separate processes as
  well; `InMemoryResearchCache` is for unit tests.
- `rag.retrieve`: knowledge-base passages as the same `SearchResult` shape.
- `research.rank`: deduplicates (same source id or canonical URL, identical content, same title and
  publisher; the queries that found a source are merged) and ranks with a pluggable `Ranker`.
  `HeuristicRanker` combines relevance, source quality (by provider-reported source type), freshness (only
  when a date exists), language match and publisher novelty, with configurable `RankingWeights`.

The agent selects sources above a reliability threshold, then asks the model for evidence: verbatim quotes
with character offsets into the source text, and key findings that point at that evidence. The agent's
`check` rejects any quote that is not literally at the stated location. Citations are built by code, one per
evidence item, never by the model. The resulting `ResearchBundle` holds the objective, queries, selected and
rejected sources, evidence, key findings, citations, status (`complete` / `partial` / `failed`), warnings and
errors; its validator enforces deduplicated sources and a complete Citation → Evidence → Source chain.

Search failures are recorded in the bundle, never papered over with invented sources. The workflow's
`research_policy` node (`app/runtime/workflows/research_policy.py`, `TA_RESEARCH_REQUIREMENT`) decides: when
research is `mandatory` a failed bundle fails the task; when `optional` the lesson continues with the empty
bundle and an explicit warning, which reaches `TaskResult.warnings`, and the reviewer marks uncited sections
as unverified. The planner and reviewer receive the full bundle and the teacher the part for the planned
concepts. Lesson sections cite citation ids, and the stored lesson carries the resolved `references`, so a
claim traces Lesson → ResearchBundle → Evidence → Source. Events: `research.started`,
`research.query_created`, `research.search_completed`, `research.source_selected`, `research.completed`,
`research.failed`. Search and retrieval usage is tracked per service in the task cost (`by_service`); a cost
is recorded only when the provider reports one.

## Visuals

`VisualAgent` (`app/agents/visual/`) runs only for a lesson the reviewer approved: the `visual_gate` node skips it
for a lesson accepted with warnings (with a warning saying so), and a rejected draft never reaches it, so no image
is made for a lesson that did not pass review. It asks the model for a `VisualPlan` from an answer-free brief of the
approved lesson (`briefing.py`: its teaching sections behind opaque refs, never its exercises, check questions or
their answers; see docs/security.md, "Artifact content"): one `VisualRequirement` per visual (visual id, purpose, lesson section,
concept, description, `VisualType`, preferred source, search query and/or generation prompt, aspect ratio, required,
attribution required). The schema rejects URLs anywhere in a requirement, a photo or map that is not searched, and
a generated visual that is not generated; the agent's `check` rejects unknown sections, too many visuals and any
requirement text that states an exercise or check-question answer. The
plan id is a hash of the plan, so re-planning the same lesson the same way reuses the stored plan and images.
`VisualType` (photo, illustration, diagram, chart, map, icon, generated_visual) carries no subject logic.

For each requirement the agent tries the preferred source, then the other one when the visual allows it (a photo
or map is never replaced by a generated image). All of it goes through tools on the ToolManager:

- `image.search` (`ImageSearchTool`): `ImageSearchRequest` → `ImageSearchResult`s with a stable `image_id`, URLs,
  title, source page, publisher, creator, size, format, licence and credit line exactly as the provider reported
  them (unknown fields stay None; provider-only fields go to `metadata`). `ImageSearchProvider` is the adapter
  interface (Unsplash, Wikimedia Commons, Pexels, ... later); `MockImageSearchProvider` is deterministic over
  `fixtures/demo/image_catalog.json` and renders its downloads locally.
- `image.select` (`ImageSelector`): a deterministic score over relevance, aspect ratio, visual type, licence and
  credit availability, source quality and resolution; unlicensed candidates are ineligible when attribution is
  required. Candidates are passed through untouched, so the selected image keeps all its source metadata.
- `image.fetch`: downloads a candidate through its provider into the object store.
- `image.generate` (`ImageGenerationTool`): `ImageGenerationRequest` (prompt, negative prompt, aspect ratio, size,
  style, seed) → `ImageGenerationResult` (asset id, provider, model, generation metadata with timestamp and prompt
  hash, storage reference, usage). Parameters the provider does not support are recorded as ignored.
  `ImageGenerationProvider` is the adapter interface; `MockImageGenerationProvider` renders a deterministic PNG.
- `image.validate` (`ImageValidator`): reads format and size from the bytes, recomputes the checksum, and checks
  declared vs actual size and format, the expected aspect ratio, a non-empty source, licence and credit when
  attribution is required, and generation metadata (provider, model, timestamp, prompt hash). Failures are
  structured `ImageValidationError`s and an `image.validation_failed` event; the next candidate is tried.
- `image.create_asset` (`ImageAssetTool`): re-validates the bytes itself and only then stores an `IMAGE_ASSET`
  artifact whose metadata is the `ImageAsset`: visual id, plan id, section, type, origin, size, format, checksum,
  attribution, selection record (rank, score, signals, rejected candidates) and validation report.

Image bytes are content-addressed in the existing filesystem object store (`ArtifactService.put_object`,
`objects/sha256/<xx>/<sha256>.<ext>`): identical bytes are written once and every artifact using them points at
the same object; SQLite holds metadata only. Attribution is a separate chain from the lesson's textual citations:
lesson sections reference their image assets in `LessonSection.visuals` (attached by the workflow, never by a
model), while `citations` and `references` still trace Lesson → Citation → Evidence → Source. A generated image's
attribution has no source URL: it is never treated as evidence.

Failures are recorded per visual with every attempt (`VisualResult.failures`). An optional visual that fails
leaves a warning on the task result and the lesson artifact metadata. A required visual that fails follows
`TA_VISUAL_FAILURE_POLICY` in the `visual_policy` node: `fail` (default) fails the task with the visual and reason
named, `continue` completes with a warning. Events: `visual.started`, `visual.plan_created`,
`image.search_started`, `image.search_completed`, `image.selected`, `image.generation_started`,
`image.generation_completed`, `image.validation_failed`, `image.asset_created`, `visual.completed`,
`visual.failed`. Image search, fetch and generation usage is tracked per service in the task cost, with units
(requests, images, megapixels, bytes); a cost is recorded only when the provider reports one.

## Presentation

Planning, building and rendering are separate steps with separate representations:

```
Lesson + LessonPlan + ResearchBundle + IMAGE_ASSETs → SlidePlannerAgent → SlideDeckPlan (WHAT appears)
→ SlidePlanValidator → PresentationBuilder → Presentation (renderer-independent) → PresentationRenderer → .pptx
```

- `SlideDeckPlan` (`app/schemas/presentation.py`): deck id, title, language, level, topic, objective, metadata and
  `SlidePlan`s. Each slide has an id, order, `SlideType` (title, objectives, explanation, example, comparison,
  vocabulary, exercise, answer, summary, references), title, subtitle, structured content blocks (`TextBlock`,
  `BulletBlock`, `TableBlock`, `QuestionBlock`, `AnswerBlock`, `VocabularyBlock`, `CitationBlock`, `ImageBlock`;
  never raw HTML or one string), `visual_refs` (IMAGE_ASSET artifact ids), `citation_refs` (research citation
  ids), `section_refs` (lesson section ids), speaker notes, a semantic `SlideLayout` (title, title_content,
  two_column, image_text, full_image, exercise, summary) and a duration hint. No geometry or file details.
- `SlidePlannerAgent` (`app/agents/slides/`, id `slide_planner`) runs only for an approved lesson
  (`presentation_gate`). The model proposes the slides from the lesson, plan, the research citations and the image
  assets (ids and descriptions, never bytes or paths); code assigns a deterministic deck id and the lesson metadata,
  then calls `slide_plan.validate` through the ToolManager and sends any errors back to the model. It never builds or
  renders files, touches storage or calls image providers.
- `SlidePlanValidator` (`app/tools/presentation/validation.py`, tool `slide_plan.validate`) is deterministic: schema
  (slide types, block kinds, non-empty fields), slide count, unique ids, ordering 1..n, a title slide first,
  non-empty content slides, lesson sections, image artifacts (existing, declared, placed), citation ids, question
  ids (an answer only after its question), layout fit (an image layout has one image; text-only layouts none), the
  block a slide type needs, and density (blocks and words per slide). The workflow's `validate_slide_plan` node
  runs it with `enforce`: an invalid deck fails the task there, before any artifact of it exists.
- `PresentationBuilder` (`app/tools/presentation/builder.py`, tool `presentation.build`) turns the validated deck into
  a `Presentation` of `PresentationSlide`s and `PresentationElement`s (title, text, bullets, table, image, footer)
  placed in layout regions. It resolves citations Slide → Citation → Evidence → Source through the research bundle
  (numbered by first use, footers and a references slide) and images through their IMAGE_ASSET metadata (object,
  checksum, size, alt text, attribution credit), so the plan never duplicates image metadata. Visual attribution
  stays separate: Slide → IMAGE_ASSET → source or generation metadata.
- `PresentationRenderer` (`app/providers/presentation/base.py`): `render(presentation) -> RenderedPresentation`.
  `PptxPresentationRenderer` uses python-pptx locally: it maps each semantic layout to geometry from
  `PresentationConfig` (aspect ratio, width, height, language, theme, footer) and `PresentationTheme` (fonts,
  typography scale, spacing, colours, border/radius where supported), places the stored image bytes after checking
  their checksum (it never generates an image), adds footers, slide numbers and speaker notes, and writes
  byte-reproducible files (fixed zip and core-property timestamps). `MockPresentationRenderer` writes a canonical
  JSON description for tests.
- `presentation.render` stores the file content-addressed in the existing object store and creates the
  `PRESENTATION` artifact (MIME type, checksum, object key, renderer, slide/element counts, placed images, citations,
  layouts; parents: slide_plan, lesson, placed images). Its identity is the artifact id, not a path. Re-rendering the
  same presentation produces the same bytes, so a rerun reuses the artifact instead of adding a version.

Failures: an invalid plan fails the task at `validate_slide_plan`; a render failure fails it at
`render_presentation` with the error persisted and the built presentation still inspectable; a missing optional
visual follows the visual policy and is simply not placed. A lesson accepted with warnings gets no presentation (a
warning says so); a rejected lesson never reaches it. Resume continues from the last completed presentation node.
Events: `slide_planning.started`, `slide_plan.created`, `slide_plan.validated`, `presentation.build_started`,
`presentation.build_completed`, `presentation.render_started`, `presentation.render_completed`,
`presentation.artifact_created`, `presentation.failed`. The planner's tokens and cost are recorded like any agent's;
rendering is recorded per service (`presentation_render:<renderer>`, units: slides, images, bytes) with no cost.

## Audio

Planning, synthesis and timing are separate steps with separate representations:

```
Lesson + SlideDeckPlan (+ ResearchBundle) → AudioPlannerAgent → AudioPlan → AudioPlanValidator → TTSTool → TTSProvider
→ AudioValidator → AUDIO_ASSET → timing resolver → PresentationTimeline (→ PRESENTATION, slides, AUDIO_ASSETs)
```

- `AudioPlan` (`app/schemas/audio.py`): plan id, task id, deck id, language (BCP 47), default voice, metadata and
  ordered `AudioSegment`s. A segment names its slide, its source (`slide_title`, `slide_content`, `speaker_notes`,
  `exercise_instructions`, `answer_explanation`) and `source_ref`, the text, language, voice, speaking rate, pitch,
  pauses, a planning estimate of its duration and whether it is required. `start_time`/`end_time`/`duration` stay
  empty until the audio exists. No provider details are in the plan.
- `AudioPlannerAgent` (`audio_planner`, `app/agents/audio/`) runs only for a rendered presentation. The model sees the
  slides' speakable text (titles, text/bullet/vocabulary lines, speaker notes, questions, answers), never images,
  captions, tables or citations, and proposes concise segments. Code picks the voice from the provider's catalog
  (`tts.voices`), assigns deterministic segment ids (`<slide_id>_a<n>`) and plan id, and checks the plan with
  `audio_plan.validate` through the ToolManager, sending errors back to the model. It never synthesizes or stores.
- `AudioPlanValidator` (`app/tools/audio/validation.py`): unique segment ids, known slides in deck order, contiguous
  order, non-empty and concise text, no citation ids/source titles/URLs read aloud, language and voice against the
  provider's live catalog and, for a timed plan, no negative durations or overlaps. The workflow gate
  (`validate_audio_plan`) fails the task before any speech is made.
- `TTSProvider` (`app/providers/tts/base.py`): `voices()` and `synthesize(ProviderSpeechRequest)`, with declared
  formats and optional parameters (rate, pitch, sample rate) and reported usage (characters, tokens, seconds,
  estimated and actual cost). Real adapters (OpenAI TTS, ElevenLabs, Azure Speech, Google Cloud TTS) keep their SDKs
  in their own provider module. `MockTTSProvider` writes a real 16-bit PCM WAV, deterministic per request, whose
  length follows the text and rate and whose tone follows the voice and pitch.
- `TTSTool` (`tts.synthesize`): `TTSRequest` → `TTSResult` (stored object reference, declared duration, sample rate,
  channels, format, provider, model, usage, ignored parameters). Usage is recorded per service (`tts:<provider>`).
- `NarrationNode` (`synthesize_audio`) voices each segment: reuse an AUDIO_ASSET made from the same inputs whose bytes
  still match (`audio.find_asset`), otherwise synthesize and create the asset (`audio.create_asset`), which re-reads
  the bytes and runs `AudioValidator` (MIME type, readable container, non-empty, non-zero measured duration, declared
  vs measured duration, sample rate, channels, checksum; `app/utils/audio.py` has the container readers, WAV for now).
  Invalid audio never becomes an asset. Identical bytes are one object in the store.
- Failure policy (`audio_policy`): an optional segment that fails becomes a warning and its slide plays without it;
  a required one fails the task (`TA_AUDIO_FAILURE_POLICY=fail`, the default) or becomes a warning (`continue`).
  Generated assets are kept either way, and every failure names its segment, stage and reason.
- `audio.timeline` resolves timing deterministically in whole milliseconds from the measured durations: slides in
  deck order, each segment after its `pause_before` and followed by its `pause_after`, a slide without narration
  held for `TA_AUDIO_SILENT_SLIDE_SECONDS`. `PresentationTimeline` has one `SlideTiming` per slide (start, end,
  duration, segment refs) and one `SegmentTiming` per voiced segment (with its AUDIO_ASSET id), references the
  PRESENTATION artifact and slide ids (never the PPTX file, which is not modified) and is stored as
  PRESENTATION_TIMELINE. This is the timeline a video composer will consume.

A rejected lesson, a lesson accepted with warnings, or a failed presentation gets no audio. Resume continues from
the last completed audio node; a narration interrupted mid-plan reuses the assets already stored. Events:
`audio_planning.started`, `audio_plan.created`, `audio_plan.validated`, `tts.started`, `tts.completed`,
`audio.validation_failed`, `audio.asset_created`, `timeline.created`, `audio.completed`, `audio.failed`.

## Video

```
Presentation + PresentationTimeline + IMAGE_ASSETs + AUDIO_ASSETs → VideoAgent → VideoPlan → VideoPlanValidator
→ VideoNode: video.compose → VideoService → VideoComposer (FFmpegVideoComposer → FFmpegAdapter) → MP4 object
→ video.validate (VideoValidator + VideoProber/ffprobe) → video.create_artifact → VIDEO
```

- `VideoConfig` (`app/schemas/video.py`) holds every output default in one place: 1920x1080, 30 fps, H.264, AAC,
  MP4, yuv420p, background colour, cut transitions (or fade), ±0.1 s duration tolerance and the subtitle style
  (size and margin as fractions of the frame height, 42 characters x 2 lines, white on a translucent box).
  `TA_VIDEO_*` settings override single fields; 1280x720 or any even resolution and any frame rate work.
- `VideoPlan`: plan id (derived from the timeline checksum, every image and audio checksum and the configuration),
  presentation and timeline refs, resolution, fps, duration, one `VideoSegment` per slide (times from the timeline,
  `VisualRef` = the slide's IMAGE_ASSET on a slide card, or the slide card alone, its `AudioTrack` refs, subtitle
  refs and the incoming `Transition`), the `AudioTrack`s, the `SubtitleTrack` and the `TransitionPoint`s. Assets are
  referenced by artifact id, object URI and checksum. Nothing in the plan is FFmpeg-specific.
- `VideoAgent` (`video`, `app/agents/video/`) is deterministic (no model call) and makes only the semantic decisions:
  visuals, narration placement, subtitle cues (the AUDIO_ASSET narration text, split into cues timed in proportion
  to their length; no speech-to-text) and transitions. It validates its plan through `video_plan.validate`.
- `VideoPlanValidator` (`app/tools/video/validation.py`): unique ordered contiguous segments for known slides,
  durations (at least one frame), segment and audio times equal to the timeline, total duration, image and audio
  refs matching the given assets (and their checksums), audio inside its segment and not overlapping (unless
  `allow_audio_overlap`), subtitle timing, transitions and configuration. The `validate_video_plan` gate stops an
  invalid plan before any composition.
- `VideoService` (`app/tools/video/service.py`) drives the composer and prober against the object store: the
  composer writes into a `ScratchSpace` directory (`app/utils/workspace.py`; removed on success, kept under
  `work/failed/` on failure with the FFmpeg arguments and log), the MP4 is streamed into the content-addressed
  object store (`put_object_file`; never loaded whole, never in SQLite), validation measures a streamed scratch
  copy. A composition key (plan id + configuration + composer version) finds an equivalent VIDEO artifact to reuse.
- `FFmpegVideoComposer` (`app/providers/video/ffmpeg.py`): slide frames (card, image, burned-in subtitle) are drawn
  with Pillow (`frames.py`); each segment is split where its subtitle changes, every still is held for a whole
  number of frames on the global timeline (so the video has exactly round(duration x fps) frames), stills are
  concatenated per slide, faded through the background where the plan says so, and concatenated again. Narration
  is placed with `adelay` at its timeline position over a silent bed of the exact timeline length and mixed without
  normalisation, so silence (pauses, silent slides) is preserved. `FFmpegAdapter` runs typed argument lists without
  a shell, with `file:` paths inside the workspace only, a timeout, and no lesson text in any filter graph.
- `VideoValidator` with `FFprobeVideoProber`: `ftyp` magic plus the parser's container, checksum, non-zero duration
  within tolerance of the timeline, resolution, frame rate, codecs, an audio stream, narration audible in every
  narrated window and silence on silent slides (decoded PCM), and sampled frames (one per segment) that are not
  flat and change between slides.
- Failure policy (`VideoNode`, `app/runtime/workflows/video.py`): `TA_VIDEO_FAILURE_POLICY=fail` (default, video is
  required) fails the task with a persisted error and no VIDEO artifact, keeping every earlier artifact;
  `continue` completes with a warning and no VIDEO artifact. Progress is checkpointed after composition and after
  validation, so a resumed task does not compose again.

Video only follows a timeline (so an approved, rendered, narrated presentation). Events: `video_planning.started`,
`video_plan.created`, `video_plan.validated`, `video_composition.started`, `video_composition.completed`,
`video.validation_started`, `video.validation_completed`, `video.artifact_created`, `video.failed`. Usage is recorded
as `video_compose:<composer>` with render seconds, CPU seconds, frames and output bytes, and no cost.

## Generated video segments

Optional short generated clips inside the lesson video, for the sections where motion teaches better than a still.
Only lessons whose request carries the capability `video.generated_segments` get the three extra nodes; every other
lesson runs exactly the nodes it ran before.

```
audio_policy → video_segment_plan (visual.video_strategy) → store_video_segment_plan (VIDEO_SEGMENT_PLAN)
→ generate_video_segments: video_generation.submit → generic poller → video_generation.status
  → video_generation.create_asset (download → validate bytes → normalise → validate → GENERATED_VIDEO_ASSET)
→ audio_timeline → video_plan (clips placed in their slides) → compose_video (FFmpeg) → VIDEO
```

- `VideoGenerationProvider` (`app/providers/video_generation/base.py`) is an async job interface: `submit`,
  `status`, `download`, `cancel`, `limits` (durations, aspect ratios, seed, cancel and audio support), with statuses
  SUBMITTED, PROCESSING, COMPLETED, FAILED and CANCELLED. `MockVideoGenerationProvider` is the default and renders a
  real, deterministic Motion-JPEG AVI per request. `MiniMaxVideoGenerationProvider` (Hailuo) maps MiniMax's
  task/query/file API onto it over plain HTTP; it lives only under `providers/` and is built only by the composition
  root, when `VIDEO_GENERATION_PROVIDER=minimax` in production mode. `ManagedVideoGenerationProvider` admits each
  submission against the task budget and records usage.
- `VideoStrategy` (`app/tools/visual/video_strategy.py`) extends visual planning with a deterministic pedagogical
  policy. Each lesson section gets a recorded decision: exercises, reviews, definitions, grammar and short factual
  text stay text; processes, movement, cause and effect, procedures, comparisons over time and pronunciation score
  from cue words (English plus the lesson language's own lexicon), visual hints and model suggestions (which only add
  weight). A section that already has an image needs a strong case. Durations follow the slide's narration within
  `TA_GENERATED_VIDEO_MIN/MAX_SECONDS`, snapped to what the provider offers. The budget takes the highest priority
  clips first (urgent knowledge gaps raise priority) within `MAX_GENERATED_VIDEO_SEGMENTS`,
  `MAX_GENERATED_VIDEO_SECONDS` and, when the price is known, `MAX_VIDEO_GENERATION_COST_USD`. Nothing is dropped
  silently: every skip has a reason and every budget cut a warning.
- `VideoPromptBuilder` writes every prompt in one fixed structure from cleaned lesson content (no URLs, emails,
  internal ids, markup or instructions). A request carries the prompt and technical parameters only; no learner
  data or id ever reaches a provider. Prompts are language-agnostic; only pronunciation clips name the language.
- The generation node (`app/runtime/workflows/generative_video.py`) owns the waiting, not the agents. It polls with
  the generic `poll_until` (`app/utils/polling.py`) for at most the poll timeout per run, then checkpoints the jobs
  and puts the task in WAITING (kind `video_generation`); resuming polls the same jobs. Cancelling the task cancels
  open jobs at the provider, or records them as cancelled locally when the provider cannot cancel, and starts none.
- Idempotency: a generation key (request hash + provider + model) indexes a ledger in the object store
  (`records/video-generations/<key>.json`) holding the job, the downloaded file and the normalised clip. A resume or
  a later task asking for the same clip reuses the job, the file and the normalised clip: nothing is submitted,
  downloaded or normalised twice.
- Never paid twice when unclear (issue #96): the spend ledger holds each submission under the clip's key from before
  it is sent. When the generation ledger knows no usable job, the submit tool looks there: an accepted submission gives
  the provider's job id, and the lesson goes on with that job; one in flight or with an unknown outcome is never sent
  again, by any lesson (`SubmissionUnclear`), and the clip uses its fallback. Only a clear refusal is retried or moved
  to the fallback provider (docs/production.md, spend ledger). A job known to have failed or been cancelled can be
  submitted again, under a key derived from that job. If storing the job's record fails, the lesson goes on with the
  job in its checkpoint.
- `ClipValidator` (`app/tools/video/clips.py`) checks a clip from its bytes, never from the provider's claims:
  checksum, container, video stream, decode errors, codec, duration, resolution, aspect ratio, frame rate and audio.
  The provider file is validated, normalised by the `VideoNormalizer` (FFmpeg: scaled and letterboxed to the lesson's
  resolution and frame rate, H.264 yuv420p MP4, muted unless kept) and validated again before it becomes a
  `GENERATED_VIDEO_ASSET` with the VIDEO_SEGMENT_PLAN as parent.
- Composition: the VideoAgent places a clip from the start of its slide for its own length, cut at the slide's end,
  so the narration timeline stays authoritative. TTS and subtitles are unchanged and drawn on top; clip audio is
  muted. `FULL_FRAME_REPLACE` fills the frame; `INSET` plays inside the slide card's media box. The VIDEO artifact's
  parents include the clip assets.
- Failure policy, per segment: an optional clip that fails at any stage (budget, submit, poll, download, validate,
  normalise) falls back to the slide's image or the slide, with a `generated_video.fallback` event and a warning; a
  required clip fails the task under `fail` and falls back under `continue`.

Events: `video_strategy.completed`, `video_generation.submitted`, `.polled`, `.waiting`, `.completed`, `.failed`,
`.cancelled`, `.reused`, `generated_video.validated`, `generated_video.asset_created`, `generated_video.fallback`.

## Providers

```
Agents ──► Tools / ModelRouter ──► provider interfaces (*.base) ──► Managed providers ──► concrete adapters
                                                                   (invoker: offline guard, request id,
                                                                    rate limit, timeout, retry, events,
                                                                    usage; explicit fallback chain)
```

- **Interfaces.** `LLMProvider`, `TTSProvider`, `ImageGenerationProvider`, `ImageSearchProvider`, `SearchProvider`
  share the `Provider` base: `provider_id`, `capabilities`, `configuration()` (never secrets), `health_check()`
  (a structured `HealthStatus`; local checks for mocks and Tavily, a cheap authenticated GET for LLMs), plus the
  capability's invocation method and usage. The mocks implement the same interfaces and stay the default.
- **Adapters** (plain HTTPS through `app/providers/core/http.py`, `httpx` as the optional `providers` extra, no
  SDKs): `llm/openai_compatible.py` (Chat Completions; any compatible server via `OPENAI_BASE_URL`),
  `llm/anthropic.py` (Messages API), `tts/openai.py` (`/audio/speech`, PCM wrapped as WAV so duration is measured),
  `image/openai.py` (`/images/generations`; the nearest supported size, centre-cropped to the exact request),
  `search/tavily.py` (`/search` with domain filters and page text). Image search stays on the mock catalogue.
- **Registry and selector.** `ProviderRegistry` holds every provider by capability, the default per capability
  and the last health status; it refuses network providers in offline mode. `ProviderSelector` resolves the
  provider (and model, for LLMs: tier chain or per-agent route) for a capability or agent from configuration;
  no agent names a vendor.
- **Invoker.** Every call runs through `ProviderInvoker`: a per-attempt timeout, retries only for timeouts, 429,
  5xx and connection failures (typed errors; never auth or invalid requests), bounded exponential backoff that
  honours `Retry-After` up to a cap, a requests-per-minute and concurrency limit per capability and provider
  (admitted before anything is reserved or sent; shared by every process on PostgreSQL, `SharedRateLimiter`, and
  failing closed when it cannot decide: docs/deployment.md, "Shared state"), a unique `preq_` request
  id (sent as a header where the vendor accepts one, and recorded with the vendor's own request id), a
  `ProviderUsage` record and the events `provider.request_started`, `provider.request_completed`,
  `provider.request_failed`, `provider.rate_limited` and `provider.fallback`. Events go to the task that made the
  call (the execution scope travels in a context variable set by ToolManager and the router).
- **Fallback** is explicit: only a configured `*_FALLBACK_PROVIDER` (or a later routing target) is tried, only
  after a transient failure, and always with a `provider.fallback` event.
- **Structured output.** `StructuredLLM` is the one place that turns a schema (Pydantic model or JSON Schema) into a
  validated object: it asks for the vendor's native JSON-schema mode when the schema fits its strict subset
  (otherwise JSON mode), parses fenced or embedded JSON, validates, and sends validation errors back for a
  correction. `Agent.generate` delegates to it.
- **Security.** Keys are `SecretStr`, registered with the redactor, and removed from logs, events, errors and
  provider error excerpts; https is required (except localhost), redirects are not followed, request and response
  bodies are size-limited. Usage and events never carry prompts, binary content or headers.
- **Run mode.** `TEACHING_AGENT_MODE=offline` (the default, or `TEACHING_AGENT_OFFLINE=true`) makes a real provider a
  startup error and makes the HTTP client refuse any request; the test suite runs this way, so CI needs no keys.
  Real providers run only with `TEACHING_AGENT_MODE=production`, never because a key is present.
- **Budgets and the spend ledger.** Every billable provider attempt is *reserved* before it is sent and *settled*
  once after, in the durable spend ledger (`spend_entries`, `spend_counters`; `SqlSpendRepository` behind the
  `SpendStore` protocol in `app/observability/spend.py`). The work's `SpendAccount` names the budgets it charges: a
  task's (`task:{id}`, the budget in its metadata, else the production `MAX_*` defaults), a teaching session's teacher
  turns (`session:{id}`), the grading of one API assessment attempt (`attempt:{id}`, plus the session's when a
  teaching session submitted it), and the optional daily caps per learner and across all work (UTC days, the day of
  each reservation: an attempt reserved before midnight is settled, swept or corrected on that day's counters, never
  split or moved to the next). A reservation adds the
  attempt's estimate to every counter of the account in one transaction, each a conditional increment
  (`settled + reserved + estimate <= limit` in the UPDATE itself), so concurrent calls cannot pass the same check; it
  is refused (`BudgetExceededError`, nothing sent) when any counter has no room, and refused with `LeaseLost` when the
  task worker no longer holds its lease. Settlement is never fenced: money a provider may have charged is recorded
  whatever happened to the lease. Entry ids are our own request ids (`preq_...`), one per attempt, with one operation
  id (`pop_...`) per logical call; a provider's request id is only stored alongside. The in-memory usage summary
  (`UsageLedger.summary`, checkpointed with the task) is kept as before for reports; the ledger is the source of
  truth for budgets. A budget stop is never retried or fallen back from; interactive routes answer 429 for it
  (`BudgetExhausted`), distinct from 503. Details, the states and the crash-recovery policy:
  [production](production.md#the-spend-ledger).

## Agents

Each agent declares id, name, description, input/output schemas, a system prompt (`prompt.md`), a tool
allow-list with permissions, a model tier, timeout and retry policy. Every model response goes through
`StructuredLLM`: parsed and validated against the output schema plus the agent's semantic `check`; failures go
back to the model with the error, up to `validation_retries`. The mock LLM returns text exactly like a real provider, so it goes
through the same path.

## Learner model

Subjects carry a pluggable `LevelFramework` (`cefr`, `mastery`, more can be registered). Concepts carry
mastery (0–1), confidence, evidence, correct / incorrect counts, the current incorrect streak, exposure counts and
a review date. The snapshot answers what the learner knows, probably does not know, should learn next and should
review. Recording a diagnostic, a lesson or an evaluation is idempotent per task, so a resumed task never applies
the same evidence twice.

History is stored, not just state: `LearningEvidence` (immutable, append-only: re-recording the same id is a no-op
and different content under the same id is refused), `LearningEvent`s (diagnostic and evaluation completed, lesson
completed, concept mastered or reviewed) and `LearningGoal`s, each in its own table. Any concept's state can be
rebuilt from its evidence and exposures alone (`LearnerMemoryService.rebuild`).

## Adaptive pedagogy

```
Learner → LearnerModel → Diagnostic → evidence → MasteryUpdater → Knowledge gaps → Pedagogical plan
→ Personalised lesson → Evaluation → evidence → MasteryUpdater → Next recommendation
```

What is decided by code and what by models:

| Deterministic (code, `app/learner` + `app/pedagogy`) | Model (agents) |
|---|---|
| Mastery from evidence (`MasteryUpdater`), confidence, review dates | A candidate grade for a free-text answer (validated; the outcome is classified by code) |
| Learner-model categories (mastered / developing / weak / unknown) | Diagnostic and assessment questions |
| Knowledge gaps and their priority, the recommended action | Wording of the lesson plan, explanations and examples |
| Target concepts, prerequisite review, introduce vs reinforce, activities, difficulty band, minutes | Exercises within the planned activity types |
| Next recommendation and evaluation feedback | |

- **Evidence.** Diagnostic and evaluation answers become `LearningEvidence` (source, correctness, score, difficulty,
  timestamp). Only evidence moves mastery; being taught a concept counts an exposure and schedules a review only.
  `MasteryUpdater` moves mastery toward the evidence score at a rate that grows with how informative the item was
  (a hard success or an easy failure) and shrinks as evidence accumulates; a `manual` placement is calibrated
  (`manual_weight`). Values stay within 0–1.
- **Spaced review.** `IntervalReviewScheduler` sets `next_review_at` from mastery (weak / medium / strong
  intervals), sooner after an error, longer after a correct answer that was retained over a gap. It is a protocol
  (`ReviewScheduler`), so a different algorithm can replace it.
- **Concept graph.** `ConceptGraph` validates prerequisites (known, no self-reference, no cycles) and keeps a stable
  topological order; `KnowledgeBase` is the interface the engine reads concepts from (`RetrieverKnowledgeBase`
  wraps the existing local knowledge base; no graph database).
- **Knowledge gaps.** `KnowledgeGapAnalyzer` scopes the goal's targets plus their prerequisites, treats concepts at
  or above `mastery_target` as mastered, and scores the rest:
  `priority = Σ weight × factor` over the deficit, prerequisite importance, goal relevance, recent errors, recency
  and repeated failure (weights in `PedagogyConfig.weights`). The action is `prerequisite_first` when a
  prerequisite is below `prerequisite_threshold`, `reteach` after repeated failure, `introduce` when unassessed or
  foundational, `reinforce` otherwise.
- **Planning.** `PedagogicalPlanner` picks targets by priority within the time available (the request, else the
  learner's session length): a target whose unmet prerequisites are at least `guided` is taught after reviewing
  them; otherwise it is deferred and its deepest blocking prerequisite is taught instead. Mastered concepts are
  only reviewed when due. Concepts taught before are reinforced, not re-introduced. The plan is validated (unique
  roles, objectives and activities on plan concepts, prerequisites first, positive minutes that add up within the
  time available) and its id is a hash of its content.
- **Strategies.** `PedagogicalStrategy` turns a concept treatment into objectives and activities;
  `GenericStrategy` (explain → practise at the learner's band → check) is the default for every domain, and a
  domain can name another one in `PedagogyConfig.strategies`. Activity types are open (`role_play`, `coding`, ...).
- **Difficulty bands.** foundational < 0.3 ≤ guided < 0.6 ≤ independent < 0.8 ≤ consolidation (configurable).
- **Adaptive questioning.** `AdaptiveQuestioningPolicy`: concepts memory already knows with confidence are not
  asked, a missed concept gets an easier follow-up, at most `max_follow_ups_per_concept` each, never more than
  `max_questions` in total; the diagnostic stops when nothing is left to follow up. The diagnostic agent's check
  enforces it.
- **Teacher.** The teacher receives the plan brief, the learner context and the gaps; its check enforces the plan's
  objectives, one objective per section of its own concept, a typed section purpose (`explanation`, `example`,
  `guided_practice`, `free_practice`, `review`, `assessment`) and no section on a concept outside the plan.
- **Privacy.** Providers get a pseudonymous learner context (level, preferences, the planned concepts' state), never
  the learner id, display name or full history; the learner id appears only in stored artifacts and events.
- **Failures.** Learner state changes only in `record_diagnostic` and `update_mastery`/`update_learner`, from
  validated, graded answers. A failed model call, review or evaluation leaves mastery as it was (the evaluation
  can be resumed); nothing is invented to fill a gap.

## Courses

The knowledge base is authored as courses (`courses/*.json`, [format and rules](../courses/README.md)), selected
with `TA_COURSES`. At startup the composition root loads every course with `app/content/course.py`: each is parsed,
validated (levels against the framework, unique ids and topics, known and acyclic prerequisites never above the
concept's level, enough probes with an easier follow-up) and compiled to `concept` and `reference` documents that
the local retriever indexes. Every problem is reported at once with its field path, and an invalid course stops
startup. The engine is unchanged: it still reads concepts through the `KnowledgeBase` interface and research reads
the references through `rag.retrieve`.

## Goals and curricula

```
Learner → LearningGoal → Curriculum (versioned) → objectives → mastery targets → next learning action
→ adaptive lesson for that objective → evaluation → mastery update → objective progress → curriculum progress
→ next learning action
```

The curriculum engine (`app/curriculum/`) extends the adaptive loop; it does not replace the learner model, the
mastery updater, the gap analysis, the pedagogical planner or the evaluation workflow. Goals are optional: a learner
without one keeps the adaptive loop exactly as before.

| Deterministic (code, `app/curriculum`) | Model (`learning_path_planner` agent) |
|---|---|
| A goal's scope: its targets (explicit, or the knowledge base's concepts up to a target level) plus every prerequisite from the knowledge base | Wording of each objective |
| Objective order (prerequisites first), role, mode (learn / maintain), target mastery, evidence required, priority | A suggested order (used only when it respects every prerequisite) |
| Validation, version ids and content hashes, replanning triggers | The explanation of the learning path |
| Objective status, curriculum progress, goal completion, the next action and its priority | |

- **Goal.** `LearningGoal` (title, description, domain, target level and concepts, optional target date, priority
  1–5, status ACTIVE / PAUSED / COMPLETED / CANCELLED). The same idempotency key (or, without one, the same request)
  never creates a second goal. COMPLETED is set only by the completion rule.
- **Planning.** A `curriculum_planning` task: concept graph → goal → learner model → `curriculum.draft` →
  `learning_path_planner` (sees a `CurriculumBrief`: concepts, prerequisites and a coarse state band; no learner,
  goal or task ids, evidence or numbers) → `curriculum.finalize` → a new version only when its content changed →
  LEARNING_GOAL → CURRICULUM_VERSION → LEARNING_OBJECTIVE artifacts → `curriculum.save`.
- **Validation** (`app/curriculum/validation.py`): concepts exist; prerequisites are exactly the knowledge base's,
  inside the curriculum and acyclic; every target is covered; target mastery is valid; prerequisites come first;
  objectives belong to the goal and the goal to the learner; version histories are consistent. An invalid
  curriculum fails the planning task; nothing is stored and no lesson starts from it. The model's proposal has no
  field for mastery, status, completion or prerequisites (unknown fields fail validation); unknown concepts are
  rejected as unresolved, concepts outside the scope are rejected.
- **Versions.** Immutable. The id derives from the content hash (goal definition, objective structure,
  configuration; not wording, progress or timestamps), so identical inputs give the same version and a resumed task
  never stores a second one. A goal change, a target-date change or a replanning trigger (repeated failure, a
  prerequisite that regressed, a concept mastered before its prerequisite) produces a new version when the path
  changes; older versions stay readable (`GET /goals/{id}/curriculum/versions`).
- **Objective status.** MASTERED (mastery ≥ target and enough evidence), BLOCKED (a prerequisite below
  `prerequisite_threshold`), IN_PROGRESS (some evidence), NOT_STARTED.
- **Next action** (`NextActionEngine`): per objective, REVIEW (mastered and due), EVALUATE (at target, evidence
  missing), LEARN (reteach after repeated failure, or below `practice_from`), PRACTICE (otherwise); BLOCKED
  objectives are never selected. COMPLETE when an active goal's completion rule holds; WAIT when nothing is
  eligible. The winner is the highest priority score
  (`score = prerequisite_ready × Σ weight × factor / Σ weight` over deficit, objective priority, goal priority, review
  urgency, target-date pressure, recent failure and recency; `app/curriculum/priority.py`), ties by goal priority,
  goal id, objective order. Completed goals contribute only reviews; paused and cancelled goals nothing.
- **Review.** `MasteryReviewPolicy` reads the learner model's review dates (the existing `IntervalReviewScheduler`):
  `next_review_at`, interval, review count, last review. Replaceable (`ReviewPolicy`).
- **Lessons.** `CurriculumService.start_lesson(action)` starts a normal lesson task with a `LessonFocus` (the
  objective and the action) in its metadata. The pedagogical planner then targets that objective's concept: LEARN
  teaches it, REVIEW retrieves it, PRACTICE adds an applied exercise, EVALUATE retrieves it and assesses it twice.
  The LEARNING_ACTION artifact and the lesson derive from the LEARNING_OBJECTIVE artifact.
- **Evaluation.** After the mastery update the evaluation runs `curriculum.track`: objective progress, transitions
  (`objective.started`, `objective.mastered`), completion (`goal.completed`), deterministic replanning, and the next
  action (a LEARNING_ACTION artifact). Nothing happens for a learner without curricula.
- **Target dates.** Feasibility (`sessions needed / sessions_per_week` against the days left) is reported as a
  structured warning (`deadline_infeasible`, `deadline_passed`); the plan is never compressed.

## Interactive teaching sessions

```
Lesson → Interactive Teaching Session → Teacher Turn → Learner Turn → Adaptive Response → Interaction Evidence
→ (completion) summary → LearningEvidence → mastery update → objective progress → next learning action
```

A session (`TeachingSession`, `app/teaching/`) is opt-in per lesson: `POST /lessons/{lesson_id}/teaching-session`
starts one on a generated lesson (the LESSON artifact, or the completed lesson task). It does not replace the
evaluation workflow, the learner model or the curriculum: it is one more source of evidence for them. Nothing about
it lives in `AgentContext`; its state is a serializable `SessionState` stored with the session.

| Deterministic (code, `app/teaching`) | Model (`teaching_session` agent) |
|---|---|
| The next action (EXPLAIN, ASK, HINT, FEEDBACK, RETEACH, PRACTICE, CHECK, SUMMARIZE, COMPLETE) | The wording of that one turn |
| Grading (normalised expected and accepted answers, multiple-choice labels) | The question's wording and its expected answer (validated) |
| Difficulty (`DifficultyController`), hint levels, misconception thresholds | Misconception candidates (validated, stored as evidence) |
| Completion (objective demonstrated, repeated failure, question limit, turn budget, learner stop) | Answers to learner questions, from the grounded material only |
| The summary's numbers, mastery (learner memory's updater), objective progress, the next action | The summary's narrative |

- **Lifecycle.** ACTIVE (the teacher owes turns) → WAITING_FOR_LEARNER → ... → COMPLETED; PAUSED, CANCELLED (keeps
  the history; cancelling again is a no-op) and FAILED. Every transition is a pure function in
  `app/teaching/engine.py` that returns a `SessionChange` (the new session, its new turns and evidence, and outbox
  items); `TeachingRepository.apply` writes it in one transaction.
- **Two phases.** A learner answer is first recorded and graded deterministically (the session stays ACTIVE with the
  teacher turns it owes planned in its state), then each owed teacher turn is generated and committed. If the model
  fails, nothing is lost: the session stays ACTIVE, and a resume or the replayed request generates the turns.
- **Difficulty.** `increase_after_successes` consecutive correct answers raise it, `decrease_after_failures`
  consecutive misses lower it; a correct answer after a hint keeps it; an incorrect answer after a recorded
  misconception (`reteach_after_misconceptions`) reteaches. Every change is a DIFFICULTY change with its reason.
- **Hints.** Level 1 conceptual, 2 targeted, 3 a worked step; a hint never reveals the expected answer unless
  `reveal_answer_in_hints`. Hint use and the answer after a hint are evidence; a hinted correct answer counts as
  partial credit (`1 - hint_penalty × level`).
- **Learner questions** are answered only from the lesson's sections, its research and the knowledge base
  (`teaching.ground`). Citations must be refs of that material; with nothing relevant the answer is a structured
  limitation (`grounded: false`), never an invented source.
- **Validation of the model's output** (`TeachingSessionAgent.check`): the turn is exactly the requested action and
  concept at the requested difficulty; no COMPLETE; one question for question turns and none otherwise; neither a
  short-answer question's prompt nor the text of the turn asking it states its expected or an accepted answer; hints
  and each misconception label proposed with a hint do not reveal it; an answer to a learner question (its response
  and limitation) does not reveal the open question's answer; citations exist; misconceptions only for an incorrect
  answer about the session's concept. The output schema has no field for mastery, objective or session status
  (unknown fields fail validation). Invalid output is retried, then the turn fails as above.
- **Context window** (`TeachingTurnInput`): the objective, the lesson's sections, practice items, a compact state,
  the last `recent_turns` turns, this question and answer, and grounding passages. No learner, session, task or goal
  ids, no learner history, profile or other sessions.
- **Persistence and resume.** Sessions, turns (unique `(session_id, sequence)`), interaction evidence, request records
  and the outbox are SQL tables. A new process reads the session back and continues where it was; the session's
  next write, or the sweeper, publishes the outbox's events (stable ids, so never twice) and artifacts (deduplicated
  by content) that a crash left behind. A read never publishes them.
- **Idempotency and concurrency.** An answer carries a `client_turn_id`: the same id with the same answer replays the
  stored result, with a different answer is a 409. Starting a session is idempotent per `idempotency_key`. Every
  write is an optimistic-locking update (`version`); a concurrent answer gets a 409 conflict and is never silently
  dropped or applied twice.
- **Teaching-turn lease** (issue #66 PR 1). The teacher turns a session owes are produced only under its
  teaching-turn lease (`TeachingSessionService._drive`): a request claims it (a conditional `UPDATE` of the session
  row, judged in database time), re-reads the session (a holder before it stores its turns and gives the lease back in
  one statement, so turns already produced are seen and not produced again), renews it every third of `TURN_LEASE`
  (60 s) while the teacher call runs, and stores the turns with the lease's token checked in the same statement as
  the version check (`TurnLeaseLost` otherwise: a holder whose lease ran out and was claimed by another request
  stores nothing; every claim writes a new token, so an unchanged token means nobody took over). A repeat of an input
  whose reply is already stored returns it without waiting. The claim and the renew are writes for the learner:
  they take the learner's deletion lock first, like every guarded write. So concurrent requests on any API process make one teacher call per owed turn. Decision A4: a repeat of
  the same input (the same `client_turn_id`, an idempotent start, a resume) waits up to `TURN_WAIT_SECONDS` (5 s),
  polling the stored session, for the holder's result, then gets `TeachingTurnBusy` (409, `Retry-After`); a
  different input while a reply is produced gets that 409 at once, before any grading call. A holder whose call
  failed gives the lease back, and a waiting request then produces the reply; a killed holder's lease runs out after
  `TURN_LEASE` and the next request produces it. A live teaching-turn lease makes a learner data deletion
  `LearnerDataBusy`, like a task lease or a cycle's drive lease.
- **Completion.** The summary (`TeachingSessionSummary`) is stored, then, once: each graded answer becomes
  `LearningEvidence` (`source_type: interaction`) recorded through `LearnerMemoryService.record_evidence` (practice
  sessions record none), the curriculum's objective progress is read back and `CurriculumService.next_action` selects
  the next action. TEACHING_SESSION_SUMMARY → LEARNING_EVIDENCE → LEARNER_MODEL → LEARNING_ACTION artifacts.
- **Artifacts.** LEARNING_GOAL → CURRICULUM_VERSION → LEARNING_OBJECTIVE → LESSON → TEACHING_SESSION →
  TEACHING_TURN → INTERACTION_EVIDENCE, all on the lesson task.
- **Events.** `teaching_session.started` / `paused` / `resumed` / `completed` / `cancelled` / `failed`,
  `teaching_turn.created`, `learner_answer.received`, `hint.given`, `misconception.detected`, `difficulty.changed`;
  stable ids, the concept, correctness, hint level and difficulty; no answer or turn text, no learner profile, no
  provider details.

## Semantic assessment

```
Lesson → AssessmentItem (+ AssessmentRubric) → attempt → normalisation → acceptable answers → deterministic rules
→ rubric grading → semantic grading (free text only) → validation → AssessmentGrade → LearningEvidence → mastery
→ objective progress → next learning action
```

`AssessmentService` (`app/services/assessment.py`) is the one place answers are graded. Interactive sessions, the
evaluation workflow (`POST /tasks/{id}/evaluation`, through the `grade_answers` tool node) and the assessment API all
call it; nothing else grades. The pipeline is `AssessmentEngine` (`app/assessment/engine.py`):

| Step | Decides | Model call |
|---|---|---|
| 1. Normalisation | Unicode form, case, punctuation, whitespace; accents only for `accent_insensitive_languages` (ñ is kept) | no |
| 2. Acceptable answers | The expected and acceptable answers; a choice or its label; true/false words per language | no |
| 3. Deterministic rules | An empty answer, an invalid choice, a known error (`known_errors`, with its misconception), any closed question that did not match | no |
| 4. Rubric grading | A `deterministic` rubric: each criterion is met when the answer contains one of its indicators | no |
| 5. Semantic grading | Free text (or short text with a rubric) that the steps above cannot decide | one validated call |

- **Items and rubrics.** `AssessmentItem` (prompt, expected answer or meaning, acceptable answers, response type
  SHORT_TEXT / FREE_TEXT / MULTIPLE_CHOICE / TRUE_FALSE, concept, objective, difficulty, language, known errors,
  misconception patterns) and `AssessmentRubric` (criteria with weights that must sum to 1, `required` criteria, a
  score scale, a passing threshold) are immutable: the same id with other content is a conflict. A free-text item
  without a rubric gets one required "meaning" criterion.
- **The model boundary.** The `semantic_grader` agent (standard tier) receives `SemanticGradingRequest`: the item,
  the rubric, the answer and at most `max_context_passages` lesson sections and research findings on the item's
  concept; no learner, task, goal or session ids, history or profile. It proposes a `SemanticGradeCandidate`;
  `app/assessment/validation.py` checks it in the agent (so invalid output is retried) and again in the engine (so no
  grader implementation can bypass it). Named rules: `malformed_json`, `state_mutation` (any mastery, objective, goal
  or curriculum field), `schema` (scores outside 0-1, unknown outcomes), `unknown_criterion`, `duplicate_criterion`,
  `missing_criterion`, `fabricated_citation`, `unknown_concept`, `contradictory_scores`, `contradictory_outcome`,
  `answer_revealed` (a learner-visible text, i.e. feedback, a criterion rationale or a misconception, states the
  expected or an acceptable answer that the learner's own answer does not already say: the teacher's `reveals()`).
  Criterion scores are snapped to the scale; the overall score and the outcome are always recomputed.
- **Aggregation and outcome.** score = Σ criterion score × weight. `≥ correct_threshold` (the rubric's passing
  threshold) CORRECT, `≥ partial_threshold` PARTIAL, otherwise INCORRECT; an unmet required criterion caps CORRECT at
  PARTIAL. A semantic grade also needs confidence: `≥ accept_confidence` (0.85) stands; between `min_confidence`
  (0.60) and it, `mid_confidence: partial` caps CORRECT at PARTIAL and turns INCORRECT into UNCERTAIN; below
  `min_confidence` UNCERTAIN.
- **UNCERTAIN** is a first-class outcome, never converted to INCORRECT: the grader failed, was rejected, said the
  context is insufficient, or was not confident. The attempt and its grade are kept, no evidence is recorded, the
  feedback asks for another attempt, and in a session the same question stays open.
- **Misconceptions** come from known errors (rule, confidence 1.0) or the grader (semantic, at or above
  `misconception_min_confidence`, only on INCORRECT or PARTIAL grades, only about the item's concepts). They are
  recorded with the learning evidence and as `misconception.detected` events; mastery moves only by the score.
- **Attempts.** `AssessmentAttempt` (attempt id, number, answer, submitted_at, grade id, source) is stored with its
  grade in one write and never overwritten. The same attempt id with the same answer replays the stored grade
  (nothing graded or recorded again); with another answer it is a 409 conflict. A crash after grading is finished on
  the next submission without grading again.
- **Mastery.** An API attempt that is not UNCERTAIN becomes `LearningEvidence` (`source_type: assessment`; correct,
  partial with its score, or incorrect) recorded through `LearnerMemoryService.record_evidence`, then the objective's
  progress is read back and `CurriculumService.next_action` selects the next action. Sessions and evaluations record
  their graded answers through their own existing paths, with the grade's outcome and score.
- **Sessions.** `TeachingSessionService` grades every answer through the service (`source: teaching_session`) and
  hands the engine an `AnswerAssessment`; the engine never grades a model's output. PARTIAL closes the question with
  feedback and partial credit; UNCERTAIN keeps it open and the teacher asks again without revealing the answer.
- **Artifacts and events.** LESSON → ASSESSMENT_ITEM → ASSESSMENT_GRADE → ASSESSMENT_FEEDBACK, ASSESSMENT_RUBRIC →
  ASSESSMENT_GRADE, and ASSESSMENT_GRADE → LEARNING_EVIDENCE, on the lesson's (or the evaluation's) task.
  `assessment.started` / `graded` / `uncertain` / `completed` and `misconception.detected`, with stable ids: ids,
  outcome, scores, grader type and the grader's provider, model, tokens and estimated cost; never the answer, the
  prompt or a provider payload.
- **Cost.** Steps 1-4 call no model. A semantic grade records its calls, provider, model, tokens and estimated cost
  (`GraderUsage`, from the existing usage ledger); in the evaluation workflow they count in the task's cost.
- **Production.** The grader routes like every agent: mock offline (the default), the configured LLM provider only
  under `TEACHING_AGENT_MODE=production`. No new provider settings.

## Learning cycles

```
learner state → next learning action → cycle (RUNNING) → step: lesson workflow → step: interactive session or
evaluation → WAITING ⇄ learner response → evidence → mastery (learner memory's updater) → objective progress
→ next learning action → cycle COMPLETED
```

A learning cycle executes one curriculum action end to end. It is an orchestration layer, not an agent: it calls no
model and decides nothing the existing layers already decide. `LearningCycleService` (`app/services/learning_cycles.py`)
drives it; the state machine is pure (`app/curriculum/cycle.py`); the schemas are in `app/schemas/learning_cycle.py`
(a file of their own, since they reference curriculum, lesson and teaching schemas).

- **Dispatch.** The action comes from `CurriculumService.next_action` and is recorded on the cycle when it starts; the
  cycle never re-selects. Each action maps to existing workflows (`STEP_POLICY`):

  | Action | Steps |
  |---|---|
  | LEARN | a new lesson for the objective (lesson workflow, with its diagnostic) → interactive session (LEARN) |
  | REVIEW · PRACTICE | the objective's newest completed lesson (a new one if none) → interactive session (REVIEW · PRACTICE) |
  | EVALUATE | the objective's lesson (reused or new) → the evaluation workflow |
  | COMPLETE | no steps: the goal's completion rule is verified by code (`progress.goal_complete`), else FAILED |
  | WAIT | no steps: NOTHING_DUE, with the action (and `next_review_at`) as the outcome |

  Before the first step the action is checked against the current curriculum (`action_problem`): an objective that
  left the curriculum, a changed curriculum version, a blocked objective, or an already mastered one (except REVIEW)
  fail the cycle as VALIDATION without generating anything.
- **States.** RUNNING → WAITING (the learner is needed) → RUNNING → COMPLETED; BLOCKED (a retryable failure: resume
  retries), FAILED (permanent), CANCELLED. Steps: PENDING → STARTED (key recorded) → RUNNING (child attached) →
  WAITING → COMPLETED. One active (RUNNING, WAITING or BLOCKED) cycle per learner, enforced by a unique slot row.
- **Mastery and state.** Evidence comes from the session's or the evaluation's own grading (`AssessmentService`) and
  reaches mastery only through learner memory's updater, exactly as without a cycle; objective progress and goal
  completion are recomputed by the curriculum. The cycle copies their results into its outcome; models never write
  mastery, curriculum state, objective completion, task or cycle status.
- **Persistence.** `learning_cycles` (the cycle as a versioned JSON body), `learning_cycle_slots`,
  `learning_cycle_requests` (received responses). Every change is computed by a pure transition and applied against
  the version it was computed from (optimistic lock); a conflicting writer reloads.
- **Drive lease.** Only the holder of the cycle's lease (a request now, a worker later) creates, runs or resumes a
  child or hands it a response. The lease is taken and given back in version-checked writes on the cycle record; a
  concurrent request sees the cycle busy (`busy_until`; a response gets a 409 and can be retried) and only reads it.
  A lease left by a crashed process expires after `DRIVE_LEASE` (10 minutes), then the cycle can be resumed. Each
  claim raises the cycle's `lease_generation` with a fresh random token; the driver's commits of the cycle record are
  fenced by that token and the lease's expiry (the cycle's own artifacts are not) (see [execution leases](#execution-leases-fencing-and-versioned-writes)), the holder renews
  it between steps, and a request that is cancelled gives it back.
- **Idempotency.** The cycle id is `stable_id(learner, idempotency_key)`: the same key returns, and continues, the
  same cycle; the same key with a different request is a 409. Before a child is created its step key is recorded; children carry the key (task metadata, the session's
  idempotency key), so a crash between creating a child and attaching it finds it again. A response is recorded with
  the transition that receives it (`client_response_id`, request hash); the same id and body replay, another body is
  a 409, and the child gets it with an idempotency key derived from the cycle and response id. Artifacts reuse
  identical content; events have ids derived from the cycle, type and version and the event store keeps one per id.
- **Resume.** WAITING returns to the caller; nothing polls. A response or `resume` reconciles the cycle with its
  child, and so do the worker once a child's job ends and the sweeper; a read (`GET`) shows the reconciled cycle
  and stores nothing. `resume` retries a BLOCKED step through the child's own recovery
  (`TaskService.resume` from the workflow checkpoint, `TeachingSessionService.resume`); completed side effects are
  never repeated.
- **Failures.** VALIDATION (a stale or invalid action, an unmet completion rule, a configuration error: FAILED),
  PROVIDER (retryable: BLOCKED), APPROVAL (the lesson step's lesson is held for the teacher's release: BLOCKED while
  PENDING, and `resume` looks again; FAILED once the teacher rejected it; CANCELLED once withdrawn because the learner
  left the class; see [Teacher review](#teacher-review)),
  WORKFLOW (a failed workflow stage, or a teacher reply or the grading of a session
  answer refused by a learner or global daily cap: BLOCKED, resumable once the UTC day resets, when a refused answer
  is asked for again; an exhausted task budget, daily caps included, a teacher reply refused by the session's own
  budget, the grading of an answer refused by the session's or the attempt's budget, or a failed session: FAILED). A
  grader outage is not a budget failure: the answer is stored as UNCERTAIN. Invalid learner input is refused with a
  422 and changes nothing; the cycle keeps waiting.
- **Artifacts.** LEARNING_GOAL → CURRICULUM_VERSION → LEARNING_OBJECTIVE → LEARNING_CYCLE → LESSON (a cycle's lesson
  and its LEARNING_ACTION draft hang off the cycle artifact) → ASSESSMENT_GRADE / TEACHING_SESSION → LEARNING_EVIDENCE;
  the `learning_cycle_outcome` artifact links the cycle, the lesson and the resulting LEARNING_ACTION or evaluation.
- **Events.** `learning_cycle.started`, `action_selected`, `step_started`, `step_completed`, `waiting`,
  `response_received`, `action_completed`, `resumed`, `completed`, `failed`, `cancelled`, stored under the cycle id
  and published through the event bus from an outbox on the cycle (published after the state is saved, republished
  after a crash). Payloads carry ids, the action, kinds and counts; no learner id, answer, prompt, credential or
  provider payload.
- **Compatibility.** Cycles are opt-in. Lessons, sessions and evaluations started directly behave as before, and a
  learner without goals gets a WAIT (NOTHING_DUE) cycle.

## Cost and observability

`ModelRouter` maps tiers (reasoning / standard / cheap) to fallback chains of provider models and prices every
call. Each task carries estimated cost (from the workflow template's expected calls) and actual cost and tokens,
broken down by agent and model. Every event (task, node, agent, tool, LLM call, review, artifact, learner) is
persisted and logged as JSON, so a task can be reconstructed from its event log.

A failed task records a failure category (`ConfigurationError`, `BudgetExceededError`, `ProviderError`, or the stage:
`ResearchError`, `VisualError`, `AudioError`, ...) classified from the typed errors in its cause chain
(`app/runtime/failures.py`).

Spend-ledger time (issue #66 PR 1): a reservation's UTC day (the learner and global daily caps) and its expiry
(`reserved_until`) come from one reading of the database's clock (`SpendStore.database_now()`, PostgreSQL), and the
abandoned-reservation sweep and the reservation's fence check read the database's clock in their own transactions. So
every process charges the same UTC day whatever its own clock says, and a sweeper whose clock runs ahead never
abandons a reservation whose call may still be running. On SQLite and in the in-memory store the account's clock
decides, as before.

## Production runs

`ProductionService` (`app/services/production.py`) plans, runs, resumes and reports a production lesson on top of
`TaskService`: it resolves the request (level framework, subject, language), checks readiness for the capabilities
the workflow needs, health-checks them, derives a deterministic run key for idempotency, verifies artifact checksums
on resume and invalidates only the nodes whose artifacts are missing or corrupt, and builds the run report (artifact
graph, per-node trace, usage). `scripts/run_production_demo.py` is a thin CLI over it; see
[production](production.md).

## Progress streams

`GET /tasks/{id}/stream` and `GET /learning-cycles/{id}/stream` serve a task's or a learning cycle's progress as
server-sent events (`text/event-stream`; issue #54). The polling routes (`GET /tasks/{id}`, `/events`,
`GET /learning-cycles/{id}`) are unchanged, so any client can still poll. One read-only service owns both streams
(`app/services/progress_stream.py`); the routes only check access and wrap it in a response
(`app/api/streaming.py`).

**Frames.** `status` carries the `TaskView` or `LearningCycleView`, on open and whenever it changes. `progress`
carries one `LearnerEvent` and its source, `{"source": "cycle" | "task:<id>", "event": {...}}`. `end` comes only at
a stop state (below), with the final view. `reconnect` comes at the maximum lifetime (`TA_STREAM_MAX_SECONDS`, 10
minutes): the client reconnects, and so goes through the gateway and is authenticated again. A `: keepalive` comment
follows `TA_STREAM_HEARTBEAT_SECONDS` (15 s) without a frame, well inside the gateway's 300 s read timeout. Payloads
are built only from those three learner-safe projections; nothing is read from an event's `data`.

**Sources and the cursor.** A source is a key the events table stores events under: `cycle` (the cycle's own events,
stored under the cycle id) and `task:<id>` (a task; for a cycle, each LESSON or EVALUATION step's child task, checked
to belong to the cycle's learner). A teaching-session step has no events: its progress shows in `status`. A source's
position is the highest `events.seq` delivered from it. Every `progress`, `end` and `reconnect` frame carries the
cursor as its SSE `id`: `v1.` and base64url JSON of `{source: position}`. It is versioned and not signed: it holds
positions in the caller's own streams only, and a stream reads only the sources it owns, whatever a cursor names (a
foreign source is ignored, a missing one is read from its start). A cursor that does not parse is a 400. A client
resumes with `Last-Event-ID`; within a source frames are in `seq` order, and across sources merged by `seq`.

**Delivery** is at least once. Within one connection a position only increases, so nothing is sent twice. A
reconnect resumes strictly after the positions it names; an event whose frame was written but whose cursor never
reached the client is sent again, and the client deduplicates by the stable `event_id` (the student app keeps the
ids it has shown per cycle, and shows progress from the latest `status` and that set).

**Event commits in `seq` order.** `seq` is allocated at INSERT and visible at commit, so on PostgreSQL a row with a
lower `seq` could otherwise become visible after one with a higher `seq` (a stalled connection, a slow commit, a paused
process), after a stream's cursor had passed it. `SqlEventRepository.append` therefore takes a transaction-scoped
advisory lock (`_lock_event_order`, `pg_advisory_xact_lock(54, 1)`, the two-key form, a key space apart from the
learner and object locks) as the last lock of its transaction, just before the lookup of the event id and the INSERT,
in the same transaction and connection. It is held until that transaction commits or rolls back, and PostgreSQL makes
a commit visible before it releases the transaction's locks, so the next append allocates its `seq` only once the
previous one is visible or gone. The rows visible at any moment are therefore every row up to the highest visible
`seq` (a rolled-back `seq` is a gap that never fills), and a cursor never passes a committed event, however long a
commit takes. The same lock makes a stable event id appended twice at once stored once (the second sees the first).
It cannot be part of a deadlock: nothing else takes it, and its holder only does its own lookup, INSERT and commit.
SQLite needs nothing: every write there takes the database's write lock.

*Trade-off.* Event appends from the API and the worker take turns for the lock's hold time (one indexed lookup, one
INSERT and the commit, milliseconds). Measured on a local PostgreSQL 16 (a development container), appends ran at
about 700 to 750 a second from 1 or 4 writers with the lock, against 700 to 900 without it; a lesson writes tens of
events. A commit that stalls now delays the other event writes (and the requests or task steps that emit them) until
it commits or its connection is dropped, instead of letting a stream pass the event.

**Settled reads.** Each poll also records the table's highest visible `seq`, and events are delivered only up to the
highest value recorded at least `TA_STREAM_SETTLE_SECONDS` (2 s) earlier; positions never advance past that bound.
With ordered commits this is defence in depth, not what completeness depends on.
`tests/postgres/test_progress_stream_postgres.py` holds a real append after its INSERT and checks that later appends
wait for it far beyond the bound, that a rollback frees them, and that concurrent appends become visible in `seq`
order. Before `end`, the stream waits until the bound covers every event that was stored when the stop state was read.

**Access loss.** Each poll reads the state and the events in a worker thread and then re-runs the GET route's access
rule (`owned_task` / `owned_cycle`: the learner scope, the teacher's roster, the resource and its learner still
existing). Only if it passes is anything read in that poll sent. When it fails, or anything in the poll raises (a
not-found, a database error), the stream stops at once and the body is closed: no `end`, no error frame, nothing that
names the resource. The log gets the exception type only. The client treats a stream that closed without `end` or
`reconnect` as lost and reads the resource through its GET route, which answers 404 when it is gone or no longer
visible; a reconnect is a new request and gets the same 404.

**Termination.** The task stream ends when no job is QUEUED or RUNNING and the task is COMPLETED, FAILED, CANCELLED,
PAUSED or WAITING for the learner (`LEARNER_WAITS`): a task in CREATED, PLANNING, RUNNING or REVIEWING, a WAITING
task whose wait is not the learner's, or a FAILED task whose job retries (QUEUED) keeps it open. The cycle stream
reads the cycle exactly as `GET /learning-cycles/{id}` does (it folds in what the children did and never drives one).
It is in progress while the cycle is RUNNING (with or without a live drive lease: a RUNNING cycle nobody drives is the
gap between two requests), while a drive lease is live whatever the status, or while the current step's child task
owes work (as `_observe` decides) or has an active job. It ends only when it is not in progress and the cycle is
terminal, or WAITING or BLOCKED at a `version` above the client's `after_version`. Not being busy is never a stop on
its own. A refused POST (409, 422) leaves the version as it was, so the stream does not end: the client closes it,
and the maximum lifetime is the backstop. A stream that ended can be reopened with its cursor: it sends only newer
events, then a fresh `status`.

**`version` is not the cursor.** `LearningCycleView.version` is the cycle record's optimistic-lock version, exposed
read-only. Every stored change goes through one transition that copies the record and adds 1 (`_next` in
`app/curriculum/cycle.py`) and a version-checked write, so it strictly increases: status, the current step, a child
attached, the drive lease (claim, renew, release, takeover), the waiting prompt, failure and outcome all advance it.
A child's own progress advances it once a writer stores it (the cycle's own POSTs, the worker's cycle hook, the
sweeper; a read folds it into the view only, and a stream whose view is ahead of the stored record is in progress,
so `end` waits for the writer to store and publish what the view shows); the termination rule also reads the current child's
status and job directly. `after_version` (query parameter, cycle stream only) is set by the client to the `version`
of the view it showed when it sent a POST, and only decides whether WAITING or BLOCKED may send `end`. The cursor
orders event rows by `seq`; the version orders cycle states. Neither is encoded in or compared with the other.

**Limits.** The loop is a coroutine: it sleeps on the event loop (`TA_STREAM_POLL_SECONDS`, 1 s) and runs each
poll's reads in a worker thread, so an idle stream holds no thread. Open streams are capped per principal
(`TA_STREAM_MAX_PER_PRINCIPAL`, 4) and in total (`TA_STREAM_MAX_STREAMS`, 200); above either the open is a 429. A
client that goes away is noticed by the response's disconnect watch, and its slot is freed. On PostgreSQL the caps
are counted across every API process (`SharedStreamSlots`): a slot is a row of `stream_slots`, a lease renewed every
third of `TA_STREAM_SLOT_TTL_SECONDS` and deleted when the stream closes, so a dead process's slots free themselves
at their expiry; a slot store that cannot decide refuses the stream (503), and a lost slot stops it as access loss
does. That row is the only write a stream makes (decision A3 of issue #66: bookkeeping tables only, never domain
tables or events). DB load per open stream and poll is a handful of small
queries (about 5 for a task: the task, its job, the table's top `seq`, the events, the access rule; about 9 for a
cycle, whose read is `GET /learning-cycles/{id}`'s, view included). The polls' reads run on their own pool of 8
threads, not the event loop's default pool, so many open streams queue there instead of starving other work. The
response sets `Cache-Control: no-cache, no-transform` and `X-Accel-Buffering: no`.

## Student web app

`/app/` is the learner's web app (MVP item 6): one HTML page, one stylesheet and dependency-free scripts: the app's
and the interface's texts ([below](#interface-languages)) (`app/api/web/`), served by the API itself and calling the same JSON API every other client uses. There is no build
step and no server-side rendering; the page holds no data until the API returns it.

| Screen | API |
|---|---|
| Sign-in (development token; behind the gateway the browser's session is enough) | `GET /me` |
| Onboarding: name and session length | `GET/PUT /learners/{id}` |
| New goal: course and level (from `GET /courses`; CEFR when the knowledge base is the fixture), title, date | `POST /learners/{id}/goals`, `POST /goals/{id}/curriculum` |
| Today: the active cycle, or the next action with "Start", or "Plan my path"; goals with progress | `GET /learners/{id}/next-action`, `/goals`, `/learning-cycles`, `GET /goals/{id}/curriculum` |
| A learning cycle: steps; diagnostic and evaluation forms; the session as a chat (answer, ask, stop); outcome | `POST /learners/{id}/learning-cycles`, `GET /learning-cycles/{id}`, `POST .../responses`, `.../resume`, `.../cancel`, `GET /teaching-sessions/{id}` |
| The lesson: answer-isolated reading with its images | `GET /lessons/{id}/reading`, `GET /artifacts/{id}/content` |
| Progress: mastery, weak and due concepts, each goal's objectives | `GET /learners/{id}/progress`, `GET /learners/{id}`, curricula |
| History: past cycles | `GET /learners/{id}/learning-cycles` |
| Your data (on Progress): the privacy notice, and "Delete my data" (type DELETE to confirm) | `DELETE /learners/{id}` |

The app is a thin client: every decision (what to learn next, the questions, grading, mastery) stays in the API.
Retries are safe because every write it sends is idempotent (`idempotency_key` for goals and cycles,
`client_response_id` for responses, reused until the response is accepted). A cycle that another request is driving
(`busy_until`) is followed through its progress stream (below); a RUNNING cycle nobody drives is resumed, as before.
Lesson generation happens inside the cycle's start and response requests; while one is in flight the page reads the
cycle's progress stream (`GET /learning-cycles/{id}/stream`, with `after_version` set to the version of the view it
sent the request from) and shows a line per learner event (its fixed message and the step it belongs to) instead of
a bare spinner. For a start, the cycle is found by its idempotency key in `GET /learners/{id}/learning-cycles` while
the request runs. The stream is read with `fetch()` (an `EventSource` cannot send the `Authorization` header, and a
token never goes in a URL). After `reconnect` or a dropped connection the page reconnects with `Last-Event-ID`; it
shows each event id once, so a replayed event is not shown twice. A stream that closed without `end` is checked
with `GET /learning-cycles/{id}` first: a 404 shows the page's error state. After three failed stream requests in a
row the page polls as before (every two seconds while another request drives the cycle). The request's own
response still renders the result, and closes the stream.

The lesson player is text and images: the deck, narration and video are blocked for learners because they can hold
answer slides (see [security](security.md#lesson-reading)); serving them needs an answer-free render first.

## Interface languages

Both apps speak English, Spanish and Simplified Chinese. The words live in one dictionary per language
(`i18n-en.js`, `i18n-es.js`, `i18n-zh.js` in `app/api/web/`: stable keys to templates, with plural forms), apart from
the engine (`i18n.js`) and the pages' scripts, which name keys only. A key a language lacks is shown in English.

- **The choice** is made in the header's menu and kept in `localStorage` under `ta.lang`: a language code and nothing
  else, shared by both apps and followed by every open tab. Until someone chooses, the browser's language decides
  (Spanish, Chinese, else English), and nothing is stored.
- **A change** rewrites the texts in place: `tr(key, params)` returns a live text, and the pages' `h()` remembers
  where each is shown. Nothing is fetched or rendered again, so the route, typed input, dialogs and a running session
  stay. A live text put into a template string is frozen in one language: use params, or `I18N.join`.
- **Dates, numbers and percentages** use `Intl` with the locales `en`, `es` and `zh-CN`. The dates and
  numbers sent and stored do not change.
- **The interface's language never decides the language of content.** Lessons and plans use the assignment's
  teaching language, else the learner's `language_of_instruction` (see "Teaching language" under Class assignments);
  no page sets either from the interface's language. The title suggested for a new goal is
  content too (it is saved, planned from and shown to teachers), so it is written with `I18N.content` in that same
  language. Saved content is never translated or rewritten. `<html lang>` is the interface's language; the student
  app marks lessons, questions and turns with the teaching language, and so does the dashboard a lesson's preview; other
  content, whose language the API does not say, has `lang=""` there (unknown), so a screen reader does not read it as
  the interface's.
- **The API** is unchanged and answers in English. Its statuses are labelled by the pages, and its own sentences
  (errors, the reason for the next action) are matched word for word against the English `server.*` texts; one that
  matches none is shown as it came. When you add or reword such a sentence, change its `server.*` text too.
- **Not translated**: lessons, exercises, answers, course and topic names, and whatever a person wrote. The privacy
  notice stays in English (the deployer edits it), and so does the word `DELETE` that confirms a deletion.

To add a language, add its dictionary file, list it in `FILES` (`app/api/routes/web.py`) and in both pages.
`tests/unit/test_i18n.py` checks that the dictionaries match each other, the pages and the API's sentences;
`tests/browser/test_language.py` checks every page for untranslated text and that it fits.

## Teacher dashboard

`/app/teacher.html` is the teacher's page (MVP item 7): the same stylesheet and rules as the student app (its
own dependency-free script, `app/api/web/teacher.js`, text set with `textContent` only, the same strict CSP), for a
principal with the `teacher` role. It reads learners' data through the routes a teacher may read; its writes are the
teacher's own (creating a class, rotating its join code, the lesson-approval setting) and the teacher reviews below,
all on class routes: approving or rejecting a previewed lesson and overriding an UNCERTAIN grade.

| Screen | API |
|---|---|
| Classes: the teacher's classes and a new class (its join code is shown once) | `GET/POST /classes` |
| A class: each learner's goal progress, average mastery, concepts needing work and due, current cycle, last activity and answers to review; the answers the grader could not decide (UNCERTAIN), with the question and the learner's answer | `GET /classes/{id}/dashboard`, `GET /classes/{id}/uncertain-grades`, `POST /classes/{id}/join-code` |
| A learner: mastery by concept, each goal's objectives, recent learning sessions, their answers to review | `GET /learners/{id}`, `/progress`, `/goals`, `/learning-cycles`, `GET /goals/{id}/curriculum` (the learner routes a teacher may read) |
| Plan and usage (`#/plan`): the teacher's workspace, its plan, what is left of each monthly allowance its classes share, the limit for each student, this month's tutoring by student, the past months and what the plan includes; Compare plans (`#/plans`): Free and Pro side by side | `GET /me/plan`, `GET /me/workspace/usage`, `GET /me/usage/history`, `GET /plans` |

The plan pages only show what the server decided: they send no change, show no price and offer nothing to buy. A
feature the API marks `planned` is shown as planned, never as included, and a plan that is not `available` (School) is
not listed. Where the plan routes answer 404 (plans switched off) the pages have no link and nothing else changes. A
refusal (`PlanAllowanceExhausted`, `PlanFeatureUnavailable`) says what still works and when allowances start again; the
dashboard links to the comparison only when the API says an upgrade would help (`upgrade_available`). The student app
shows on Progress what is left of the learner's own allowance and, for each class, of their own limit in the teacher's
workspace. Of the workspace it says only that it has run out (`available`, and a refusal's `source`): never its plan,
limits or totals. It never offers a plan.

The two class routes are served by `ClassDashboardService` (`app/services/class_dashboard.py`). It is read-only and
reads stored records only: profiles, goals and curricula (progress computed now and not recorded, as
`GET /goals/{id}/curriculum` does), learning cycles as stored (no reconciliation) and the roster's assessment attempts
with their grades, in one query (`graded_attempts`). An UNCERTAIN grade is never evidence; it stays "to review" until
the learner answers the same item again and that answer is graded, or the teacher overrides it (`resolved`; see
[Teacher review](#teacher-review)). The
learner's side of a class is a "Join a class" form on the student app's Progress page (`POST /learners/{id}/classes`).

## Teacher review

Important item 2 (issue #56). A class's teacher may approve lessons before its learners see them, and decide the
answers the grader could not. Both are changes a teacher makes for a learner, and both are class routes through
`taught_class`, for a learner still on that class's roster; `Access.check` (a teacher reads learner routes, never
changes them) is unchanged ([security](security.md#teacher-review)).

**Lesson approval** (`app/services/releases.py`, `LessonReleaseService`):

- `classes.lesson_approval`, off by default, set with `PATCH /classes/{id}`. The decision is taken when a lesson is
  requested: when `TaskService` creates a lesson task (`POST /tasks`, a cycle's lesson step), it first, in the
  same request and learner-writes guard, has `request` store a PENDING `lesson_releases` row for the first class of
  the learner that requires approval, and only then writes the task. So a lesson task never exists without the
  release it was owed: a failure in between leaves no task (the request is retried) or a release of no task (never
  shown). No row means released, so nothing changes for a learner in no such class, or for a lesson
  requested before the setting was turned on (turning it off later does not release a pending lesson either).
- A lesson is **held** while its release is PENDING, REJECTED or WITHDRAWN, whoever is on the roster now; only
  APPROVED (or no release) is readable. Leaving the class, or being removed, never lifts a hold (issue #59): in the
  same transaction as the roster delete, the learner's PENDING releases of that class become WITHDRAWN
  (`SqlClassRepository.remove`, a compare-and-set on PENDING, so a racing approve or reject and the departure make
  exactly one transition: `tests/postgres/test_teacher_review_postgres.py`). A WITHDRAWN release is final: rejoining
  does not revive it, the teacher's lists and decisions no longer see it (404), and it is not a rejection, failed work
  or an assessment. Approved lessons stay readable after leaving, rejoining or joining another class. Held, every
  learner surface refuses it with `409 LessonHeld` and a fixed message: the reading, starting, viewing, answering,
  pausing, resuming and cancelling a teaching session on it, creating its evaluation, an attempt on an item
  registered on it, and `GET /artifacts/{id}/content` of its artifacts for the learner's own scope (the class's
  teacher still reads them, for the preview's images). `GET /tasks/{id}` shows `release`. Authors may still register
  items on it. Migration `0007_withdraw_orphaned_releases` withdraws the PENDING releases of learners who left
  before this rule (a no-op downgrade).
- A learning cycle observes its lesson step's lesson: held PENDING, the cycle is BLOCKED (failure kind APPROVAL,
  retryable; `resume` looks again and carries on once approved); REJECTED, it FAILED; WITHDRAWN, it is CANCELLED
  (the departure cancels the learner's active cycle and any queued lesson task at once), so the learner's next cycle
  requests a fresh lesson. `CurriculumService.lesson_for` never reuses a rejected or withdrawn lesson. The student
  app shows "Waiting for your teacher" and a "Check again" button, and does not resume a cycle waiting for approval
  by itself. A lesson requested while its learner leaves the approving class reads the roster again inside the
  release's insert (under the same learner lock as the departure), so it is never left PENDING with no teacher.
- The teacher lists the class's releases (`GET /classes/{id}/lessons`), previews one (`.../preview`: the learner's
  answer-isolated `LessonReading`, the same filter, with no gate) and approves or rejects it (`.../approve`,
  `.../reject`, an optional note). A decision needs a completed lesson and is final: a compare-and-set on PENDING,
  so of two racing decisions exactly one wins (`tests/postgres/test_teacher_review_postgres.py`); the same decision
  again returns it, the other one is 409. Events `lesson_release.requested|approved|rejected|withdrawn` carry ids
  and the status only.

**Grade overrides** (`AssessmentService.override`): `POST /classes/{id}/attempts/{attempt_id}/override` with
`CORRECT`, `PARTIAL` or `INCORRECT` and an optional note, for an UNCERTAIN grade of a learner on the roster. The
stored grade stays as it was (grades are immutable). The override is a `grade_overrides` row, one per attempt, and
one piece of `LearningEvidence` (`source_type="teacher_review"`, score 1, 0.5 or 0, a stable id per attempt)
recorded through learner memory's MasteryUpdater, inside the learner-writes guard. The same override again is a
replay that records the evidence again (a no-op), so a crash between the two writes heals; until the evidence
is recorded the override counts for nothing (the learner's view and the dashboard ignore it, so the teacher's page
offers the buttons again); a different one, or a
grade that is not UNCERTAIN, is 409. The learner's attempt view carries `override` (`retry_recommended` false), and
the dashboard counts an overridden grade as resolved. Overriding a grade that already counted would need retracting
evidence from the append-only evidence model, and is not offered.

Both tables are learner data, erased by the learner data deletion (`ERASED_TABLES`).

## Class assignments

Important item 3 (issue #62). A class's teacher assigns a goal (a target level) or course topics (units), with a
deadline, to the whole class, and follows each learner's progress on it. There is no new goal or lesson concept: an
assignment is a class-level template that is **materialized as one ordinary `LearningGoal` per learner**, so
curricula, next actions, learning cycles, completion by mastery, the dashboard and the learner data deletion all work
on it unchanged (`app/schemas/assignment.py`, `app/services/assignments.py`).

| Route | What |
|---|---|
| `POST /classes/{id}/assignments` | Create: `title`, `description`, `domain`, exactly one of `target_level` (with an optional `framework_id`) or `topics`, `due_at` (an aware time; stored in UTC), optional `teaching_language` (`en` or `es`), optional `idempotency_key`. No learner list: always the whole class |
| `GET /classes/{id}/assignments`, `/assignments/{aid}` | The class's assignments with totals; one assignment with each roster learner's progress |
| `PATCH /classes/{id}/assignments/{aid}` | `title`, `description`, `due_at` only; the targets cannot change (422): cancel and assign again |
| `POST /classes/{id}/assignments/{aid}/cancel` | Cancel (idempotent) |
| `GET /learners/{id}/assignments` | The learner's assignments in the classes they are in now (a teacher reading a learner sees only their own classes') |

- **Data.** `class_assignments` (the assignment; teacher data, names no learner, kept on a learner's deletion) and
  `assignment_learners` (one row per learner it was given to: their goal id, `ASSIGNED` or `NOT_ASSIGNED`, when and
  how; learner data, erased). Migration `0004_class_assignments`. The goal carries `metadata.assignment_id` and
  `metadata.class_id`, `target_date = due_at`, and the concepts the topics or level were resolved to **once, at
  creation** (a topic is the knowledge base concepts with that `topic`; a level, `targets_for_level`), with
  `target_source: explicit`. `LearningGoal.completed_at` is new (in the goal's JSON body, no column).
- **Teaching language.** What the assignment's lessons, exercises, feedback and tutoring are written in, chosen by the
  teacher in the form and fixed at creation, like the targets (cancel and assign again to change it). It is in the
  assignment's JSON body (no column, no migration) and copied to each goal as `metadata.teaching_language`, which no
  learner can set. `CurriculumService` puts it in the curriculum and lesson requests it makes from the goal, else the
  learner's own `language_of_instruction`; every stage then follows its *request* (`language_of_instruction`), so a
  profile changed mid-lesson, a resume or a retry does not mix languages. Agents whose output learners read are told
  so by `TEACHING_LANGUAGE_RULE` (`app/agents/base.py`), and the reviewer checks it. An assignment without one (every
  assignment made before) teaches each learner in their own language, as before, and is stored without the field.
  Nothing existing is translated: titles, course content and finished lessons stay as written. Chinese is not offered
  yet: the answer-leak check (`reveals`) cannot find an answer inside text without spaces.
- **Materializing.** Creating gives the assignment to every learner on the roster; a learner who joins later gets
  every active one in `POST /learners/{id}/classes`, with the original deadline (D5). Both are idempotent: the goal
  id is `stable_id("goal", learner, assignment)`, made through `CurriculumService.create_goal` with the assignment id as
  its idempotency key, then the learner's row is written. Repeating the create, or joining again, completes a run
  that stopped part way. A late joiner whose assigned concepts are no longer all in the knowledge base still joins;
  the assignment is `NOT_ASSIGNED` for them and the teacher sees that (D12).
- **Teacher changes, without replanning (D10).** A change is written to the assignment under its row lock (its
  `version` rises), then carried to each current member's goal by `SqlAssignmentRepository.sync_goal`, which takes the
  assignment row lock again and writes the assignment's values as they are *then*: concurrent changes, a
  materialization racing a change, and a cancellation racing a change all leave every goal at the latest values
  (`tests/postgres/test_class_assignments_postgres.py`). No curriculum is rebuilt and no model is called: the deadline
  is read when next actions are ranked. A COMPLETED or CANCELLED goal is never changed. Cancelling cancels the open
  goals of the learners on the roster and archives their curricula.
- **Goal writes are atomic.** A goal's every update (the learner's PATCH, a refresh completing it, a teacher's change)
  is one read-modify-write of the stored goal under its row lock (`GoalRepository.update`), so none overwrites
  another with a stale copy. Lock order: the learner's deletion lock and learner row (`_guard`), the assignment row,
  the goal row.
- **What the learner may change (D7, D13).** `CurriculumService.goal_lock` is `AssignmentService.locks`: a goal
  materialized for this learner from an assignment of a class they are still in. On it the learner may change only
  `priority` and pause or resume (`ACTIVE` <-> `PAUSED`); anything else, and any change of a COMPLETED or CANCELLED
  assigned goal, is `409 GoalLocked`, checked before anything is resolved or written and again inside the atomic
  update. A learner cannot make a goal of their own look assigned (the metadata keys are dropped).
- **Leaving (D9).** A learner who leaves (or is removed) keeps the goal, unlocked; the teacher's views list only the
  roster, and the teacher's later changes and cancellation no longer reach it. Joining again locks it again and
  brings its title, description and deadline back to the assignment's, while the assignment is open; an open goal of
  an assignment cancelled while they were away stays theirs, unlocked.
- **A deadline that has passed.** A new assignment is refused (422) when its `due_at` is before now (exactly now is
  not, as for `OVERDUE`). Repeating the create of a stored one still works after its deadline, late joiners still get
  it, and a teacher's change of `due_at` may still name a past time.
- **Repeating a create.** The same idempotency key (or, without one, the same content) with the same targets and
  teaching language returns the stored assignment as it is now, even after its title or deadline changed; the same
  key with other targets or another language is 409. The same content after the assignment was cancelled is a new
  assignment.
- **Status, derived when read (D4, D8).** Per learner: `CANCELLED`, `NOT_ASSIGNED`, `COMPLETED` (the goal is
  COMPLETED, or its mastery completion rule holds now), `OVERDUE` (not completed and *after* `due_at`: exactly at it
  is not), `IN_PROGRESS` (a curriculum with evidence or teaching on an objective), `NOT_STARTED`; plus `paused`, per
  topic `mastered/total`, and `completed_late`. Overdue is display only: nothing is cancelled, locked or sent.
  The views are read-only, as the dashboard is (`curriculum()` progress computed now, nothing recorded).
- **When it was completed (D11).** `completed_at` is set once, when a refresh completes the goal, to the time the
  learner *first* reached the mastery: the timestamp of the earliest piece of evidence after which the completion
  rule held, found by replaying the counted concepts' evidence and exposures forward, in one pass, through the
  MasteryUpdater (`CurriculumTracker.completion_time`, `LearnerMemoryService.mastery_history`). So a refresh long
  after the deadline does not make a goal mastered in time late, and neither practice after mastery nor a dip and a
  regain before the refresh moves it. The latest evidence's time is used only when the replay never shows the rule
  holding. Until a refresh records it, the views compute the same time read-only. Evidence recorded before the goal
  existed counts like any other: a learner who had mastered the topics already completes it at that earlier time.
- **Events** `assignment.created|updated|cancelled|materialized` carry ids, the status and counts, never the title or
  description.
- **UI.** The teacher's class page has an Assignments section (a form with the course, its topics or a level, and a
  due date in the teacher's own time zone, default the last 23:59 within the seven days that both apps count as due
  soon; no learner picker; what is missing is said beside the submit button, a new assignment is confirmed with how
  many learners have it, and a repeated create, answered 200, says that nothing new was created) and a page per assignment
  (each learner's status, progress by topic, completed late, a "Change due date" form and "Cancel assignment"). The
  student app's Today shows an assigned goal as "Assigned by your teacher in {class}", its due date, an Overdue or
  Completed late badge, and only Pause/Resume and Priority controls; Progress lists the assignments.

## Deployment

MVP item 8 ([deployment](deployment.md)). The layers are unchanged; what changes is how the outer services are
chosen. `Settings.deployment_problems` is the production profile (`TA_DEPLOYMENT=production`), checked by
`build_container` before anything is opened. `create_db(url, schema)` either creates the tables (`create`) or
requires the newest Alembic revision (`migrations`, `app/storage/migrate.py`, revisions in
`app/storage/migrations/versions/`). `build_object_store` picks `FilesystemObjectStore` (storage layer) or
`S3ObjectStore` (provider layer: it is network code), both behind the artifact service's `ObjectStore` protocol and
both recording `object:<key>` URIs (`app/utils/object_uri.py`). The identity gateway (`app/gateway/`) is its own
layer and process: it imports only the signing side of the API's identity contract (`app.api.auth.gateway_headers`)
and may use httpx, which the architecture test otherwise keeps in the provider layer.

## Accounts

The foundation of the multi-user identity milestone, beside the learning tables (revision `0009_identity_foundation`):
`users`; `user_identities` (many per user, unique by issuer and subject); `user_roles` (many per user);
`teacher_profiles`, `student_profiles` and `user_preferences` (at most one each per user). All five reference `users`
and nothing else; no learning table references them. `IdentityService` (`app/services/identity.py`) works through
`SqlIdentityRepository` (`app/storage/identity.py`); the container builds it, and only plans (below) use it
([security](security.md#accounts-not-used-for-access-yet)). `app/services/identity_inventory.py` is the read-only report
on the ids in existing data, with its queries in `app/storage/inventory.py`
([deployment](deployment.md#identity-inventory)).

### Plans and usage

Off unless `TA_PLANS_ENABLED` ([rules and limits](configuration.md#plans-and-monthly-allowances)). `PlanService`
(`app/services/plans.py`) is the one place that decides who pays (`charge`), which plan they have and what it allows;
the services ask it, never the routes or a request body.

- **Catalogue**: `config/plans.toml`, validated at startup (`PlanCatalog`, `app/schemas/plans.py`).
- **Subscription** (revision `0011_plans_and_usage`): `subscriptions` holds each account's plan and who set it,
  `subscription_changes` the history. There is no price, invoice or payment state. A payment provider's adapter would
  keep its own state and call `PlanService.set_plan`, as the operator's command does.
- **Who pays**: `charge` looks the learner's goal up in `assignment_learners`. With an active assignment of a class whose
  roster has the learner (`SqlClassRepository.member`, the same check as every roster read), the payer is the class's
  teacher; otherwise the person who asked. A task keeps the payer it was counted under while it runs.
- **Assigned lessons**: every student's version is a `usage_events` row of its own. It points to one `class_lesson` row
  (`credit_id`) that holds the single place, taken with the first version. If that one fails, the next takes it over, and it is
  given back only when none is left.
  Versions that joined spend against `copies:{user_id}:{YYYY-MM}` instead of the account's scope.
- **Fair use**: `student:{id}:{YYYY-MM}` counters, raised in the same transaction as the account's. The id is a hash of
  the workspace and the learner (`student_ref`).
- **Lessons and actions**: one `usage_events` row each, `held`, then `used` or `released`. Its id is derived from the
  account, the kind and the work's own id, so a repeated request finds it. Taking a place is one transaction: the event
  is inserted, then `spend_counters` is raised only if the limit allows it, so parallel requests cannot pass it.
- **Speech, searches, tokens and cost**: the spend ledger gets one more scope, `account:{user_id}:{YYYY-MM}`. Every
  provider attempt is reserved against it in the same transaction as the run's own budget.
- **Recovery**: a lesson's place is settled from its task's stored outcome. `reconcile` does it for work whose process
  died, before an account is refused and in every sweep.
- **Features**: `require_feature` refuses what the plan does not include (`PlanFeatureUnavailable`, 403). No route
  calls it yet, because no feature that only Pro has exists yet.

## Learner data deletion

MVP item 9 ([privacy](privacy.md)). `LearnerDeletionService` (`app/services/learner_deletion.py`) deletes a
learner's rows through `SqlLearnerDataRepository` (`app/storage/repositories.py`), queueing their stored objects in
`object_deletions` in the same transaction, then deletes the objects after the commit (`purge`), each under its
object lock with the references re-checked; one the store refuses stays queued for the sweeper (`purge_due`). It
refuses while a job, a task lease or a cycle drive is live. Requests that write for a learner run under
`learner_writes(learner_id, task_id)` (`app/schemas/lease.py`): each repository write takes the learner's id lock
(shared; the deletion's is exclusive) and checks and locks the task and learner rows first (`_guard`), in the
deletion's lock order. A content-addressed object is held (`object_holds`) under its object lock (`_lock_object`, a
PostgreSQL advisory lock) before it is put or reused, and its artifact row is added under that lock only once the
object is there. Every table is listed in `ERASED_TABLES` or `KEPT_TABLES` (a unit test checks they cover the schema). The
student app's Progress page has the "Delete my data" card; `/app/privacy.html` is the privacy notice.

## Not in this release

Learned mastery models (BKT / IRT) and FSRS-style scheduling (the updater and scheduler are replaceable), courses
beyond the Spanish A1 to B1 pilot and a course authoring UI, real image-search providers, video generation providers other than MiniMax, AI avatars, web scraping, vector retrieval and embeddings, advanced slide
design, animations, cloud rendering, coding exercises and VS Code integration, overrides of grades that already counted
(only UNCERTAIN grades can be overridden), deployment. The provider and
tool interfaces they plug into already exist.
