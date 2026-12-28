"""Class assignments end to end in a real browser (Important item 3, #62).

A teacher assigns a course topic with a due date to their class on the class page; the learner sees it on Today as a
goal "assigned by your teacher", with the due date, and may pause and resume it (nothing else). The teacher follows
the learner on the assignment's page, moves the due date into the past (the learner then sees it overdue, display
only), and cancels it. Every click goes through the pages' own scripts against the real API."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.api.app import create_app
from app.api.auth import TEACHER
from app.content.course import concepts_of, read_course, summarize
from app.curriculum.planner import targets_for_level
from tests.auth import TestAuth
from tests.browser.conftest import serve
from tests.learning_cycle_fixtures import LEARNER

expect = pytest.importorskip("playwright.sync_api").expect

TIMEOUT = 30000
PHONE = {"width": 390, "height": 844}


def token_for(auth: TestAuth, *learner_ids: str, **kw) -> str:
    return auth.headers(*learner_ids, **kw)["Authorization"].removeprefix("Bearer ")


@pytest.fixture
def world(cycle_env_at):
    from fastapi.testclient import TestClient

    env = cycle_env_at("base")
    c = env.container
    auth = TestAuth()
    app = create_app(c, authenticator=auth.authenticator)
    teacher_headers = auth.headers(user_id="teacher-web", roles=(TEACHER,))
    with TestClient(app) as client:
        made = client.post("/classes", json={"name": "Spanish B1"}, headers=teacher_headers).json()
        joined = client.post(f"/learners/{LEARNER}/classes", json={"join_code": made["join_code"]},
                             headers=auth.headers(LEARNER))
        assert joined.status_code == 201, joined.text
    served = serve(app)

    class World:
        url = served.url
        container = c
        class_id = made["class_id"]
        teacher = token_for(auth, user_id="teacher-web", roles=(TEACHER,))
        student = token_for(auth, LEARNER)

        def new_class(self, name: str) -> str:
            with TestClient(app) as client:
                return client.post("/classes", json={"name": name}, headers=teacher_headers).json()["class_id"]

        def assign(self, body: dict) -> dict:
            with TestClient(app) as client:  # its own thread and event loop, not the browser's
                r = client.post(f"/classes/{made['class_id']}/assignments", json=body, headers=teacher_headers)
                assert r.status_code == 201, r.text
                return r.json()

    yield World()
    served.stop()


@pytest.fixture
def open_page(browser):
    contexts = []

    def opener(url: str, path: str, token: str, viewport: dict | None = None, *, now: datetime | None = None,
               tz: str | None = None, courses: list | None = None):
        """`now`: the time the page's own clock shows (the server keeps the real one); `courses`: GET /courses."""
        options = {k: v for k, v in (("viewport", viewport), ("timezone_id", tz)) if v}
        context = browser.new_context(**options)
        contexts.append(context)
        page = context.new_page()
        if now is not None:
            page.clock.set_fixed_time(now)
        if courses is not None:
            page.route("**/courses", lambda r: r.fulfill(json=courses))
        page.set_default_timeout(TIMEOUT)
        page.problems = []
        page.on("console", lambda m: page.problems.append(m.text)
                if m.type == "error" and not m.text.startswith("Failed to load resource") else None)
        page.on("pageerror", lambda e: page.problems.append(str(e)))
        page.add_init_script(f"sessionStorage.setItem('ta.token', {json.dumps(token)})")
        page.goto(f"{url}{path}")
        return page

    yield opener
    for c in contexts:
        c.close()


def assigned_card(page):
    return page.locator("[data-testid=goal]", has=page.get_by_test_id("assigned-by"))


