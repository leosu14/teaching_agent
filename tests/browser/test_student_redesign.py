"""The student app redesign (redesign PR 3) in a real browser: the shell (top bar, phone tab bar, skip link), Today,
My Learning, Progress, History, the lesson reader and the learning session, driven through the page's own script
against the real API on mock providers. Layout checks run at phone, tablet and desktop widths in both colour schemes."""

from __future__ import annotations

import json

import pytest

from app.config.settings import Settings
from app.providers.llm.mock import MockLLMProvider
from app.providers.llm.mock_responders import default_responders
from app.schemas.learner import LearnerProfileInput
from app.services.container import build_container
from tests.browser.test_student_app import TIMEOUT, site, token_for  # noqa: F401
from tests.learning_cycle_fixtures import LEARNER

PHONE = {"width": 375, "height": 812}
TABLET = {"width": 768, "height": 1024}
LAPTOP = {"width": 1024, "height": 768}
DESKTOP = {"width": 1440, "height": 900}
WIDTHS = [PHONE, TABLET, LAPTOP, DESKTOP]
WIDTH_IDS = ["375", "768", "1024", "1440"]


@pytest.fixture
def open_page(browser):
    """`open_page(url, token, route="#/", viewport=None, scheme="light")`: a signed-in page; console errors and page
    errors (CSP violations included) are collected in `page.problems`."""
    contexts = []

    def opener(url: str, token: str, route: str = "#/", viewport: dict | None = None, scheme: str = "light"):
        context = browser.new_context(viewport=viewport or DESKTOP, color_scheme=scheme)
        contexts.append(context)
        page = context.new_page()
        page.set_default_timeout(TIMEOUT)
        page.problems = []
        page.on("console", lambda m: page.problems.append(m.text)
                if m.type == "error" and not m.text.startswith("Failed to load resource") else None)
        page.on("pageerror", lambda e: page.problems.append(str(e)))
        page.add_init_script(f"sessionStorage.setItem('ta.token', {json.dumps(token)})")
        page.goto(f"{url}/app/{route}")
        return page

    yield opener
    for c in contexts:
        c.close()


def fits(page) -> bool:
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def box(locator) -> dict:
    b = locator.bounding_box()
    assert b is not None
    return b


@pytest.fixture
def done(cycle_env_at, site):  # noqa: F811
    """A learner who finished one learning cycle: a lesson, a quick check, a practice session and mastery."""
    env = cycle_env_at("done")
    url, token = site(env.container, LEARNER)
    [cycle] = env.container.learning_cycle_service.repository.for_learner(LEARNER)
    return url, token, cycle


# --- the shell ------------------------------------------------------------------------------------------------------

def test_the_four_places_are_linked_and_marked_current(done, open_page) -> None:
    url, token, _ = done
    page = open_page(url, token)
    page.get_by_test_id("next-action").wait_for()
    for testid, ready, title in (("nav-learning", "skills", "My Learning"), ("nav-progress", "summary", "Progress"),
                                 ("nav-history", "history", "History"), ("nav-today", "today-stats", None)):
        page.get_by_test_id(testid).click()
        page.get_by_test_id(ready).wait_for()
        current = page.locator("#nav a[aria-current=page]")
        assert current.count() == 1 and current.get_attribute("data-testid") == testid
        if title:
            assert page.locator("main h1").inner_text() == title
        # after a move, focus is on the new page's heading (a screen reader announces where the learner is)
        assert page.evaluate("document.activeElement && document.activeElement.tagName") == "H1"
    assert page.problems == []


def test_the_skip_link_moves_focus_to_the_page_without_changing_the_route(done, open_page) -> None:
    url, token, _ = done
    page = open_page(url, token, "#/progress")
    page.get_by_test_id("summary").wait_for()
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "skip-link"
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.id") == "main"
    assert page.url.endswith("#/progress")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_on_a_phone_the_places_are_a_tab_bar_at_the_bottom(done, open_page, scheme) -> None:
    url, token, _ = done
    page = open_page(url, token, viewport=PHONE, scheme=scheme)
    page.get_by_test_id("next-action").wait_for()
    bar = box(page.get_by_test_id("tabbar"))
    assert bar["y"] + bar["height"] == pytest.approx(PHONE["height"], abs=1)  # fixed to the bottom edge
    assert bar["width"] == pytest.approx(PHONE["width"], abs=1)
    for link in page.locator("#nav a").all():
        b = box(link)
        assert b["height"] >= 44 and b["width"] >= 44  # touch targets
    assert box(page.locator("#sign-out"))["height"] >= 44
    # the last of the page can be scrolled above the bar
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    foot = page.get_by_test_id("privacy-link").bounding_box()
    assert foot["y"] + foot["height"] <= box(page.get_by_test_id("tabbar"))["y"]
    page.get_by_test_id("nav-history").click()
    page.get_by_test_id("history").wait_for()
    assert page.problems == []


