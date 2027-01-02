# Deployment

MVP item 8: how the single-teacher pilot runs. One image, run as four processes, on PostgreSQL and an S3-compatible
bucket, behind an identity gateway, with secrets from files and spending capped per day and at every vendor.

```
browser ──> login proxy (optional) ──> identity gateway ──> API ──┐
                                        (verifies the IdP's       ├──> PostgreSQL (schema under migrations)
                                         token, signs identity)   ├──> S3 bucket (artifacts)
                                      worker (lessons, cycles) ───┘
```

## The image

`Dockerfile` builds one image (Python 3.11, FFmpeg, DejaVu fonts, a non-root user). Its commands
(`deploy/entrypoint.sh`):

| Command | Runs |
|---|---|
| `api` | the HTTP API, port 8000 (`uvicorn app.api.main:app`) |
| `worker` | the task worker (`python -m app.services.worker`); one per pilot |
| `gateway` | the identity gateway, port 8080 (`uvicorn app.gateway.main:app`); the only published port |
| `migrate` | the schema to the newest revision, then exit (`python -m app.storage.migrate upgrade`) |
| `check` | the deployment check, then exit (`python -m app.services.deployment check --connect`) |
| `create-bucket` | create `TA_S3_BUCKET` if it does not exist, then exit (for a self-hosted store) |

`deploy/compose.yaml` is a complete pilot on one machine (PostgreSQL and an S3-compatible store, RustFS, beside the app). CI's `deploy` job
builds the image, starts that stack and runs `deploy/smoke.py` through the gateway. A hosted pilot uses the same
image with managed PostgreSQL and a managed bucket.

Release order: build the image, run `migrate`, run `check`, then replace `api`, `worker` and `gateway`.

### Upgrading to assignment teaching languages (PR 111)

**Never run versions from before and after this change at the same time once an assignment with a teaching language
may exist.** The older version refuses the stored field: the class's assignment list, the learners' assignments,
changes to the assigned goal and joining the class all answer 500. An older API or worker that makes or finishes a
lesson for such an assignment teaches it in the learner's profile language, or in a mix, without any error. The usual
release order above replaces the services one by one, so for this upgrade use this one instead:

1. Back up the database and build the new image.
2. Stop the old gateway, so nobody can create an assignment.
3. Stop every old API instance.
4. Stop every old worker.
5. Run `migrate` and `check` as usual (this change adds no migration), then start the new API and worker.
6. Verify before letting teachers in: the API is healthy, the worker is running, and an existing class and assignment
   still load. Do not create an assignment yet: until one exists, going back to the old version is still safe.
7. Start the new gateway.

**Do not roll back after the first new assignment.** The form always sends a language, so an English assignment counts
too. From then on, fix problems with a new release (a forward fix). An older version does not change or delete the
stored assignments, so the fixed release reads them again; lessons the older version made meanwhile stay as written.
Assignments without a teaching language are stored as before and both versions read them.

With narration on, `GOOGLE_TTS_VOICES` (with OpenAI speech: `TTS_LANGUAGES`) must cover both English and Spanish, and `TA_AUDIO_LANGUAGE` must stay unset, or
every lesson is narrated in that one language.

## The production profile

`TA_DEPLOYMENT=production` makes the API and the worker refuse to start unless every deployment check passes; the
error names each problem. `check` prints the same list (and, with `--connect`, also reaches the database and the
bucket). The checks:

| Check | Setting |
|---|---|
| PostgreSQL, not SQLite | `TA_DATABASE_URL=postgresql+psycopg://...` |
| Schema under migrations | `TA_DATABASE_SCHEMA=migrations` (the default in production) |
| The S3 object store | `TA_OBJECT_STORE=s3` and `TA_S3_*` |
| The signed gateway identity | `TA_AUTH_MODE=gateway`, `TA_AUTH_GATEWAY_SECRET` of 32 characters or more |
| The worker is its own process | `TA_WORKER_EMBEDDED=false` |
| The sweeper runs | `TA_WORKER_SWEEP_SECONDS` above 0 (default 60), or `0` with `TA_SWEEP_EXTERNAL=true` and cron running `--sweep` ([The sweeper](#the-sweeper)) |
| Daily caps on, per learner and overall | `TA_BUDGET_{LEARNER,GLOBAL}_DAILY_MAX_LLM_REQUESTS` and `..._MAX_LLM_TOKENS`, or `..._MAX_COST_USD` with LLM pricing configured |
| A hard cap at every real vendor in use | `TA_VENDOR_CAPS=openai=200,tavily=30` (USD per month) |

Vendor caps are set by the operator in each vendor's console (OpenAI, Anthropic, Tavily, MiniMax usage limits); the
application cannot set them. `TA_VENDOR_CAPS` records what was set, and a deployment whose configuration can call a
real vendor (any capability's provider or fallback, or a per-role LLM route) without a declared cap does not start.
On the offline mock providers there is no vendor and nothing to declare.

## Database and migrations

The schema is versioned with Alembic (`app/storage/migrations/`). Revision `0001_baseline` is the schema of MVP items
1 to 7; `0002_object_holds` adds the object holds and the object-deletion queue of the learner data deletion (MVP
item 9); `0003_teacher_review` adds `classes.lesson_approval` (off) and the `lesson_releases` and `grade_overrides`
tables of teacher review (Important item 2); `0004_class_assignments` adds the `class_assignments` and
`assignment_learners` tables of class assignments (Important item 3; nothing to backfill: existing goals are not
assigned); `0005_teaching_turn_lease` adds the two nullable teaching-turn lease columns to `teaching_sessions`
(issue #66 PR 1; nothing to backfill: no session holds a lease); `0009_identity_foundation` adds the six account
tables, empty (no existing table is changed and nobody gets an account). `python -m app.storage.migrate`:

- `upgrade`: an empty database gets the whole schema; a database at an older revision is upgraded; a database that
  an earlier version made with `create_all` (no `alembic_version` table) is adopted: the tables and the columns of
  `ADDED_COLUMNS` it lacks are added, the result is compared with the baseline, and only an exact match is stamped
  (any other difference is listed and nothing is stamped).
- `check`: exit 1 unless the database is at the newest revision.
- `current`: the database's revision and the newest one.
- `step-back --to REVISION [--drop-empty-tables]`: before a rollback of the application (see below).

In `migrations` mode the API and the worker never create or alter tables; on a database that is not at the newest
revision they refuse to start. Development keeps `create` mode (tables made on startup). A schema change ships as a
new revision (`alembic revision --autogenerate` against a database at head, reviewed); the unit and PostgreSQL tests
fail when the ORM and the migrated schema differ.

Backups are the managed database's (point-in-time recovery); restore into a new database and run `check`.

### Rolling back revision 0009

A version starts only on a database at exactly its own newest revision, so the version before 0009 refuses to start
once `migrate` has run, although the new tables do not matter to it. Between `migrate` and the replacement of `api` and
`worker`, the old processes keep running but would not restart. To go back:

1. Stop the new `api` and `worker`.
2. With the **new** image (the old one does not know revision 0009), against the same database:
   `python -m app.storage.migrate step-back --to 0008_spend_idempotency_index`. It moves the version marker in one
   transaction and changes no table and no row.
3. Start the previous version of `api` and `worker`; its `check` passes.

Going forward again is the normal release: `upgrade` finds the account tables and keeps them with their rows.
`--drop-empty-tables` also removes the six tables, and is refused, with nothing changed, while any of them holds a row;
it is never needed for the rollback. `step-back` refuses to pass a revision that does not declare itself `additive`
(all before 0009): those need a backup or a fix forward. It never touches a learning table.

### Identity inventory

`python -m app.services.identity_inventory [--json] [--show-ids]` reports who the existing data names: the user,
teacher and learner ids per table, how learners relate to classes and tenants, and the ambiguous cases. Review it before
any stored record is linked to an account; the command links and guesses nothing. It reads in a transaction the
database itself keeps read-only (PostgreSQL: `READ ONLY`, one snapshot; SQLite: the file is opened read-only) and also
runs on a database that is not at revision 0009 yet, so it can run before the release. On a large database, run it at a
quiet time: it reads whole tables. Ids found only in the spend ledger, which is kept when a learner is deleted,
are counted apart. It prints counts only; `--show-ids` adds the tenants and the ids of the ambiguous
cases, which may be personal data (an id can be an email address), so do not share that output. Exit codes: 0 done,
2 configuration or not this application's database, 3 the database could not be read.

## Object storage

`TA_OBJECT_STORE=s3` stores artifact bytes in a bucket, through `app/providers/storage/s3.py` (AWS Signature
Version 4 over httpx, no SDK). Objects are recorded as store-relative URIs, `object:<key>`, so a row resolves on
any machine and the bucket and prefix can change by copying keys. Rows written before this release hold absolute
`file://` URIs; the filesystem store still reads them under its root.

| Variable | Meaning |
|---|---|
| `TA_S3_BUCKET` | the bucket (it must exist) |
| `TA_S3_REGION` | default `us-east-1` |
| `TA_S3_ENDPOINT_URL` | unset for AWS; the endpoint of MinIO, R2 and the like |
| `TA_S3_PREFIX` | an optional key prefix inside the bucket |
| `TA_S3_PATH_STYLE` | unset: path style for a custom endpoint, virtual-hosted for AWS |
| `TA_S3_ALLOW_HTTP` | plain http, only for a store on a private network |
| `TA_S3_ACCESS_KEY_ID`, `TA_S3_SECRET_ACCESS_KEY`, `TA_S3_SESSION_TOKEN` | the credentials (as secret files) |

New objects are written with `If-None-Match: *`, so an existing object is never replaced (the store needs
conditional writes: AWS S3, MinIO and RustFS have them). The bucket should block public access; the API is the only reader.
Instance-role credentials are not supported yet: use an access key scoped to the bucket.

## Identity

The API trusts only the gateway's HMAC-signed headers (`docs/security.md`). The gateway (`app/gateway/`) sits in
front of it and is the only thing published:

1. It takes the identity provider's token from `Authorization: Bearer` (API clients) or from the header a login
   proxy sets after the browser signs in (`X-Forwarded-Access-Token`, as oauth2-proxy sends it).
2. It verifies the token with the issuer's public keys (`TA_GATEWAY_JWKS_URL`, the issuer's discovery document, or a
   `TA_GATEWAY_JWKS_FILE`): an allowed asymmetric algorithm only (never `none` or HMAC), the issuer, the audience,
   and an unexpired `exp`. Without a valid token it answers 401 and the API is not called.
3. It drops what the client sent that is identity-shaped (`Authorization`, cookies, every `x-auth-*` header, the
   token headers, forwarding headers) and signs the verified identity over the method and the path.

| Variable | Default | Meaning |
|---|---|---|
| `TA_GATEWAY_UPSTREAM_URL` | `http://127.0.0.1:8000` | the API on the private network |
| `TA_GATEWAY_OIDC_ISSUER`, `TA_GATEWAY_OIDC_AUDIENCE` | | the IdP's issuer and the audience of its tokens |
| `TA_GATEWAY_ALGORITHMS` | `RS256,ES256` | allowed signature algorithms (asymmetric only) |
| `TA_GATEWAY_USER_CLAIM` | `sub` | the user id |
| `TA_GATEWAY_LEARNERS_CLAIM` | `ta_learners` | the learner scope (a guardian's children); absent: the user is their own learner (`TA_GATEWAY_SELF_LEARNER`) |
| `TA_GATEWAY_ROLES_CLAIM`, `TA_GATEWAY_ROLE_MAP` | `ta_roles`, `teacher=teacher,author=author` | IdP group or role values mapped to `teacher` and `author`; others are ignored |
| `TA_GATEWAY_TENANT_CLAIM` | unset | a tenant id |

For the pilot, create the teacher and the learners in the IdP (Google Workspace, Microsoft Entra ID, Auth0,
Keycloak, ...), put the teacher in a group mapped to `teacher`, and run a login proxy in front of the gateway for
the browser (for example oauth2-proxy with `--pass-access-token`, or `--set-authorization-header` with an ID token
whose audience is `TA_GATEWAY_OIDC_AUDIENCE`). The proxy must not forward a client-sent `X-Forwarded-Access-Token`;
the gateway verifies the token either way. Teachers' class access is decided by the API from the rosters; the IdP
only says who is a teacher.

## Secrets

Every secret can come from a file: `<NAME>_FILE=/run/secrets/<name>` sets `<NAME>` (`app/config/secrets.py`). This
is how Docker and Compose secrets, Kubernetes secrets and the cloud secret-store CSI drivers (or a Vault agent)
deliver them, so no secret is in the image, the compose file or the environment listing. The variables that may come
from files: `TA_AUTH_GATEWAY_SECRET`, `TA_DATABASE_URL`, `TA_S3_ACCESS_KEY_ID`, `TA_S3_SECRET_ACCESS_KEY`,
`TA_S3_SESSION_TOKEN` and the provider keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `TTS_API_KEY`, `IMAGE_API_KEY`,
`SEARCH_API_KEY`, `TAVILY_API_KEY`, `VIDEO_GENERATION_API_KEY`, `MINIMAX_API_KEY`, `GOOGLE_TTS_CREDENTIALS`). Setting a variable both ways,
an empty or unreadable file, and a misspelt secret file variable stop the process.

`deploy/compose.yaml` reads them from `deploy/secrets/` (git-ignored): `database_url`, `postgres_password`,
`s3_access_key_id`, `s3_secret_access_key`, `gateway_secret` (the same file for the API and the gateway).
The gateway, the only published service, gets `gateway_secret` alone: it holds no database or object-store
credential. A static key set for it (`TA_GATEWAY_JWKS_FILE=/run/ta-config/jwks.json`) goes in `deploy/gateway/`
(git-ignored), mounted read-only; it is public key material, never a secret file.

## Learner data and privacy

Learners delete their own data from the student app (`DELETE /learners/{id}`): the rows go from PostgreSQL and the
objects from the bucket, while the spend ledger stays so the daily caps hold. The privacy notice
(`/app/privacy.html`) is part of the image; read it against the deployment and change it where it differs (who runs
the service and a contact, the vendors, backup retention) before going live. Database backups and bucket object
versions are not reached by a deletion. See [privacy](privacy.md).

## Live smoke run

The `live-smoke` workflow (`.github/workflows/live-smoke.yml`, MVP item 10) proves the deployed stack on the real
providers: one lesson queued through the gateway and run by the worker on OpenAI (LLM, images), Google
(speech) and Tavily (search) to an MP4 that plays (read from the bucket and probed with ffprobe; the API lists it but never serves a
VIDEO's bytes to a learner, since it is rendered from a deck that can hold answer slides, and the run checks that
refusal and that a servable image is served), one teaching-session answer graded, then the learner's data
deleted. It runs `deploy/live_smoke.py`, which reuses `deploy/smoke.py`'s identity provider and checks.

**The teacher's approval.** Before the lesson is requested, a teacher creates a class, turns on lesson approval, and
the learner joins it with its code. The teacher then assigns one course topic to the class
(`POST /classes/{id}/assignments`: `greetings and introductions`, the first unit of `spanish-a1-b1`, after checking
`GET /courses` lists it; the mock rehearsal, which loads no course, assigns a demo topic), another teacher gets 404 on
the class's assignments, and the learner must see the assignment (`GET /learners/{id}/assignments`, `NOT_STARTED`)
before asking for the lesson. The lesson is requested on that same topic. `POST /tasks` names no goal or assignment;
the lesson's plan resolves, per topic, to the learner's active goal covering it, which is the goal the assignment
made, but the lesson is **not linked to the assignment record**: nothing records it against the assignment or
updates the assignment's progress (the report's `assignment.linked_to_lesson` is `false`; the fully linked path, a
learning cycle, would let the curriculum choose the next action and add paid calls).
The one lesson is then held: the learner's reading, its images and a teaching
session answer 409. The class's teacher lists it (`GET /classes/{id}/lessons?status=PENDING`), previews it, fetches
its images (one the content policy withholds answers 404 to everyone and is counted, not fetched) and approves it
(`POST .../approve`), all through the gateway with the teacher's token; another teacher
gets 404 and the learner cannot preview. A reject after the approval is a 409 (the decision is final). Only then
does the learner read the lesson, start the session and fetch an image. It is the same lesson throughout: the
class setup and the review make no paid call (the run counts the ledger's attempts before and after each, and fails
if they changed), so the run's spend is that of the lesson and the graded answer, as before. Afterwards the
learner's progress and the class dashboard must show the lesson. The approval is the teacher route under the
run's own teacher identity, not a person: the person's decision is the human review below.

**The human review.** The repository is public, so a workflow artifact can be downloaded by anyone signed in to
GitHub; the lesson is therefore kept *sealed*. The teacher's preview, the learner's reading after approval, the
release decision (without the learner's id or name), the images as the teacher fetched them and a `REVIEW.md` (the
lesson as text, the stage times, the lesson's cost and a blank scoring rubric) are zipped and encrypted to the
reviewer's RSA public key (`REVIEW_PUBLIC_KEY`, a `staging` variable: AES-256-GCM, key wrapped with RSA-OAEP
SHA-256; `deploy/review_bundle.py`). The plaintext is scanned for the provider keys and never written on the runner.
The workflow uploads `live-smoke-review.enc.json` as the `live-smoke-review` artifact, kept 14 days; it is written
right after the approval, so a later failure still keeps it. The reviewer, on their own machine:

    openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out ~/review.pem   # once; keep it there
    openssl pkey -in ~/review.pem -pubout                                            # paste as REVIEW_PUBLIC_KEY
    pip install "cryptography>=42"
    python deploy/review_bundle.py open live-smoke-review.enc.json --private-key ~/review.pem --out ./review

then scores `review/REVIEW.md`, records the result, deletes the `review` folder (the only plaintext copy) and, if it
is no longer needed, the artifact from the run's page (it expires by itself after 14 days). Everything else of the
run (the class, the learner, the lesson in the database and the bucket) is deleted with the stack at the end of the
run, as before.

**The report.** `live-smoke-report.json` (public, ids and numbers only) gives each stage's start, end and duration
(`stages`: `stack`, `stack_ready`, `class_setup`, `generation`, `review`, `grade`), the lesson task's time from its
request to its completion, queue and diagnostic answers included (`generation_server_seconds`), and `lesson_cost` from the ledger: the lesson task's attempts outside any
session (`generation`) and its teaching session's (`teaching_session`), each split into `measured_usd` (from the
usage the provider returned, at the configured prices, or a cost the provider reported) and `estimate_usd` (charged
at the pre-send reservation because no usable usage came back). Neither is the vendor's invoice; compare it with
the OpenAI and Tavily usage pages by hand.

**When it runs.** Only when started by hand (Actions, `live-smoke`, Run workflow, branch `main`), with the input
`max_cost_usd` (default `1.00`, at most `5.00`). Its job runs only on `main` and inside the `staging` environment; it
has no push, pull-request or schedule trigger and is not a required check.

**The temporary stack.** The image is built from the dispatched commit and `deploy/compose.yaml` plus
`deploy/compose.live.yaml` start on the GitHub-hosted runner under the compose project `ta-live`, with
`TA_DEPLOYMENT=production`: PostgreSQL, the S3-compatible store, the migration, the API, the worker and the gateway.
Only the gateway is published, on the runner. Nothing is created outside the runner, and the runner is discarded
after the job.

**The ceiling.** `TA_BUDGET_TOTAL_MAX_COST_USD=max_cost_usd` (see [production](production.md#the-run-wide-cap)): every
paid call of the run is reserved against that one cap before it is sent, and refused when it would pass it; the task,
session, grading and daily USD budgets are set to the same amount, and the unit limits are small (one generated image,
no image search, no generated video). Afterwards the script reads the ledger in PostgreSQL directly and fails unless
the run's total is at or under the ceiling, nothing is left reserved, every paid attempt was charged to the cap and
none was unpriced. The report (`live-smoke-report.json`, a workflow artifact) gives the total and the cost by
capability and source.

**The keys.** They come only from the `staging` environment's secrets, are written to `deploy/secrets/` in a step
that never prints them, and reach the API and the worker as secret files (`OPENAI_API_KEY_FILE`,
`TAVILY_API_KEY_FILE`), never as environment variables; the gateway gets none. The run scans every service's logs, a
dump of the whole database, every object in the bucket, every API answer it received and its own report for each key
(as is, base64 and URL-encoded) before and after the deletion; a hit fails the run naming only the variable and the
place. Failure output is redacted (`***`), and a report holding a key is never written.

**Cleanup.** The learner's data is deleted through the API, then `docker compose down -v --remove-orphans` (with a
by-label fallback) and the key files and generated key set are removed, on success, failure, the script's own
30-minute deadline and SIGINT or SIGTERM (a cancelled run; a further signal during the cleanup does not stop it).
The step's 35-minute timeout is under the job's 45, and `if: always()` steps repeat the teardown
(`live_smoke.py teardown`) and fail the job if any container, volume or network of `ta-live`, or a key file, is left
(`live_smoke.py verify-clean`). Both leave the sealed review bundle, which holds no key and opens only for the
reviewer, for the upload step that follows them.

**The rehearsal.** The required `deploy` job runs the same script with `--mock`: the offline mock providers, fake
values in the key files (no real credential is reachable from that job), the mock TTS, images and search priced,
and the same cap, scans and cleanup, the teacher's approval and a sealed bundle it opens again with its own
throwaway key; then once more with `--fail-after review`, which must fail and leave nothing but the sealed bundle.
`tests/e2e/test_live_smoke_flow.py` runs the same script in process against the API on every test run.

### The Spanish assignment run

`--assignment-language es` (the workflow's `assignment_language: es`) proves an assignment taught in Spanish instead of
the usual lesson. The learner's profile says English, so any fallback shows. A teacher assigns `nouns and articles` in
Spanish; a learning cycle makes that assignment's lesson (not `POST /tasks`), and the learner answers its diagnostic;
the teacher previews and approves it as above; in tutoring the learner gives a wrong answer, asks for a hint, asks
something the lesson does not cover and then finishes; one evaluation answer is wrong on purpose and must not be graded
`CORRECT` (if every question lists choices, the learner may have to guess: the review sheet says so). The run fails
unless the assignment, the cycle and the reading all say `es`. Its stack is the same temporary one: it upgrades and
touches no existing deployment, and it is thrown away with its Spanish assignment, so the rule against rolling back past
the first such assignment does not apply to it. It does apply to every lasting deployment.

**The rehearsal pays nobody.** CI's `deploy` job and `tests/e2e/test_live_smoke_flow.py` run it with `--mock`: mock
providers, fake keys, and a failure unless the ledger names no provider but `mock` (`spend.providers` in the report).

**The paid run needs a person's approval each time, and is capped at 2.00 USD.** Do not start it before the
upgrade instructions for assignment teaching languages (PR 112), the Spanish answer check (PR 114) and the video check
for short slides (PR 115) are on `main` with green CI. Then, in Actions, `live-smoke`, Run workflow, branch `main`:

1. `max_cost_usd`: `2.00` (more is refused), `assignment_language`: `es`.
2. `approve_paid_run`: `APPROVE PAID SPANISH RUN`. Without the exact phrase nothing starts (exit code 2, before the keys
   are written). An approval covers one run: a re-run of it is refused. Make the owner a required reviewer of the
   `staging` environment for a second gate.

The workflow and the script (`SPANISH_CEILING_USD`) both refuse a higher ceiling. The script passes it to the API and
the worker as `TA_BUDGET_TOTAL_MAX_COST_USD`; the deployment check, with the same configuration, must name it. The
application reserves each call's highest cost against it before sending and refuses one that would pass it. A run the
cap stops has failed: report it, do not raise the cap or start it again. The amounts come from the configured prices, so
check those ("Prices" below) before the run.

**Checking the result.**

1. The run is green, with `live smoke: torn down` and `live smoke: clean` in its last steps.
2. `live-smoke-report.json`: `status` is `PASSED`, `languages` is `es` for `assignment`, `cycle` and `reading` and `en`
   for `profile`, `spend.total_usd` is at most `2.00`, `spend.entries_still_reserved` is `0`, `leaks` and
   `cleanup_errors` are empty. `evaluation` holds the outcome of each answer and of the wrong one; `UNCERTAIN` means the
   grader was not sure enough, which the reviewer judges.
3. Open `live-smoke-review` as in "The human review" and read `REVIEW.md` (the lesson) and `SPANISH_REVIEW.md` (the
   tutoring, the evaluation and what to judge: good Spanish, and no hint that gives an answer away). The script checks
   the language setting, not the writing: the run is a pass only once a person has read both.
4. Compare the cost with the OpenAI and Tavily usage pages.

**Setting up `staging` (once, by the repository owner):** Settings, Environments, New environment `staging`;
deployment branches: `main` only (a required reviewer is optional). Secrets: `OPENAI_API_KEY`, `TAVILY_API_KEY`
and `GOOGLE_TTS_CREDENTIALS` (see "Setting up Google speech").
Variables: the models and billing parameters, their prices (below; for a GPT image model that includes
`IMAGE_OUTPUT_PRICE_PER_MTOK`), `TA_VENDOR_CAPS` (for example `openai=20,tavily=10,google=5`; the hard caps
set in each vendor's console) and `REVIEW_PUBLIC_KEY` (the reviewer's RSA public key, PEM, at least 3072 bits; see "The human
review"). A missing or invalid price, model, parameter, vendor
cap or review key stops the run before anything starts (exit code 2), and a combination the prices cannot bound
stops the API and the worker at startup (`check` names it).

**Setting up Google speech (once, by the owner of the Google account).** Use a Google Cloud project that holds nothing
else, with billing on. In Cloud Shell, with your own project id:

```bash
PROJECT=<your-project-id>
gcloud config set project "$PROJECT"
gcloud services enable texttospeech.googleapis.com
gcloud iam service-accounts create teaching-agent-tts --display-name="teaching_agent speech"
gcloud iam service-accounts keys create tts-key.json \
  --iam-account="teaching-agent-tts@$PROJECT.iam.gserviceaccount.com"
```

- **Role: none.** Google documents no role for speech with Standard voices, and the application names no other project
  for quota, so give the account no role. If the health check below answers 403 naming `serviceusage.services.use`,
  give it only `roles/serviceusage.serviceUsageConsumer` on this project. Never Owner, Editor or a Vertex AI role.
- If creating the key is refused, an organization policy (`iam.disableServiceAccountKeyCreation`) forbids keys. Ask the
  organization's administrator for an exception for this project only.
- Store the key with `gh secret set GOOGLE_TTS_CREDENTIALS --env staging --repo <owner>/<repo> < tts-key.json`, or paste
  the whole file into the environment's secret, then delete `tts-key.json`. It goes in no variable, chat, issue or
  commit. To replace it: create a second key, update the secret, then delete the old key in the Google console.
- In the Google console, lower the API's requests-per-minute quota (APIs & Services, Cloud Text-to-Speech API, Quotas)
  and add a budget alert (Billing, Budgets). An alert only sends a message; it stops nothing.
- Set the variables `TTS_PROVIDER=google`, `GOOGLE_TTS_PRICE_PER_MCHAR=4` (after checking Google's price list),
  `GOOGLE_TTS_VOICES=es-ES-Standard-E,es-ES-Standard-F,es-ES-Standard-G,es-ES-Standard-H,en-US-Standard-C`, and add
  `google=<USD per month>` to `TA_VENDOR_CAPS`. A production deployment uses the same names, with the key as the secret
  file that `GOOGLE_TTS_CREDENTIALS_FILE` names.

**Speech health check.** `python -m app.services.deployment check --connect` (the image's `check` command) signs in to
Google and looks for every configured voice. It lists voices, which Google does not bill, and speaks nothing. A wrong
key, an API that is off or a voice that Google does not have is reported as `UNREACHABLE: Google speech: ...`.

**Prices.** Every price is USD, copied from the vendor's own price list for exactly the model and parameters below
(OpenAI: https://developers.openai.com/api/docs/pricing and each model's page under
https://developers.openai.com/api/docs/models, at least the Standard rates, not Batch or Flex: the run calls the
synchronous APIs; Tavily: https://docs.tavily.com/documentation/api-credits), at or above it; the repository holds
no rates. Which OpenAI tier a request is actually billed at is not confirmed (see "Which pricing tier is billed"
below), so where a model lists more than one synchronous rate that could apply to a request naming no tier (as
the image model below does), configure the higher one; the run does not request a tier that must be named
explicitly, such as Priority. Check https://developers.openai.com/api/docs/deprecations first: a model past its
shutdown date fails on its first request.

| Variable | Unit | What it prices |
|---|---|---|
| `LLM_MODEL` | | The OpenAI chat model (base name, e.g. as listed; dated snapshots in replies are priced as it) |
| `LLM_INPUT_PRICE_PER_MTOK` / `LLM_OUTPUT_PRICE_PER_MTOK` | USD per 1M tokens | `LLM_MODEL`'s input (cached input is charged at this price too) and output tokens |
| `TTS_PROVIDER` | | `google`. Any other value stops the run: OpenAI ends every speech model it could use on 2027-01-06 |
| `GOOGLE_TTS_VOICES` | | Standard voices, at least one Spanish and one English |
| `GOOGLE_TTS_PRICE_PER_MCHAR` | USD per 1M characters | The price of a Standard voice |
| `IMAGE_MODEL`, `IMAGE_QUALITY`, `IMAGE_SIZE` | | A `gpt-image*` model at `low`/`medium`/`high` and `1024x1024`/`1536x1024`/`1024x1536`, or `dall-e-3` at `standard`/`hd` and its sizes; every image is generated at that quality and size |
| `IMAGE_PRICE_PER_IMAGE` | USD per image | DALL·E: the listed price of one image at `IMAGE_QUALITY` and `IMAGE_SIZE`. GPT image models: the **pre-call reservation** for one image's output tokens, an estimate (OpenAI does not publish the output tokens per image of every model); the image is then charged from its reported tokens, and the run fails if any image cost more than this |
| `IMAGE_INPUT_PRICE_PER_MTOK` | USD per 1M tokens | GPT image models only: the prompt's text input tokens (at least the Standard rate; the billed tier is unconfirmed) |
| `IMAGE_OUTPUT_PRICE_PER_MTOK` | USD per 1M tokens | GPT image models only: the image output tokens (at least the Standard rate, not Batch: the run calls the synchronous API; the billed tier is unconfirmed) |
| `SEARCH_PRICE_PER_REQUEST` | USD per request | The price of one Tavily credit (the run pins `SEARCH_DEPTH=basic`, one credit per search) |

Set `GOOGLE_TTS_VOICES`, `IMAGE_MODEL`, `IMAGE_QUALITY` and `IMAGE_SIZE` before the prices, and price those exact values.

**Which pricing tier is billed is unconfirmed.** The application sends no `service_tier` (or any other tier)
parameter on its chat or image requests; the image generation response does not expose the billed tier, and the
application reads no tier field from chat responses. The configured prices are therefore an accounting
assumption, not a verified billed rate:

- Image model: OpenAI's pricing page shows two rate pairs for `gpt-image-2.6-sunburst` (as read on 2026-12-01,
  per 1M tokens, text input / image output): $5.00 / $30.00 under "Speed" and $2.50 / $15.00 under "Standard", and
  does not say which applies to a request that names no tier. The configuration uses the higher pair, $5.00 /
  $30.00, as the conservative choice; it is not known to be the Standard rate or the rate actually billed.
- Chat model: the configured `LLM_MODEL` prices (for example $0.40 / $1.60 per 1M input / output tokens for
  `gpt-4.1-mini`) are the accounting assumption for that model. Omitting `service_tier` is not taken here as proof
  of Standard billing; no source checked for this repository states which tier an untiered request is billed at.

Compare the run's report with the OpenAI usage dashboard after a run; if the dashboard shows a higher rate than
the one configured, raise the configured price to it.

The run may send at most 8,000 characters to the speech provider, retries included
(`TA_BUDGET_TOTAL_MAX_TTS_CHARACTERS`, set by the script; the report's `spend.speech`).

The run also caps its image-generation attempts at 6 (`TA_BUDGET_TOTAL_MAX_GENERATED_IMAGES`, set by the script),
reserved before each like the dollar ceiling. The report's `spend.images` lists each settled image's reservation,
charge, reported output tokens and cost source; the run fails when an image cost more than its reservation
(`overruns`), came back without usable usage (`usage_missing`), or was sent and never answered (`unknown`: charged
its reservation, its real cost not known), and a live run fails when no image reported its output tokens at all
(`with_output_tokens`), since then the reservation was never checked against real usage. The ceiling bounds the
application's own
accounting: the calls in flight when an overrun is settled were already sent, so the total can end above the
ceiling by their overruns, and the spending limit set in the OpenAI project's console (which `TA_VENDOR_CAPS` only
records) remains the backstop for the vendor's actual charges.

**How a GPT image is charged, with an example.** The application charges each generated image
(`app/providers/managed.py`, `ManagedImageGenerationProvider`):

    reserved = IMAGE_PRICE_PER_IMAGE + (prompt UTF-8 bytes + 16) × IMAGE_INPUT_PRICE_PER_MTOK / 1,000,000   # before sending
    measured = output_tokens × IMAGE_OUTPUT_PRICE_PER_MTOK / 1,000,000
             + input_tokens  × IMAGE_INPUT_PRICE_PER_MTOK  / 1,000,000                                       # from the reported usage
    charged  = max(reserved, measured)

`IMAGE_INPUT_PRICE_PER_MTOK` is the model's **text** input rate (generation sends no input image, so the image input
rate does not apply), and `IMAGE_OUTPUT_PRICE_PER_MTOK` its **image output** rate. `IMAGE_PRICE_PER_IMAGE` is not a
price OpenAI lists for token-billed models: it is how much output one image may cost before the run counts it as an
overrun, so set it from an expected number of output tokens with a margin:
`IMAGE_PRICE_PER_IMAGE = output tokens per image × IMAGE_OUTPUT_PRICE_PER_MTOK / 1,000,000`.

For example, the conservative higher pair configured for `gpt-image-2.6-sunburst` (per 1M tokens, as read on
2026-12-01; the billed tier is unconfirmed, see above) is text input $5.00 and image output $30.00; OpenAI publishes
no output-token count per image for it. With `IMAGE_QUALITY=low`, `IMAGE_SIZE=1024x1024`, the variables would be
`IMAGE_INPUT_PRICE_PER_MTOK=5.00`, `IMAGE_OUTPUT_PRICE_PER_MTOK=30.00` and, as a pre-call reservation estimate (not
a verified image price), `IMAGE_PRICE_PER_IMAGE=0.06` (room for 2,000 output tokens at $30.00). A 1,500-byte prompt
then reserves 0.06 + 1,516 × 5 / 1,000,000 ≈ $0.0676; an image reporting 40 input and 1,000 output tokens measures
$0.0302 and is charged the $0.0676 reserved; one reporting 5,000 output tokens measures $0.1502, is charged that,
and fails the run as an overrun. These numbers are an example, not rates the repository keeps: re-read the model page before
setting them.

**After the first run, verify the reservation.** In the report, `spend.images.settled[].output_tokens` is what each
image actually reported. Compare it with the OpenAI usage dashboard for that hour, then set `IMAGE_PRICE_PER_IMAGE`
to the observed output tokens with a margin (e.g. ×1.5) at `IMAGE_OUTPUT_PRICE_PER_MTOK`. Until a run has reported
real output tokens for the configured model, quality and size, the per-image value is an estimate.

**Before the first paid run (checklist).** Everything below is set in the GitHub UI (Settings, Environments,
`staging`) and the vendors' consoles; nothing is pasted into chat, issues or logs, and no secret value is printed.

- Secrets present: `OPENAI_API_KEY`, `TAVILY_API_KEY`, `GOOGLE_TTS_CREDENTIALS` (and no repository-level
  secrets of the same names with other values). The OpenAI key's project can use `LLM_MODEL` and `IMAGE_MODEL`.
- Variables present: `LLM_MODEL`, `LLM_INPUT_PRICE_PER_MTOK`, `LLM_OUTPUT_PRICE_PER_MTOK`, `TTS_PROVIDER`,
  `GOOGLE_TTS_VOICES`, `GOOGLE_TTS_PRICE_PER_MCHAR`, `IMAGE_MODEL`, `IMAGE_QUALITY`, `IMAGE_SIZE`, `IMAGE_PRICE_PER_IMAGE`,
  `IMAGE_INPUT_PRICE_PER_MTOK`, `IMAGE_OUTPUT_PRICE_PER_MTOK`, `SEARCH_PRICE_PER_REQUEST`, `TA_VENDOR_CAPS`,
  `REVIEW_PUBLIC_KEY`; no model is past its shutdown date, and every price is the Standard rate or higher
  (the billed tier itself is unconfirmed; see "Which pricing tier is billed").
- `REVIEW_PUBLIC_KEY` made on the reviewer's own machine (see "The human review"); the private key kept there and
  backed up: without it the 14-day review artifact cannot be opened.
- A monthly spending limit set in the OpenAI project's console and a usage limit in Tavily's, low (e.g. a few times
  the run's ceiling) and recorded in `TA_VENDOR_CAPS`: the application's ceiling is not a guarantee about the
  vendor's invoice.
- The `staging` environment deploys from `main` only; `main`'s CI is green at the commit to run.
- One run, `max_cost_usd=1.00`, started by hand; exit code 2 means a configuration problem and nothing was spent.

## Progress streams

`GET /tasks/{id}/stream` and `GET /learning-cycles/{id}/stream` are long-lived `text/event-stream` responses
(docs/architecture.md, Progress streams). The gateway streams them as they come (it proxies every response
unbuffered). A login proxy, load balancer or ingress in front of the gateway must not buffer `text/event-stream`
either, and its read timeout must exceed the heartbeat (`TA_STREAM_HEARTBEAT_SECONDS`, 15 s): nginx honours the
API's `X-Accel-Buffering: no`; elsewhere turn response buffering off for these paths. The gateway's own read timeout
(`TA_GATEWAY_TIMEOUT_SECONDS`, 300 s) is well above the heartbeat. A stream asks the client to reconnect after
`TA_STREAM_MAX_SECONDS` (10 minutes), so a token that expires is checked again by the gateway on the next
connection. Open streams are capped per principal (`TA_STREAM_MAX_PER_PRINCIPAL`) and in total
(`TA_STREAM_MAX_STREAMS`), with 429 above either (see "Stream caps" below). `deploy/smoke.py` reads a task's stream
through the gateway to its end while the worker runs the lesson.

### Stream caps

On PostgreSQL both caps are counted across every API process (`SharedStreamSlots`, issue #66 PR 2; "Shared state"
below): each open stream holds a row in `stream_slots`, renewed every third of `TA_STREAM_SLOT_TTL_SECONDS` (60 s)
while it is open and deleted when it ends, reconnects or the client goes away. A stream of an API process that died
keeps its slot until the TTL runs out, then the slot is reusable. On SQLite (one process) they are counted in memory.

## Time and leases

Lease expiry, fencing, the sweeper, spend-reservation expiry and the daily budget's UTC day are judged by the
database's clock on PostgreSQL (`clock_timestamp()`, read in each decision's own transaction; docs/architecture.md,
"Time"), not by the clocks of the API and worker machines. Requirements and failure behaviour:

- **Clocks.** Keep every host NTP-synchronised anyway (log timestamps, `created_at`), but a drifting API or worker
  clock no longer lets two processes hold one lease, abandons a live reservation, or charges a call to the wrong day.
  The database host's clock is the one that counts: it must be NTP-synchronised and must not jump backwards (a managed
  PostgreSQL is). A backwards jump of the database clock lengthens every live lease by that amount; a forward jump
  ends leases early, which the fencing token makes safe (a stale holder's writes are refused) at the cost of the
  repeated work.
- **Database unreachable during a renew.** A task worker's or job's heartbeat that cannot reach the database keeps
  trying on its next beat; if the lease runs out meanwhile, the next holder takes over after expiry and every later
  write of the old holder is refused (`LeaseLost`, nothing stored). A teaching-turn holder whose renew fails tries again
  on its next beat; if its lease runs out and another request claims it, its turns are refused (`TurnLeaseLost`)
  and the request answers 409 `TeachingTurnBusy`; if nobody claimed it meanwhile, its turns are stored as usual
  (the turns' write is fenced by the lease token, which every claim replaces). A paid call made under a lease that
  was lost is still recorded in the spend ledger (settlement is never fenced).
- **Database unreachable when a decision is made.** No lease is claimed, no fenced write is made and no reservation
  (so no paid call) is made without reading the database's clock: those requests fail as any request does when the
  database is down.
- **SQLite** (development, one machine) keeps the process clock.

## Shared state

The provider rate limiter, the progress-stream caps and the research cache are shared by every API process and worker
on one PostgreSQL database (issue #66 PR 2; `app/storage/shared_state.py`, migration `0006_shared_state`). Time is the
database's (above, "Time and leases"). No Redis or other service is needed.

| Part | Where | When it cannot decide |
|---|---|---|
| Rate limiter: `<CAP>_REQUESTS_PER_MINUTE` (a 60 s window of admitted starts) and `<CAP>_MAX_CONCURRENCY` (slots held as leases of `TA_RATE_LIMIT_SLOT_TTL_SECONDS`, 30 s, renewed every third of it while the request runs) per capability and provider | `rate_limit_starts`, `rate_limit_slots` | **Fails closed** (D3): the request is not sent and nothing is reserved; it fails as `RateLimiterUnavailable` (retryable, so the task retries or goes `BLOCKED` like any provider outage), with `provider.request_failed` (`reason: rate_limiter_unavailable`) and the log line "provider rate limiter unavailable: no rate-limit decision could be made; the request is not sent". An admission waits at most 5 s on a lock or a statement. |
| Stream caps (`TA_STREAM_MAX_PER_PRINCIPAL`, `TA_STREAM_MAX_STREAMS`) | `stream_slots` (a hash of the principal and an expiry) | A stream that cannot get a decision is refused with `503`; a stream whose renew fails, or finds its slot gone, stops as on access loss (the client reconnects). |
| Research cache (`TA_RESEARCH_CACHE`): web search results per learner for 7 days | `research_cache` | A failed read is a miss (the search runs, rate-limited and budgeted); a failed write is not cached. |

A process that dies keeps its rate-limit slots and stream slots only until their TTL: the next admission deletes
expired rows before it counts, and the sweeper (`python -m app.services.worker --sweep`, and every
`TA_WORKER_SWEEP_SECONDS` in the worker) deletes the rest, with expired cache entries.

`TA_SHARED_STATE` chooses where the rate limiter and the stream caps are counted: `database` (the default on
PostgreSQL) or `memory` (the default on SQLite: each process counts its own). The research cache is always in the
database. Every process refuses to start with `memory` on PostgreSQL unless `TA_SINGLE_PROCESS=true` declares that it
is the only process using the database, with the worker embedded (`TA_WORKER_EMBEDDED=true`) and `WEB_CONCURRENCY` not
above 1; a production deployment (`TA_DEPLOYMENT=production`, an API and a worker) refuses `memory` always. The check
cannot see `uvicorn --workers` or a second process started by hand with the same declaration: do not declare
`TA_SINGLE_PROCESS` for those.

## The sweeper

The sweeper is required in production (issue #66, A5). GET routes write nothing (PR 3), so the writes they used to
make belong to the writers and to the sweeper: refreshing each learner's curricula (reviews falling due, mastery
decay, completion of a mastered goal with D11's time, the curriculum following its goal), reconciling active
learning cycles with their children, and publishing what a crash left in a cycle's events or a teaching session's
outbox. It also queues the recovery of tasks a killed worker left mid-run, fails exhausted jobs and deletes expired
shared-state rows ([Shared state](#shared-state)), and provider answers kept for a retry that is no longer needed
([Privacy](privacy.md)).

- **Coverage.** Curricula: every learner with a curriculum (so a curriculum whose goal was completed or cancelled by a
  writer that crashed before the curriculum followed it is repaired too). Cycles: every active one, and any with
  events a crash left. Outboxes: every teaching session with unpublished items.
- **Startup.** The worker sweeps every `TA_WORKER_SWEEP_SECONDS` (default 60). With `TA_DEPLOYMENT=production` the
  API and the worker refuse to start with `TA_WORKER_SWEEP_SECONDS=0` unless `TA_SWEEP_EXTERNAL=true` declares that
  cron runs `python -m app.services.worker --sweep` instead (for example every minute; one at a time is enough, and
  overlapping runs are harmless). `check` names the problem.
- **Bounded batches.** Each pass in the worker refreshes at most `TA_SWEEP_BATCH` (default 100) learners, reconciles
  as many cycles and publishes as many outboxes, continuing where the previous pass stopped (round robin), so a pass
  takes about the same time whatever the number of learners, and every learner is refreshed within
  ceil(N / `TA_SWEEP_BATCH`) intervals: with 1,000 learners, the defaults reach each one every 10 minutes. Raise the
  batch or shorten the interval for a tighter bound. `--sweep` walks every id, `TA_SWEEP_BATCH` at a time.
- **Idempotent.** Every action can repeat or run on several workers at once: events and artifacts have stable ids,
  writes are version-checked or fenced, objective transitions and `goal.completed` are reported once, and a goal's
  completion time is the evidence's, not the sweep's. A learner deleted during a pass is skipped.
- **Monitoring.** Each pass logs one line, `sweeper: learning pass: curricula: N done, F failed; cycles: ...;
  outboxes: ...`, at INFO, or at WARNING when anything failed; each failure is logged as a WARNING line with its
  kind and exception type (never a learner id, nor a message that could name one) and retried on the next pass.
  `--sweep` prints the same counts and exits 1 when anything in the learning sweep failed, 0 otherwise (an error of
  the task sweep itself ends it with a traceback, also non-zero; tasks left FAILED for a manual resume are counted,
  not an error): alert on a non-zero exit, or on WARNING lines from the worker.
- **Recovery.** Nothing to do by hand for a failure that clears (a database blip): the next pass retries every id.
  A failure that persists keeps its WARNING line and traceback until fixed; after the fix, the next pass (or a manual
  `python -m app.services.worker --sweep`) catches up on everything owed. A stopped worker leaves the work owed, not
  lost: it is done once the worker (or the cron sweep) runs again.

## Known limits

- One API replica (one Uvicorn process) and one worker, as piloted. Issue #66's multi-replica items are in place:
  database-time leases and the teaching-turn lease (PR 1), the shared rate limiter, stream caps and research cache
  (PR 2), and GET routes that write nothing with the required sweeper (PR 3).
- No metrics or alerting yet; `/health` and `check` are the readiness signals.
- The login proxy is the deployment's choice and is not part of the image.
- **One school only.** Do not onboard a second real school: see the open cross-school gap in
  [security](security.md#open-high-priority-learning-data-is-not-isolated-between-schools).