def test_a_teacher_assigns_a_topic_and_the_learner_works_on_it(world, open_page) -> None:
    teacher = open_page(world.url, f"/app/teacher.html#/class/{world.class_id}/assignments", world.teacher)
    teacher.get_by_text("No assignments yet").wait_for()  # and the New assignment form open: the next step
    teacher.get_by_test_id("assignment-title").fill("The preterite")
    teacher.get_by_test_id("assignment-description").fill("Finished actions in the past.")
    teacher.get_by_test_id("assignment-subject").fill("spanish")  # the fixture knowledge base lists no courses
    teacher.get_by_test_id("assignment-topics").fill("preterite")
    due = teacher.get_by_test_id("assignment-due-input").input_value()
    assert due.endswith("T23:59")  # a week ahead, at the end of the teacher's day
    teacher.get_by_test_id("create-assignment").click()
    row = teacher.get_by_test_id("assignment-row")
    row.wait_for()
    assert "The preterite" in row.inner_text() and "preterite" in row.inner_text()
    assert teacher.get_by_test_id("assignment-totals").inner_text() == "0 of 1 learner completed"

    # a topic the course does not have is refused with the API's reason (the form folds away once one exists)
    assert teacher.get_by_test_id("assignment-title").is_hidden()
    teacher.get_by_test_id("new-assignment-toggle").click()
    teacher.get_by_test_id("assignment-title").fill("Klingon")
    teacher.get_by_test_id("assignment-subject").fill("spanish")
    teacher.get_by_test_id("assignment-topics").fill("no such topic")
    teacher.get_by_test_id("create-assignment").click()
    teacher.get_by_test_id("error").wait_for()
    assert "no topic called" in teacher.get_by_test_id("error").inner_text()

    student = open_page(world.url, "/app/#/learning", world.student)  # goals in full are on My Learning
    card = assigned_card(student)
    card.wait_for()
    text = card.inner_text()
    assert "The preterite" in text and "Assigned by your teacher in Spanish B1" in text and "due" in text
    assert "Finished actions in the past." in text
    card.get_by_test_id("pause-goal").click()
    assigned_card(student).get_by_test_id("resume-goal").wait_for()
    # a repaint of the same page: focus is back on the control (now Resume), not on the page heading
    assert student.evaluate("document.activeElement.dataset.testid") == "resume-goal"
    assert "Paused" in assigned_card(student).get_by_test_id("goal-status").inner_text()
    assigned_card(student).get_by_test_id("resume-goal").click()
    assigned_card(student).get_by_test_id("pause-goal").wait_for()
    assigned_card(student).get_by_test_id("goal-priority").select_option("1")
    student.wait_for_function("() => document.querySelector('[data-testid=goal-priority]') && "
                              "document.querySelector('[data-testid=goal-priority]').value === '1'")

    teacher.get_by_test_id("assignment-link").click()
    teacher.get_by_test_id("assignment-summary").wait_for()
    learner = teacher.get_by_test_id("assignment-learner")
    assert learner.count() == 1 and "not started" in learner.inner_text()
    # the due date moves into the past: overdue, display only
    teacher.get_by_test_id("change-due-input").fill("2020-01-01T09:00")
    teacher.get_by_test_id("change-due").click()
    teacher.get_by_text("past due").wait_for()
    assert "overdue" in teacher.get_by_test_id("assignment-learner").inner_text()
    student.reload()
    assigned_card(student).get_by_test_id("overdue").wait_for()
    assert assigned_card(student).get_by_test_id("pause-goal").is_visible()  # still the learner's to work on

    teacher.get_by_test_id("cancel-assignment").click()
    teacher.get_by_test_id("dialog-confirm").click()  # the page's own confirmation, not window.confirm
    teacher.get_by_test_id("assignment-learner").get_by_text("cancelled").wait_for()
    assert teacher.get_by_test_id("cancel-assignment").count() == 0
    student.reload()
    assigned_card(student).wait_for()
    assert "Cancelled" in assigned_card(student).inner_text()
    assert assigned_card(student).get_by_test_id("pause-goal").count() == 0
    student.goto(f"{world.url}/app/#/learning")
    student.get_by_test_id("assignment").wait_for()
    assert "The preterite" in student.get_by_test_id("assignments").inner_text()
    assert teacher.problems == [] and student.problems == []  # no script error, no CSP violation


def test_the_assignment_pages_fit_a_phone(world, open_page) -> None:
    made = world.assign({"title": "The preterite", "domain": "spanish", "topics": ["preterite"],
                         "due_at": "2099-01-01T12:00:00Z"})
    for path, ready in ((f"/app/teacher.html#/class/{world.class_id}/assignments", "assignment-row"),
                        ("/app/teacher.html#/assignments", "assignment-row"),
                        (f"/app/teacher.html#/class/{world.class_id}/assignment/{made['assignment_id']}",
                         "assignment-learner")):
        page = open_page(world.url, path, world.teacher, viewport=PHONE)
        page.get_by_test_id(ready).wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), path
        assert page.problems == []
    student = open_page(world.url, "/app/#/learning", world.student, viewport=PHONE)
    assigned_card(student).wait_for()
    assert student.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


