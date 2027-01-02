"""Plan and usage, and the plans side by side, in a real browser.

The teacher dashboard shows the account's plan, what is left of each monthly allowance, the past months and what Free
and Pro each have; the student app shows a learner what is left. A used-up allowance says what still works and when it
starts again. No page shows a price or a way to pay, a feature that is not built yet is marked as planned and never as
included, a plan that is not available (School) is not offered, and where plans are switched off nothing changes.

For the states of the pages (used up, running low, no limit, Pro) the plan routes are stubbed in the browser; the last
tests read the real routes (app/api/routes/plans.py) with the repository's own plans, config/plans.toml."""

from __future__ import annotations

import copy
import json
import re

import pytest

from tests.browser import test_language as language
from tests.browser import test_student_app as student
from tests.browser import test_teacher_dashboard as dashboard
from tests.learning_cycle_fixtures import LEARNER
from tests.plan_fixtures import plans_file

world, open_page, site = dashboard.world, dashboard.open_page, student.site
visit, done = language.visit, language.done
no_horizontal_scroll = dashboard.no_horizontal_scroll
expect = pytest.importorskip("playwright.sync_api").expect

TEACHER = "/app/teacher.html"
PERIOD = {"start": "2031-01-01T00:00:00Z", "end": "2031-02-01T00:00:00Z"}


def allowance(key: str, used: int, limit: int | None, reserved: int = 0) -> dict:
    return {"key": key, "used": used, "reserved": reserved, "limit": limit,
            "remaining": None if limit is None else max(0, limit - used - reserved)}


# a teacher's account is a workspace: its classes share the allowances, and each student has a limit in it
WORKSPACE = {"scope": "workspace", "student_limits": {"tutoring_actions": 10, "lessons": None}, "classes": []}
FREE = {"plan": "free", "period": PERIOD, "features": {}, **WORKSPACE, "allowances": [
    allowance("lessons", 2, 5, 1), allowance("tutoring_actions", 17, 20), allowance("speech_characters", 4200, 10_000),
    allowance("searches", 3, 30)]}
OUT = {**FREE, "allowances": [allowance("lessons", 5, 5), *FREE["allowances"][1:]]}
PRO = {"plan": "pro", "period": PERIOD, "features": {}, **WORKSPACE, "allowances": [
    allowance("lessons", 12, 40), allowance("tutoring_actions", 80, 300), allowance("speech_characters", 31_000, 100_000),
    allowance("searches", 9, None)]}


def feature(key: str, included: bool, status: str = "available") -> dict:
    return {"key": key, "included": included, "status": status}


PLANS = [
    {"plan": "free", "status": "available", "limits": {"lessons": 5, "tutoring_actions": 20, "speech_characters": 10_000, "searches": 30},
     "student_limits": {"tutoring_actions": 10, "lessons": 4},
     "features": [feature("lesson_history", True), feature("licensed_images", True), feature("voice_choice", False),
                  feature("batch_generation", False, "planned")]},
    {"plan": "pro", "status": "available", "limits": {"lessons": 40, "tutoring_actions": 300, "speech_characters": 100_000, "searches": None},
     "student_limits": {"tutoring_actions": 60, "lessons": None},
     "features": [feature("lesson_history", True), feature("licensed_images", True), feature("voice_choice", True),
                  feature("batch_generation", True, "planned")]},
    {"plan": "school", "status": "planned", "limits": {}, "student_limits": {}, "features": []},
]


def month(start: str, end: str, plan: str, *counts: int) -> dict:
    kinds = ("lessons", "tutoring", "evaluations", "speech_characters", "searches")
    return {"period": {"start": start, "end": end}, "plan": plan, "usage": dict(zip(kinds, counts, strict=True))}


MONTHS = [month(PERIOD["start"], PERIOD["end"], "free", 2, 11, 6, 4200, 3),
          month("2030-12-01T00:00:00Z", PERIOD["start"], "free", 5, 14, 6, 9800, 12)]


