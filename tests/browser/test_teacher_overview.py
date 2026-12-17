"""The teacher Overview (PR #83) in a real browser: the dashboard's landing page at `#/`.

It reads only what the class pages already read (GET /classes, and per class its dashboard, pending lessons,
assignments and open UNCERTAIN grades) and shows the totals, what needs attention (each linking to its section of the
class page), a card per class (the class list and the New class form are on the Classes page since #90), and the most
recently active learners. A
learner in two of the teacher's classes, and their one undecided answer, count once. A class that cannot be loaded
shows its own error and the rest still loads; a slow Overview never paints over the page the teacher moved on to. It
sends no change of any kind. Every click goes through the page's own script against the real API."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app.api.app import create_app
from app.api.auth import TEACHER
from tests.browser import test_teacher_dashboard as dashboard

world, open_page = dashboard.world, dashboard.open_page
PHONE, no_horizontal_scroll = dashboard.PHONE, dashboard.no_horizontal_scroll

expect = pytest.importorskip("playwright.sync_api").expect
DESKTOP = {"width": 1280, "height": 900}


def make_class(world, name: str, *, join: bool = True) -> str:
    made = world.container.classes.create(teacher_id="teacher-web", tenant_id=None, name=name)
    if join:
        world.container.classes.join(world.learner_id, made.join_code, tenant_id=None)
    return made.class_id


def hold_lesson(world, class_id: str) -> None:
    """The fixture's generated lesson, held for this class's teacher (as tests/browser/test_teacher_dashboard.py)."""
    from app.schemas.common import utcnow
    from app.schemas.review import LessonRelease, ReleaseStatus

    world.container.lesson_releases.repository.request(LessonRelease(
        task_id=world.lesson_task, learner_id=world.learner_id, class_id=class_id, status=ReleaseStatus.PENDING,
        requested_at=utcnow()))


def assign_due_soon(world, class_id: str) -> None:
    from fastapi.testclient import TestClient

    from app.schemas.common import utcnow

    headers = world.test_auth.headers(user_id="teacher-web", roles=(TEACHER,))
    with TestClient(create_app(world.container, authenticator=world.test_auth.authenticator)) as client:
        r = client.post(f"/classes/{class_id}/assignments", headers=headers, json={
            "title": "The preterite", "domain": "spanish", "topics": ["preterite"],
            "due_at": (utcnow() + timedelta(days=2)).isoformat()})
        assert r.status_code == 201, r.text


def busy_world(world):
    """Class A: lesson approval with a held lesson; class B: the same learner, an assignment due in two days;
    class C: nobody yet. The learner's one UNCERTAIN answer is open in both A and B."""
    assert world.answer("uncertain", "overview-unsure")["grade"]["outcome"] == "UNCERTAIN"  # before the lesson is held
    a = make_class(world, "Overview A")
    world.container.classes.set_lesson_approval(next(k for k in world.container.classes.repository.for_teacher("teacher-web", None) if k.class_id == a), True)
    hold_lesson(world, a)
    b = make_class(world, "Overview B")
    assign_due_soon(world, b)
    c = make_class(world, "Overview C", join=False)
    return a, b, c


def tile(page, testid: str) -> str:
    return page.get_by_test_id(testid).get_by_test_id("tile-value").inner_text()


def row(page, class_id: str):
    return page.locator(f'[data-testid=attention-row][data-class="{class_id}"]')


def card(page, class_id: str):
    return page.locator(f'[data-testid=class-card][data-class="{class_id}"]')


def test_a_teacher_with_no_classes_is_welcomed_and_creates_one(world, open_page) -> None:
    page = open_page(world.url, "/app/teacher.html", world.teacher, viewport=DESKTOP)
    page.get_by_text("No classes yet").wait_for()
    assert page.locator("main h1").inner_text() == "Overview"
    nav = page.get_by_test_id("nav-classes")
    assert nav.inner_text() == "Overview" and nav.get_attribute("aria-current") == "page"
    assert nav.get_attribute("href") == "#/"
    assert page.get_by_test_id("welcome-steps").locator("li").count() == 3
    assert page.get_by_test_id("tiles").count() == 0 and page.get_by_test_id("attention").count() == 0
    page.get_by_test_id("class-name").fill("First class")
    page.get_by_test_id("create-class").click()
    page.get_by_test_id("join-code").wait_for()
    assert page.locator("main h1").inner_text() == "First class"
    assert page.get_by_test_id("crumbs").inner_text().startswith("Classes")
    page.get_by_test_id("nav-classes").click()  # the sidebar's Overview
    page.get_by_test_id("class-card").wait_for()
    assert page.locator("main h1").inner_text() == "Overview" and page.problems == []


