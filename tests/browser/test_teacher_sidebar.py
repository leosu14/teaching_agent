"""The teacher dashboard's sidebar (PR #82) in a real browser.

From 1024px up the sidebar is always there: "Overview" (PR #83; still `nav-classes`) and the pages over every class
(Classes, Assignments, Lessons, Review: issue #90), and inside a class its own links (Learners, Assignments, Lessons
when approval is on, Review, Settings), the one for where the teacher is marked `aria-current`. Each class section is
its own view under the class header (`#/class/{id}/{section}`), with focus on the section's heading, whether opened
from the class, from a learner's page or by a fresh load; a link to the view on screen only brings its heading back;
the "N to review" badge goes to the same place. Narrower,
the header's Menu button opens the sidebar as a panel that a link or Escape closes. Signed out or not a teacher, there
is no sidebar. Every click goes through the page's own script against the real API."""

from __future__ import annotations

import pytest

from tests.browser import test_teacher_dashboard as dashboard

# the dashboard tests' world (the teaching fixture's learner behind a served app) and signed-in page opener
world, open_page = dashboard.world, dashboard.open_page
PHONE, no_horizontal_scroll = dashboard.PHONE, dashboard.no_horizontal_scroll

expect = pytest.importorskip("playwright.sync_api").expect  # the page's CSP refuses wait_for_function's eval
DESKTOP = {"width": 1280, "height": 800}


def class_with_a_review(world, name: str, attempt_id: str):
    """A class of the fixture's learner, with one answer the grader could not decide."""
    made = world.container.classes.create(teacher_id="teacher-web", tenant_id=None, name=name)
    world.container.classes.join(world.learner_id, made.join_code, tenant_id=None)
    assert world.answer("uncertain", attempt_id)["grade"]["outcome"] == "UNCERTAIN"
    return made.class_id


def current(page, testid: str) -> str | None:
    return page.get_by_test_id(testid).get_attribute("aria-current")


def focused_id(page) -> str:
    return page.evaluate("document.activeElement && document.activeElement.id")


def in_view(page, selector: str) -> bool:
    return page.evaluate(f"""(() => {{
      const r = document.querySelector({selector!r}).getBoundingClientRect();
      return r.top >= 0 && r.top < window.innerHeight;
    }})()""")