def student_row(learner: str, name: str, tutoring: dict, repeats: dict) -> dict:
    return {"learner_id": learner, "display_name": name, "allowances": [tutoring, repeats]}


STUDENTS = {"period": PERIOD, "teacher_tutoring_actions": 2, "other_students_tutoring_actions": 1, "students": [
    student_row("l1", "Ana", allowance("tutoring_actions", 9, 10, 1), allowance("lessons", 1, None)),
    student_row("l2", "Bo", allowance("tutoring_actions", 4, 10), allowance("lessons", 0, None))]}


def stub(target, plan=FREE, plans=PLANS, months=MONTHS, students=STUDENTS) -> None:
    """Serve the plan routes on a page or a context; None is a 404 (plans switched off), an int that status."""
    def serve(pattern: str, body) -> None:
        def answer(route) -> None:
            if body is None or isinstance(body, int):
                return route.fulfill(status=body or 404, content_type="application/json", body='{"error": "NotFound", "detail": "not found"}')
            return route.fulfill(content_type="application/json", body=json.dumps(body))
        target.route(re.compile(pattern), answer)
    serve(r"/me/plan$", plan)
    serve(r"/plans$", plans)
    serve(r"/me/usage/history\?months=\d+$", months)
    serve(r"/me/workspace/usage$", students)


def open_plan(world, visit, view: str = "#/plan", *, code=None, width=1280, before=None, **stubs):
    def first(page) -> None:
        stub(page, **stubs)
        if before:
            before(page)
    page = visit(world.url, f"{TEACHER}{view}", world.teacher, width=width, language=code, before=first)
    language.ready(page)
    return page


def part(page, key: str):
    return page.locator(f'[data-testid=allowance][data-allowance="{key}"]')


def test_a_teacher_sees_their_plan_and_what_is_left(world, visit) -> None:
    page = open_plan(world, visit)
    assert page.locator("main h1").inner_text() == "Plan and usage"
    assert page.get_by_test_id("nav-plan").get_attribute("aria-current") == "page"
    assert page.get_by_test_id("plan-name").inner_text() == "Free"
    assert "2031" in page.get_by_test_id("renews").inner_text()
    lessons = part(page, "lessons")  # a lesson still being made counts as used
    assert lessons.get_by_test_id("remaining").inner_text() == "2"
    assert "3 of 5 used" in lessons.inner_text() and lessons.get_by_test_id("reserved").inner_text() == "1 in progress"
    bar = lessons.get_by_role("progressbar")
    assert (bar.get_attribute("aria-valuenow"), bar.get_attribute("aria-valuemax")) == ("3", "5")
    assert lessons.get_attribute("data-state") == "ok"
    assert part(page, "tutoring_actions").get_attribute("data-state") == "low"
    assert page.get_by_test_id("used-up").count() == 0
    own = page.get_by_test_id("own-allowance").inner_text()
    assert "You own this workspace, and all your classes share its allowances." in own
    assert "Planned" in part(page, "speech_characters").inner_text()  # narration is counted, but nothing plays it

    # what Pro has is explained; what nobody has yet is marked as planned, and is not in "In your plan"
    locked = page.get_by_test_id("locked")
    assert locked.evaluate_all("els => els.map((e) => e.dataset.feature)") == ["voice_choice", "batch_generation"]
    assert "Planned" in locked.nth(1).inner_text() and "Planned" not in locked.nth(0).inner_text()
    assert page.get_by_test_id("included").count() == 2

    rows = page.get_by_test_id("usage-month")  # a month is the plan's own (UTC), wherever the browser is
    assert rows.count() == 2
    assert rows.nth(0).locator("td").all_inner_texts() == ["January 2031 so far", "Free", "2", "11", "6", "4,200", "3"]
    assert rows.nth(1).locator("td").first.inner_text() == "December 2030"
    assert page.problems == []