def test_the_overview_counts_once_and_links_to_each_class_section(world, open_page) -> None:
    a, b, c = busy_world(world)
    context_requests = []
    page = open_page(world.url, "/app/teacher.html", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("tiles").wait_for()  # the first load is done: only the reload's requests are counted
    page.on("request", lambda r: context_requests.append((r.method, r.url)))
    page.reload()
    page.get_by_test_id("tiles").wait_for()

    # the totals: one learner in two classes, one held lesson, one undecided answer listed by both A and B
    assert tile(page, "tile-classes") == "3" and tile(page, "tile-learners") == "1"
    assert tile(page, "tile-lessons") == "1" and tile(page, "tile-review") == "1"
    assert tile(page, "tile-assignments") == "1"
    assert "0 overdue · 1 due in 7 days" in page.get_by_test_id("tile-assignments").inner_text()
    assert page.get_by_test_id("tiles-partial").count() == 0

    # what needs attention, per class, busiest first; C has nothing waiting
    assert page.get_by_test_id("attention-row").count() == 2
    assert page.get_by_test_id("attention-row").first.get_attribute("data-class") == a
    lessons = row(page, a).get_by_test_id("attention-lessons")
    assert lessons.inner_text() == "1 lesson to approve"
    assert lessons.get_attribute("aria-label") == "1 lesson to approve in Overview A"
    assert lessons.get_attribute("href") == f"#/class/{a}/lessons"
    assert row(page, a).get_by_test_id("attention-review").get_attribute("href") == f"#/class/{a}/review"
    assert row(page, b).get_by_test_id("attention-lessons").count() == 0
    assert row(page, b).get_by_test_id("attention-assignments").inner_text() == "Assignments: 1 due soon"
    assert row(page, c).count() == 0

    # the class cards and the class list; C says how learners join
    assert page.get_by_test_id("class-card").count() == 3 and page.get_by_test_id("class-row").count() == 0  # list: Classes
    assert tile(page, "tile-mastery").endswith("%")  # each learner once
    assert card(page, c).get_by_test_id("class-card-empty").is_visible()
    assert "1 learner" in card(page, a).inner_text()
    recent = page.get_by_test_id("recent-learner")  # the learner's latest activity, once, though on two rosters
    assert recent.count() == 1 and recent.first.get_attribute("data-learner") == world.learner_id

    # the Overview sends no change: GETs only, and only of the routes the class pages read
    api = [(m, u.split("/", 3)[3]) for m, u in context_requests if "/app/" not in u]
    assert api and all(m == "GET" for m, _ in api), api
    assert len([u for _, u in api if u.endswith("/uncertain-grades")]) == 3

    # quick actions: the busiest class's waiting lessons, and the New class form
    assert page.get_by_test_id("quick-busiest").get_attribute("href") == f"#/class/{a}/lessons"
    page.get_by_test_id("quick-new-class").click()  # the New class form is on the Classes page
    expect(page.get_by_test_id("class-name")).to_be_focused()
    assert page.evaluate("location.hash") == "#/classes"
    page.go_back()
    page.get_by_test_id("tiles").wait_for()
    lessons = row(page, a).get_by_test_id("attention-lessons")

    # each link lands on its class section, focus on its heading
    lessons.click()
    expect(page.locator("#lessons")).to_be_focused()
    assert page.locator("main h1").inner_text() == "Overview A"
    assert page.get_by_test_id("nav-lessons").get_attribute("aria-current") == "page"
    page.go_back()
    page.get_by_test_id("tiles").wait_for()
    row(page, b).get_by_test_id("attention-assignments").click()
    expect(page.locator("#assignments")).to_be_focused()
    assert page.locator("main h1").inner_text() == "Overview B"
    page.get_by_test_id("nav-classes").click()
    page.get_by_test_id("tiles").wait_for()
    assert page.get_by_test_id("nav-classes").get_attribute("aria-current") == "page"
    assert page.problems == []


def test_a_class_that_fails_to_load_does_not_hide_the_others(world, open_page) -> None:
    a, b, _ = busy_world(world)
    page = open_page(world.url, "/app/teacher.html#/class/none", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("error").wait_for()
    page.route(f"**/classes/{a}/dashboard", lambda r: r.fulfill(
        status=500, content_type="application/json", body=json.dumps({"detail": "boom"})))
    page.goto(f"{world.url}/app/teacher.html#/")
    page.get_by_test_id("tiles").wait_for()
    assert card(page, a).get_by_test_id("class-card-error").is_visible()
    assert card(page, a).get_by_test_id("class-card-link").get_attribute("href") == f"#/class/{a}"
    assert "leave out 1 class" in page.get_by_test_id("tiles-partial").inner_text()
    # B still counts: its own copy of the undecided answer and its assignment
    assert tile(page, "tile-review") == "1" and tile(page, "tile-lessons") == "0"
    assert row(page, b).count() == 1 and row(page, a).count() == 0
    assert page.get_by_test_id("class-card").count() == 3
    assert "boom" not in page.locator("main").inner_text()


def test_a_slow_overview_does_not_paint_over_the_next_page(world, open_page) -> None:
    a, b, _ = busy_world(world)
    held = []
    page = open_page(world.url, "/app/teacher.html#/class/none", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("error").wait_for()
    page.route(f"**/classes/{a}/dashboard", lambda r: held.append(r))
    with page.expect_request(f"**/classes/{a}/dashboard"):  # the Overview is past /classes, reading the classes
        page.goto(f"{world.url}/app/teacher.html#/")
    expect(page.get_by_test_id("busy")).to_be_visible()
    page.evaluate(f"location.hash = '#/class/{b}'")
    page.get_by_test_id("roster").wait_for()
    assert held, "the Overview's read of class A was not held"
    with page.expect_response(f"**/classes/{a}/dashboard"):
        for r in held:
            r.continue_()
    page.evaluate("new Promise((done) => setTimeout(done, 100))")  # the response's own handlers run first
    assert page.locator("main h1").inner_text() == "Overview B"
    assert page.get_by_test_id("tiles").count() == 0 and page.problems == []


def roster_of(learners):
    """Dashboard learners for `route.fulfill`: (id, hours since last active or None) pairs."""
    from app.schemas.common import utcnow

    now = utcnow()
    return [{"learner_id": lid, "display_name": f"Learner {lid}", "joined_at": now.isoformat(), "average_mastery": 0.5,
             "mastered": 0, "weak": 0, "due_for_review": 0, "lessons_completed": 0, "assessments_taken": 0,
             "goals": [], "cycles": 1, "current_cycle_status": None, "last_cycle_status": "COMPLETED",
             "last_active_at": None if hours is None else (now - timedelta(hours=hours)).isoformat(),
             "uncertain_open": 0, "assignments_overdue": 0} for lid, hours in learners]


def test_recently_active_learners_are_the_newest_eight_each_once(world, open_page) -> None:
    a, b, _ = busy_world(world)
    rosters = {a: roster_of([(f"l{i}", i + 1) for i in range(6)]),  # l0 newest of A
               b: roster_of([("l5", 0.5), ("l6", 7), ("l7", 8), ("l8", 9), ("l9", 10), ("never", None)])}

    from fastapi.testclient import TestClient

    headers = world.test_auth.headers(user_id="teacher-web", roles=(TEACHER,))
    with TestClient(create_app(world.container, authenticator=world.test_auth.authenticator)) as client:
        boards = {cid: {**client.get(f"/classes/{cid}/dashboard", headers=headers).json(), "learners": rosters[cid]}
                  for cid in rosters}

    def fake(class_id):  # Playwright passes (route, request) to a two-argument handler: one argument only
        return lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(boards[class_id]))

    page = open_page(world.url, "/app/teacher.html#/class/none", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("error").wait_for()
    for class_id in (a, b):
        page.route(f"**/classes/{class_id}/dashboard", fake(class_id))
    page.goto(f"{world.url}/app/teacher.html#/")
    page.get_by_test_id("recent").wait_for()
    rows = page.get_by_test_id("recent-learner")
    assert [r.get_attribute("data-learner") for r in rows.all()] == ["l5", "l0", "l1", "l2", "l3", "l4", "l6", "l7"]
    assert "Overview B" in rows.first.inner_text()  # l5's latest activity is listed under the class it came from
    assert rows.first.get_by_role("link").get_attribute("href") == f"#/class/{b}/learner/l5"
    assert page.problems == []


def test_an_expired_sign_in_stops_the_overview_loading(world, open_page) -> None:
    """Every class answers 401: the sign-in shows once, and no further class is read (it would repaint it)."""
    for i in range(10):
        make_class(world, f"Expired {i}", join=False)
    page = open_page(world.url, "/app/teacher.html#/class/none", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("error").wait_for()
    seen, held = [], []

    def expired(route):
        seen.append(route.request.url)
        if route.request.url.endswith("/uncertain-grades") and not held:
            held.append(route)  # one read still in flight when the sign-in shows
            return
        route.fulfill(status=401, content_type="application/json", body=json.dumps({"detail": "expired"}))

    page.route("**/classes/*/*", expired)
    page.goto(f"{world.url}/app/teacher.html#/")
    page.get_by_test_id("token").wait_for()
    page.get_by_test_id("token").fill("typed")
    assert held
    with page.expect_response("**/uncertain-grades"):
        held[0].fulfill(status=401, content_type="application/json", body=json.dumps({"detail": "expired"}))
    page.evaluate("new Promise((done) => setTimeout(done, 100))")  # the response's own handlers run first
    assert page.get_by_test_id("token").input_value() == "typed"  # its late 401 did not repaint the form
    assert len(seen) <= 4 * 4, seen  # at most the first batch of classes, never all ten
    assert page.get_by_test_id("tiles").count() == 0


@pytest.mark.parametrize("width", [320, 390, 768])
def test_the_overview_fits_a_phone_and_a_tablet(world, open_page, width) -> None:
    busy_world(world)
    page = open_page(world.url, "/app/teacher.html", world.teacher, viewport={**PHONE, "width": width})
    page.get_by_test_id("tiles").wait_for()
    assert no_horizontal_scroll(page)
    for locator in (page.get_by_test_id("tiles").locator("li"), page.get_by_test_id("class-card"),
                    page.get_by_test_id("attention-row")):
        for item in locator.all():
            box = item.bounding_box()
            assert box["x"] >= 0 and box["x"] + box["width"] <= width + 0.5
    for link in page.locator("[data-testid^=attention-]:is(a)").all():
        assert link.bounding_box()["height"] >= 24  # WCAG 2.5.8 target size
    for button in (page.get_by_test_id("quick-new-class"), page.get_by_test_id("quick-busiest")):
        assert button.bounding_box()["height"] >= 44
    if width < 1024:  # the menu still opens over the Overview
        page.get_by_test_id("menu-toggle").click()
        assert page.get_by_test_id("nav-classes").is_visible()
        page.keyboard.press("Escape")
    assert page.problems == []


def test_the_overview_reads_in_order_for_the_keyboard_and_a_screen_reader(world, open_page) -> None:
    busy_world(world)
    page = open_page(world.url, "/app/teacher.html", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("tiles").wait_for()
    assert page.locator("main h1").count() == 1
    headings = page.locator("main h2").all_inner_texts()
    assert headings == ["At a glance", "Needs attention", "Recently active learners", "Your classes"]
    assert page.get_by_role("group", name="Quick actions").count() == 1
    # after the skip link, the page starts at its quick actions
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    page.keyboard.press("Tab")
    expect(page.get_by_test_id("quick-busiest")).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.get_by_test_id("quick-new-class")).to_be_focused()
    for testid in ("tile-lessons", "tile-review", "tile-assignments"):  # the action tiles, each a link to its page
        page.keyboard.press("Tab")
        expect(page.get_by_test_id(testid).locator("a")).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.locator("[data-testid=attention-row] a").first).to_be_focused()
    assert page.problems == []