def test_on_a_desktop_the_places_are_in_the_top_bar(done, open_page) -> None:
    url, token, _ = done
    for viewport in (TABLET, LAPTOP, DESKTOP):
        page = open_page(url, token, viewport=viewport)
        page.get_by_test_id("next-action").wait_for()
        bar = box(page.get_by_test_id("tabbar"))
        top = box(page.locator("header.top"))
        assert bar["y"] >= top["y"] and bar["y"] + bar["height"] <= top["y"] + top["height"]
        assert top["height"] <= 72  # one line: brand, places and Sign out
        assert box(page.locator("#sign-out"))["y"] < 72


def test_signed_out_there_is_no_tab_bar(container, site, open_page) -> None:  # noqa: F811
    container.learner_service.upsert("web-out", LearnerProfileInput(display_name="Bo"))
    url, _ = site(container, "web-out")
    page = open_page(url, "not-a-token", viewport=PHONE)
    page.get_by_test_id("token").wait_for()
    assert page.get_by_test_id("tabbar").is_hidden() and page.locator("#sign-out").is_hidden()


@pytest.mark.parametrize("viewport", WIDTHS, ids=WIDTH_IDS)
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_every_page_fits_the_screen(done, open_page, viewport, scheme) -> None:
    url, token, cycle = done
    lesson = cycle.steps[0].child_id
    for route, ready in (("#/", "today-stats"), ("#/learning", "skills"), ("#/progress", "curriculum"),
                         ("#/history", "history-session"), (f"#/lesson/{lesson}", "lesson"),
                         (f"#/cycle/{cycle.cycle_id}", "outcome"), ("#/goal/new", "save-goal")):
        page = open_page(url, token, route, viewport=viewport, scheme=scheme)
        page.get_by_test_id(ready).first.wait_for()
        assert fits(page), route
        assert page.problems == [], route


# --- Today ----------------------------------------------------------------------------------------------------------

def test_today_shows_the_next_step_the_tasks_and_the_goals(done, open_page) -> None:
    url, token, _ = done
    page = open_page(url, token)
    page.get_by_test_id("next-action").wait_for()
    assert page.get_by_test_id("start").is_visible()
    assert "Your usual session: 30 minutes" in page.get_by_test_id("session-length").inner_text()  # their preference
    assert page.get_by_test_id("stat-lessons").inner_text().startswith("1")
    assert page.get_by_test_id("stat-checks").inner_text().startswith("1")
    review = page.get_by_test_id("task-review")
    assert "due for review" in review.inner_text()
    assert review.locator("a, button").count() == 0  # information, not a button that does nothing
    goal = page.get_by_test_id("today-goal")
    assert goal.count() == 1 and "skills mastered" in goal.inner_text()
    page.get_by_test_id("manage-goals").click()
    page.get_by_test_id("goal").wait_for()
    assert page.problems == []


def test_today_continues_a_session_waiting_for_the_learner(cycle_env_at, site, open_page) -> None:  # noqa: F811
    env = cycle_env_at("diagnostic")
    url, token = site(env.container, LEARNER)
    page = open_page(url, token)
    card = page.get_by_test_id("active-cycle")
    card.wait_for()
    assert "A quick check is waiting for your answers" in card.inner_text()
    card.get_by_test_id("continue").click()
    page.get_by_test_id("diagnostic").wait_for()
    assert page.problems == []


# --- My Learning ----------------------------------------------------------------------------------------------------