def test_a_teacher_sees_the_limit_and_the_usage_of_each_student(world, visit) -> None:
    page = open_plan(world, visit)
    limits = page.get_by_test_id("student-limits").locator("> div")
    assert [" ".join(t.split()) for t in limits.all_inner_texts()] == ["Tutoring and checks 10", "Lessons started for the class No limit"]
    rows = page.get_by_test_id("student-usage")
    assert [[" ".join(c.split()) for c in row.locator("td").all_inner_texts()] for row in rows.all()] == [
        ["Ana", "10 of 10 used Limit reached", "1"], ["Bo", "4 of 10 used", "0"], ["You", "2", "–"], ["Students who have left", "1", "–"]]
    # a workspace without students, or one that cannot be read, leaves the rest of the page
    none = {**STUDENTS, "students": [], "teacher_tutoring_actions": 0, "other_students_tutoring_actions": 0}
    page = open_plan(world, visit, students=none)
    assert page.get_by_test_id("students-empty").is_visible() and part(page, "lessons").is_visible()
    page = open_plan(world, visit, students=500)
    assert page.get_by_test_id("error").count() == 1 and page.get_by_test_id("usage-history").is_visible()


def test_a_used_up_allowance_says_what_still_works_and_is_on_the_overview(world, visit) -> None:
    page = open_plan(world, visit, "", plan=OUT)
    notice = page.get_by_test_id("used-up")
    text = notice.inner_text()
    assert "This month's lessons are used up. Lessons already made stay open for you and your students." in text
    assert "Allowances start again on" in text and "Pro" not in text  # the Overview tells, it does not sell
    page.get_by_test_id("see-usage").click()
    part(page, "lessons").wait_for()
    assert part(page, "lessons").get_attribute("data-state") == "out"
    assert page.get_by_test_id("used-up").get_by_test_id("see-plans").get_attribute("href") == "#/plans"
    assert page.problems == []


def test_an_account_on_pro_is_offered_nothing_more(world, visit) -> None:
    out = copy.deepcopy(PRO)
    out["allowances"][0] = allowance("lessons", 40, 40)
    page = open_plan(world, visit, plan=out)
    assert page.get_by_test_id("plan-name").inner_text() == "Pro"
    assert page.get_by_test_id("used-up").is_visible() and page.get_by_test_id("see-plans").count() == 0
    assert page.get_by_test_id("locked-features").count() == 0
    assert "No limit" in part(page, "searches").inner_text() and "9 used" in part(page, "searches").inner_text()
    page.goto(f"{world.url}{TEACHER}#/plans")
    page.get_by_test_id("plan-table").wait_for()
    assert page.locator("th[data-plan=pro]").get_by_test_id("your-plan").count() == 1
    assert page.get_by_test_id("pro-status").count() == 0


def test_the_plans_side_by_side(world, visit) -> None:
    page = open_plan(world, visit, "#/plans")
    table = page.get_by_test_id("plan-table")
    assert table.locator("thead th").evaluate_all("els => els.map((e) => e.dataset.plan)") == ["free", "pro"]  # no School
    assert page.get_by_test_id("nav-plan").get_attribute("aria-current") == "true"
    assert table.locator("[data-allowance=lessons] td").all_inner_texts() == ["5", "40"]
    assert table.locator("[data-allowance=searches] td").all_inner_texts() == ["30", "No limit"]
    assert table.locator("[data-share=tutoring_actions] td").all_inner_texts() == ["10", "60"]
    assert table.locator("[data-share=lessons] td").all_inner_texts() == ["4", "No limit"]
    assert table.locator("[data-feature=voice_choice] td .visually-hidden").all_text_contents() == ["Not included", "Included"]
    assert table.locator("[data-feature=batch_generation] td").nth(1).inner_text() == "Planned"
    assert "not on sale yet" in page.get_by_test_id("pro-status").inner_text()
    assert page.problems == []


@pytest.mark.parametrize("code", ["en", "es", "zh"])
@pytest.mark.parametrize("view", ["#/plan", "#/plans"])
def test_no_page_shows_a_price_or_a_way_to_pay(world, visit, view, code) -> None:
    page = open_plan(world, visit, view, code=code, plan=OUT)
    main = page.locator("main")
    assert not re.search(r"[$€£¥￥]|\b(EUR|USD|CNY|RMB)\b|[欧美]元|\d\s*元", main.inner_text())
    assert main.locator("button").count() == 0  # nothing on these pages changes anything
    assert all(h.startswith("#/") for h in main.locator("a").evaluate_all("els => els.map((e) => e.getAttribute('href'))"))


