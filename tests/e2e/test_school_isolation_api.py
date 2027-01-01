"""School isolation over HTTP: nobody of one school reaches anything of another, on any route, with any id.

`school` is the security matrix's world (learner A with every kind of resource, and their teacher) moved into
`school-a`. The attackers are signed in properly, in `school-b` or in no school."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import insert, text, update

from app.api.auth import AUTHOR, TEACHER
from app.schemas.common import utcnow
from app.schemas.learner_record import derived_record_id
from app.schemas.learner import LearnerProfileInput
from app.storage.orm import ClassMemberRow, ClassRow, LearnerRecordRow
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
        assert c.put("/learners/ana", json={"display_name": "A", "preferences": {}}).status_code == 200
        in_b = auth.headers("ana", tenant_id=B)
        assert c.put(f"/learners/{record}", json={"display_name": "B", "preferences": {}},
                     headers=in_b).status_code == 200
        for tenant in (A, B, None):
            thief = auth.headers(record, tenant_id=tenant, user_id="thief")
            assert c.get("/me", headers=thief).json()["learner_ids"] == []
            assert c.get(f"/learners/{record}", headers=thief).json() == NOT_FOUND


def test_reads_make_no_record_and_the_first_change_does(container) -> None:
    auth = TestAuth()
    with client_for(container, "ana", auth=auth, tenant_id=A) as c:
        before = rows(container)
        assert c.get("/me").json()["learner_ids"] == ["ana"] and c.get("/learners/ana").status_code == 404
        assert rows(container) == before
        assert c.put("/learners/ana", json={"display_name": "Ana", "preferences": {}}).status_code == 200
        with container._sessions() as s:
            row = s.get(LearnerRecordRow, "ana")
            assert (row.external_id, row.tenant_id) == ("ana", A)
        assert c.delete("/learners/ana").json()["records"] == {"learners": 1, "learner_records": 1}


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


def test_schools_claiming_one_id_at_once_never_share_a_record(container) -> None:
    auth = TestAuth()
    tenants = [f"school-{i}" for i in range(6)] + [None]
    with client_for(container, auth=auth) as c:
        for round_ in range(4):
            learner = f"racer-{round_}"
            headers = [auth.headers(learner, tenant_id=t) for t in tenants]

            def start(h, learner=learner):
                return c.put(f"/learners/{learner}", json={"display_name": "x", "preferences": {}}, headers=h)

            with ThreadPoolExecutor(len(tenants)) as pool:
                statuses = [r.status_code for r in pool.map(start, headers)]
            assert statuses.count(200) == 1 and set(statuses) == {200, 404}, statuses
            scopes = [c.get("/me", headers=h).json()["learner_ids"] for h in headers]
            assert len({s[0] for s in scopes}) == len(tenants)  # every school its own record
            assert sum(c.get(f"/learners/{learner}", headers=h).status_code == 200 for h in headers) == 1


def test_requests_of_two_schools_at_once_each_get_their_own_answer(school) -> None:
    env, ids, auth = school
    ta, tb = teacher(auth, A, TEACHER_ID, (TEACHER,)), teacher(auth, B, TEACHER_ID, (TEACHER,))
    with client_for(env.container, auth=auth) as c:
        with ThreadPoolExecutor(8) as pool:
            got = list(pool.map(lambda h: c.get(f"/tasks/{ids['task']}", headers=h).status_code, [ta, tb] * 20))
        assert got == [200, 404] * 20
