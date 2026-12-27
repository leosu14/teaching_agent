"""Deciding on a lesson on a phone (the wrong-lesson approval found in the mobile review of 9233c50), in a real browser.

Below 1024 px a lesson's preview opens under its card. Its Approve used to stay above the preview, so the end of the
text met the next lesson's Approve, and one tap there released a lesson nobody had read, for good. Now a lesson is
decided only at the end of its own preview, beside its title and its learner, and approving asks first, naming both.
A rejection note survives a cancelled dialog, a failed request and a repaint; a lesson that cannot be decided says
why; and "approval is off" is said only when every class was read. From 1024 px up nothing moves: the buttons are on
the card and Approve is one click. The decisions go to the real API; only the previews' texts and the failures are
stubbed (the fixture has one generated lesson)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app.schemas.common import utcnow
from app.schemas.review import LessonRelease, ReleaseStatus
from app.schemas.task import TaskStatus
from tests.browser import test_teacher_dashboard as dashboard
from tests.browser import test_teacher_overview as overview

world, open_page = dashboard.world, dashboard.open_page
expect = pytest.importorskip("playwright.sync_api").expect

DESKTOP = {"width": 1280, "height": 900}
PHONES = pytest.mark.parametrize("viewport", [{"width": 375, "height": 667}, {"width": 390, "height": 844}],
                                 ids=["375", "390"])
LESSONS = {  # newest first, as the page lists them: task -> (learner, topic, the title its preview shows)
    "task-ana": ("Ana Ruiz", "preterite", "Finished actions in the past"),
    "task-ben": ("Ben Okafor", "imperfect", "How things used to be"),
    "task-chi": ("Chi Tanaka", "subjunctive", "Wishes and doubts"),
}
NOTE = "Too advanced: revisit the endings first."


@pytest.fixture
def lessons(world):
    """A class with approval on and three finished lessons of three learners waiting; `statuses()` reads them back."""
    c = world.container
    made = c.classes.create(teacher_id="teacher-web", tenant_id=None, name="Spanish B1")
    room = next(k for k in c.classes.repository.for_teacher("teacher-web", None) if k.class_id == made.class_id)
    c.classes.set_lesson_approval(room, True)
    now = utcnow()
    for age, (task_id, (name, topic, _)) in enumerate(LESSONS.items()):
        learner = f"learner-{task_id}"
        profile = c.memory.get_or_create(learner)
        profile.display_name = name
        c.memory._repo.save(profile)
        c.classes.join(learner, made.join_code, tenant_id=None)
        hold(world, made.class_id, task_id, learner, topic, now - timedelta(minutes=age))

    class Lessons:
        class_id = made.class_id
        classroom = room

        @staticmethod
        def statuses() -> dict[str, str]:
            return {t: c.lesson_releases.status(t).value for t in LESSONS}

    return Lessons


def hold(world, class_id, task_id, learner_id, topic, requested_at, status=TaskStatus.COMPLETED) -> None:
    c = world.container
    task = c.task_service.get(world.lesson_task).model_copy(deep=True)
    task.task_id, task.learner_id, task.status = task_id, learner_id, status
    task.plan.lesson_request.topic = topic
    assert c.lesson_releases._tasks.create(task)
    c.lesson_releases.repository.request(LessonRelease(task_id=task_id, learner_id=learner_id, class_id=class_id,
                                                       status=ReleaseStatus.PENDING, requested_at=requested_at))


def open_lessons(world, open_page, viewport, where="#/lessons"):
    page = open_page(world.url, "/app/teacher.html#/class/none", world.teacher, viewport=viewport)
    page.get_by_test_id("error").wait_for()

    def preview(route):
        task_id = route.request.url.split("/")[-2]
        text = [f"Paragraph {n} of this lesson, long enough to fill a few lines on a phone's screen." for n in range(20)]
        route.fulfill(status=200, content_type="application/json", body=json.dumps({
            "lesson_id": f"lesson-{task_id}", "task_id": task_id, "title": LESSONS[task_id][2], "introduction": [],
            "sections": [{"section_id": "s1", "purpose": "teach", "heading": "Reading", "paragraphs": text,
                          "examples": [], "analogy": None, "images": []}], "summary": [], "withheld": 0}))

    page.route("**/lessons/*/preview", preview)
    page.goto(f"{world.url}/app/teacher.html{where}")
    card(page, "task-ana").wait_for()
    return page


def card(page, task_id):
    return page.locator(f'[data-testid=pending-lesson][data-task="{task_id}"]')


def read(page, task_id) -> None:
    card(page, task_id).get_by_test_id("preview").click()
    expect(page.get_by_test_id("lesson-preview").locator("h3")).to_have_text(LESSONS[task_id][2])


def refuse(route) -> None:
    route.fulfill(status=503, content_type="application/json", body="{}")


def first_approve_after_the_preview(page):
    """What a teacher who has read to the end taps: the first Approve below the lesson's last line."""
    page.evaluate("""() => {
        const end = [...document.querySelectorAll('[data-testid=lesson-preview] .reading p')].pop().getBoundingClientRect().bottom;
        const below = [...document.querySelectorAll('[data-testid=approve]')].filter((b) => b.getBoundingClientRect().top >= end);
        below.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top)[0].id = 'next-approve'; }""")
    return page.locator("#next-approve")