@pytest.mark.parametrize("width", [320, 375, 768, 1024, 1440])
@pytest.mark.parametrize("code", ["en", "es", "zh"])
def test_the_pages_fit_every_width(world, visit, width, code) -> None:
    page = open_plan(world, visit, code=code, width=width, plan=OUT)
    assert no_horizontal_scroll(page)
    page.goto(f"{world.url}{TEACHER}#/plans")
    table = page.get_by_test_id("plan-table")
    table.wait_for()
    assert no_horizontal_scroll(page)
    assert table.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert table.evaluate("""el => [...el.querySelectorAll("th, td")].every((c) => c.scrollWidth <= c.clientWidth + 1)""")


def test_the_pages_are_in_every_language(world, visit) -> None:
    page = open_plan(world, visit, code="zh", plan=OUT, before=language.bracketed)
    assert language.untranslated(page) == []
    page.goto(f"{world.url}{TEACHER}#/plans")
    page.get_by_test_id("plan-table").wait_for()
    assert language.untranslated(page) == []
    page = open_plan(world, visit, plan=OUT)
    language.assert_switching_is_like_opening(page, f"{world.url}{TEACHER}", ["#/plan", "#/plans"])


def test_where_plans_are_off_nothing_changes(world, visit) -> None:
    page = open_plan(world, visit, "", plan=None)
    assert page.get_by_test_id("nav-plan").count() == 1 and page.get_by_test_id("nav-plan").is_hidden()
    assert page.get_by_test_id("used-up").count() == 0
    page.goto(f"{world.url}{TEACHER}#/plan")  # an old link still gets an answer
    page.get_by_test_id("plans-off").wait_for()
    assert page.problems == []


def test_a_part_that_cannot_be_read_leaves_the_rest(world, visit) -> None:
    page = open_plan(world, visit, plans=500, months=500)
    assert part(page, "lessons").is_visible() and page.get_by_test_id("error").count() == 2
    page = open_plan(world, visit, "", plan=500)  # the Overview only misses its notice
    assert page.locator("main h1").inner_text() == "Overview" and page.get_by_test_id("error").count() == 0


REFUSED = {"error": "PlanAllowanceExhausted", "detail": "x", "allowance": "lessons", "plan": "free", "limit": 5,
           "resets_at": PERIOD["end"], "upgrade_available": True}


def refuse(body: dict, status: int):
    return lambda r: (r.fulfill(status=status, content_type="application/json", body=json.dumps(body))
                      if r.request.method == "POST" else r.fallback())


@pytest.mark.parametrize("upgrade", [True, False])
def test_a_refusal_offers_pro_only_when_the_server_says_it_would_help(world, visit, upgrade) -> None:
    page = open_plan(world, visit, "#/classes")
    page.route("**/classes", refuse({"error": "PlanFeatureUnavailable", "detail": "x", "feature": "batch_generation",
                                     "required_plan": "pro", "upgrade_available": upgrade}, 403))
    page.get_by_test_id("class-name").fill("Spanish")
    page.get_by_test_id("create-class").click()
    refusal = page.get_by_test_id("plan-refusal")
    assert "Not part of this plan: Several lessons at once." in refusal.inner_text()
    assert refusal.get_by_test_id("see-plans").count() == (1 if upgrade else 0)


