"""The Teacher Dashboard redesign (design system v2, PR 2, issue #90) in a real browser.

The pages over every class (Lessons, Review, Assignments, Classes) act on the right class through the class routes, and
one class that cannot be read leaves the rest on screen; a rejection asks for its optional note in the page's own
dialog (no native prompt or confirm anywhere), and Decided lists it with the note; an answer in two classes is listed
once; the roster sorts and filters by keyboard and becomes a card per learner on a phone; the join code has a Copy
button; every teacher view fits every width without sideways scroll; and the rendered teacher components meet WCAG AA
contrast in both themes (#89 review F5), disabled buttons included (F3). Every click goes through the page's own script
against the real API; nothing is stubbed but the model providers (and, where named, one class's read)."""

from __future__ import annotations

import json
import re

import pytest

from app.api.routes import web
from tests.browser import test_teacher_dashboard as dashboard
from tests.browser import test_teacher_overview as overview

world, open_page = dashboard.world, dashboard.open_page
PHONE, no_horizontal_scroll = dashboard.PHONE, dashboard.no_horizontal_scroll

expect = pytest.importorskip("playwright.sync_api").expect
DESKTOP = {"width": 1280, "height": 900}


def no_native_dialogs(page) -> None:
    page.on("dialog", lambda d: page.problems.append(f"native dialog: {d.type} {d.message}"))


def test_the_page_uses_no_native_dialog() -> None:
    js = (web.WEB_DIR / "teacher.js").read_text(encoding="utf-8")
    assert not re.search(r"window\.(prompt|confirm|alert)\(|\b(prompt|confirm|alert)\(", js.replace("confirmDialog(", ""))


def test_a_rejection_asks_for_its_note_in_the_page_and_decided_shows_it(world, open_page) -> None:
    a, _, _ = overview.busy_world(world)
    page = open_page(world.url, "/app/teacher.html#/lessons", world.teacher, viewport=DESKTOP)
    no_native_dialogs(page)
    lesson = page.get_by_test_id("pending-lesson")
    lesson.wait_for()
    assert page.locator("main h1").inner_text() == "Lessons"
    assert page.get_by_test_id("lessons-pending").get_attribute("aria-pressed") == "true"

    # the preview opens in the pane beside the list
    page.get_by_test_id("preview").click()
    pane = page.get_by_test_id("lesson-preview")
    pane.locator("h3").wait_for()
    assert lesson.bounding_box()["x"] + lesson.bounding_box()["width"] <= pane.bounding_box()["x"]
    assert world.item["expected_answer"] not in page.locator("main").inner_text()

    # Escape cancels the dialog and gives focus back to Reject; nothing is sent
    page.get_by_test_id("reject").click()
    dialog = page.get_by_test_id("dialog")
    expect(dialog).to_be_visible()
    expect(page.get_by_test_id("dialog-note")).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(page.get_by_test_id("reject")).to_be_focused()
    assert world.container.lesson_releases.status(world.lesson_task).value == "PENDING"

    page.get_by_test_id("reject").click()
    page.get_by_test_id("dialog-note").fill("Too advanced for this group.")
    page.get_by_test_id("dialog-confirm").click()
    page.get_by_text("No lesson is waiting for you.").wait_for()
    assert world.container.lesson_releases.status(world.lesson_task).value == "REJECTED"

    page.get_by_test_id("lessons-decided").click()
    decided = page.get_by_test_id("decided-lesson")
    decided.wait_for()
    assert decided.get_attribute("data-task") == world.lesson_task
    assert "rejected" in decided.inner_text()
    assert page.get_by_test_id("decided-note").inner_text().endswith("Too advanced for this group.")
    # and in the class's own Lessons view
    page.goto(f"{world.url}/app/teacher.html#/class/{a}/lessons")
    page.get_by_test_id("lessons-decided").click()
    page.get_by_test_id("decided-lesson").wait_for()
    assert page.problems == []