@PHONES
def test_the_approve_after_a_preview_approves_the_lesson_just_read(world, lessons, open_page, viewport) -> None:
    """The regression: before the fix this tap released Ben's lesson while the teacher was reading Ana's."""
    page = open_lessons(world, open_page, viewport)
    read(page, "task-ana")
    first_approve_after_the_preview(page).click()
    if page.get_by_test_id("dialog").count():
        page.get_by_test_id("dialog-confirm").click()
    expect(page.get_by_test_id("pending-lesson")).to_have_count(2)
    assert lessons.statuses() == {"task-ana": "APPROVED", "task-ben": "PENDING", "task-chi": "PENDING"}
    assert page.problems == []


@PHONES
def test_only_the_lesson_being_read_can_be_decided_and_it_is_named(world, lessons, open_page, viewport) -> None:
    page = open_lessons(world, open_page, viewport)
    expect(page.get_by_test_id("approve")).to_have_count(0)  # nothing read yet: nothing to decide
    expect(page.get_by_test_id("reject")).to_have_count(0)
    expect(card(page, "task-ana").locator(".hint")).to_have_text("Open the preview to approve or reject this lesson.")
    for task_id in ("task-ben", "task-ana", "task-chi"):  # down, up and past the lesson read before
        read(page, task_id)
        name, _, title = LESSONS[task_id]
        expect(page.get_by_test_id("approve")).to_have_count(1)
        expect(page.get_by_test_id("reject")).to_have_count(1)
        decision = page.get_by_test_id("lesson-preview").get_by_test_id("lesson-decision")
        assert decision.get_attribute("data-task") == task_id
        expect(decision.get_by_test_id("decision-lesson")).to_have_text(title)
        expect(decision.get_by_test_id("decision-learner")).to_have_text(name)
        last_line = page.locator(".reading p").last.bounding_box()
        approve = decision.get_by_test_id("approve").bounding_box()
        assert approve["y"] >= last_line["y"] + last_line["height"] and approve["height"] >= 44
        assert dashboard.no_horizontal_scroll(page)
    assert page.problems == []


@PHONES
def test_approving_asks_first_naming_the_learner_and_the_lesson(world, lessons, open_page, viewport) -> None:
    page = open_lessons(world, open_page, viewport)
    sent = []
    page.on("request", lambda r: sent.append(r.url) if r.method == "POST" else None)
    read(page, "task-ana")
    read(page, "task-ben")
    page.get_by_test_id("approve").click()
    dialog = page.get_by_test_id("dialog")
    expect(dialog.locator("h2")).to_have_text('Approve "How things used to be" for Ben Okafor?')
    assert "Ana" not in dialog.inner_text() and "cannot undo" in dialog.inner_text()
    for cancel in (lambda: page.get_by_test_id("dialog-cancel").click(), lambda: page.keyboard.press("Escape")):
        cancel()
        expect(dialog).to_have_count(0)
        assert sent == [] and set(lessons.statuses().values()) == {"PENDING"}
        page.get_by_test_id("approve").click()
    page.get_by_test_id("dialog-confirm").click()
    expect(page.get_by_test_id("pending-lesson")).to_have_count(2)
    assert [u.split("/")[-2:] for u in sent] == [["task-ben", "approve"]]
    assert lessons.statuses() == {"task-ana": "PENDING", "task-ben": "APPROVED", "task-chi": "PENDING"}
    assert page.problems == []


