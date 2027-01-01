# API security: authentication, learner ownership and learner-facing responses

```
External auth gateway (OIDC, SSO, sessions: whatever the deployment uses)
        |  signed identity headers
        v
API  ->  Authenticator  ->  Principal(user_id, learner_ids, roles, tenant_id)
        |
        v
Authorization boundary (app/api/authorization.py): owner of the resource, from stored data, in the principal's scope?
        |
        v
Application services  ->  runtime, agents, tools, providers (unchanged; they never see how the caller authenticated)
```

## Principal

Every protected route receives a `Principal` (`app/api/auth.py`):

| Field | Meaning |
|---|---|
| `user_id` | Who is calling. Recorded as the `user_id` of the tasks, curricula and learning cycles they start. Request bodies can no longer choose it (`user_id` in a body is accepted for compatibility and ignored). |
| `learner_ids` | The learner scope: the learners whose data this caller may read and change. A learner has their own id; a guardian may have several. A teacher does not need their class's learners here: rosters give read access (see Teachers, classes and rosters). |
| `roles` | Capabilities beyond the scope. `author`: may register assessment items (with their answer keys and rubrics) on lessons in scope. `teacher`: may create classes and read (never change) the data of the learners on their rosters. |
| `tenant_id` | Scopes classes: a class belongs to its creator's tenant, and rosters and join codes are matched within the caller's tenant only (no tenant matches only classes without one). It also decides which learner records the caller's learner ids name (see Schools are isolated by learner record). |

## Authentication

Every route except `GET /health` and the student web app's static files (`GET /app/`, below) requires an
authenticated principal. The routers are mounted behind the authentication dependency in `create_app`, so a new route
is protected unless it is deliberately added to the public router. There is **no anonymous mode**: a request without valid credentials gets `401` with
`{"error": "Unauthenticated", "detail": "authentication required"}` and `WWW-Authenticate: Bearer`, whatever the
reason (the reason is not disclosed).

`TA_AUTH_MODE` selects the authenticator:

| Mode | Use | Configuration |
|---|---|---|
| `gateway` (default) | Production | `TA_AUTH_GATEWAY_SECRET` (at least 32 characters, from the secret store), `TA_AUTH_GATEWAY_MAX_SKEW_SECONDS` (default 300) |
| `static` | Local development | `TA_AUTH_STATIC_TOKENS_FILE`: a JSON file of bearer tokens, never committed |

A configuration that cannot authenticate anyone stops the API from starting (`ConfigError` in `create_app`): the
default `gateway` mode without a secret, `static` without a tokens file, a short secret or token. Production cannot
fall back to anonymous access because no such fallback exists.

### Production: the auth gateway boundary

The API does not talk to an identity provider. A gateway in front of it (an API gateway, an ingress auth plugin or a
small backend-for-frontend) authenticates the user with the organisation's identity provider, maps the identity to a
learner scope, and forwards it on every request in these headers:

| Header | Value |
|---|---|
| `X-Auth-Subject` | The user id (e.g. the OIDC `sub`) |
| `X-Auth-Learners` | Comma-separated learner ids the user may act for |
| `X-Auth-Roles` | Comma-separated roles (`author`, `teacher`), or empty |
| `X-Auth-Tenant` | Optional tenant id |
| `X-Auth-Timestamp` | Unix seconds when the gateway signed the request |
| `X-Auth-Signature` | Hex HMAC-SHA256 with the shared secret over `v1\nMETHOD\nPATH\nTIMESTAMP\nSUBJECT\nTENANT\nLEARNERS\nROLES` |

`gateway_headers()` in `app/api/auth.py` is the reference implementation of the gateway's side. The signature binds the
identity to the method, the path and the time, so a captured set of headers cannot be reused on another route or after
the allowed skew. The gateway must strip any `X-Auth-*` headers a client sends, must be the only network path to the
API, and signs the path as the API receives it (after any prefix the gateway removes).

How the gateway maps identity to learner scope is a deployment decision; typical mappings:

- a learner signs in: `X-Auth-Learners` is their own learner id (e.g. a claim, or a lookup of `sub` -> learner id);
- a guardian: the learner ids they are linked to;
- a teacher: the `teacher` role, usually with no learner ids: their classes' rosters, stored by the API, give them
  read access to their learners (below);
- an author (teacher creating assessments): the `author` role plus the learners whose lessons they write for.

Replacing the gateway with direct token verification (e.g. a JWT authenticator) means adding one `Authenticator`
class that returns the same `Principal`; nothing behind the boundary changes.

#### The bundled identity gateway