def test_review_over_every_class_lists_an_answer_once_and_decides_it(world, open_page) -> None:
    a, _, _ = overview.busy_world(world)  # the learner's one undecided answer is open in A and in B
    page = open_page(world.url, "/app/teacher.html#/review", world.teacher, viewport=DESKTOP)
    no_native_dialogs(page)
    item = page.get_by_test_id("uncertain-item")
    item.wait_for()
    assert item.count() == 1 and "also in Overview B" in item.inner_text()
    assert page.locator(f'[data-testid=review-group][data-class="{a}"]').count() == 1
    assert world.item["expected_answer"] not in page.locator("main").inner_text()
    page.get_by_test_id("override-partial").click()
    expect(page.get_by_test_id("dialog")).to_be_visible()
    page.get_by_test_id("dialog-cancel").click()
    assert world.container.assessment_service.override_of("overview-unsure") is None
    page.get_by_test_id("override-partial").click()
    page.get_by_test_id("dialog-confirm").click()
    page.get_by_text("Nothing to review. Every answer was graded.").wait_for()
    assert world.container.assessment_service.override_of("overview-unsure").outcome == "PARTIAL"
    page.get_by_test_id("show-settled").check()
    page.get_by_test_id("overridden").first.wait_for()
    assert page.problems == []