@PHONES
def test_a_preview_still_loading_or_failed_offers_no_decision(world, lessons, open_page, viewport) -> None:
    page = open_lessons(world, open_page, viewport)
    read(page, "task-ana")
    held = []
    page.route("**/lessons/task-ben/preview", lambda r: held.append(r))
    with page.expect_request("**/lessons/task-ben/preview"):
        card(page, "task-ben").get_by_test_id("preview").click()
    expect(page.get_by_test_id("approve")).to_have_count(0)  # not Ana's, which is no longer shown, nor Ben's yet
    refuse(held[0])
    page.get_by_test_id("lesson-preview").get_by_test_id("error").wait_for()
    expect(page.get_by_test_id("approve")).to_have_count(0)
    read(page, "task-chi")
    expect(page.get_by_test_id("lesson-decision")).to_have_attribute("data-task", "task-chi")


def test_leaving_the_page_closes_the_question(world, lessons, open_page) -> None:
    """Back under an open dialog: the lesson it asks about is no longer shown, so it cannot be confirmed."""
    page = open_lessons(world, open_page, {"width": 390, "height": 844})
    read(page, "task-ana")
    page.get_by_test_id("approve").click()
    page.get_by_test_id("dialog").wait_for()
    page.evaluate("location.hash = '#/classes'")
    expect(page.locator("main h1")).to_have_text("Classes")
    expect(page.get_by_test_id("dialog")).to_have_count(0)
    assert set(lessons.statuses().values()) == {"PENDING"}


def test_the_decision_follows_the_width(world, lessons, open_page) -> None:
    """A tablet turned across 1024 px keeps the lesson read and its decision, on the side that width uses."""
    page = open_lessons(world, open_page, {"width": 1000, "height": 800})
    read(page, "task-ben")
    expect(page.get_by_test_id("approve")).to_have_count(1)
    page.set_viewport_size(DESKTOP)
    expect(page.get_by_test_id("approve")).to_have_count(3)
    expect(card(page, "task-ben").get_by_test_id("approve")).to_be_visible()
    page.set_viewport_size({"width": 1000, "height": 800})
    expect(page.get_by_test_id("approve")).to_have_count(1)
    expect(page.get_by_test_id("lesson-decision")).to_have_attribute("data-task", "task-ben")


@pytest.mark.parametrize("viewport", [{"width": 375, "height": 667}, {"width": 390, "height": 844}, DESKTOP],
                         ids=["375", "390", "desktop"])
def test_a_rejection_note_is_kept_until_the_lesson_is_rejected(world, lessons, open_page, viewport) -> None:
    page = open_lessons(world, open_page, viewport)
    read(page, "task-ana")

    def reject(task_id="task-ana"):
        scope = card(page, task_id) if viewport is DESKTOP else page.get_by_test_id("lesson-decision")
        scope.get_by_test_id("reject").click()

    reject()
    if viewport is not DESKTOP:
        expect(page.get_by_test_id("dialog").locator("h2")).to_have_text('Reject "Finished actions in the past" for Ana Ruiz?')
    note = page.get_by_test_id("dialog-note")
    note.fill(NOTE)
    page.keyboard.press("Escape")
    expect(page.get_by_test_id("dialog")).to_have_count(0)
    reject()
    expect(note).to_have_value(NOTE)

    page.route("**/reject", refuse)
    page.get_by_test_id("dialog-confirm").click()
    page.get_by_test_id("error").wait_for()
    read(page, "task-ben")  # another lesson's note is its own
    reject("task-ben")
    expect(note).to_have_value("")
    page.get_by_test_id("dialog-cancel").click()
    expect(card(page, "task-ana").get_by_test_id("error")).to_be_visible()
    read(page, "task-ana")
    reject()
    expect(note).to_have_value(NOTE)
    page.unroute("**/reject")
    page.get_by_test_id("dialog-confirm").click()
    expect(page.get_by_test_id("pending-lesson")).to_have_count(2)
    [stored] = world.container.lesson_releases.for_class(lessons.classroom, ReleaseStatus.REJECTED)
    assert (stored.task_id, stored.note) == ("task-ana", NOTE)
    assert page.problems == []