# --- the New assignment form (#62, UX) -------------------------------------------------------------------------------

COURSE = {"course_id": "es", "title": "Spanish", "subject": "spanish", "framework": "cefr", "levels": ["A2", "B1"],
          "units": 14, "concepts": 14, "probes": 0, "concepts_per_level": {},
          "topics": ["preterite", "subjunctive", *(f"another topic {i}" for i in range(12))]}
FORM = "/app/teacher.html#/class/{}/assignments"


def fill(page, title: str = "The preterite", topic: str = "preterite") -> None:
    page.get_by_test_id("assignment-title").fill(title)
    page.get_by_test_id("assignment-topic").and_(page.locator(f"[value='{topic}']")).check()


def due_soon(page) -> str:
    """The Assignments page's own count, e.g. "1 due in 7 days"."""
    page.get_by_test_id("assignment-group").first.wait_for()
    return page.locator("main").inner_text().split("overdue · ")[1].split("\n")[0]


def listed_today(page) -> bool:
    page.get_by_test_id("today-tasks").wait_for()
    return page.get_by_test_id("task-assignment").count() == 1


def in_view(page, testid: str) -> bool:
    return page.get_by_test_id(testid).evaluate(
        "e => { const r = e.getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight; }")


@pytest.mark.parametrize("tz, now, due", [
    # the last end of day within 7 x 24 hours: six days ahead, or seven in the day's last minute
    ("UTC", "2030-06-10T12:00:00Z", "2030-06-16T23:59"),
    ("Asia/Tokyo", "2030-06-10T14:59:30Z", "2030-06-17T23:59"),  # 23:59:30 there
    ("America/New_York", "2030-10-28T04:30:00Z", "2030-11-02T23:59"),  # 00:30, and the clocks go back on 3 November
    ("America/New_York", "2030-03-05T05:30:00Z", "2030-03-11T23:59"),  # 00:30, and they go forward on 10 March
])
def test_the_default_due_date_counts_as_due_soon_for_teacher_and_student(world, open_page, tz, now, due) -> None:
    now = datetime.fromisoformat(now)
    teacher = open_page(world.url, FORM.format(world.class_id), world.teacher, now=now, tz=tz, courses=[COURSE])
    assert teacher.get_by_test_id("assignment-due-input").input_value() == due
    fill(teacher)
    teacher.get_by_test_id("create-assignment").click()
    teacher.get_by_test_id("assignment-created").wait_for()
    everywhere = open_page(world.url, "/app/teacher.html#/assignments", world.teacher, now=now, tz=tz)
    assert due_soon(everywhere) == "1 due in 7 days"
    # the student counts the same instant, in whatever time zone they are
    student = open_page(world.url, "/app/#/", world.student, now=now, tz="Pacific/Auckland")
    assert listed_today(student)


def test_teacher_and_student_share_the_exact_seven_day_boundary(world, open_page) -> None:
    due = datetime(2030, 6, 17, 12, 0, tzinfo=timezone.utc)
    world.assign({"title": "The preterite", "domain": "spanish", "topics": ["preterite"], "due_at": due.isoformat()})
    for early, soon in ((timedelta(0), True), (timedelta(milliseconds=1), False)):
        now = due - timedelta(days=7) - early
        teacher = open_page(world.url, "/app/teacher.html#/assignments", world.teacher, now=now, tz="Asia/Tokyo")
        assert due_soon(teacher) == f"{int(soon)} due in 7 days"
        student = open_page(world.url, "/app/#/", world.student, now=now, tz="America/New_York")
        assert listed_today(student) is soon


def test_what_is_missing_is_said_beside_the_button_on_a_phone(world, open_page) -> None:
    page = open_page(world.url, FORM.format(world.class_id), world.teacher, viewport=PHONE, courses=[COURSE])
    sent = []
    page.on("request", lambda r: sent.append(r.url) if r.method == "POST" else None)
    submit, error = page.get_by_test_id("create-assignment"), page.get_by_test_id("error")

    page.get_by_test_id("assignment-title").fill("   ")  # only spaces, and no topic
    submit.click()
    assert error.locator("li").all_inner_texts() == ["Give the assignment a title.", "Choose at least one topic."]
    assert in_view(page, "error") and in_view(page, "create-assignment")
    assert page.get_by_test_id("assignment-title").get_attribute("aria-invalid") == "true"

    fill(page)
    page.get_by_test_id("assignment-due-input").fill("2020-01-01T09:00")
    submit.click()
    assert error.inner_text() == "The due date has already passed. Choose a later date and time."
    assert in_view(page, "error")
    assert page.get_by_test_id("assignment-title").get_attribute("aria-invalid") is None  # that one is right now
    page.get_by_test_id("assignment-due-input").fill("")
    submit.click()
    assert error.inner_text() == "Choose a due date and time."
    assert sent == []  # none of these reached the API
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth") and page.problems == []