def test_the_sidebar_follows_the_route_and_its_links_open_each_view(world, open_page) -> None:
    class_id = class_with_a_review(world, "Sidebar class", "side-unsure")
    page = open_page(world.url, "/app/teacher.html", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("class-card").wait_for()
    sidebar = page.get_by_test_id("sidebar")
    assert sidebar.is_visible() and page.get_by_test_id("menu-toggle").is_hidden()
    assert current(page, "nav-classes") == "page"
    assert page.get_by_test_id("nav-class").is_hidden()
    # what waits across every class, beside its link (the Overview read every class)
    assert page.get_by_test_id("nav-count-review").locator("span").first.inner_text() == "1"
    assert page.get_by_test_id("nav-all-review").get_attribute("aria-current") is None
    assert page.get_by_test_id("nav-count-lessons").is_hidden()

    # the pages over every class: each its own view, focus on its title
    for testid, title, ready in (("nav-all-classes", "Classes", "class-row"), ("nav-all-assignments", "Assignments", "assignment-group"),
                                 ("nav-all-lessons", "Lessons", "lessons-off"), ("nav-all-review", "Review", "uncertain-item")):
        page.get_by_test_id(testid).click()
        page.get_by_test_id(ready).first.wait_for()
        assert page.locator("main h1").inner_text() == title
        assert current(page, testid) == "page" and current(page, "nav-classes") is None
        expect(page.locator("main h1")).to_be_focused()

    # the class's links appear once a class is open; its name is text, so the page's link is the only one by that name
    page.get_by_test_id("nav-all-classes").click()
    page.get_by_test_id("class-row").get_by_role("link", name="Sidebar class").click()
    page.get_by_test_id("learner-row").wait_for()
    assert page.get_by_test_id("nav-class-name").inner_text() == "Sidebar class"
    assert current(page, "nav-roster") == "page" and current(page, "nav-all-classes") == "true"
    assert current(page, "nav-classes") is None
    assert page.get_by_test_id("nav-lessons").count() == 0  # lesson approval is off
    expect(page.locator("main h1")).to_be_focused()

    # each section of the class is its own view under the class header: focus on the section's heading
    page.get_by_test_id("nav-review").click()
    expect(page.locator("#review")).to_be_focused()
    assert page.evaluate("location.hash") == f"#/class/{class_id}/review"
    assert page.get_by_test_id("learner-row").count() == 0 and page.get_by_test_id("uncertain-item").count() == 1
    assert page.locator("main h1").inner_text() == "Sidebar class" and in_view(page, "#review")
    assert current(page, "nav-review") == "page" and current(page, "nav-roster") is None
    # the link to where the teacher already is (no hash change) brings the heading back without a new load
    page.evaluate("document.querySelector('main h1').dataset.painted = 'once'")
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    page.get_by_test_id("nav-review").click()
    expect(page.locator("#review")).to_be_in_viewport()
    expect(page.locator("#review")).to_be_focused()
    assert page.locator("main h1[data-painted=once]").count() == 1
    page.get_by_test_id("nav-assignments").click()
    expect(page.locator("#assignments")).to_be_focused()
    assert current(page, "nav-assignments") == "page"
    page.go_back()
    expect(page.locator("#review")).to_be_focused()
    page.get_by_test_id("nav-roster").click()
    page.get_by_test_id("learner-row").wait_for()
    expect(page.locator("main h1")).to_be_focused()
    assert page.evaluate("window.scrollY") == 0 and current(page, "nav-roster") == "page"

    # a learner's page sits under Learners; the review link from there opens the class's Review view
    page.get_by_test_id("learner-link").click()
    page.get_by_test_id("learner-summary").wait_for()
    assert current(page, "nav-roster") == "true"
    page.get_by_test_id("nav-review").click()
    page.get_by_test_id("uncertain-item").wait_for()
    expect(page.locator("#review")).to_be_focused()
    assert page.locator("main h1").inner_text() == "Sidebar class" and in_view(page, "#review")

    # with lesson approval on (in Settings), the class has a lessons link too
    page.get_by_test_id("nav-settings").click()
    expect(page.locator("#settings")).to_be_focused()
    page.get_by_test_id("lesson-approval").check()
    page.get_by_test_id("nav-lessons").wait_for()
    page.get_by_test_id("nav-lessons").click()
    expect(page.locator("#lessons")).to_be_focused()
    assert current(page, "nav-lessons") == "page"
    page.get_by_text("No lesson is waiting for you.").wait_for()

    page.get_by_test_id("nav-classes").click()
    page.get_by_test_id("class-card").first.wait_for()
    assert current(page, "nav-classes") == "page" and page.get_by_test_id("nav-class").is_hidden()
    assert page.problems == []


def test_a_fresh_load_of_a_section_and_the_review_badge_land_on_the_same_place(world, open_page) -> None:
    class_id = class_with_a_review(world, "Badge class", "badge-unsure")
    page = open_page(world.url, f"/app/teacher.html#/class/{class_id}/review", world.teacher, viewport=DESKTOP)
    page.get_by_test_id("uncertain-item").wait_for()
    expect(page.locator("#review")).to_be_focused()
    assert in_view(page, "#review") and current(page, "nav-review") == "page"
    assert page.get_by_test_id("nav-class-name").inner_text() == "Badge class"

    # the class header's "N to review" badge goes where the sidebar's Review link goes
    page.goto(f"{world.url}/app/teacher.html#/class/{class_id}")
    badge = page.get_by_test_id("review-count")
    badge.wait_for()
    assert badge.inner_text() == "1 to review"
    assert badge.get_attribute("href") == page.get_by_test_id("nav-review").get_attribute("href")
    badge.click()
    expect(page.locator("#review")).to_be_focused()
    assert page.evaluate("location.hash") == f"#/class/{class_id}/review"
    assert page.locator("main h1").inner_text() == "Badge class" and page.get_by_test_id("class-row").count() == 0
    assert in_view(page, "#review")
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    page.get_by_test_id("review-count").click()  # again, with the hash already there
    expect(page.locator("#review")).to_be_in_viewport()

    # lesson approval off: the lessons route says so and points to Settings
    page.goto(f"{world.url}/app/teacher.html#/class/{class_id}/lessons")
    page.get_by_test_id("lessons-off").wait_for()
    expect(page.locator("#lessons")).to_be_focused()
    assert page.get_by_test_id("nav-lessons").count() == 0
    assert page.get_by_test_id("lessons-off").get_by_role("link").get_attribute("href") == f"#/class/{class_id}/settings"
    assert page.problems == []


@pytest.mark.parametrize("width", [390, 320])
def test_on_a_phone_the_menu_opens_and_closes(world, open_page, width) -> None:
    class_id = class_with_a_review(world, "Phone menu class", f"menu-{width}")
    page = open_page(world.url, f"/app/teacher.html#/class/{class_id}", world.teacher,
                     viewport={**PHONE, "width": width})
    page.get_by_test_id("learner-row").wait_for()
    toggle, sidebar = page.get_by_test_id("menu-toggle"), page.get_by_test_id("sidebar")
    assert toggle.is_visible() and sidebar.is_hidden()
    assert toggle.get_attribute("aria-expanded") == "false" and toggle.get_attribute("aria-controls") == "nav"
    assert toggle.bounding_box()["height"] >= 44
    assert no_horizontal_scroll(page)

    toggle.click()
    assert sidebar.is_visible() and toggle.get_attribute("aria-expanded") == "true"
    for testid in ("nav-classes", "nav-all-classes", "nav-all-review", "nav-roster", "nav-assignments", "nav-review", "nav-settings"):
        box = page.get_by_test_id(testid).bounding_box()
        assert box["height"] >= 44 and box["x"] >= 0 and box["x"] + box["width"] <= width
    assert no_horizontal_scroll(page)
    page.keyboard.press("Escape")
    assert sidebar.is_hidden() and toggle.get_attribute("aria-expanded") == "false"
    assert focused_id(page) == "menu-toggle"

    # a link closes the menu and lands on its section
    toggle.click()
    page.get_by_test_id("nav-review").click()
    expect(page.locator("#review")).to_be_focused()
    assert sidebar.is_hidden() and toggle.get_attribute("aria-expanded") == "false"
    assert in_view(page, "#review")

    toggle.click()
    page.get_by_test_id("nav-classes").click()
    page.get_by_test_id("class-card").wait_for()
    assert sidebar.is_hidden() and no_horizontal_scroll(page)
    assert page.problems == []


@pytest.mark.parametrize("width", [768, 1023, 390])
def test_the_menu_opens_in_view_after_scrolling_down(world, open_page, width) -> None:
    """Between a phone and a desktop the header stays pinned while the page scrolls: the open menu must too."""
    class_id = class_with_a_review(world, "Tablet menu class", f"tablet-{width}")
    page = open_page(world.url, f"/app/teacher.html#/class/{class_id}/learner/{world.learner_id}", world.teacher,
                     viewport={"width": width, "height": 800})  # a learner's page: long enough to scroll
    page.get_by_test_id("learner-summary").wait_for()
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    assert page.evaluate("window.scrollY") > 400
    if width > 520:
        page.get_by_test_id("menu-toggle").click()
    else:  # the phone header scrolls away: back to it, then down again with the menu open
        page.evaluate("window.scrollTo(0, 0)")
        page.get_by_test_id("menu-toggle").click()
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    expect(page.get_by_test_id("sidebar")).to_be_in_viewport()
    expect(page.get_by_test_id("nav-review")).to_be_in_viewport()
    page.get_by_test_id("nav-review").click()
    expect(page.locator("#review")).to_be_focused()
    assert page.get_by_test_id("sidebar").is_hidden() and in_view(page, "#review")
    assert no_horizontal_scroll(page) and page.problems == []


@pytest.mark.parametrize("width", [768, 390])
def test_tabbing_out_of_the_open_menu_closes_it(world, open_page, width) -> None:
    """On a short screen the open menu covers the page under the header: focus moving into the page closes it, so the
    focused control is never hidden behind it."""
    class_id = class_with_a_review(world, "Short screen class", f"short-{width}")
    page = open_page(world.url, f"/app/teacher.html#/class/{class_id}", world.teacher, viewport={"width": width, "height": 400})
    page.get_by_test_id("learner-row").wait_for()
    toggle, sidebar = page.get_by_test_id("menu-toggle"), page.get_by_test_id("sidebar")
    toggle.click()
    page.locator("#sign-out").focus()  # the menu's last control
    page.keyboard.press("Tab")
    assert sidebar.is_hidden() and toggle.get_attribute("aria-expanded") == "false"
    for _ in range(10):  # and on through the page: every focused control is in view
        expect(page.locator(":focus")).to_be_in_viewport()
        page.keyboard.press("Tab")
    # backwards past the Menu button closes it too; moving within the menu does not
    toggle.click()
    page.get_by_test_id("nav-classes").focus()
    page.keyboard.press("Tab")
    assert sidebar.is_visible()
    toggle.focus()
    page.keyboard.press("Shift+Tab")
    assert sidebar.is_hidden()
    # mouse, then keyboard: a click on the panel's text leaves focus on no control; a click in the page then focuses
    # the page (main), which closes the menu, and the next Tab lands in view
    page.set_viewport_size({"width": width, "height": 900})  # room below the open panel to click the page
    toggle.click()
    page.get_by_test_id("nav-class-name").click()
    assert sidebar.is_visible() and page.evaluate("document.activeElement === document.body")
    page.mouse.click(4, 890)  # the page's gutter
    assert sidebar.is_hidden() and toggle.get_attribute("aria-expanded") == "false"
    page.keyboard.press("Tab")
    expect(page.locator(":focus")).to_be_in_viewport()
    assert page.problems == []


def test_the_skip_link_moves_focus_to_the_page_without_changing_the_route(world, open_page) -> None:
    page = open_page(world.url, "/app/teacher.html", world.teacher, viewport=DESKTOP)
    page.get_by_text("No classes yet").wait_for()
    page.keyboard.press("Tab")
    assert focused_id(page) == "skip-link" and page.get_by_test_id("skip-link").is_visible()
    page.keyboard.press("Enter")
    assert focused_id(page) == "main"
    assert page.evaluate("location.hash") == "" and page.get_by_text("No classes yet").is_visible()
    # after the skip link: the header, then the sidebar
    order = []
    page.evaluate("document.getElementById('skip-link').focus()")
    for _ in range(8):
        page.keyboard.press("Tab")
        order.append(page.evaluate("document.activeElement.ariaLabel || document.activeElement.innerText.trim()"))
    assert order[0].startswith("Teaching Agent")
    assert order[1:] == ["Language", "Overview", "Classes", "Assignments", "Lessons", "Review", "Sign out"]
    assert page.problems == []


def test_signed_out_or_not_a_teacher_there_is_no_sidebar(world, open_page) -> None:
    not_teacher = open_page(world.url, "/app/teacher.html", world.student, viewport=DESKTOP)
    not_teacher.get_by_test_id("not-teacher").wait_for()
    assert not_teacher.get_by_test_id("sidebar").is_hidden() and not_teacher.get_by_test_id("menu-toggle").is_hidden()

    signed_out = open_page(world.url, "/app/teacher.html", "not-a-token", viewport={**PHONE, "width": 320})
    signed_out.get_by_test_id("sign-in").wait_for()
    assert signed_out.get_by_test_id("sidebar").is_hidden() and signed_out.get_by_test_id("menu-toggle").is_hidden()