def test_a_learner_sees_what_is_left_and_is_never_sold_a_plan(done, visit) -> None:
    url, token, _ = done
    page = visit(url, "/app/#/progress", token, before=lambda p: stub(p, plan=OUT))
    usage = page.get_by_test_id("usage")
    usage.wait_for()
    assert "5 of 5 used" in usage.inner_text() and "You can still read the lessons you have." in usage.inner_text()
    assert "Pro" not in usage.inner_text() and no_horizontal_scroll(page)
    # a refused request says the same, not the spending limit's text, with no link to a plan
    page.route("**/learners/*/goals", refuse(REFUSED, 429))
    page.goto(f"{url}/app/#/goal/new")
    page.get_by_test_id("save-goal").click()
    refusal = page.get_by_test_id("plan-refusal")
    assert "This month's lessons are used up." in refusal.inner_text() and refusal.locator("a").count() == 0
    # assigned work is the class's: the API then names no plan, and says whose limit it was
    for source, limit, says in [("workspace", None, "The class's shared allowance for this month is used up."),
                                ("student_limit", 10, "You have reached this month's limit for work your teacher assigned.")]:
        page.route("**/learners/*/goals", refuse({**REFUSED, "source": source, "plan": None, "limit": limit, "upgrade_available": False}, 429))
        page.get_by_test_id("save-goal").click()
        expect(refusal).to_contain_text(says)
        expect(refusal).to_contain_text("You can still join a lesson once a classmate has started it.")
        expect(refusal).to_contain_text("Practice you start yourself has its own allowance: to go on with it, pause the assigned goal")
    # another person's own allowance: not said to be the learner's
    page.route("**/learners/*/goals", refuse({**REFUSED, "source": "own", "plan": None, "limit": None, "upgrade_available": False}, 429))
    page.get_by_test_id("save-goal").click()
    expect(refusal).to_contain_text("The person whose allowance pays for this has used it up for this month.")
    assert page.problems == []


@pytest.mark.parametrize("code", ["en", "es", "zh"])
def test_a_learner_sees_their_share_of_a_class_and_nothing_of_the_teachers(done, visit, code) -> None:
    url, token, _ = done
    mine = {"class_id": "c1", "learner_id": LEARNER, "available": True, "name": "5B",
            "allowances": [allowance("tutoring_actions", 10, 10), allowance("lessons", 1, 2)]}
    other = {**mine, "class_id": "c2", "name": "6A", "available": False, "allowances": [allowance("tutoring_actions", 3, 10)]}
    plan = {**FREE, "scope": "own", "student_limits": None, "classes": [mine, other, {**mine, "learner_id": "someone-else", "name": "7C"}]}
    page = visit(url, "/app/#/progress", token, width=320, language=code, before=lambda p: stub(p, plan=plan))
    classes = page.get_by_test_id("usage-class")
    classes.first.wait_for()
    assert classes.count() == 2 and no_horizontal_scroll(page)
    assert page.get_by_test_id("same-teacher").count() == 1
    assert classes.nth(0).get_by_test_id("class-out").count() == 0 and classes.nth(1).get_by_test_id("class-out").is_visible()
    assert page.get_by_test_id("usage-own").get_by_test_id("usage-allowance").count() == 2
    if code == "en":
        text = page.get_by_test_id("usage").inner_text()
        assert "Assigned work: 5B" in text and "10 of 10 used" in text and "Limit reached" in text and "1 of 2 used" in text
        assert "The class's shared allowance for this month is used up." in text and "Practice you start yourself" in text
        assert not re.search(r"\b(Free|Pro|plan)\b", text)
    assert page.problems == []


def test_a_learner_where_plans_are_off_sees_no_usage(done, visit) -> None:
    url, token, _ = done
    page = visit(url, "/app/#/progress", token, before=lambda p: stub(p, plan=None))
    language.ready(page)
    assert page.get_by_test_id("usage").count() == 0 and page.problems == []


# --- the real routes -------------------------------------------------------------------------------------------------