def test_the_servers_refusal_of_a_past_due_date_is_shown_beside_the_button(world, open_page) -> None:
    page = open_page(world.url, FORM.format(world.class_id), world.teacher, viewport=PHONE, courses=[COURSE],
                     now=datetime(2020, 1, 1, tzinfo=timezone.utc))  # a computer whose clock is wrong
    fill(page)
    page.get_by_test_id("create-assignment").click()
    page.get_by_test_id("error").wait_for()
    assert page.get_by_test_id("error").inner_text() == "The due date has already passed. Choose a later date and time."
    assert in_view(page, "error") and page.get_by_test_id("create-assignment").is_enabled()
    assert page.get_by_test_id("assignment-created").count() == 0


def test_a_new_assignment_is_confirmed_and_a_repeated_one_is_not(world, open_page) -> None:
    page = open_page(world.url, FORM.format(world.class_id), world.teacher, viewport=PHONE, courses=[COURSE])
    explained = page.get_by_test_id("assignment-explained").inner_text()
    for text in ("not notified", "Plan my path", "mastered the assigned skills, not when they finish a lesson",
                 "wait for your approval", "cannot be changed afterwards", "cancel the assignment and assign again"):
        assert text in explained
    due = page.get_by_test_id("assignment-due-input").input_value()

    def submit() -> None:
        fill(page)
        page.get_by_test_id("assignment-due-input").fill(due)
        page.get_by_test_id("create-assignment").click()

    submit()
    created = page.get_by_test_id("assignment-created")
    created.wait_for()
    text = created.inner_text()
    assert "Assignment created: The preterite" in text and "Assigned to 1 current learner, due " in text
    assert "not notified" in text and "Plan my path" in text
    assert in_view(page, "assignment-created")
    assert page.evaluate("document.activeElement.id") == "assignment-created"

    page.get_by_test_id("new-assignment-toggle").click()
    submit()  # the same content again
    duplicate = page.get_by_test_id("assignment-duplicate")
    duplicate.wait_for()
    assert "No new assignment was created." in duplicate.inner_text() and in_view(page, "assignment-duplicate")
    assert created.count() == 0  # not even the first one's confirmation
    assert page.get_by_test_id("assignment-row").count() == 1
    fill(page, title="The preterite, again")  # what the message says to do
    page.get_by_test_id("create-assignment").click()
    created.wait_for()
    assert page.get_by_test_id("assignment-row").count() == 2 and duplicate.count() == 0
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth") and page.problems == []


def test_an_empty_class_is_not_told_that_learners_got_it(world, open_page) -> None:
    page = open_page(world.url, FORM.format(world.new_class("Nobody yet")), world.teacher, courses=[COURSE])
    fill(page)
    page.get_by_test_id("create-assignment").click()
    page.get_by_test_id("assignment-created").wait_for()
    text = page.get_by_test_id("assignment-created").inner_text()
    assert "No learner has it yet, because this class is empty." in text and "Learners who join get it then" in text
    assert "Assigned to" not in text and page.problems == []


def test_enter_in_the_title_brings_the_message_into_view(world, open_page) -> None:
    page = open_page(world.url, FORM.format(world.class_id), world.teacher, viewport=PHONE, courses=[COURSE])
    page.get_by_test_id("assignment-title").fill("The preterite")
    page.get_by_test_id("assignment-title").press("Enter")  # the keyboard's Go: the button is far below the screen
    page.get_by_test_id("error").wait_for()
    assert page.get_by_test_id("error").inner_text() == "Choose at least one topic."
    assert in_view(page, "error")