@PHONES
def test_a_rejection_that_fails_after_a_repaint_says_so_and_keeps_its_note(world, lessons, open_page, viewport) -> None:
    page = open_lessons(world, open_page, viewport)
    held = []
    page.route("**/task-ana/reject", lambda r: held.append(r))
    read(page, "task-ana")
    page.get_by_test_id("reject").click()
    page.get_by_test_id("dialog-note").fill(NOTE)
    with page.expect_request("**/task-ana/reject"):
        page.get_by_test_id("dialog-confirm").click()
    read(page, "task-ben")
    page.get_by_test_id("approve").click()
    page.get_by_test_id("dialog-confirm").click()
    expect(page.get_by_test_id("pending-lesson")).to_have_count(2)  # repainted without Ben's
    refuse(held[0])
    expect(card(page, "task-ana").get_by_test_id("error")).to_be_visible()
    read(page, "task-ana")
    page.get_by_test_id("reject").click()
    expect(page.get_by_test_id("dialog-note")).to_have_value(NOTE)
    with page.expect_request("**/task-ana/reject"):
        page.get_by_test_id("dialog-confirm").click()
    expect(page.get_by_test_id("error")).to_have_count(0)  # the old failure is not shown beside the new try
    refuse(held[1])
    expect(page.get_by_test_id("error")).to_have_count(1)
    assert lessons.statuses() == {"task-ana": "PENDING", "task-ben": "APPROVED", "task-chi": "PENDING"}


def test_a_note_survives_an_expired_sign_in_but_not_a_sign_out(world, lessons, open_page) -> None:
    page = open_lessons(world, open_page, {"width": 390, "height": 844})
    page.route("**/reject", lambda r: r.fulfill(status=401, content_type="application/json", body="{}"))
    read(page, "task-ana")
    page.get_by_test_id("reject").click()
    page.get_by_test_id("dialog-note").fill(NOTE)
    page.get_by_test_id("dialog-confirm").click()
    page.get_by_test_id("token").fill(world.teacher)
    page.get_by_test_id("sign-in").click()  # reloads the page
    read(page, "task-ana")
    page.get_by_test_id("reject").click()
    expect(page.get_by_test_id("dialog-note")).to_have_value(NOTE)
    page.keyboard.press("Escape")
    notes = "Object.keys(sessionStorage).filter((k) => k.startsWith('ta.note.')).length"
    assert page.evaluate(notes) == 1
    page.get_by_test_id("menu-toggle").click()
    with page.expect_navigation():
        page.locator("#sign-out").click()
    assert page.evaluate(notes) == 0


@pytest.mark.parametrize("viewport", [{"width": 375, "height": 667}, DESKTOP], ids=["375", "desktop"])
def test_one_decision_at_a_time(world, lessons, open_page, viewport) -> None:
    """While a decision is sent, its lesson takes no other; after a failure it can be tried again."""
    page = open_lessons(world, open_page, viewport)
    held = []
    page.route("**/task-ana/approve", lambda r: held.append(r))
    read(page, "task-ana")
    scope = card(page, "task-ana") if viewport is DESKTOP else page.get_by_test_id("lesson-decision")
    with page.expect_request("**/task-ana/approve"):
        scope.get_by_test_id("approve").click()
        if viewport is not DESKTOP:
            page.get_by_test_id("dialog-confirm").click()
    expect(scope.get_by_test_id("approve")).to_be_disabled()
    expect(scope.get_by_test_id("reject")).to_be_disabled()
    refuse(held[0])
    expect(scope.get_by_test_id("error")).to_be_visible()
    expect(scope.get_by_test_id("approve")).to_be_enabled()
    expect(scope.get_by_test_id("reject")).to_be_enabled()
    expect(scope.get_by_test_id("approve")).to_be_focused()  # disabling it had taken the focus away


@pytest.mark.parametrize("viewport", [{"width": 375, "height": 667}, DESKTOP], ids=["375", "desktop"])
def test_a_decision_that_lands_after_leaving_and_coming_back_is_said(world, lessons, open_page, viewport) -> None:
    page = open_lessons(world, open_page, viewport)
    held = []
    page.route("**/task-ana/approve", lambda r: held.append(r))
    read(page, "task-ana")
    page.get_by_test_id("approve").first.click()
    if viewport is not DESKTOP:
        page.get_by_test_id("dialog-confirm").click()
    expect(page.locator("[data-testid=approve]:disabled")).to_have_count(1)
    page.evaluate("location.hash = '#/classes'")
    expect(page.locator("main h1")).to_have_text("Classes")
    page.evaluate("location.hash = '#/lessons'")
    card(page, "task-ana").wait_for()
    held[0].continue_()
    expect(card(page, "task-ana").get_by_role("status")).to_have_text("You approved this lesson.")
    assert lessons.statuses() == {"task-ana": "APPROVED", "task-ben": "PENDING", "task-chi": "PENDING"}