MVP item 8 ships one such gateway, `app/gateway/` (the image's `gateway` command; [deployment](deployment.md#identity)).
It verifies the identity provider's OIDC tokens with the issuer's public keys only: the token's `alg` must be in the
configured asymmetric list (RS256/ES256 by default; `none` and HMAC are refused, so a public key can never be used as
a shared secret), and `iss`, `aud` and an unexpired `exp` are required. User, learner and tenant ids must be plain
identifiers (no comma, whitespace or newline), so a claim cannot add a learner to the signed comma-separated list.
Roles come only from values listed in `TA_GATEWAY_ROLE_MAP`. Before forwarding, the gateway removes `Authorization`,
cookies, every `x-auth-*` header, the token headers and the forwarding headers the client sent; the token never
reaches the API, and without a valid one the API is never called (401). `/health` and the web app's static files
under `/app` pass through without an identity, as the API serves them publicly. The gateway holds no authorization
rule: learner scope, rosters and answer isolation stay in the API.

#### Deployment secrets and storage

The shared gateway secret, the database URL, the bucket credentials and the provider keys are read from secret
files (`<NAME>_FILE`, `app/config/secrets.py`) and reported only as set or missing; `check` prints the database
scheme without its URL. Artifact rows hold store-relative `object:` keys, never a host path, a bucket or an endpoint,
and `ArtifactView` still serves no URI at all. The S3 store refuses plain http unless `TA_S3_ALLOW_HTTP` is set for a
private network, signs every request, and its errors carry the operation, status and S3 error code only.

### Development

Create a tokens file outside the repository and point the API at it:

```bash
cat > ~/.teaching-agent-tokens.json <<'EOF'
{"<a random token of 16+ characters>": {"user_id": "dev", "learner_ids": ["demo-learner"], "roles": ["author"]}}
EOF
TA_AUTH_MODE=static TA_AUTH_STATIC_TOKENS_FILE=~/.teaching-agent-tokens.json uvicorn app.api.main:app --reload
curl -H "Authorization: Bearer <the token>" localhost:8000/learners/demo-learner
```

### The student web app

`/app/` serves the student web app (`app/api/web/`): an HTML page, a stylesheet and its scripts, with no data in them
(`/app/teacher.html` and `teacher.js`, the teacher dashboard, follow every rule below too, and so does
`/app/privacy.html`, the privacy notice, which has no script at all).
They are public like `/health` (`app/api/routes/web.py` serves exactly the listed files, never a path from the
request), and everything the page shows comes from the authenticated JSON API, called from the page on the same
origin. `tests/unit/test_student_app.py` checks that these are the only routes outside the OpenAPI schema, so the
security matrix still covers every other route.

- **Sign-in.** Behind the gateway, the browser's session is the gateway's business (a cookie, typically): the page
  calls the API with `credentials: "same-origin"` and the gateway signs each request as for any other client. The
  page starts with `GET /me` (the caller's user id, learner ids and roles) and acts for the one learner in scope (a
  guardian picks one; an account without learners is told so). In `static` development mode the page asks for a
  development token and keeps it in `sessionStorage` (this tab only); a `401` returns to that screen. The teacher page also keeps a rejection note not yet sent there, until it is sent or the teacher signs out.
- **Headers.** Every file is served with `Content-Security-Policy: default-src 'none'; script-src 'self';
  style-src 'self'; img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; base-uri 'none';
  form-action 'none'; frame-ancestors 'none'`, plus `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and
  `Referrer-Policy: no-referrer`. No inline script or style, no third-party origin, no `eval`.
- **Rendering.** Model-written text (teacher turns, lesson text, questions) is only ever set with `textContent`; the
  script has no `innerHTML`-style sink (a unit test checks the source). Lesson images are fetched with the learner's
  credentials from `GET /artifacts/{id}/content` and shown from a `blob:` URL.
- **Browser storage.** `localStorage` holds one thing: the interface's language (`ta.lang`, a code such as `es`),
  only once someone has chosen it. A stored value that is not a known code is ignored. Tokens never go there.

### Tests

Tests build the app with an injected `StaticTokenAuthenticator` (`tests/auth.py`): `client_for(container, *learner_ids,
roles=...)` returns a client that authenticates as a principal scoped to those learners, and `TestAuth.headers(...)`
registers further principals (deterministic tokens derived from the principal). Nothing in the test helpers is a
credential outside the test process. The demos call the services directly and are unaffected.

## Authorization

Learner-owned resources are checked at one backend boundary, `app/api/authorization.py`, before any service runs.
The owner is read from stored data by `OwnershipService` (`app/services/ownership.py`), never taken from the request:

| Resource | Owner |
|---|---|
| `/learners/{learner_id}/...` | the learner id itself |
| task (lesson, evaluation, curriculum planning) | `task.learner_id` |
| goal, its curriculum and versions | `goal.learner_id` |
| lesson (`/lessons/{id}`: LESSON artifact or lesson task) | the lesson task's learner |
| teaching session (and its turns, evidence, summary) | `session.learner_id` |
| assessment item | the learner whose lesson it was registered on |
| assessment attempt and grade | `attempt.learner_id` |
| learning cycle (and its events and artifacts) | `cycle.learner_id` |
| artifact (`/artifacts/{id}/content`) | the learner of the task, or learning cycle, that stored it |

Ids in request bodies are checked too: `learner_id` on `POST /tasks` and on attempts, `task_id` on
`POST /learners/{id}/assessment`, `lesson_id` and an existing item id on `POST /assessment-items`, and a client-chosen
`attempt_id` that already belongs to another learner. The services' own consistency checks (the item's lesson belongs
to the attempt's learner, a cycle's children belong to its learner) remain as a second line.

A resource outside the principal's scope gets the same response as one that does not exist: `404` with
`{"error": "NotFound", "detail": "not found"}`, so ids cannot be probed. A missing role is `403`. `/agents`, `/tools`
and `/providers` describe the system, not anyone's data: any authenticated principal may read them.

## Teachers, classes and rosters

MVP item 4. A principal with the `teacher` role creates classes; a learner joins one with its join code; the teacher
then **reads, never changes,** the data of every learner on their rosters, through the same learner routes and the
same learner-safe views the learner gets (no answer keys, no internal state).

| Route | Who | What |
|---|---|---|
| `POST /classes` | teacher | A new class of the caller (in the caller's tenant), with its join code. `201` |
| `GET /classes` | teacher | The caller's classes and rosters |
| `GET /classes/{class_id}` | the class's teacher | The class and its roster |
| `POST /classes/{class_id}/join-code` | the class's teacher | A new join code; the old one stops working at once, the roster stays |
| `DELETE /classes/{class_id}/learners/{learner_id}` | the class's teacher, or the learner (their own scope) | Ends the membership and the teacher's access through it. `204` |
| `POST /learners/{learner_id}/classes` | the learner (their own scope) | Join with `{"join_code": ...}`: `201`, or `200` with the same enrollment when already in |
| `GET /learners/{learner_id}/classes` | the learner (their own scope) | The classes they are in: class id and name, not the roster or the teacher |

The rule (`Access.check` in `app/api/authorization.py`), for the learner that owns a resource:

1. In the principal's own scope (`X-Auth-Learners`): read and change, as before.
2. Otherwise, when the principal has the `teacher` role and the learner is on the roster of a class whose
   `teacher_id` is the principal's user id and whose tenant is the principal's: a **read** (`GET` or `HEAD`) is
   allowed; anything else is `403 Forbidden`. The rule is by HTTP method, so a new non-GET route is closed to
   teachers by default. Inline checks of ids in request bodies (`POST /tasks`, attempts, `POST /assessment-items`)
   use the same rule, so they are changes too; the `author` role does not widen it.
3. Otherwise the uniform `404`. A class of another teacher or tenant, a wrong or retired join code, and a learner
   who left all get the same `404` as something that does not exist.

The rosters are looked up only for a learner outside the principal's own scope and only for a teacher, on every
request, so removing a learner, a learner leaving, or the gateway dropping the `teacher` role ends access at once.
A teacher's `403` discloses nothing, because they can already read the resource.

**Consent.** A learner joins with the code; a teacher cannot add a learner. That is why the join route is a change
in the learner's own scope and not a teacher route.

**Join codes** are 16 URL-safe characters (96 random bits from `secrets`), shown only in the `POST /classes` and
rotation responses, and stored only as a SHA-256 hash (`classes.join_code_hash`, unique), so neither the database
nor `GET /classes` reveals a usable code. A join takes the class row by its code hash under a row lock and inserts
the membership in the same transaction, so a join cannot land after the rotation that retired its code; the roster's
primary key makes a join idempotent under races (`tests/postgres/test_classes_postgres.py`).

**Residual points.** GET routes that reconcile state (`GET /learning-cycles/{id}`, next action, the teaching
session view: PR17 M1) do so for a teacher's read too; they never drive a child or call a model, and they store only what the learner's own next read would. `GET /learners/{id}/next-action` stores the curriculum's progress as of its `as_of` query parameter, so only the learner's own scope may pass it: from a teacher it is a `403`. Join codes are
bearer secrets: anyone with a learner's credentials and the code can join that learner, and a leaked code should
be rotated. There is no rate limit on joins at the API (gateway limits apply).

### Schools are isolated by learner record

A learner record (a learner id and everything stored under it) belongs to exactly one school, or to none
(`learner_records`, `app/schemas/learner_record.py`). A school is the sign-in's tenant. A person in two schools has two
records with two ids, and neither school can reach the other's:

- **The caller's own scope.** The authorization boundary replaces the learner ids a sign-in lists with the records of
  the caller's school, before any check. The same learner id signed in at another school, or at none, names a different
  record. `GET /me` returns the resolved ids (with `sign_in_ids`, the sign-in's id for each), and clients must use
  those. A school's record has an id of the form `lrn_…`, computed from the school and the sign-in's id. A sign-in that
  lists such an id gets nothing for it. The sign-in's own id names the personal record, or one the operator assigned.
- **No id moves between schools** while the API runs. So a check stays true while the request runs, whatever other
  schools do meanwhile. Only the operator's assignment gives an id to a school, with the API stopped. An id the operator assigned to a school keeps its `learner_records` row when the learner's data is deleted
  ([privacy](privacy.md)).
- **Teachers.** A roster entry counts only when the learner record belongs to the class's school. This is checked in
  the database on every roster read (`of_class_school`, `app/storage/learner_records.py`), so it covers the learner
  routes, the class routes, the dashboard, lesson approval and assignments alike, and open progress streams before
  each send.
- **Joining.** A record joins classes of its own school only, checked in the join's own transaction.
- **First change.** A new record's row is stored with the first change made for it, for good. Reads store nothing.
- **Rubrics and task keys.** A rubric belongs to the school of the lesson it was registered for (`rubric_key`): another
  school's author can neither use nor detect it, and may use the same id. Rubrics from before this rule have no school:
  the items that use them go on doing so until an author of their school stores one under the same id, and authors without a school can still use them if they know the id. `Idempotency-Key`s are per school's record.
- **Data from before.** A learner stored before this rule has no school. With a sign-in that has a school it is open to
  nobody (`404`, and missing from `/me`) until the operator assigns it
  ([deployment](deployment.md#assigning-existing-learners-to-schools)). Without schools it stays a personal record.

Deliberate limits: progress does not carry over between schools. Independent teachers (no tenant) share the learner's
personal record, which the learner agrees to by joining, so two of them see the same work. Authors without a school share one
space of rubric ids. The ids a client chooses for an assessment item or an attempt are one space for everyone: a taken
one answers `404`, which shows that somebody used it and nothing else, so clients should use random ids. Daily spending caps count per record, so a person with
two records has two. Roles and the tenant come from the signed-in token, so the gateway must only assert a tenant the
identity provider vouches for.

**Before a second real school is onboarded**, this change must be released, existing learners assigned, and the School
plan enabled by an explicit decision.

### Accounts (not used for access yet)

`users`, `user_identities`, `user_roles`, `teacher_profiles`, `student_profiles` and `user_preferences` (revision 0009)
are the foundation for accounts. No route reads or writes them: the `Principal` still comes from the authenticator
alone, so a stored role, profile or `disabled` status gives and removes no access today. Their rules for later use:

- The server makes the user id. A sign-in is matched only by its exact issuer and subject, never by a name or an email
  address (none is stored), and never connects to an existing learner, teacher or user id.
- Only a row of `user_roles` is a role. Profiles and preferences are not, and an unknown stored role is an error.
- Accounts are disabled, not deleted, and no foreign key cascades.

### Teacher review

Important item 2 ([architecture](architecture.md#teacher-review)). The teacher of a class may approve lessons before
its learners see them, and override the UNCERTAIN grades of its learners. These are the only changes a teacher makes
for a learner. `Access.check` is unchanged: on every learner route a teacher's change is still `403`. Each review is
a class route through `taught_class` (a class of another teacher or tenant, or no teacher role: the uniform `404`),
for a learner still on that class's roster (a learner who left, an unknown attempt and a lesson this class never held
are the same `404`).

| Route | What |
|---|---|
| `PATCH /classes/{class_id}` | `lesson_approval`: lessons requested from now on for the class's learners wait for approval |
| `GET /classes/{class_id}/lessons`, `/lessons/{task_id}` | The class's held and decided lessons (learner, topic, status, note) |
| `GET /classes/{class_id}/lessons/{task_id}/preview` | The lesson as the learner's reading will show it: the same answer-isolated `LessonReading` |
| `POST /classes/{class_id}/lessons/{task_id}/approve`, `/reject` | The final decision, with an optional note |
| `POST /classes/{class_id}/attempts/{attempt_id}/override` | A teacher's outcome for an UNCERTAIN grade, once |

- **Nothing of a held lesson reaches its learner.** Every learner surface of it answers `409 LessonHeld` with a fixed
  message and no lesson content (`tests/e2e/test_teacher_review_api.py`). The preview is the learner's own filtered
  reading, so a teacher sees no exercise, check question or answer key there either (the security matrix's sentinel
  is checked); the full lesson with its answers is still never served.
- **Leaving never bypasses approval** (issue #59). The hold follows the release's status, not the roster: a PENDING
  lesson becomes WITHDRAWN atomically with the departure, and REJECTED and WITHDRAWN lessons answer `409 LessonHeld` on
  every learner route, after leaving, after rejoining and in another class; the former teacher gets 404, and nobody can
  approve a withdrawn lesson. Approved lessons stay readable (`tests/e2e/test_class_departure_holds.py`).
- **An override changes mastery only through the MasteryUpdater**, as one piece of evidence with a stable id, and
  only for an UNCERTAIN grade (never evidence before); the grade stays immutable. Neither the events nor the logs
  carry the teacher's note or the learner's answer. The learner sees the outcome and the note on their attempt.
- **Writes are guarded** like every other write for a learner (`learner_writes`): a deletion that committed first
  refuses them, and the deletion erases `lesson_releases` and `grade_overrides`.
- All seven routes are in the security matrix (`tests/e2e/test_security_api.py`).

### Class assignments

Important item 3 ([architecture](architecture.md#class-assignments)). The teacher of a class assigns goals or course
topics with deadlines to the whole class. As with teacher review, `Access.check` is unchanged: a teacher still never
changes a learner route (`PATCH /goals/{id}` from a teacher is `403`). Every teacher write is a class route through
`taught_class` (a class of another teacher or tenant, or no teacher role: the uniform `404`; an assignment of
another class is the same `404`).

| Route | Who |
|---|---|
| `POST`/`GET /classes/{id}/assignments`, `GET`/`PATCH /classes/{id}/assignments/{aid}`, `POST .../cancel` | The class's teacher only |
| `GET /learners/{id}/assignments` | The learner's own scope (their classes now), or a teacher of theirs (only that teacher's classes) |

- **The learner's goal stays theirs, within limits.** On a goal an assignment made, the learner may change only its
  priority and pause or resume it while they are on the roster; everything else is `409 GoalLocked`, checked against
  the stored goal inside the atomic update, so a racing request cannot slip a change past it. A COMPLETED or CANCELLED
  assigned goal cannot be reopened. A learner cannot mark a goal of their own as assigned (the keys are dropped from
  their metadata). Leaving the class unlocks the goal and ends the teacher's view of it (the consent rule of classes).
- **No cross-learner exposure.** A learner's view lists their own progress only, never the class's other learners;
  the teacher's views list the roster only (a learner who left is not shown).
- **Writes are guarded** (`learner_writes`): a deletion that committed first refuses a materialization or a
  propagation, which then skips that learner; `assignment_learners` is erased with the learner, and the PostgreSQL
  race tests check that nothing of a learner deleted mid-propagation is left.
- **Events and logs** carry ids, status and counts only: never the assignment's title or description.
- All six routes are in the security matrix (`tests/e2e/test_security_api.py`) and the deletion write-window test.

### The teacher dashboard

MVP item 7. Two read-only routes aggregate a class for its teacher; both take the class through `taught_class`, so a
class of another teacher or tenant, a principal without the `teacher` role and a class that does not exist all get the
uniform `404`, and only `GET` is served (any other method is `405`).

| Route | What |
|---|---|
| `GET /classes/{class_id}/dashboard` | Per learner on the roster: display name, mastery numbers and counts (`/progress`), goals with curriculum progress, learning-cycle state, last activity, open UNCERTAIN count |
| `GET /classes/{class_id}/uncertain-grades` | The roster's UNCERTAIN grades: the item's `prompt` and `choices` (what the learner was shown), the learner's own answer, the source, attempt number, time, grader type and confidence, and whether a later graded attempt settled it |

- **Roster only.** The roster is read on every request, like the access rule: a learner who left, or was removed,
  is not read at all. Nothing of a learner outside the roster is read.
- **The same learner-safe information.** The dashboard carries what the learner's own views carry. An UNCERTAIN grade
  is served without the answer key (`expected_answer`, acceptable answers, rubric, known errors) and without
  `uncertainty_reason`, the grader's raw text that can quote the expected answer (the same rule as `PublicGrade`).
  `tests/e2e/test_class_dashboard_api.py` grades an answer on an item whose key is the security matrix's sentinel and
  checks that no response carries it; both routes are in the security matrix.
- **Read-only.** Nothing is reconciled, recorded or graded: the service reads stored records only
  (`tests/integration/test_class_dashboard.py` compares every table before and after). The page sends only class
  routes: the teacher's own changes (creating a class, rotating its join code, the lesson-approval setting) and the
  teacher reviews above; `tests/unit/test_student_app.py` checks its script.
- **Residual points.** The learner page of the dashboard uses the learner routes a teacher may already read
  (above); it does not call `GET /learning-cycles/{id}` or the next action, the reads that reconcile or store. A
  teacher sees the learner's own answer text, which the learner wrote to be graded.

## Learner data deletion

MVP item 9 ([privacy](privacy.md)). `DELETE /learners/{learner_id}` deletes everything stored about a learner. It is
a change, so `Access.check` decides as for every other change: the learner's own scope may (`200` and a receipt of
counts), a teacher of their class gets `403`, anyone else the uniform `404` (the route is in the security matrix,
and `tests/e2e/test_learner_deletion_api.py` checks each case leaves the learner's data as it was).

- **Nothing of the deleted data in the answer.** The receipt carries table names and counts; the store's error on a
  failed object deletion is logged, never returned (the object stays queued and the sweeper retries it; the receipt
  counts it in `objects_pending`). The log line has no learner id.
- **No resurrection.** The deletion refuses (`409`) while a worker may write for the learner, and a worker's later
  fenced writes fail because the task row they are fenced by is gone (`tests/postgres/test_learner_deletion_postgres.py`).
  A request that writes for the learner without a lease (grading an answer, a teaching session, queueing a lesson, a
  learning cycle, a goal, joining a class) checks, inside each of its write transactions, that the lesson task and
  the learner rows still exist, and locks them in the order the deletion does; a deletion that committed first makes
  every later write fail (`LearnerDataGone`, the uniform `404`), and one that came second waits and deletes what the
  write committed. A file put for a refused artifact row is removed again (`tests/e2e/test_learner_deletion_race.py`,
  `tests/postgres/test_learner_deletion_race_postgres.py`). The same check guards registering an assessment item, the
  next action and the sweeper's recovery jobs (`tests/e2e/test_learner_deletion_write_window.py` lands a deletion
  before each write of every protected route).
- **Shared objects stay whole.** A content-addressed object another learner's lesson uses is never deleted under it:
  holds and the file deletion's re-check take the object's lock (a PostgreSQL advisory lock, across processes and
  instances), and files are deleted only after the rows' commit (`tests/postgres/test_shared_object_race_postgres.py`,
  `tests/integration/test_learner_deletion_flow.py`).
- **Exact matching.** Events outside a task are found by `"learner_id":"<id>"`, or the id of one of the learner's
  goals or curricula, in their JSON with LIKE wildcards escaped, so a learner id with `_` or `%` never takes another
  learner's events with it (tested on SQLite and PostgreSQL).
- **Spending caps hold.** The spend ledger is kept, so deleting a learner does not reset their daily cap.
- **The research cache is per learner** (issue #66, decision A2). Search queries can come from a learner's own
  lesson request, so an entry is stored and found under that learner only, never served to another learner; a search
  made for no learner's lesson task is not cached. Its rows are erased with the learner (a write for a lesson task
  that is gone is refused inside its transaction, as every learner write is), and expire after 7 days anyway
  (`tests/unit/test_shared_state.py`, `tests/postgres/test_shared_state_postgres.py`).

## Learner-facing responses

The internal records are unchanged: tasks keep their workflow state with every node's output (diagnostic items and
evaluation questions with `expected_answer` and `accepted_answers`), assessment items keep their answer keys, rubrics
and known errors, and the learner profile keeps the expected answer of every graded question. Grading uses them as
before, and the event log and `TaskError.message` keep the full diagnostic text for operators (the services'
`events()` and `get()`, and the logs). Responses are built from explicit DTOs instead:

| Route | Served as | Not served |
|---|---|---|
| every `/tasks` route, `POST /learners/{id}/assessment` | `TaskView` | `workflow` (answer keys, every node's output), `plan`, `metadata`, `control`, provider requests and per-model cost lines, artifact storage locations |
| `GET/PUT /learners/{id}` | `LearnerProfileView` | `expected` answers and the feedback that quotes them, in past assessments and mistakes (diagnostic questions recur, so a past key is a future key) |
| task and cycle `/artifacts` | `ArtifactView` | `uri` (a host path) and the content digest and byte length (`content_hash`, `size_bytes`): an artifact can hold an answer key (an open teaching question is stored as an `ASSESSMENT_ITEM` whose other fields the learner already sees), so its hash would check guessed keys offline and its size would give the key's length. Metadata is served by per-type allowlist (`PUBLIC_METADATA` in `app/schemas/artifact.py`), flat values only; a key or a type without an entry is not served. Never on it: free text a model or provider wrote (an `AUDIO_ASSET`'s narration `text`, which reads exercise answers aloud (issue #28); image titles, credits, descriptions, selection and rejection records), ids a model chooses (`visual_id`, section, slide and segment ids, `source_ref`), length signals of narration (clip `duration`, TTS `usage`), and storage keys, digests and byte lengths. The internal `Artifact` keeps all of it. To the learner of a lesson held for its teacher's release (issue #97), nothing that belongs to it: the task's list is empty, the cycle's leaves its artifacts out, and `GET /tasks/{id}` (and `POST /tasks` replayed under its `Idempotency-Key`) serves `result: null` and `artifact_ids: []` |
| `GET /tasks/{id}/events`, `GET /learning-cycles/{id}/events` | `LearnerEvent`: `event_id`, `type`, `status`, a fixed `message` chosen by the status, `task_id`, `node_id`, `at` | the event's `data` (raw exception and validation text, which can quote model output and so answer keys; storage URIs; provider, model, token and cost records), `agent_id`, `tool` |
| `TaskView.errors`, `CurriculumBuild.errors` | `TaskErrorView`: `category`, `stage`, `node_id`, `at` and a fixed message per failure category | the internal `TaskError.message` (raw exception text: a structured-output failure quotes the invalid output, answer keys included) |
| `POST /assessment-items/{id}/attempts`, `GET /assessment-attempts/{id}/grade`, `AnswerResult.assessment` of the teaching `/answers` route | `PublicGrade` | `uncertainty_reason` (the semantic grader's raw error text, which quotes its invalid output and so can quote the item's expected answer; an UNCERTAIN grade's fixed `feedback` asks for another attempt), `matched`, grader usage. Grader-written text it does serve (`feedback`, criterion `rationale`, misconception `type` and `description`) is checked first: see below |
| teaching sessions, attempts, cycles | already public views (`TeachingSessionView`, `AttemptView`, `LearnerPrompt`) | unchanged |

`POST /assessment-items` returns the registered item, answer key included, to its author (the `author` role is required).

A teaching session's own question item (`metadata.session_id`) is answered through the session only:
`POST /assessment-items/{id}/attempts` returns the uniform 404 for it, so the open question cannot be graded outside the
session's hints and penalties (`tests/e2e/test_artifact_answer_oracle.py`).

The semantic grader is given the item's expected and acceptable answers, and the text it writes is served in
`PublicGrade`. The `answer_revealed` validation rule (`app/assessment/validation.py`) applies the teacher's
`reveals()` check to every learner-visible grader text (`feedback.explanation`, `next_hint`, each `strengths` and
`errors` entry, each criterion `rationale`, each misconception `type` and `description`) against the expected and every
acceptable answer, except an answer the learner's own text already says. A leaking candidate is sent back to the grader
naming only the fields; if every attempt leaks, the grade is UNCERTAIN with the fixed feedback. The rule and fields stay
in the internal grade reason and `agent.validation_failed` events. Like the teacher's check, it matches whole words after
normalisation, so a paraphrase is not caught.

The teacher is given the open question's expected and acceptable answers too. While that question is open,
`TeachingSessionAgent.check` applies `reveals()` against all of them to everything of the teacher's served next to it:
the HINT response and each misconception label proposed with it, the UNCERTAIN feedback, the answer to a learner
question (`response` and `limitation`), and the text of the turn that asks a short-answer question. A leaking output
is sent back to the model without the answer; if every attempt leaks, the turn fails with the fixed
`TeacherUnavailable` text and the question stays open (`tests/e2e/test_teacher_answer_leak.py`).

`tests/unit/test_auth.py` walks every response schema in the OpenAPI document for answer-key and internal field
names; `tests/e2e/test_security_api.py` checks the actual responses of every route (including free-form metadata and
events) for those names and for a sentinel answer key. `tests/e2e/test_learner_event_sanitization.py` injects a
structured-output validation failure that quotes a canary answer key and checks that the canary reaches the internal
log and task record but none of the task, cycle or event responses.

## Lesson reading

The lesson player of the student app reads `GET /lessons/{lesson_id}/reading` (`app/services/lesson_reading.py`), not
the lesson: the LESSON artifact, the deck, narration and video all stay blocked (above and below). The reading is
built by code, field by field, from the stored lesson: title, level, objective descriptions, introduction, each
section's heading, explanation, examples and analogy, the summary, answer-isolated images (only those the content
policy would serve) and references (http(s) links only). Never the exercises, check questions, narration, plan,
research bundle or review.

Text is checked sentence by sentence (examples, headings, analogies, image descriptions and reference fields as a
whole) with `reveals()` against every answer the learner is graded on with this lesson, and a sentence that states
one is left out:

- always: the lesson's exercise and check-question answers, and the expected and acceptable answers of every
  assessment item registered on the lesson (by its artifact or its task id; the session's graded questions are
  registered there too);
- while a question is open for the learner: the pending question of any of their teaching sessions, and the answer
  keys of any of their tasks waiting on a sheet (diagnostic or evaluation), read from the stored records on every
  request (so any replica sees them). The reading is never an open book on a question being answered.

`withheld` counts what was left out and `question_open` says whether an open question held back more than the
lesson's own keys, so the app can say "come back after answering". A lesson that is not complete is a `409`.
Ownership is the lesson's (a teacher reads their learner's, like every GET). Residual risks: as for images,
`reveals()` matches whole words, so a paraphrase or translation is not caught; a question opened after the learner
loaded the reading does not change a page already shown (the app reloads the reading each time it is opened).

**Short Spanish answers.** "la", "por" or "que" can be the answer to a blank and are also in most Spanish sentences.
In Spanish text, for a question with a blank and a word beside it, the articles, possessives, "lo", "se", "es", "que"
and the short prepositions (`FUNCTION_WORDS`, `app/utils/mentions.py`) count as stated when quoted, marked, in
capitals, named ("el artículo la", "usa por porque...", "la respuesta es la."), said something about ("por indica la
causa"), or used beside the question's own words ("___ casa": "la casa"). Their ordinary use elsewhere does not
count; before, hints in Spanish were refused and the session could stop. For every other answer (also "más", "hay",
"no" and letters), language and question, and the images' check, any whole word counts. Two limits: these are word
patterns, not a grammar, so an unusual way of naming the word can pass, and so does an example with other words ("la
mesa", "voy a comer").

## Artifact content

`GET /artifacts/{artifact_id}/content` streams an artifact's stored bytes to the learner who owns it. Every artifact
type can carry answer keys or material built from them (a deck can have answer slides; a lesson's exercises and check
questions hold the answers that grade practice; an open teaching question is an `ASSESSMENT_ITEM`), so the route is
**block-by-default** (`app/services/artifact_content.py`):

- Checks run in order: authentication (the usual `401`), ownership (`OwnershipService.artifact`), then the content
  policy. An unknown id, another learner's artifact and an artifact whose type is not servable all get the same
  `404 {"error": "NotFound", "detail": "not found"}`.
- `SERVABLE` maps a type to the media types it may be served as; anything else is blocked. `BLOCKED` records why
  each other type is not served. Every `ArtifactType` must be in exactly one of them
  (`tests/e2e/test_artifact_content.py`), so a new type is blocked until someone classifies it.
- **Only raster images are servable**: `IMAGE_ASSET` as `image/png`, `image/jpeg`, `image/webp` or `image/gif`, and
  only when its metadata records `planning: "answer-isolated/1"` (`PROVENANCE`). Every other type stays blocked, and
  so does `image/svg+xml` (an SVG is text: it could spell an answer out). Allowing a type is a reviewed change to
  `SERVABLE`, `BLOCKED`, its test and this section.
- Why images are answer-free (issue #26): an image comes from the search query or generation prompt the visual
  planner writes, and those are the only lesson-derived text that reaches image search or generation. The planner's
  model gets an explicit brief (`app/agents/visual/briefing.py`), not the lesson: title, subject, topic, level,
  objectives and the explanation, example and review sections (concept, heading, explanation, examples, analogy)
  behind opaque refs. No exercises or check questions, answers, answer explanations, lesson plan, research bundle,
  narration, introduction, summary or section ids. Any brief field that `reveals()` an exercise or check-question
  answer is dropped (a section whose concept name does is left out), and `VisualAgent.check` sends back a plan whose
  purpose, concept, description, search query, generation prompt or rationale states one. The model writes no
  identifiers: code assigns each visual id (`v<section>_<type>`, both system values; a `visual_id` the model writes
  anyway is dropped unread), so nothing model-written becomes an artifact name, and a rejection names a requirement
  by its position and a field by its name, never by a value the model wrote. The marker is written only when the
  finished plan passes the answer check again over every model-derived field, ids included, and then, per image,
  when its artifact name and every string of its full stored metadata (planned text, provider attribution and
  titles, selection and validation records), not only the allowlisted keys `ArtifactView` serves, pass it too: an
  image whose stored record states an answer is stored unmarked and never served.
  Images made before this change were planned from the whole lesson and carry no marker, so they stay blocked
  (`tests/integration/test_visual_answer_isolation.py`, `tests/e2e/test_image_content.py`).
- Residual risks: `reveals()` matches whole words, so a paraphrase or translation is not caught; a searched image is
  third-party and could show an answer by coincidence; a generated image can render text; image metadata (EXIF,
  PNG text chunks) is not stripped; answers authored after the lesson (evaluations, assessment items) can quote its
  teaching text, which the planner is meant to illustrate; a schema error sent back to the planner can replay the
  model's own rejected value (pydantic's `input_value`), which never reaches a provider or a learner. Images made
  before the fix keep their metadata in the artifact listing, and a re-run that reuses one returns it unmarked
  (blocked, so it fails closed).
- Served content is streamed from `ObjectStore.open` in 64 KiB chunks, never read whole. Responses carry
  `Content-Disposition: attachment; filename="<artifact_id><ext>"`, `X-Content-Type-Options: nosniff`,
  `Cache-Control: no-store` and `Content-Security-Policy: default-src 'none'; sandbox`, and no `Content-Length`,
  `ETag` or `Last-Modified`: like `ArtifactView`, nothing reveals the object's location, digest or byte length.
- A servable artifact whose stored object is missing or unreadable (or whose URI is outside the object store) gets
  the fixed `500 {"error": "ContentUnavailable", "detail": "artifact content is unavailable"}`; the artifact id is
  logged for operators. Others still get the `404`, because ownership and the policy are checked first.