def test_a_retry_after_a_lost_answer_shows_the_assignment_it_made(world, open_page) -> None:
    page = open_page(world.url, FORM.format(world.class_id), world.teacher, courses=[COURSE])
    lost = []

    def lose_the_first_answer(route) -> None:
        if route.request.method == "POST" and not lost:
            lost.append(route.fetch().status)  # the server made it, and the answer never arrives
            return route.abort()
        route.continue_()

    page.route("**/assignments", lose_the_first_answer)
    fill(page)
    page.get_by_test_id("create-assignment").click()
    page.get_by_test_id("error").wait_for()
    assert lost == [201] and page.get_by_test_id("assignment-row").count() == 0
    page.get_by_test_id("create-assignment").click()
    page.get_by_test_id("assignment-duplicate").wait_for()
    page.get_by_test_id("assignment-row").wait_for()  # the list under the message shows it too
    assert page.get_by_test_id("assignment-created").count() == 0


@pytest.mark.parametrize("totals, says, never", [
    ({"learners": 3, "not_assigned": 1}, ["Assigned to 2 current learners", "1 learner could not get it"], "empty"),
    ({"learners": 1, "not_assigned": 1}, ["1 learner could not get it"], "empty"),
])
def test_the_confirmation_counts_only_learners_who_got_it(world, open_page, totals, says, never) -> None:
    page = open_page(world.url, FORM.format(world.class_id), world.teacher, courses=[COURSE])

    def answer(route) -> None:
        if route.request.method != "POST":
            return route.continue_()
        made = route.fetch()
        route.fulfill(response=made, json={**made.json(), "totals": totals})

    page.route("**/assignments", answer)
    fill(page)
    page.get_by_test_id("create-assignment").click()
    page.get_by_test_id("assignment-created").wait_for()
    text = page.get_by_test_id("assignment-created").inner_text()
    assert all(s in text for s in says) and never not in text
    assert ("Assigned to" in text) == (totals["learners"] > totals["not_assigned"])


def test_a_new_assignment_is_confirmed_even_when_the_page_cannot_reload(world, open_page) -> None:
    page = open_page(world.url, FORM.format(world.class_id), world.teacher, courses=[COURSE])
    page.get_by_test_id("assignment-title").wait_for()
    page.route("**/dashboard", lambda r: r.fulfill(status=503, json={}))
    fill(page)
    page.get_by_test_id("create-assignment").click()
    page.get_by_test_id("error").wait_for()
    assert "Assigned to 1 current learner" in page.get_by_test_id("assignment-created").inner_text()


# --- opening the form from the page over every class, and what a level covers ---------------------------------------


@pytest.mark.parametrize("viewport", [None, PHONE])
def test_new_assignment_on_the_all_classes_page_opens_that_classs_form(world, open_page, viewport) -> None:
    other = world.new_class("Another class")
    world.assign({"title": "Already there", "domain": "spanish", "topics": ["preterite"],
                  "due_at": "2099-01-01T12:00:00Z"})  # a class with assignments keeps its form closed otherwise
    page = open_page(world.url, "/app/teacher.html#/assignments", world.teacher, viewport, courses=[COURSE])
    title = page.get_by_test_id("assignment-title")
    page.get_by_role("link", name="New assignment in Spanish B1").click()
    expect(title).to_be_focused()  # one click, and typing goes into the title
    expect(title).to_be_in_viewport()
    assert page.locator("main h1").inner_text() == "Spanish B1"
    assert page.evaluate("location.hash") == f"#/class/{world.class_id}/assignments/new"
    assert page.get_by_test_id("new-assignment-toggle").get_attribute("aria-expanded") == "true"
    assert page.get_by_test_id("nav-assignments").get_attribute("aria-current") == "page"

    page.go_back()  # one step, to where the teacher came from
    page.get_by_test_id("assignment-group").first.wait_for()
    page.go_forward()
    expect(title).to_be_focused()
    page.reload()
    expect(title).to_be_focused()

    fill(page, title="Made from there")
    page.get_by_test_id("create-assignment").click()
    page.get_by_test_id("assignment-created").wait_for()
    assert "Made from there" in page.get_by_test_id("assignments").inner_text()  # in the class it was opened for
    # the form has served: the address is the list's, so a reload does not open an empty form, and Back still works
    assert page.evaluate("location.hash") == f"#/class/{world.class_id}/assignments"
    assert title.is_hidden()
    page.reload()
    page.get_by_test_id("assignment-row").first.wait_for()
    assert title.is_hidden() and page.get_by_test_id("assignment-created").count() == 0
    page.go_back()
    page.get_by_test_id("assignment-group").first.wait_for()

    page.get_by_role("link", name="New assignment in Another class").click()  # the other class's link, its form
    expect(title).to_be_focused()
    assert page.evaluate("location.hash") == f"#/class/{other}/assignments/new" and page.problems == []