def test_my_learning_lists_goals_vocabulary_and_grammar_and_classes(done, open_page) -> None:
    url, token, _ = done
    page = open_page(url, token, "#/learning")
    page.get_by_test_id("skills").wait_for()
    assert page.get_by_test_id("goal").count() == 1
    assert "Active" in page.get_by_test_id("goal-status").inner_text()
    skills = page.get_by_test_id("skill")
    assert skills.count() == 4  # the path's objectives, each with its mastery
    groups = page.get_by_test_id("skills").text_content()  # (the group labels are uppercased by CSS)
    assert "Learning now" in groups and "Mastered" in groups
    assert "No assignments" in page.get_by_test_id("assignments").inner_text()
    page.get_by_test_id("join-code").wait_for()  # joining a class lives here now
    assert page.get_by_test_id("course").count() == 0  # the fixture knowledge base has no course
    page.get_by_test_id("add-goal").click()
    page.get_by_test_id("save-goal").wait_for()
    assert page.locator("#nav a[aria-current=page]").get_attribute("data-testid") == "nav-learning"
    assert page.problems == []


def test_my_learning_shows_the_course_of_the_goal(tmp_path, browser, open_page) -> None:
    from tests.auth import TestAuth
    from tests.browser.conftest import serve
    from app.api.app import create_app

    settings = Settings(data_dir=tmp_path / "data", log_json=False, courses="spanish-a1-b1", visual_failure_policy="continue")
    container = build_container(settings, llm_providers={"mock": MockLLMProvider(default_responders())})
    served = None
    try:
        auth = TestAuth()
        served = serve(create_app(container, authenticator=auth.authenticator))
        token = token_for(auth, "course-web")
        container.learner_service.upsert("course-web", LearnerProfileInput(display_name="Ana"))
        page = open_page(served.url, token, "#/goal/new")
        page.get_by_test_id("level").select_option("A2")
        page.get_by_test_id("save-goal").click()
        page.get_by_test_id("next-action").wait_for()
        page.get_by_test_id("nav-learning").click()
        course = page.get_by_test_id("course")
        course.wait_for()
        text = course.inner_text()
        assert "Your course" in text and "Levels A1–B1" in text and "Reach A2 Spanish" in text
        assert page.get_by_test_id("skill").count() > 0
        assert page.problems == []
    finally:
        if served:
            served.stop()
        container.close()


# --- Progress -------------------------------------------------------------------------------------------------------

def test_progress_shows_levels_the_path_and_check_results(done, open_page) -> None:
    url, token, _ = done
    page = open_page(url, token, "#/progress")
    page.get_by_test_id("curriculum").wait_for()
    assert page.get_by_test_id("objective-step").count() == 4
    assert page.locator(".path-step.mastered").count() == 2
    assert page.get_by_test_id("level-now").first.inner_text() == "B1"
    result = page.get_by_test_id("check-result")
    assert result.count() == 1 and page.get_by_test_id("score").inner_text() == "1 of 1 correct"
    page.get_by_test_id("your-data").wait_for()
    text = page.locator("main").inner_text()
    assert "IN_PROGRESS" not in text and "in progress" not in text  # learner words, not the API's enums
    assert page.problems == []


# --- History --------------------------------------------------------------------------------------------------------

def test_history_is_one_timeline_with_working_filters(done, open_page) -> None:
    url, token, cycle = done
    page = open_page(url, token, "#/history")
    page.get_by_test_id("history-session").wait_for()
    assert page.get_by_test_id("history-lesson").count() == 1
    assert page.get_by_test_id("history-check").count() == 1
    assert page.get_by_test_id("filter-all").get_attribute("aria-pressed") == "true"
    page.get_by_test_id("filter-lesson").click()
    assert page.get_by_test_id("filter-lesson").get_attribute("aria-pressed") == "true"
    assert page.get_by_test_id("history-session").count() == 0 and page.get_by_test_id("history-check").count() == 0
    page.get_by_test_id("read-again").click()
    page.get_by_test_id("lesson").wait_for()
    page.get_by_test_id("back").click()
    page.get_by_test_id("filter-check").click()
    assert page.get_by_test_id("history-check").count() == 1 and page.get_by_test_id("history-lesson").count() == 0
    page.get_by_test_id("filter-session").click()
    page.get_by_test_id("history-session").locator("a").click()
    page.get_by_test_id("outcome").wait_for()
    assert page.url.endswith(f"#/cycle/{cycle.cycle_id}")
    assert page.problems == []


def test_history_on_a_phone_keeps_the_date_on_one_line(done, open_page) -> None:
    """PR #89 review F2: the History table wrapped its date to five lines at 375 px."""
    url, token, _ = done
    page = open_page(url, token, "#/history", viewport={"width": 375, "height": 812})
    page.get_by_test_id("history-session").wait_for()
    t = page.get_by_test_id("history-session").locator("time")
    assert box(t)["height"] < 30
    assert fits(page)