def test_the_repositorys_own_plans_are_shown_in_words(cycle_env_at, site, visit) -> None:
    """No feature or allowance of config/plans.toml is shown by its key, in any language, and School's are not shown."""
    c = cycle_env_at("base", plans_enabled=True).container
    url, token = site(c, user_id="teacher-plans", roles=("teacher",))
    page = visit(url, f"{TEACHER}#/plan", token)
    part(page, "lessons").wait_for()
    assert page.get_by_test_id("plan-name").inner_text() == "Free"
    assert page.get_by_test_id("usage-empty").is_visible()
    language.assert_switching_is_like_opening(page, f"{url}{TEACHER}", ["#/plan", "#/plans"])
    table = page.get_by_test_id("plan-table")
    shown = table.locator("[data-feature]").evaluate_all("els => els.map((e) => e.dataset.feature)")
    catalog = c.plans.catalog
    assert set(shown) == {f for p in catalog.available() for f in catalog.plans[p].features}
    assert page.evaluate("""keys => keys.filter((k) => !I18N.has(`feature.${k}`) || !I18N.has(`feature_note.${k}`))""", shown) == []
    for key in shown:  # never a tick on what the application does not have
        ticks = table.locator(f"[data-feature={key}] .tick").count()
        assert (ticks > 0) == (catalog.features[key] == "available"), key
    c.plans.set_plan("teacher-plans", "pro", source="admin")
    page.goto(f"{url}{TEACHER}#/plan")
    page.reload()
    expect(page.get_by_test_id("plan-name")).to_have_text("专业版")
    expect(page.get_by_test_id("usage-month")).to_have_count(1)  # the account exists from now on
    assert page.problems == []


def test_a_learner_without_lessons_left_is_told_so_by_the_real_api(cycle_env_at, site, visit, tmp_path) -> None:
    env = cycle_env_at("base", plans_enabled=True, plans_file=plans_file(tmp_path, free={"lessons": 0, "tutoring_actions": 0}))
    url, token = site(env.container, LEARNER)
    page = visit(url, "/app/", token)
    page.get_by_test_id("plan").click()
    page.get_by_test_id("start").click()
    refusal = page.get_by_test_id("plan-refusal")
    refusal.wait_for()
    assert "used up" in refusal.inner_text() and "Allowances start again on" in refusal.inner_text()
    page.goto(f"{url}/app/#/progress")
    parts = page.get_by_test_id("usage-allowance")
    parts.first.wait_for()
    assert parts.evaluate_all("els => els.map((e) => e.dataset.allowance)") == ["lessons", "tutoring_actions"]
    assert page.problems == []


def test_a_class_is_shown_to_its_teacher_and_to_its_student_by_the_real_api(cycle_env_at, site, visit) -> None:
    c = cycle_env_at("base", plans_enabled=True).container
    made = c.classes.create(teacher_id="teacher-plans", tenant_id=None, name="5B")
    c.classes.join(LEARNER, made.join_code, tenant_id=None)
    limits = c.plans.catalog.plans["free"].student_limits
    url, token = site(c, user_id="teacher-plans", roles=("teacher",))
    page = visit(url, f"{TEACHER}#/plan", token)
    row = page.get_by_test_id("student-usage")
    row.wait_for()
    assert row.locator("td").all_inner_texts()[1:] == [f"0 of {limits.tutoring_actions} used", f"0 of {limits.lessons} used"]
    page.goto(f"{url}{TEACHER}#/plans")
    shares = page.locator("[data-share=tutoring_actions] td")
    shares.first.wait_for()
    assert shares.all_inner_texts() == [str(c.plans.catalog.plans[p].student_limits.tutoring_actions) for p in ("free", "pro")]
    assert page.problems == []
    url, token = site(c, LEARNER)
    page = visit(url, "/app/#/progress", token)
    share = page.get_by_test_id("usage-class")
    share.wait_for()
    assert "Assigned work: 5B" in share.inner_text() and f"0 of {limits.lessons} used" in share.inner_text()
    assert page.get_by_test_id("class-out").count() == 0 and page.problems == []


BEFORE, NOW = "2030-12-20T00:00:00Z", PERIOD["start"]  # paused in the month before, or in this one
AGAIN = "Allowances start again on"


def share(tutoring: int, lessons: int, *, available: bool = True, limits=(10, 4), class_id: str = "c1") -> dict:
    return {"class_id": class_id, "learner_id": LEARNER, "name": class_id, "available": available, "allowances": [
        allowance("tutoring_actions", tutoring, limits[0]), allowance("lessons", lessons, limits[1])]}