def test_a_class_that_fails_to_load_leaves_the_other_classes_on_each_page(world, open_page) -> None:
    _, b, _ = overview.busy_world(world)
    page = open_page(world.url, "/app/teacher.html#/class/none", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("error").wait_for()
    page.route(f"**/classes/{b}/dashboard", lambda r: r.fulfill(
        status=500, content_type="application/json", body=json.dumps({"detail": "boom"})))
    for path, ready, partial in (("#/lessons", "pending-lesson", "lessons-partial"),
                                 ("#/assignments", "assignment-group", "assignments-partial"),
                                 ("#/review", "uncertain-item", "review-partial")):
        page.goto(f"{world.url}/app/teacher.html{path}")
        page.get_by_test_id(ready).first.wait_for()
        note = page.get_by_test_id(partial)
        assert "Overview B" in note.inner_text() and note.get_by_role("link").get_attribute("href") == f"#/class/{b}"
        assert "boom" not in page.locator("main").inner_text()
    assert page.problems == []


def test_the_roster_sorts_and_filters_by_keyboard_and_is_a_card_per_learner_on_a_phone(world, open_page) -> None:
    a, _, _ = overview.busy_world(world)
    page = open_page(world.url, f"/app/teacher.html#/class/{a}", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("learner-row").wait_for()
    assert page.get_by_test_id("roster-count").inner_text() == "1 learner"
    page.get_by_test_id("roster-sort").focus()
    page.keyboard.press("ArrowDown")
    assert page.get_by_test_id("roster-sort").input_value() == "progress"
    page.get_by_test_id("roster-filter").focus()
    page.keyboard.press("Space")
    assert page.get_by_test_id("roster-filter").is_checked()
    assert "need a look" in page.get_by_test_id("roster-count").inner_text()
    assert page.get_by_test_id("learner-row").count() == 1  # the fixture's learner has concepts that need work

    phone = open_page(world.url, f"/app/teacher.html#/class/{a}", world.teacher, viewport=PHONE)
    row = phone.get_by_test_id("learner-row")
    row.wait_for()
    assert phone.evaluate("getComputedStyle(document.querySelector('[data-testid=learner-row]')).display") == "block"
    assert phone.locator("[data-testid=roster] thead").bounding_box()["width"] <= 1
    assert row.bounding_box()["width"] <= PHONE["width"] and no_horizontal_scroll(phone)
    assert page.problems == [] and phone.problems == []


def test_the_join_code_is_shown_once_with_a_copy_button(world, open_page, browser) -> None:
    page = open_page(world.url, "/app/teacher.html#/classes", world.teacher, viewport=DESKTOP)
    no_native_dialogs(page)
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=world.url)
    page.get_by_text("No classes yet").wait_for()
    page.get_by_test_id("class-name").fill("Copy class")
    page.get_by_test_id("create-class").click()
    code = page.get_by_test_id("join-code").inner_text().strip()
    page.get_by_test_id("copy-join-code").click()
    expect(page.get_by_test_id("copy-status")).to_have_text("Copied.")
    assert page.evaluate("navigator.clipboard.readText()") == code

    # a new code from Settings, after the page's own confirmation
    page.get_by_test_id("nav-settings").click()
    page.locator("#settings").wait_for()
    assert page.get_by_test_id("join-code").count() == 0  # shown once
    page.get_by_test_id("rotate-code").click()
    page.get_by_test_id("dialog-confirm").click()
    fresh = page.get_by_test_id("join-code")
    fresh.wait_for()
    assert fresh.inner_text().strip() not in ("", code)
    assert page.problems == []


VIEWS = ["#/", "#/classes", "#/assignments", "#/lessons", "#/review", "#/class/{a}", "#/class/{b}/assignments",
         "#/class/{a}/lessons", "#/class/{a}/review", "#/class/{a}/settings", "#/class/{a}/learner/{learner}",
         "#/class/{b}/assignment/{assignment}"]


def assignment_of(world, class_id: str) -> str:
    from fastapi.testclient import TestClient

    from app.api.app import create_app
    from app.api.auth import TEACHER

    headers = world.test_auth.headers(user_id="teacher-web", roles=(TEACHER,))
    with TestClient(create_app(world.container, authenticator=world.test_auth.authenticator)) as client:
        return client.get(f"/classes/{class_id}/assignments", headers=headers).json()[0]["assignment_id"]


def ready(page) -> None:
    page.locator("main h1").first.wait_for()
    expect(page.get_by_test_id("busy")).to_have_count(0)


def test_every_teacher_view_fits_every_width(world, open_page) -> None:
    a, b, _ = overview.busy_world(world)
    views = [v.format(a=a, b=b, learner=world.learner_id, assignment=assignment_of(world, b)) for v in VIEWS]
    page = open_page(world.url, "/app/teacher.html#/", world.teacher, viewport=DESKTOP)
    ready(page)
    for width in (360, 390, 768, 1024, 1280, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        for view in views:
            page.goto(f"{world.url}/app/teacher.html{view}")
            ready(page)
            assert no_horizontal_scroll(page), (width, view)
    assert page.problems == []


# The WCAG 2 contrast of rendered text against the first opaque background behind it.
RENDERED_CONTRAST_JS = """(selectors) => {
    const parse = (c) => (c.match(/[\\d.]+/g) || []).map(Number);
    const lum = ([r, g, b]) => [r, g, b].map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; })
        .reduce((s, v, i) => s + v * [0.2126, 0.7152, 0.0722][i], 0);
    const backdrop = (el) => { for (let e = el; e; e = e.parentElement) {
        const c = parse(getComputedStyle(e).backgroundColor); if (c.length === 3 || (c.length === 4 && c[3] === 1)) return c; }
        return parse(getComputedStyle(document.body).backgroundColor); };
    const out = [];
    for (const sel of selectors) for (const el of [...document.querySelectorAll(sel)].slice(0, 3)) {
        if (!el.getClientRects().length) continue;
        const [a, b] = [lum(parse(getComputedStyle(el).color)), lum(backdrop(el))].sort((x, y) => y - x);
        out.push([sel, Math.round(((a + 0.05) / (b + 0.05)) * 100) / 100]);
    }
    return out; }"""
COMPONENTS = [".tile-value", ".tile-label", ".tile-note", ".badge", ".kpi-label", ".kpi-value", ".crumbs a",
              ".crumbs li[aria-current]", ".eyebrow", ".page-header p", ".sidebar a", ".nav-count", "button",
              "button.secondary", "button:disabled", ".answer", ".answer .who", ".question-text", ".decide-label",
              ".dialog p", ".dialog h2", "th", "td", ".muted", ".hint", ".tabs a"]


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_rendered_teacher_components_meet_wcag_contrast(world, browser, scheme) -> None:
    a, _, _ = overview.busy_world(world)
    context = browser.new_context(viewport={"width": 900, "height": 900}, color_scheme=scheme,
                                  reduced_motion="reduce")  # no colour transition half-way when measured
    try:
        page = context.new_page()
        page.add_init_script(f"sessionStorage.setItem('ta.token', {json.dumps(world.teacher)})")
        low = []
        for view in ("#/", f"#/class/{a}", f"#/class/{a}/lessons", f"#/class/{a}/review", f"#/class/{a}/learner/{world.learner_id}"):
            page.goto(f"{world.url}/app/teacher.html{view}")
            ready(page)
            if view.endswith("/lessons"):  # a disabled button (as while a request runs), and the confirmation dialog
                page.get_by_test_id("preview").click()  # below 1024 px the decision is at the end of the preview
                page.get_by_test_id("lesson-decision").wait_for()
                page.evaluate("document.querySelector('[data-testid=approve]').disabled = true")
                page.get_by_test_id("reject").click()
                page.get_by_test_id("dialog").wait_for()
            low += [(view, sel, r) for sel, r in page.evaluate(RENDERED_CONTRAST_JS, COMPONENTS) if r < 4.5]
            if page.get_by_test_id("dialog").count():
                page.keyboard.press("Escape")
        assert low == []
        page.goto(f"{world.url}/app/teacher.html#/class/{a}/lessons")
        ready(page)
        page.get_by_test_id("preview").click()
        page.get_by_test_id("approve").wait_for()
        page.evaluate("document.querySelector('[data-testid=approve]').disabled = true")
        opacity = page.evaluate("getComputedStyle(document.querySelector('[data-testid=approve]')).opacity")
        assert float(opacity) == 1  # a muted palette, not a faded button (#89 review F3)
    finally:
        context.close()


# --- review of 5afe49a: late answers never paint over what the teacher moved on to ----------------------------------

def test_a_late_preview_does_not_replace_the_lesson_now_selected(world, open_page) -> None:
    """Two lessons waiting: the first one's preview answers after the second's, and is dropped."""
    from fastapi.testclient import TestClient

    from app.api.app import create_app
    from app.api.auth import TEACHER

    a, _, _ = overview.busy_world(world)
    headers = world.test_auth.headers(user_id="teacher-web", roles=(TEACHER,))
    with TestClient(create_app(world.container, authenticator=world.test_auth.authenticator)) as client:
        [held] = client.get(f"/classes/{a}/lessons?status=PENDING", headers=headers).json()
        reading = client.get(f"/classes/{a}/lessons/{held['task_id']}/preview", headers=headers).json()
    second = {**held, "task_id": "task-second", "topic": "second topic"}
    page = open_page(world.url, "/app/teacher.html#/class/none", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("error").wait_for()
    page.route(f"**/classes/{a}/lessons?status=PENDING", lambda r: r.fulfill(
        status=200, content_type="application/json", body=json.dumps([held, second])))
    slow = []
    page.route(f"**/classes/{a}/lessons/{held['task_id']}/preview", lambda r: slow.append(r))
    page.route(f"**/classes/{a}/lessons/task-second/preview", lambda r: r.fulfill(
        status=200, content_type="application/json", body=json.dumps({**reading, "title": "Second lesson"})))
    page.goto(f"{world.url}/app/teacher.html#/class/{a}/lessons")
    page.get_by_test_id("pending-lesson").nth(1).wait_for()
    with page.expect_request(f"**/lessons/{held['task_id']}/preview"):
        page.get_by_test_id("preview").nth(0).click()
    page.get_by_test_id("preview").nth(1).click()
    pane = page.get_by_test_id("lesson-preview")
    expect(pane.locator("h3")).to_have_text("Second lesson")
    with page.expect_response(f"**/lessons/{held['task_id']}/preview"):
        slow[0].continue_()
    page.evaluate("new Promise((done) => setTimeout(done, 100))")
    assert pane.locator("h3").inner_text() == "Second lesson" and pane.get_attribute("data-task") == "task-second"
    assert page.locator(".pending-lesson.selected").get_attribute("data-task") == "task-second"
    assert page.problems == []


def test_a_change_that_answers_after_the_teacher_moved_on_does_not_repaint_the_old_view(world, open_page) -> None:
    a, _, _ = overview.busy_world(world)
    page = open_page(world.url, f"/app/teacher.html#/class/{a}/review", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("uncertain-item").wait_for()
    held = []
    page.route("**/attempts/*/override", lambda r: held.append(r))
    with page.expect_request("**/attempts/*/override"):
        page.get_by_test_id("override-correct").click()
        page.get_by_test_id("dialog-confirm").click()
    page.get_by_test_id("nav-classes").click()  # to the Overview, while the override is in flight
    page.get_by_test_id("tiles").wait_for()
    with page.expect_response("**/attempts/*/override"):
        held[0].continue_()
    page.evaluate("new Promise((done) => setTimeout(done, 300))")
    assert page.locator("main h1").inner_text() == "Overview" and page.get_by_test_id("tiles").count() == 1
    page.get_by_test_id("nav-all-review").click()  # and the sidebar still loads where it points
    page.get_by_text("Nothing to review. Every answer was graded.").wait_for()
    assert page.locator("main h1").inner_text() == "Review" and page.problems == []


def test_the_rejection_note_is_limited_to_what_the_api_accepts(world, open_page) -> None:
    overview.busy_world(world)
    page = open_page(world.url, "/app/teacher.html#/lessons", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("reject").click()
    note = page.get_by_test_id("dialog-note")
    assert note.get_attribute("maxlength") == "500"  # app/schemas/review.py NOTE_MAX
    note.fill("x" * 600)
    assert len(note.input_value()) == 500
    page.get_by_test_id("dialog-confirm").click()
    page.get_by_text("No lesson is waiting for you.").wait_for()
    assert world.container.lesson_releases.status(world.lesson_task).value == "REJECTED"
    assert page.problems == []