def test_an_empty_history_says_so(container, site, open_page) -> None:  # noqa: F811
    container.learner_service.upsert("web-empty", LearnerProfileInput(display_name="Bo"))
    url, token = site(container, "web-empty")
    page = open_page(url, token, "#/history")
    page.get_by_test_id("history-empty").wait_for()
    assert "No learning sessions yet" in page.get_by_test_id("history-empty").inner_text()
    assert page.get_by_test_id("history-filter").count() == 0


# --- the lesson and the session -------------------------------------------------------------------------------------

def test_the_lesson_reader(done, open_page) -> None:
    url, token, cycle = done
    page = open_page(url, token, f"#/lesson/{cycle.steps[0].child_id}")
    lesson = page.get_by_test_id("lesson")
    lesson.wait_for()
    assert page.get_by_test_id("lesson-level").inner_text().startswith("Level ")
    assert lesson.locator(".check-list li").count() >= 1  # objectives as a checklist
    assert lesson.locator(".example-list li").count() >= 1
    page.get_by_test_id("lesson-summary").wait_for()
    # no narration, slides or video in the beta reader
    assert lesson.locator("audio, video, iframe, object, embed").count() == 0
    assert not any(w in lesson.inner_text().lower() for w in ("narration", "slides", "video"))
    line = box(lesson.locator("section p").first)
    assert line["width"] <= 800  # a 68-character reading line, not the full page width
    assert page.problems == []


def test_the_diagnostic_counts_answers_and_stopping_uses_the_page_dialog(cycle_env_at, site, open_page) -> None:  # noqa: F811
    env = cycle_env_at("diagnostic")
    url, token = site(env.container, LEARNER)
    [cycle] = env.container.learning_cycle_service.repository.for_learner(LEARNER)
    page = open_page(url, token, f"#/cycle/{cycle.cycle_id}")
    page.get_by_test_id("diagnostic").wait_for()
    total = page.locator(".question").count()
    assert page.get_by_test_id("answered").inner_text() == f"0 of {total} answered"
    page.locator(".question input[type=text]").first.fill("hola")
    assert page.get_by_test_id("answered").inner_text() == f"1 of {total} answered"

    stop = page.get_by_test_id("cancel")
    b = box(stop)
    assert b["height"] >= 44  # PR #89 review N1: the real "Stop this session", not sample markup
    assert stop.evaluate("e => getComputedStyle(e).fontSize") == "14px"
    page.on("dialog", lambda d: pytest.fail("window.confirm is not used"))
    stop.click()
    dialog = page.get_by_test_id("dialog")
    dialog.wait_for()
    page.keyboard.press("Escape")  # closes, nothing stopped, focus back on the button
    dialog.wait_for(state="detached")
    assert page.evaluate("document.activeElement.dataset.testid") == "cancel"
    assert env.container.learning_cycle_service.repository.for_learner(LEARNER)[0].status.value == "WAITING"
    stop.click()
    page.get_by_test_id("dialog-confirm").click()
    page.get_by_test_id("cancelled").wait_for()
    assert env.container.learning_cycle_service.repository.for_learner(LEARNER)[0].status.value == "CANCELLED"
    assert page.problems == []


def test_practice_speaks_to_the_learner_not_in_engine_terms(cycle_env_at, site, open_page) -> None:  # noqa: F811
    env = cycle_env_at("session")
    url, token = site(env.container, LEARNER)
    [cycle] = env.container.learning_cycle_service.repository.for_learner(LEARNER)
    page = open_page(url, token, f"#/cycle/{cycle.cycle_id}")
    page.get_by_test_id("chat").wait_for()
    text = page.locator("main").inner_text()
    assert "difficulty" not in text.lower()  # was "Question at difficulty 0.5, hint 1"
    page.get_by_test_id("ask").click()  # an empty question: the page says what to do, and keeps focus in the box
    assert "Type your question" in page.get_by_test_id("reply-hint").inner_text()
    assert page.evaluate("document.activeElement.id") == "reply"
    page.on("dialog", lambda d: pytest.fail("window.confirm is not used"))
    page.get_by_test_id("stop").click()
    page.get_by_test_id("dialog-cancel").click()
    page.get_by_test_id("dialog").wait_for(state="detached")
    page.get_by_test_id("reply").fill("cenamos")
    before = page.locator(".bubble").count()
    page.get_by_test_id("send").click()
    page.locator(".bubble").nth(before).or_(page.get_by_test_id("outcome")).first.wait_for()
    if page.get_by_test_id("reply").count():  # the next question: focus is back in the answer box
        assert page.evaluate("document.activeElement.id") == "reply"
    assert page.problems == []