@pytest.mark.parametrize("plan,source,at,says,waits", [
    (OUT, "own", BEFORE, "This month's lessons are used up. Allowances start again on", True),
    (FREE, "own", BEFORE, "Your own allowance has room. Try again to go on.", False),  # the month after, or a larger plan
    ({**FREE, "classes": [share(0, 0, available=False)]}, "workspace", NOW, "The class's shared allowance for this month is used up.", True),
    # tutoring has room, so it may be the lessons: neither used up for sure nor free for sure
    ({**FREE, "classes": [share(0, 0)]}, "workspace", NOW, "had run out. There may be room now. Try again to go on.", True),
    ({**FREE, "classes": [share(10, 0)]}, "student_limit", NOW, "You have reached this month's limit for work your teacher assigned.", True),
    ({**FREE, "classes": [share(1, 4)]}, "student_limit", NOW, "You can still join a lesson once a classmate has started it.", True),
    # the teacher moved to Pro (another class is still at its limit), or the learner left the class
    ({**FREE, "classes": [share(10, 4, class_id="c2"), share(10, 4, limits=(60, 20))]}, "student_limit", NOW, "There may be room now. Try again", False),
    (FREE, "student_limit", NOW, "There may be room now. Try again", False),
    (FREE, "workspace", NOW, "There may be room now. Try again", False),
    ({**OUT, "classes": [share(10, 4)]}, "workspace", BEFORE, "A new month has started. Try again to go on.", False),
], ids=["own", "own-room", "class-out", "class-maybe", "limit", "limit-lessons", "larger-plan", "left", "left-workspace", "new-month"])
def test_a_session_paused_by_the_allowance_says_when_it_goes_on(done, visit, plan, source, at, says, waits) -> None:
    url, token, routes = done
    page = visit(url, "/app/", token, before=lambda p: stub(p, plan=plan))
    language.ready(page)
    cycle = next(r for r in routes if r.startswith("#/cycle/"))

    def paused(route) -> None:
        body = {**route.fetch().json(), "status": "BLOCKED", "failure": {
            "kind": "WORKFLOW", "retryable": True, "message": "x", "category": "PlanAllowanceExhausted", "source": source, "at": at}}
        route.fulfill(json=body)

    def assigned(route) -> None:
        route.fulfill(json=[{**g, "metadata": {**g["metadata"], "class_id": "c1"}} for g in route.fetch().json()])

    page.route(re.compile(r"/learning-cycles/[^/]+$"), paused)
    page.route(re.compile(r"/learners/[^/]+/goals$"), assigned)
    page.goto(f"{url}/app/{cycle}")
    blocked = page.get_by_test_id("blocked")
    expect(blocked).to_contain_text(says)
    text = blocked.inner_text()
    assert "stopped because a monthly limit was reached" in text
    assert (AGAIN in text) == waits
    assert ("pause the assigned goal and stop its session" in text) == (waits and source != "own")
    if "classmate" in says:  # every sentence, the date too, follows the language
        language.assert_switching_is_like_opening(page, f"{url}/app/", [cycle])
    assert page.problems == []


def test_no_page_waits_for_the_plan(world, done, visit) -> None:
    """A slow read of the plan holds back only what it is for, on an installation without plans too."""
    hold = lambda p: p.route(re.compile(r"/me/plan$"), lambda route: None)  # noqa: E731 - never answered
    page = visit(world.url, TEACHER, world.teacher, before=hold)
    page.get_by_test_id("welcome-steps").wait_for()
    url, token, _ = done
    page = visit(url, "/app/#/progress", token, before=hold)
    page.get_by_test_id("summary").wait_for()


def test_narration_used_up_is_not_announced(world, visit) -> None:
    out = copy.deepcopy(FREE)
    out["allowances"][2] = allowance("speech_characters", 10_000, 10_000)
    page = open_plan(world, visit, plan=out)
    assert page.get_by_test_id("used-up").count() == 0 and "Used up" not in part(page, "speech_characters").inner_text()