@pytest.mark.parametrize("leave, address, heading", [("nav-classes", "#/", "Overview"), (None, "#/assignments", "Assignments")])
def test_a_late_answer_leaves_the_page_the_teacher_went_to_alone(world, open_page, leave, address, heading) -> None:
    page = open_page(world.url, "/app/teacher.html#/assignments", world.teacher, courses=[COURSE])
    held = []
    page.route(f"**/classes/{world.class_id}/assignments",
               lambda r: held.append(r) if r.request.method == "POST" else r.continue_())
    page.get_by_role("link", name="New assignment in Spanish B1").click()
    expect(page.get_by_test_id("assignment-title")).to_be_focused()
    fill(page)
    with page.expect_request(lambda r: r.method == "POST"):
        page.get_by_test_id("create-assignment").click()
    page.get_by_test_id(leave).click() if leave else page.go_back()
    expect(page.locator("main h1")).to_have_text(heading)
    with page.expect_response(lambda r: r.request.method == "POST") as answered:
        held[0].continue_()
    assert answered.value.status == 201
    answered.value.finished()
    page.evaluate("() => new Promise((r) => setTimeout(r, 200))")  # the page has handled the answer
    assert page.evaluate("location.hash") == address
    assert page.locator("main h1").inner_text() == heading and page.problems == []


def test_the_classs_own_assignments_link_still_leaves_the_form_closed(world, open_page) -> None:
    world.assign({"title": "Already there", "domain": "spanish", "topics": ["preterite"],
                  "due_at": "2099-01-01T12:00:00Z"})
    page = open_page(world.url, FORM.format(world.class_id) + "/new", world.teacher, courses=[COURSE])
    expect(page.get_by_test_id("assignment-title")).to_be_focused()  # a deep link opens it too
    page.get_by_test_id("nav-assignments").click()
    expect(page.locator("#assignments")).to_be_focused()
    assert page.get_by_test_id("assignment-title").is_hidden() and page.problems == []


def course(**kw) -> dict:
    return {**COURSE, "levels": ["A1", "A2", "B1", "B2"], "concepts_per_level": {"A1": 1, "A2": 11, "B1": 13, "B2": 7},
            **kw}


def test_a_level_says_which_levels_and_how_many_skills_it_covers(world, open_page) -> None:
    french = course(course_id="fr", title="French", subject="french", levels=["A1", "A2"],
                    concepts_per_level={"A1": 4, "A2": 5})
    page = open_page(world.url, FORM.format(world.class_id), world.teacher, PHONE, courses=[course(), french])
    scope, level = page.get_by_test_id("assignment-level-scope"), page.get_by_test_id("assignment-level")
    page.get_by_test_id("assignment-title").wait_for()
    assert scope.count() == 0  # course topics: nothing to say
    page.get_by_test_id("assignment-kind").select_option("level")
    assert scope.inner_text() == "A1 is the lowest level: 1 skill."
    for chosen, text in (("A2", "A2 includes A1: 12 skills."), ("B1", "B1 includes A1 and A2: 25 skills."),
                         ("B2", "B2 includes A1, A2 and B1: 32 skills."), ("A2", "A2 includes A1: 12 skills.")):
        level.select_option(chosen)
        assert scope.inner_text() == text
    page.get_by_test_id("assignment-subject").select_option("french")  # that course's own numbers
    level.select_option("A2")
    assert scope.inner_text() == "A2 includes A1: 9 skills."
    page.get_by_test_id("create-assignment").click()  # refused (no title): still said, and still the field's own text
    page.get_by_test_id("error").wait_for()
    assert scope.inner_text() == "A2 includes A1: 9 skills."
    assert level.get_attribute("aria-describedby") == scope.get_attribute("id")
    page.get_by_test_id("assignment-kind").select_option("topics")
    assert scope.count() == 0
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth") and page.problems == []