def test_a_confirmation_left_open_does_not_act_on_the_next_page(cycle_env_at, site, open_page) -> None:  # noqa: F811
    """The Back button while "Stop this session?" is open: the dialog closes with the page it belongs to."""
    env = cycle_env_at("diagnostic")
    url, token = site(env.container, LEARNER)
    page = open_page(url, token)
    page.get_by_test_id("continue").click()
    page.get_by_test_id("diagnostic").wait_for()
    page.get_by_test_id("cancel").click()
    page.get_by_test_id("dialog").wait_for()
    page.go_back()
    page.get_by_test_id("active-cycle").wait_for()
    assert page.get_by_test_id("dialog").count() == 0
    page.wait_for_timeout(500)
    assert env.container.learning_cycle_service.repository.for_learner(LEARNER)[0].status.value == "WAITING"
    assert page.problems == []


def test_the_lesson_contents_list(done, open_page) -> None:
    """A lesson with three or more titled sections gets a contents list (the fixture lesson has one section, so the
    reading is extended in the response: the page only lays it out)."""
    url, token, cycle = done
    lesson = cycle.steps[0].child_id

    def longer(route):
        body = route.fetch().json()
        first = body["sections"][0]
        body["sections"] = [dict(first, section_id=f"s{i}", heading=f"Part {i}") for i in range(1, 5)]
        route.fulfill(json=body)

    for viewport in (PHONE, DESKTOP):
        page = open_page(url, token, "#/", viewport=viewport)
        page.route(f"**/lessons/{lesson}/reading", longer)
        page.goto(f"{url}/app/#/lesson/{lesson}")
        toc = page.get_by_test_id("lesson-toc")
        toc.wait_for()
        assert toc.evaluate("e => getComputedStyle(e).display") == "block"
        label, items = box(toc.locator(".group-label")), box(toc.locator("ol"))
        assert label["y"] + label["height"] <= items["y"]  # the label above the list, not beside it
        buttons = toc.locator("button")
        assert buttons.count() == 4
        assert all(box(b)["height"] >= 44 for b in buttons.all())
        buttons.nth(3).click()
        assert page.evaluate("document.activeElement.id") == "lesson-section-3"
        assert fits(page)
        assert page.problems == []


def test_phone_targets_on_today_and_in_a_check(cycle_env_at, done, site, open_page) -> None:  # noqa: F811
    url, token, _ = done
    page = open_page(url, token, viewport=PHONE)
    page.get_by_test_id("next-action").wait_for()
    assert box(page.locator("[data-testid=next-action] summary"))["height"] >= 44  # "Why this?"
    env = cycle_env_at("diagnostic")
    url2, token2 = site(env.container, LEARNER)
    [cycle] = env.container.learning_cycle_service.repository.for_learner(LEARNER)
    page = open_page(url2, token2, f"#/cycle/{cycle.cycle_id}", viewport=PHONE)
    page.get_by_test_id("diagnostic").wait_for()
    send, form = box(page.get_by_test_id("submit-sheet")), box(page.locator("[data-testid=diagnostic] form"))
    assert send["width"] == pytest.approx(form["width"], abs=1)  # full width under the thumb


# --- acceptance criteria of the approved plan -----------------------------------------------------------------------

TARGETS = ("button:visible, a.button:visible, #nav a:visible, summary:visible, select:visible, "
           "input[type=text]:visible, input[type=password]:visible, input[type=date]:visible, "
           "[data-testid=manage-goals]:visible, [data-testid=back-today]:visible, .timeline-body a:visible, .task-body a:visible")