@pytest.mark.parametrize("viewport", [{"width": 375, "height": 667}, DESKTOP], ids=["375", "desktop"])
def test_a_lesson_that_cannot_be_decided_says_why(world, lessons, open_page, viewport) -> None:
    says = {TaskStatus.RUNNING: ("being prepared", "Still being prepared"),
            TaskStatus.WAITING: ("on hold", "waiting, usually for the learner's answers. You can preview it once it is ready."),
            TaskStatus.PAUSED: ("paused", "Its preparation is paused. You can preview it once it is resumed and ready."),
            TaskStatus.FAILED: ("failed", "could not be prepared"),
            TaskStatus.CANCELLED: ("cancelled", "was cancelled before it was ready")}
    for status in says:
        hold(world, lessons.class_id, f"task-{status.value}", "learner-task-ana", "accents", utcnow(), status)
    page = open_lessons(world, open_page, viewport)
    for status, (badge, why) in says.items():
        lesson = card(page, f"task-{status.value}")
        expect(lesson.locator(".badge")).to_have_text(badge)
        expect(lesson.locator(".hint")).to_contain_text(why)
        expect(lesson.get_by_test_id("preview")).to_be_disabled()
        assert lesson.get_by_test_id("approve").count() == (1 if viewport is DESKTOP else 0)
        if viewport is DESKTOP:
            expect(lesson.get_by_test_id("approve")).to_be_disabled()
            expect(lesson.get_by_test_id("reject")).to_be_disabled()


@PHONES
def test_approval_is_called_off_only_when_every_class_was_read(world, open_page, viewport) -> None:
    a = overview.make_class(world, "Reads fine")
    b = overview.make_class(world, "Cannot be read")
    page = open_page(world.url, "/app/teacher.html#/lessons", world.teacher, viewport=viewport)
    expect(page.get_by_test_id("lessons-off")).to_contain_text("Lesson approval is off")  # true: neither class has it on

    page.route(f"**/classes/{b}/dashboard", refuse)
    page.reload()
    expect(page.get_by_test_id("lessons-unknown")).to_contain_text("No lesson is waiting in the classes that loaded.")
    expect(page.get_by_test_id("lessons-partial")).to_contain_text("Cannot be read")
    expect(page.get_by_test_id("lessons-pending")).to_have_text("Waiting")  # not "Waiting (0)"
    page.route(f"**/classes/{a}/dashboard", refuse)
    page.reload()
    expect(page.get_by_test_id("lessons-unknown")).to_contain_text("Reload the page to try again.")
    expect(page.get_by_test_id("lessons-off")).to_have_count(0)


def test_on_a_desktop_the_buttons_stay_on_the_card_and_approve_is_one_click(world, lessons, open_page) -> None:
    page = open_lessons(world, open_page, DESKTOP)
    for task_id in LESSONS:
        assert card(page, task_id).locator("button").all_inner_texts() == ["Preview", "Approve", "Reject"]
    read(page, "task-ana")
    pane, ana = page.get_by_test_id("lesson-preview"), card(page, "task-ana")
    assert ana.bounding_box()["x"] + ana.bounding_box()["width"] <= pane.bounding_box()["x"]
    expect(pane.get_by_role("button")).to_have_count(0)
    expect(page.get_by_test_id("lesson-decision")).to_have_count(0)
    ana.get_by_test_id("reject").click()
    expect(page.get_by_test_id("dialog").locator("h2")).to_have_text("Reject this lesson?")
    page.get_by_test_id("dialog-cancel").click()
    card(page, "task-ben").get_by_test_id("approve").click()
    expect(page.get_by_test_id("pending-lesson")).to_have_count(2)
    expect(page.get_by_test_id("dialog")).to_have_count(0)
    assert lessons.statuses() == {"task-ana": "PENDING", "task-ben": "APPROVED", "task-chi": "PENDING"}
    assert page.problems == []