@pytest.mark.parametrize("second, says", [
    # a level covers the whole subject: a second course of it adds its skills up to that level
    ({"levels": ["A2", "B1"], "concepts_per_level": {"A2": 2, "B1": 3}}, "A2 includes A1: 14 skills."),
    # levels the chosen course does not have: their order is not known here, so no number is claimed
    ({"levels": ["B2", "C1"], "concepts_per_level": {"B2": 2, "C1": 3}}, "A2 includes every spanish skill up to that level."),
])
def test_a_level_counts_every_course_of_the_subject(world, open_page, second, says) -> None:
    page = open_page(world.url, FORM.format(world.class_id), world.teacher,
                     courses=[course(), course(course_id="es-2", title="More Spanish", **second)])
    page.get_by_test_id("assignment-kind").select_option("level")
    page.get_by_test_id("assignment-level").select_option("A2")
    assert page.get_by_test_id("assignment-level-scope").inner_text() == says


def test_the_count_shown_for_the_bundled_course_is_what_the_api_assigns(world, open_page) -> None:
    pilot = read_course(Path(__file__).parents[2] / "courses" / "spanish-a1-b1.json")
    page = open_page(world.url, FORM.format(world.class_id), world.teacher,
                     courses=[summarize(pilot).model_dump(mode="json")])
    page.get_by_test_id("assignment-kind").select_option("level")
    for level in pilot.levels:
        page.get_by_test_id("assignment-level").select_option(level)
        assigned = len(targets_for_level(concepts_of(pilot), level, pilot.levels))  # what a level resolves to
        assert page.get_by_test_id("assignment-level-scope").inner_text().endswith(f": {assigned} skills.")


# --- the teaching language -------------------------------------------------------------------------------------------


def test_the_teacher_chooses_the_teaching_language_and_the_learner_sees_it(world, open_page) -> None:
    teacher = open_page(world.url, FORM.format(world.class_id), world.teacher, courses=[COURSE])
    sent = []
    teacher.on("request", lambda r: sent.append(r.post_data_json) if r.method == "POST" else None)
    language = teacher.get_by_test_id("assignment-language")
    expect(teacher.get_by_label("Teaching language")).to_have_count(1)
    expect(language.locator("option")).to_have_text(["English", "Spanish"])
    assert language.input_value() == "en"
    # the dashboard's own language is another matter: changing it changes the names, not the choice
    teacher.get_by_test_id("language-select").select_option("es")
    expect(language.locator("option")).to_have_text(["inglés", "español"])
    assert language.input_value() == "en" and sent == []
    teacher.get_by_test_id("language-select").select_option("en")
    fill(teacher)
    language.select_option("es")
    teacher.get_by_test_id("create-assignment").click()
    teacher.get_by_test_id("assignment-created").wait_for()
    assert [body["teaching_language"] for body in sent] == ["es"]
    teacher.get_by_test_id("assignment-link").click()
    line = teacher.get_by_test_id("assignment-summary").get_by_test_id("assignment-language")
    assert line.inner_text() == "Teaching language: Spanish"

    student = open_page(world.url, "/app/#/learning", world.student)
    writes = []
    student.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
    shown = assigned_card(student).get_by_test_id("teaching-language")
    assert shown.inner_text() == "Teaching language: Spanish"
    assert "Teaching language: Spanish" in student.get_by_test_id("assignment").inner_text()
    student.get_by_test_id("language-select").select_option("zh")
    expect(shown).to_have_text("教学语言：西班牙语")
    student.reload()
    expect(shown).to_have_text("教学语言：西班牙语")
    assert writes == []  # the interface's language is the page's own: nothing is sent
    [goal] = [g for g in world.container.curriculum_service.goals(LEARNER) if "assignment_id" in g.metadata]
    assert goal.metadata["teaching_language"] == "es"
    assert teacher.problems == [] and student.problems == []


def test_an_assignment_from_before_says_whose_language_it_uses(world, open_page) -> None:
    made = world.assign({"title": "The preterite", "domain": "spanish", "topics": ["preterite"],
                         "due_at": "2099-01-01T12:00:00Z"})
    teacher = open_page(world.url, f"/app/teacher.html#/class/{world.class_id}/assignment/{made['assignment_id']}",
                        world.teacher)
    assert "each learner's own setting" in teacher.get_by_test_id("assignment-language").inner_text()
    student = open_page(world.url, "/app/#/learning", world.student)
    assert assigned_card(student).get_by_test_id("teaching-language").inner_text() == "Teaching language: English"
