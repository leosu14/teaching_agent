"""School isolation over HTTP: nobody of one school reaches anything of another, on any route, with any id.

`school` is the security matrix's world (learner A with every kind of resource, and their teacher) moved into
`school-a`. The attackers are signed in properly, in `school-b` or in no school."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import insert, text, update

from app.api.auth import AUTHOR, TEACHER
from app.schemas.assessment import AssessmentRubric, AssessRequest, rubric_key
from app.schemas.common import utcnow
from app.schemas.learner_record import derived_record_id
from app.schemas.learner import LearnerProfileInput
from app.services.assessment import InvalidAssessmentRequest, ItemConflict
from app.storage.orm import AssessmentRubricRow, ClassMemberRow, ClassRow, LearnerRecordRow, LearnerRow
from tests.auth import TestAuth, client_for
from tests.e2e import test_security_api
from tests.e2e.test_security_api import NOT_FOUND, TEACHER_ID, routes, send
from tests.e2e.test_teacher_access_api import SYSTEM, learner_routes
from tests.learning_cycle_fixtures import LEARNER

world = test_security_api.world
A, B = "school-a", "school-b"


@pytest.fixture
def school(world):
    env, ids, auth = world
    with env.container._sessions.begin() as s:
        s.execute(update(ClassRow).values(tenant_id=A))
        s.execute(update(LearnerRecordRow).where(LearnerRecordRow.learner_id == LEARNER).values(tenant_id=A))
    return env, ids, auth


def teacher(auth, tenant_id, user_id="teacher-b", roles=(TEACHER, AUTHOR)):
    return auth.headers(user_id=user_id, roles=roles, tenant_id=tenant_id)


def rows(container) -> dict:
    """Every stored row: what a refused request must leave as it was."""
    from app.storage.orm import Base
    with container._sessions() as s:
        return {t.name: sorted(map(repr, s.execute(t.select()).all())) for t in Base.metadata.sorted_tables}


def refused_everywhere(client, container, requests, headers) -> None:
    before = rows(container)
    for method, path, body in requests:
        r = send(client, method, path, body, headers)
        assert (r.status_code, r.json()) == (404, NOT_FOUND), (method, path, r.status_code, r.text[:200])
    assert rows(container) == before


def of_a(ids) -> list:
    """Every route addressed at something of school A (the matrix without the catalog and the caller's own list)."""
    return [r for r in routes(ids) if r[1] not in SYSTEM and r[1] != "/classes"]


def test_the_own_school_still_works(school) -> None:
    env, ids, auth = school
    with client_for(env.container, LEARNER, auth=auth, tenant_id=A) as a:
        assert a.get("/me").json()["learner_ids"] == [LEARNER]
        mine = teacher(auth, A, TEACHER_ID, (TEACHER,))
        for method, path, _ in learner_routes(ids):
            if method == "GET" and not path.endswith("/content"):
                assert a.get(path).status_code == 200, path
                assert a.get(path, headers=mine).status_code == 200, path
        [row] = a.get(f"/classes/{ids['class']}/dashboard", headers=mine).json()["learners"]
        assert row["learner_id"] == LEARNER


@pytest.mark.parametrize("tenant", [B, None], ids=["another-school", "no-school"])
def test_the_same_learner_id_signed_in_elsewhere_reaches_nothing(school, tenant) -> None:
    """Reads and changes, on every route and with ids taken from school A, also with every role."""
    env, ids, auth = school
    with client_for(env.container, LEARNER, auth=auth, tenant_id=tenant, roles=(TEACHER, AUTHOR)) as c:
        record = derived_record_id(LEARNER, tenant)
        assert c.get("/me").json()["learner_ids"] == [record]
        refused_everywhere(c, env.container, of_a(ids), None)


@pytest.mark.parametrize("tenant", [B, None], ids=["another-school", "no-school"])
def test_a_teacher_elsewhere_reaches_nothing_even_with_the_learner_on_their_roster(school, tenant) -> None:
    """The reported leak. The roster row is planted, as one from before learner records had schools."""
    env, ids, auth = school
    headers = teacher(auth, tenant)
    with client_for(env.container, LEARNER, auth=auth, tenant_id=A) as c:
        made = c.post("/classes", json={"name": "B"}, headers=headers).json()
        with env.container._sessions.begin() as s:
            s.execute(insert(ClassMemberRow).values(class_id=made["class_id"], learner_id=LEARNER, joined_at=utcnow()))
        refused_everywhere(c, env.container, of_a(ids), headers)
        # and through their own class, which would name the learner
        mine = f"/classes/{made['class_id']}"
        refused_everywhere(c, env.container, [
            ("POST", f"{mine}/attempts/{ids['attempt']}/override", {"outcome": "CORRECT"}),
            ("GET", f"{mine}/lessons/{ids['task']}", None), ("GET", f"{mine}/lessons/{ids['task']}/preview", None),
            ("POST", f"{mine}/lessons/{ids['task']}/approve", None),
            ("DELETE", f"{mine}/learners/{LEARNER}", None)], headers)
        assert c.get(mine, headers=headers).json()["learners"] == []
        assert c.get(f"{mine}/dashboard", headers=headers).json()["learners"] == []
        assert c.get(f"{mine}/uncertain-grades?include_resolved=true", headers=headers).json() == []
        made_assignment = c.post(f"{mine}/assignments", headers=headers, json={
            "title": "For B", "domain": "spanish", "topics": ["preterite"], "due_at": "2099-01-01T00:00:00Z"})
        assert made_assignment.status_code == 201, made_assignment.text
        assert LEARNER not in c.get(f"{mine}/assignments/{made_assignment.json()['assignment_id']}",
                                    headers=headers).text
        assert "For B" not in c.get(f"/learners/{LEARNER}/goals").text  # nothing of B's is given to A's record


def test_the_same_teacher_account_sees_each_school_only_from_its_own_sign_in(school) -> None:
    env, ids, auth = school
    with client_for(env.container, auth=auth) as c:
        elsewhere = teacher(auth, B, TEACHER_ID)
        assert c.get("/classes", headers=elsewhere).json() == []
        refused_everywhere(c, env.container, of_a(ids), elsewhere)


def test_a_student_of_two_schools_has_two_records(school) -> None:
    env, ids, auth = school
    tb = teacher(auth, B, roles=(TEACHER,))
    with client_for(env.container, LEARNER, auth=auth, tenant_id=B) as c:
        in_a = auth.headers(LEARNER, tenant_id=A)
        [record] = c.get("/me").json()["learner_ids"]
        assert record != LEARNER and c.get(f"/learners/{record}").status_code == 404  # starts empty
        assert c.put(f"/learners/{record}", json={"display_name": "In B", "preferences": {}}).status_code == 200
        code = c.post("/classes", json={"name": "B"}, headers=tb).json()["join_code"]
        # A's record cannot be put on B's roster, from either sign-in
        for headers in (None, in_a):
            r = c.post(f"/learners/{LEARNER}/classes", json={"join_code": code}, headers=headers)
            assert r.status_code == 404, r.text
        assert c.post(f"/learners/{record}/classes", json={"join_code": ids["join_code"]}).status_code == 404
        assert c.post(f"/learners/{record}/classes", json={"join_code": code}).status_code == 201
        task = c.post("/tasks", json={"learner_id": record, "request": "a lesson asked for in B"})
        assert task.status_code == 202, task.text
        there = f"/tasks/{task.json()['task_id']}"
        ta = teacher(auth, A, TEACHER_ID, (TEACHER,))
        assert c.get(there, headers=tb).status_code == 200
        for outsider in (ta, in_a):
            assert c.get(there, headers=outsider).json() == NOT_FOUND
            assert c.get(f"/learners/{record}", headers=outsider).json() == NOT_FOUND
        refused_everywhere(c, env.container, of_a(ids), teacher(auth, B))
        # mixing ids of both records in one request
        r = c.post("/assessment-items/sec-item/attempts", json={"learner_id": record, "answer": "x"})
        assert r.json() == NOT_FOUND
        r = c.post(f"/learners/{record}/assessment", json={"task_id": ids["task"], "answers": []})
        assert r.json() == NOT_FOUND
        # deleting one school's record leaves the other's, and the same sign-ins keep their own ids
        assert c.post(f"{there}/cancel").status_code == 200  # a queued lesson would refuse the deletion
        assert c.delete(f"/learners/{record}").status_code == 200
        assert c.get("/me").json()["learner_ids"] == [record]
        assert c.get(f"/learners/{LEARNER}", headers=in_a).status_code == 200


def test_leaving_or_moving_a_record_ends_access_at_once(school) -> None:
    env, ids, auth = school
    headers = teacher(auth, A, TEACHER_ID, (TEACHER,))
    with client_for(env.container, auth=auth) as c:
        path = f"/tasks/{ids['task']}"
        assert c.get(path, headers=headers).status_code == 200
        with env.container._sessions.begin() as s:
            s.execute(text("UPDATE learner_records SET tenant_id = 'school-c' WHERE learner_id = :i"), {"i": LEARNER})
        assert c.get(path, headers=headers).json() == NOT_FOUND


def test_a_sign_in_cannot_name_a_record_id(container) -> None:
    """A learner id that looks like one of our record ids gives no scope, whoever's it is."""
    auth, record = TestAuth(), derived_record_id("ana", B)
    with client_for(container, "ana", auth=auth, tenant_id=A) as c:
        assert c.put(f"/learners/{derived_record_id('ana', A)}",
                     json={"display_name": "A", "preferences": {}}).status_code == 200
        in_b = auth.headers("ana", tenant_id=B)
        assert c.put(f"/learners/{record}", json={"display_name": "B", "preferences": {}},
                     headers=in_b).status_code == 200
        for tenant in (A, B, None):
            thief = auth.headers(record, tenant_id=tenant, user_id="thief")
            assert c.get("/me", headers=thief).json()["learner_ids"] == []
            assert c.get(f"/learners/{record}", headers=thief).json() == NOT_FOUND


def test_reads_make_no_record_and_the_first_change_does(container) -> None:
    auth, record = TestAuth(), derived_record_id("ana", A)
    with client_for(container, "ana", auth=auth, tenant_id=A) as c:
        before = rows(container)
        me = c.get("/me").json()
        assert me["learner_ids"] == [record] and me["sign_in_ids"] == {record: "ana"}
        assert c.get(f"/learners/{record}").status_code == 404
        assert rows(container) == before
        assert c.put(f"/learners/{record}", json={"display_name": "Ana", "preferences": {}}).status_code == 200
        with container._sessions() as s:
            row = s.get(LearnerRecordRow, record)
            assert (row.external_id, row.tenant_id) == ("ana", A)
        assert c.delete(f"/learners/{record}").json()["records"] == {"learners": 1, "learner_records": 1}


def test_existing_data_without_a_school_is_open_to_no_school(container) -> None:
    """A learner stored before records had schools: fine where there are no schools, closed where there are."""
    container.learner_service.upsert("old", LearnerProfileInput(display_name="Old"))
    auth = TestAuth()
    with client_for(container, "old", auth=auth) as c:
        in_a = auth.headers("old", tenant_id=A)
        assert c.get("/me", headers=in_a).json()["learner_ids"] == []
        for method, path, body in (("GET", "/learners/old", None), ("DELETE", "/learners/old", None),
                                   ("PUT", "/learners/old", {"display_name": "x", "preferences": {}}),
                                   ("POST", "/tasks", {"learner_id": "old", "request": "x"})):
            assert send(c, method, path, body, in_a).json() == NOT_FOUND
        assert c.get("/learners/old").status_code == 200  # no school anywhere in their data
        ta = teacher(auth, A, roles=(TEACHER,))
        made = c.post("/classes", json={"name": "A"}, headers=ta).json()
        with container._sessions.begin() as s:  # a roster from before, of a school
            s.execute(insert(ClassMemberRow).values(class_id=made["class_id"], learner_id="old", joined_at=utcnow()))
        for headers in (None, in_a, ta):
            assert c.get("/learners/old", headers=headers).json() == NOT_FOUND
        assert container.learner_records.assign(one_school=True, apply=True).assigned_now == 1
        assert c.get("/learners/old", headers=in_a).status_code == 200
        assert c.get("/learners/old", headers=ta).status_code == 200
        assert c.get("/learners/old").json() == NOT_FOUND


def put(c, learner_id, headers=None, name="x"):
    return c.put(f"/learners/{learner_id}", json={"display_name": name, "preferences": {}}, headers=headers)


def test_new_learners_of_several_schools_at_once_never_share_a_record(container) -> None:
    """Changes, reads and deletions of one new sign-in id, all at once: each school's stay its own. Every id is known
    before the first request, so nothing a school resolved can become another's while it is used."""
    auth = TestAuth()
    tenants = [None, A, B, "school-c"]
    with client_for(container, auth=auth) as c:
        for round_ in range(5):
            learner = f"racer-{round_}"
            headers = {t: auth.headers(learner, tenant_id=t) for t in tenants}
            ids = {t: c.get("/me", headers=headers[t]).json()["learner_ids"][0] for t in tenants}
            assert len(set(ids.values())) == len(tenants) and ids[None] == learner

            def go(job, ids=ids, headers=headers):
                method, tenant = job
                if method == "PUT":
                    return put(c, ids[tenant], headers[tenant], str(tenant))
                return send(c, method, f"/learners/{ids[tenant]}", None, headers[tenant])

            # A deletes and reads all the while; the others start
            jobs = [("PUT", t) for t in tenants if t != A] + [("DELETE", A), ("GET", A), ("PUT", A), ("DELETE", A)]
            with ThreadPoolExecutor(len(jobs)) as pool:
                got = list(pool.map(go, jobs))
            assert [r.status_code for r in got[:3]] == [200] * 3
            for t in tenants:
                if t != A:
                    assert c.get(f"/learners/{ids[t]}", headers=headers[t]).json()["display_name"] == str(t)
                for other in tenants:
                    if other != t:
                        assert c.get(f"/learners/{ids[t]}", headers=headers[other]).json() == NOT_FOUND
            # no lockout: A can go on, whichever of its requests came last
            assert c.get("/me", headers=headers[A]).json()["learner_ids"] == [ids[A]]
            assert put(c, ids[A], headers[A]).status_code == 200


def test_requests_during_a_first_save_all_name_the_same_record(container) -> None:
    """Also where there are no schools: the record row appears while other requests of the learner are resolved."""
    auth = TestAuth()
    with client_for(container, auth=auth) as c, ThreadPoolExecutor(6) as pool:
        for n in range(25):
            learner = f"new-{n}"
            h = auth.headers(learner)
            got = list(pool.map(lambda put_: put(c, learner, h) if put_ else c.get("/me", headers=h), [1, 0] * 3))
            assert [r.json()["learner_ids"] for r in got[1::2]] == [[learner]] * 3
            # two first saves at once may conflict, as before; neither is ever "not found"
            assert {r.status_code for r in got[::2]} <= {200, 409}, [r.text for r in got[::2]]


def test_an_assigned_id_stays_the_schools_after_its_data_is_deleted(container) -> None:
    """Otherwise the next sign-in with the id could own it while a request of the school still uses it."""
    container.learner_service.upsert("old", LearnerProfileInput(display_name="Old"))
    container.learner_records.assign(learners={"old": A}, apply=True)
    auth = TestAuth()
    with client_for(container, "old", auth=auth, tenant_id=A) as c:
        assert c.delete("/learners/old").json()["records"] == {"learners": 1}
        again = c.delete("/learners/old").json()
        assert again["records"] == {} and "learner_records" in again["retained"]
        assert not container.learner_deletion.repository.holds_data("old")
        for tenant in (None, B):
            elsewhere = auth.headers("old", tenant_id=tenant)
            assert c.get("/me", headers=elsewhere).json()["learner_ids"] == [derived_record_id("old", tenant)]
            assert put(c, "old", elsewhere).json() == NOT_FOUND
        assert put(c, "old").status_code == 200


def test_a_rubric_is_its_schools_own(school) -> None:
    """The ids are the authors' own choice: another school's can neither use, detect nor block them."""
    env, ids, auth = school
    rubric = {"rubric_id": "rub-a", "name": "A's", "criteria": [
        {"criterion_id": "a-secret", "description": "x", "weight": 1.0, "indicators": ["SECRET"]}]}

    def body(item_id, lesson, **more):
        return {"item": {"assessment_item_id": item_id, "lesson_id": lesson, "concept_id": concept, "prompt": "Why?",
                         "expected_answer": "x", "response_type": "FREE_TEXT", "language": "es",
                         "rubric_id": "rub-a"}, **more}

    concept = env.container.assessment_service.item(ids["item"]).concept_id
    with client_for(env.container, LEARNER, auth=auth, tenant_id=A, roles=(AUTHOR,)) as c:
        assert c.post("/assessment-items", json=body("i1", ids["task"], rubric=rubric)).status_code == 201
        assert c.post("/assessment-items", json=body("i2", ids["task"])).status_code == 201  # reused in the school
        with env.container._sessions.begin() as s:  # the lesson as one of another school
            s.execute(update(LearnerRecordRow).where(LearnerRecordRow.learner_id == LEARNER).values(tenant_id=B))
        in_b = auth.headers(LEARNER, tenant_id=B, roles=(AUTHOR,))
        refused = c.post("/assessment-items", json=body("i3", ids["task"]), headers=in_b)
        assert refused.status_code == 422 and "not registered" in refused.text
        theirs = {**rubric, "name": "B's"}
        assert c.post("/assessment-items", json=body("i3", ids["task"], rubric=theirs), headers=in_b).status_code == 201
    repo = env.container.assessment_service.repository
    assert [repo.rubric("rub-a", s).name for s in (A, B)] == ["A's", "B's"] and repo.rubric("rub-a") is None


@pytest.mark.parametrize("rubric_id", ["r", "rub_x"])
def test_an_item_from_before_keeps_its_rubric_when_its_learner_is_assigned(world, rubric_id) -> None:
    """Rubrics were stored under the author's id, whatever it looked like."""
    env, ids, auth = world
    concept = env.container.assessment_service.item(ids["item"]).concept_id
    item = {"assessment_item_id": "i1", "lesson_id": ids["task"], "concept_id": concept, "prompt": "Why?",
            "expected_answer": "x", "response_type": "FREE_TEXT", "language": "es", "rubric_id": rubric_id}
    rubric = {"rubric_id": rubric_id, "name": "Before", "criteria": [
        {"criterion_id": "the-criterion", "description": "x", "weight": 1.0, "indicators": ["hola"]}]}
    other = {**rubric, "name": "Another"}
    with client_for(env.container, LEARNER, auth=auth, roles=(AUTHOR,)) as c:
        def register(body, headers=None) -> int:
            return c.post("/assessment-items", json=body, headers=headers).status_code

        assert register({"item": item, "rubric": rubric}) == 201
        with env.container._sessions.begin() as s:
            assert s.get(AssessmentRubricRow, rubric_id) is not None  # where the version before stored and reads it
            s.execute(update(LearnerRecordRow).where(LearnerRecordRow.learner_id == LEARNER).values(tenant_id=A))
        in_a = auth.headers(LEARNER, tenant_id=A, roles=(AUTHOR,))
        r = c.post("/assessment-items/i1/attempts", json={"learner_id": LEARNER, "answer": "hola"}, headers=in_a)
        assert r.status_code == 201 and "the-criterion" in r.text, r.text
        # the item stays as it is: the same again is a no-op, another rubric a conflict
        assert register({"item": item}, in_a) == 200 and register({"item": item, "rubric": rubric}, in_a) == 200
        assert register({"item": item, "rubric": other}, in_a) == 409
        for _ in range(2):  # a new item of the school cannot use one from outside it, also when tried again
            assert register({"item": {**item, "assessment_item_id": "i2"}}, in_a) == 422
        assert register({"item": {**item, "assessment_item_id": "i2"}, "rubric": other}, in_a) == 201


def test_grading_an_unknown_item_never_finds_a_rubric_of_no_school(world) -> None:
    env, ids, auth = world
    service = env.container.assessment_service
    service.repository.save_rubric(AssessmentRubric(rubric_id="r", name="x", criteria=[
        {"criterion_id": "c", "description": "x", "weight": 1.0}]))
    with env.container._sessions.begin() as s:
        s.execute(update(LearnerRecordRow).where(LearnerRecordRow.learner_id == LEARNER).values(tenant_id=A))
    item = service.item(ids["item"]).model_copy(update={"assessment_item_id": "new", "rubric_id": "r"})
    for n in range(2):
        with pytest.raises(InvalidAssessmentRequest, match="not registered"):
            asyncio.run(service.assess(AssessRequest(item=item, learner_id=LEARNER, answer="x", attempt_id=f"n{n}",
                                                     task_id=ids["task"], source="api")))


def test_an_author_without_a_school_cannot_name_a_schools_stored_rubric(container) -> None:
    repo = container.assessment_service.repository
    repo.save_rubric(AssessmentRubric(rubric_id="r", name="x", criteria=[
        {"criterion_id": "c", "description": "x", "weight": 1.0}]), A)
    key = rubric_key("r", A)
    with container._sessions() as s:
        assert s.get(AssessmentRubricRow, key) is not None
    assert repo.rubric(key) is None and repo.rubric(key, B) is None and repo.rubric("r", A) is not None


def test_a_rubric_conflict_names_the_authors_id_only(container) -> None:
    service = container.assessment_service
    rubric = AssessmentRubric(rubric_id="mine", name="x", criteria=[
        {"criterion_id": "c", "description": "x", "weight": 1.0}])
    service._save_rubric(rubric, A)
    with pytest.raises(ItemConflict) as conflict:
        service._save_rubric(rubric.model_copy(update={"name": "y"}), A)
    assert str(conflict.value).startswith("mine ")


@pytest.mark.parametrize("tenant", [None, A])
def test_a_deletion_during_a_first_save_leaves_no_data_without_a_record(container, monkeypatch, tenant) -> None:
    auth, record = TestAuth(), "ana" if tenant is None else derived_record_id("ana", tenant)
    service = container.learner_service
    save = service.upsert

    def after_deletion(learner_id, data):
        container.learner_deletion.delete(learner_id)
        return save(learner_id, data)

    def before_deletion(learner_id, data):
        profile = save(learner_id, data)
        container.learner_deletion.delete(learner_id)
        return profile

    with client_for(container, "ana", auth=auth, tenant_id=tenant) as c:
        for raced, left in ((after_deletion, 1), (before_deletion, 0)):
            monkeypatch.setattr(service, "upsert", raced)
            assert put(c, record).status_code == 200
            with container._sessions() as s:
                assert s.query(LearnerRecordRow).count() == s.query(LearnerRow).count() == left
        other = auth.headers("ana", tenant_id=B)
        assert c.get("/me", headers=other).json()["learner_ids"] == [derived_record_id("ana", B)]


def test_an_assignment_during_a_personal_first_save_is_not_found(container, monkeypatch) -> None:
    save = container.learner_service.upsert

    def raced(learner_id, data):
        with container._sessions.begin() as s:
            s.execute(update(LearnerRecordRow).where(LearnerRecordRow.learner_id == learner_id).values(tenant_id=A))
        return save(learner_id, data)

    monkeypatch.setattr(container.learner_service, "upsert", raced)
    with client_for(container, "ana") as c:
        assert put(c, "ana").json() == NOT_FOUND


def test_an_idempotency_key_is_per_school(container) -> None:
    auth = TestAuth()
    with client_for(container, auth=auth) as c:
        made = []
        for tenant in (A, B, None):
            h = auth.headers("ana", tenant_id=tenant, user_id="ana")
            [record] = c.get("/me", headers=h).json()["learner_ids"]
            assert put(c, record, h).status_code == 200
            body = {"learner_id": record, "request": f"for {tenant}"}
            first = c.post("/tasks", json=body, headers={**h, "Idempotency-Key": "k"})
            assert first.status_code == 202, first.text
            made.append(first.json()["task_id"])
        assert len(set(made)) == 3


def test_an_independent_teacher_cannot_read_an_unassigned_learner_of_a_school(container) -> None:
    container.learner_service.upsert("old", LearnerProfileInput(display_name="Old"))
    auth = TestAuth()
    with client_for(container, auth=auth) as c:
        independent, of_a = teacher(auth, None, roles=(TEACHER,)), teacher(auth, A, roles=(TEACHER,))
        mine, theirs = (c.post("/classes", json={"name": "x"}, headers=h).json()["class_id"] for h in (independent, of_a))

        def enrol(class_id) -> None:
            with container._sessions.begin() as s:
                s.execute(insert(ClassMemberRow).values(class_id=class_id, learner_id="old", joined_at=utcnow()))

        enrol(mine)
        assert c.get("/learners/old", headers=independent).status_code == 200
        enrol(theirs)
        assert c.get("/learners/old", headers=independent).json() == NOT_FOUND
        assert c.get(f"/classes/{mine}", headers=independent).json()["learners"] == []


def test_classes_of_another_school_neither_hold_lessons_nor_are_listed(container) -> None:
    """Roster rows from before: the record went to school A, and a class of B still names it."""
    container.learner_service.upsert("old", LearnerProfileInput(display_name="Old"))
    container.learner_records.assign(learners={"old": A}, apply=True)
    made = {t: container.classes.create(teacher_id="t", tenant_id=t, name=str(t)).class_id for t in (A, B)}
    repo = container.classes.repository
    with container._sessions.begin() as s:
        s.execute(update(ClassRow).values(lesson_approval=True))
        s.execute(insert(ClassMemberRow).values(class_id=made[B], learner_id="old", joined_at=utcnow()))
    assert repo.approving_class("old") is None and repo.enrollments("old") == []
    with container._sessions.begin() as s:
        s.execute(insert(ClassMemberRow).values(class_id=made[A], learner_id="old", joined_at=utcnow()))
    assert repo.approving_class("old") == made[A] and [c.tenant_id for c, _ in repo.enrollments("old")] == [A]


def test_requests_of_two_schools_at_once_each_get_their_own_answer(school) -> None:
    env, ids, auth = school
    ta, tb = teacher(auth, A, TEACHER_ID, (TEACHER,)), teacher(auth, B, TEACHER_ID, (TEACHER,))
    with client_for(env.container, auth=auth) as c:
        with ThreadPoolExecutor(8) as pool:
            got = list(pool.map(lambda h: c.get(f"/tasks/{ids['task']}", headers=h).status_code, [ta, tb] * 20))
        assert got == [200, 404] * 20