@pytest.mark.parametrize("viewport", WIDTHS, ids=WIDTH_IDS)
def test_every_control_is_a_44px_target(done, open_page, viewport) -> None:
    url, token, cycle = done
    lesson = cycle.steps[0].child_id
    for route, ready in (("#/", "today-stats"), ("#/learning", "join-code"), ("#/progress", "your-data"),
                         ("#/history", "history-session"), (f"#/lesson/{lesson}", "lesson"),
                         (f"#/cycle/{cycle.cycle_id}", "outcome"), ("#/goal/new", "save-goal")):
        page = open_page(url, token, route, viewport=viewport)
        page.get_by_test_id(ready).first.wait_for()
        small = [(c.evaluate("e => e.dataset.testid || e.textContent.trim().slice(0, 30)"), round(box(c)["height"]))
                 for c in page.locator(TARGETS).all() if box(c)["height"] < 44]
        assert small == [], (route, small)


def test_pending_exercises_lead_today(cycle_env_at, site, open_page) -> None:  # noqa: F811
    """Acceptance 1: a session waiting for the learner is the first thing on Today, marked as a pending exercise, and
    any others are listed right under it (here a second one is added to the list the page reads)."""
    env = cycle_env_at("diagnostic")
    url, token = site(env.container, LEARNER)
    page = open_page(url, token, "#/learning")  # any page: the route is set up before Today is opened
    page.get_by_test_id("skills").wait_for()

    def two(route):
        cycles = route.fetch().json()
        cycles.append(dict(cycles[0], cycle_id="second-cycle", created_at="2020-01-01T00:00:00+00:00"))
        route.fulfill(json=cycles)

    page.route(f"**/learners/{LEARNER}/learning-cycles", two)
    page.get_by_test_id("nav-today").click()
    hero = page.get_by_test_id("active-cycle")
    hero.wait_for()
    assert page.get_by_test_id("active-status").inner_text() == "Pending exercise"
    assert "2 pending exercises" in page.locator(".page-header").inner_text()
    pending = page.get_by_test_id("pending")
    assert page.get_by_test_id("pending-count").inner_text() == "1"
    assert box(hero)["y"] < box(pending)["y"] < box(page.get_by_test_id("today-stats"))["y"]  # above everything else
    assert pending.locator("a.button").get_attribute("href") == "#/cycle/second-cycle"
    assert page.get_by_test_id("task-session").count() == 1  # listed once, not also among today's tasks
    assert page.problems == []


def test_only_sessions_waiting_for_the_learner_count_as_pending(cycle_env_at, site, open_page) -> None:  # noqa: F811
    """A session still being prepared, or paused, is not an exercise to do: the waiting one stays the hero even when
    they are newer, and they are listed among today's tasks instead."""
    env = cycle_env_at("diagnostic")
    url, token = site(env.container, LEARNER)
    page = open_page(url, token, "#/learning")
    page.get_by_test_id("skills").wait_for()

    def mixed(route):
        cycles = route.fetch().json()
        waiting = cycles[0]
        cycles += [dict(waiting, cycle_id="paused-cycle", status="BLOCKED", waiting=None, created_at="2099-01-02T00:00:00+00:00",
                        failure={"kind": "TASK_FAILED", "retryable": True, "message": "x", "at": "2099-01-02T00:00:00+00:00"}),
                   dict(waiting, cycle_id="preparing-cycle", status="RUNNING", waiting=None, created_at="2099-01-03T00:00:00+00:00")]
        route.fulfill(json=cycles)

    page.route(f"**/learners/{LEARNER}/learning-cycles", mixed)
    page.get_by_test_id("nav-today").click()
    page.get_by_test_id("active-cycle").wait_for()
    assert page.get_by_test_id("active-status").inner_text() == "Pending exercise"
    assert "You have a pending exercise" in page.locator(".page-header").inner_text()
    assert page.get_by_test_id("pending").count() == 0
    others = page.get_by_test_id("task-active")
    assert others.count() == 2
    assert "Being prepared" in others.nth(0).inner_text() and "Paused by a problem" in others.nth(1).inner_text()
    assert page.problems == []


def test_history_filters_with_nothing_to_show_offer_to_clear(cycle_env_at, site, open_page) -> None:  # noqa: F811
    """Acceptance 3: a filter with nothing in it says what will show there, and Show everything clears it."""
    env = cycle_env_at("diagnostic")  # one session, no finished lesson and no check yet
    url, token = site(env.container, LEARNER)
    page = open_page(url, token, "#/history")
    page.get_by_test_id("history-session").wait_for()
    for key, text in (("lesson", "No lessons yet"), ("check", "No checks yet")):
        page.get_by_test_id(f"filter-{key}").click()
        empty = page.get_by_test_id("history-empty")
        empty.wait_for()
        assert text in empty.inner_text()
        assert page.get_by_test_id("history-session").count() == 0
    page.get_by_test_id("clear-filter").click()
    page.get_by_test_id("history-session").wait_for()
    assert page.get_by_test_id("filter-all").get_attribute("aria-pressed") == "true"
    assert page.evaluate("document.activeElement.dataset.testid") == "filter-all"
    assert page.get_by_test_id("history-empty").count() == 0
    assert page.problems == []


def test_the_tab_bar_never_covers_actions(cycle_env_at, site, open_page) -> None:  # noqa: F811
    """Acceptance 4: the last action of a page scrolls clear of the bar, and the bar steps aside while typing."""
    env = cycle_env_at("diagnostic")
    url, token = site(env.container, LEARNER)
    [cycle] = env.container.learning_cycle_service.repository.for_learner(LEARNER)
    page = open_page(url, token, f"#/cycle/{cycle.cycle_id}", viewport=PHONE)
    page.get_by_test_id("diagnostic").wait_for()
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    stop = box(page.get_by_test_id("cancel"))
    assert stop["y"] + stop["height"] <= box(page.get_by_test_id("tabbar"))["y"]
    assert page.get_by_test_id("tabbar").evaluate("e => getComputedStyle(e).paddingBottom") == "4px"  # + the inset
    page.locator(".question input[type=text]").first.focus()
    assert page.get_by_test_id("tabbar").is_hidden()  # an on-screen keyboard is up: nothing between it and the field
    page.locator(".question input[type=text]").first.blur()
    page.get_by_test_id("tabbar").wait_for()


def test_choosing_an_answer_keeps_the_tab_bar(cycle_env_at, site, open_page) -> None:  # noqa: F811
    """A radio button brings up no keyboard: the bar stays (the fixture's questions are typed, so the first one is
    given choices in the response; the page only lays them out)."""
    env = cycle_env_at("diagnostic")
    url, token = site(env.container, LEARNER)
    [cycle] = env.container.learning_cycle_service.repository.for_learner(LEARNER)

    def choices(route):
        view = route.fetch().json()
        view["prompt"]["questions"][0]["choices"] = ["hablé", "hablo"]
        route.fulfill(json=view)

    page = open_page(url, token, "#/", viewport=PHONE)
    page.get_by_test_id("active-cycle").wait_for()
    page.route(f"**/learning-cycles/{cycle.cycle_id}", choices)
    page.get_by_test_id("continue").click()
    page.locator(".question input[type=radio]").first.check()
    assert page.evaluate("document.activeElement.type") == "radio"
    assert page.get_by_test_id("tabbar").is_visible()


def test_dialogs_are_keyboard_operable(cycle_env_at, site, open_page) -> None:  # noqa: F811
    """Acceptance 5: focus starts on Cancel, Tab reaches the confirmation, Shift+Tab goes back, Escape cancels and
    focus returns to the button that opened it; Enter on the confirmation acts."""
    env = cycle_env_at("session")
    url, token = site(env.container, LEARNER)
    [cycle] = env.container.learning_cycle_service.repository.for_learner(LEARNER)
    page = open_page(url, token, f"#/cycle/{cycle.cycle_id}")
    page.get_by_test_id("chat").wait_for()
    page.get_by_test_id("stop").focus()
    page.keyboard.press("Enter")
    dialog = page.get_by_test_id("dialog")
    dialog.wait_for()
    assert dialog.get_attribute("aria-labelledby") == "dialog-title"
    focused = lambda: page.evaluate("document.activeElement.dataset.testid")  # noqa: E731
    assert focused() == "dialog-cancel"
    page.keyboard.press("Tab")
    assert focused() == "dialog-confirm"
    page.keyboard.press("Shift+Tab")
    assert focused() == "dialog-cancel"
    page.keyboard.press("Escape")
    dialog.wait_for(state="detached")
    assert focused() == "stop"
    assert env.container.learning_cycle_service.repository.for_learner(LEARNER)[0].status.value == "WAITING"
    page.keyboard.press("Enter")  # open again, and confirm by keyboard
    dialog.wait_for()
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    page.get_by_test_id("outcome").or_(page.get_by_test_id("evaluation")).first.wait_for()  # the practice ended
    assert page.problems == []
