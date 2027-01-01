"""The interface's language (app/api/web/i18n*.js) in a real browser, in the student app and the teacher dashboard:
the menu in both headers, what it changes and what it must leave alone (the route, what was typed, content), how the
choice is kept and detected, and the headers at every width.

Two checks cover the words themselves on every page. `untranslated` serves the dictionary with each text between
brackets: whatever is then shown outside brackets, and did not come from the API, is a hardcoded interface string.
And a page switched to a language must read exactly as the same page opened in it."""

from __future__ import annotations

import json
import re

import pytest

from app.api.routes import web
from app.schemas.common import utcnow
from app.schemas.learner import LearnerPreferences, LearnerProfileInput
from app.schemas.review import ReleaseStatus
from app.schemas.task import TaskStatus
from tests.browser import test_student_app as student
from tests.browser import test_teacher_dashboard as dashboard
from tests.browser import test_teacher_lesson_decisions as decisions
from tests.browser import test_teacher_overview as overview
from tests.browser import test_teacher_redesign as redesign
from tests.learning_cycle_fixtures import LEARNER

site, world, lessons = student.site, dashboard.world, decisions.lessons
expect = pytest.importorskip("playwright.sync_api").expect

TIMEOUT = 30_000
WIDTHS = (375, 390, 768, 1024, 1440)
TEACHER_PAGE = "/app/teacher.html"
TODAY = {"en": "Today", "es": "Hoy", "zh": "今天"}
OVERVIEW = {"en": "Overview", "es": "Resumen", "zh": "概览"}
STUDENT_ROUTES = ["#/", "#/learning", "#/progress", "#/history", "#/goal/new", "#/cycle/{cycle}", "#/lesson/{lesson}"]


@pytest.fixture(scope="module", autouse=True)
def _lesson_first(teaching_lesson) -> None:
    """The teacher's world is built with asyncio.run, which cannot run once the module's browser is open."""


@pytest.fixture
def visit(browser):
    """`visit(url, path, token, width=1280, locale="en-US", language=None, context=None)`: a signed-in page. `locale`
    is the browser's own language, `language` a choice made on an earlier visit; `page.data` collects what the API sent."""
    contexts = []

    def opener(url, path, token, *, width=1280, locale="en-US", language=None, context=None, before=None):
        if context is None:
            context = browser.new_context(viewport={"width": width, "height": 900}, locale=locale)
            contexts.append(context)
        page = context.new_page()
        page.set_default_timeout(TIMEOUT)
        page.problems, page.data = [], []
        page.on("console", lambda m: page.problems.append(m.text)
                if m.type == "error" and not m.text.startswith("Failed to load resource") else None)
        page.on("pageerror", lambda e: page.problems.append(str(e)))
        page.add_init_script(f"sessionStorage.setItem('ta.token', {json.dumps(token)})")
        if language:
            page.add_init_script(f"localStorage.setItem('ta.lang', {json.dumps(language)})")
        if before:
            before(page)
        page.goto(f"{url}{path}")
        return page

    yield opener
    for c in contexts:
        c.close()


@pytest.fixture
def done(cycle_env_at, site):  # noqa: F811
    """A learner with a finished cycle: (url, token, the student routes of their pages)."""
    env = cycle_env_at("done")
    url, token = site(env.container, LEARNER)
    [cycle] = env.container.learning_cycle_service.repository.for_learner(LEARNER)
    return url, token, [r.format(cycle=cycle.cycle_id, lesson=cycle.steps[0].child_id) for r in STUDENT_ROUTES]


def ready(page) -> None:
    page.locator("main h1").first.wait_for()
    expect(page.get_by_test_id("busy")).to_have_count(0)


def choose(page, code: str) -> None:
    page.get_by_test_id("language-select").select_option(code)


def fits(page) -> bool:
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


# Every text a person can see or a screen reader reads out: [where, text]. <time> is left out (it moves with the clock).
TEXTS = """() => {
  const out = [];
  let last = null; // neighbouring text nodes are one text
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
  while (walker.nextNode()) {
    const n = walker.currentNode;
    if (n.nodeType === Node.TEXT_NODE) {
      if (!n.data.trim() || n.parentElement.closest("time, noscript, #language, #sign-out[hidden]")) continue;
      if (n.previousSibling?.nodeType === Node.TEXT_NODE && last === n.previousSibling) out.at(-1)[1] += n.data.trimEnd();
      else out.push([n.parentElement.tagName.toLowerCase() + "." + n.parentElement.className, n.data.trim()]);
      last = n;
      continue;
    }
    for (const a of ["aria-label", "title", "placeholder", "alt", "data-label"]) {
      if (n.hasAttribute(a) && n.tagName !== "TIME") out.push([a, n.getAttribute(a)]);
    }
  }
  out.push(["title", document.title]);
  return out;
}"""


# --- the menu and the choice -----------------------------------------------------------------------------------------


def test_the_student_app_speaks_three_languages(done, visit) -> None:
    url, token, _ = done
    page = visit(url, "/app/", token)
    ready(page)
    menu = page.get_by_test_id("language-select")
    assert menu.locator("option").all_inner_texts() == ["English", "Español", "中文（简体）"]
    for code, label, lang, face, reviewed in [
            ("es", "Idioma", "es", "Español", "Tus metas"), ("zh", "语言", "zh-CN", "中文（简体）", "你的目标"),
            ("en", "Language", "en", "English", "Your goals")]:
        choose(page, code)
        assert menu.get_attribute("aria-label") == label and menu.input_value() == code
        assert page.get_by_test_id("language").locator(".lang-name").inner_text() == face
        assert page.evaluate("document.documentElement.lang") == lang
        assert page.get_by_test_id("nav-today").inner_text().strip() == TODAY[code]
        assert page.locator("#goals-title").inner_text() == reviewed
    assert page.problems == []


def test_the_teacher_dashboard_speaks_three_languages(world, visit) -> None:  # noqa: F811
    a, _, _ = overview.busy_world(world)
    page = visit(world.url, TEACHER_PAGE, world.teacher)
    ready(page)
    for code, attention, title in [("es", "Requiere tu atención", "Teaching Agent para docentes"),
                                   ("zh", "需要关注", "Teaching Agent 教师版"),
                                   ("en", "Needs attention", "Teaching Agent for teachers")]:
        choose(page, code)
        assert page.locator("main h1").inner_text() == OVERVIEW[code]
        assert page.get_by_test_id("nav-classes").inner_text().strip() == OVERVIEW[code]
        assert page.locator("#attention").inner_text() == attention and page.title() == title
    page.goto(f"{world.url}{TEACHER_PAGE}#/class/{a}")
    due = page.get_by_test_id("learner-review").locator("xpath=ancestor::tr").locator("td").nth(4)
    for code, label in [("es", "Por repasar"), ("zh", "待复习"), ("en", "Due")]:  # to review, not a deadline
        choose(page, code)
        assert due.get_attribute("data-label") == label
        assert page.locator("thead th").nth(4).text_content() == label
    assert page.problems == []


def test_the_choice_is_kept_and_shared_by_both_apps(done, visit) -> None:
    url, token, _ = done
    page = visit(url, "/app/", token)
    ready(page)
    choose(page, "zh")
    page.reload()
    ready(page)
    assert page.get_by_test_id("nav-today").inner_text().strip() == "今天"
    # the dashboard, same browser: this account is no teacher, and is told so in the language chosen here
    other = visit(url, TEACHER_PAGE, token, context=page.context)
    assert other.get_by_test_id("not-teacher").inner_text().startswith("此控制台仅供教师使用")
    # and a change there reaches the student app that is already open
    choose(other, "es")
    expect(page.get_by_test_id("nav-today")).to_have_text("Hoy")
    assert page.evaluate("Object.entries(localStorage)") == [["ta.lang", "es"]]  # a language code, nothing else


@pytest.mark.parametrize("locale,code", [("es-MX", "es"), ("es", "es"), ("zh-CN", "zh"), ("zh-TW", "zh"),
                                         ("en-GB", "en"), ("fr-FR", "en"), ("de", "en")])
def test_the_first_visit_follows_the_browser(container, site, visit, locale, code) -> None:  # noqa: F811
    url, token = site(container, "someone")
    page = visit(url, "/app/", token, locale=locale)
    expect(page.get_by_test_id("language-select")).to_have_value(code)
    assert page.evaluate("localStorage.length") == 0  # detected, not chosen
    other = {"en": "es", "es": "zh", "zh": "en"}[code]
    choose(page, other)  # the person's choice wins over the browser's language from then on
    page.reload()
    expect(page.get_by_test_id("language-select")).to_have_value(other)


def test_an_unknown_stored_language_is_ignored(container, site, visit) -> None:  # noqa: F811
    url, token = site(container, "someone")
    page = visit(url, "/app/", token, locale="es-ES", language="tlh")
    expect(page.get_by_test_id("language-select")).to_have_value("es")
    assert page.problems == []


def test_without_storage_the_menu_still_works(container, site, visit) -> None:  # noqa: F811
    url, token = site(container, "someone")
    page = visit(url, "/app/", token, before=lambda p: p.add_init_script(
        "Object.defineProperty(window, 'localStorage', { get() { throw new Error('denied'); } })"))
    choose(page, "es")
    expect(page.locator("main h1")).to_have_text("Te damos la bienvenida")
    page.evaluate('window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }))')
    expect(page.locator("main h1")).to_have_text("Te damos la bienvenida")  # and lasts when Back restores the page
    assert page.problems == []


def test_an_older_browser_starts(container, site, visit) -> None:  # noqa: F811
    url, token = site(container, "someone")
    page = visit(url, "/app/", token, before=lambda p: p.add_init_script("delete Object.hasOwn"))
    expect(page.locator("main h1")).to_have_text("Welcome")
    assert page.problems == []


def test_a_page_the_back_button_restores_follows_the_choice(container, site, visit) -> None:  # noqa: F811
    """Chromium under test keeps no page aside, so the event that such a page gets is sent by hand."""
    url, token = site(container, "someone")
    page = visit(url, "/app/", token)
    expect(page.locator("main h1")).to_have_text("Welcome")
    page.evaluate("""localStorage.setItem("ta.lang", "es");
        window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));""")
    expect(page.locator("main h1")).to_have_text("Te damos la bienvenida")
    expect(page.get_by_test_id("language-select")).to_have_value("es")


def test_a_choice_that_cannot_be_saved_wins_over_an_older_one(container, site, visit) -> None:  # noqa: F811
    url, token = site(container, "someone")
    page = visit(url, "/app/", token, language="es", before=lambda p: p.add_init_script(
        "window.addEventListener('DOMContentLoaded', () => { Storage.prototype.setItem = () => { throw new Error('full'); }; })"))
    expect(page.locator("main h1")).to_have_text("Te damos la bienvenida")
    choose(page, "en")
    page.evaluate('window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }))')
    expect(page.locator("main h1")).to_have_text("Welcome")


def test_the_menu_is_operable_by_keyboard(done, visit) -> None:
    url, token, _ = done
    page = visit(url, "/app/#/progress", token)
    ready(page)
    page.evaluate("document.querySelector('#nav a[data-nav=history]').focus()")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "language-select"
    assert page.evaluate("getComputedStyle(document.getElementById('language')).outlineStyle") == "solid"
    page.keyboard.press("e")
    page.keyboard.press("s")
    expect(page.locator("main h1")).to_have_text("Progreso")
    assert page.evaluate("document.activeElement.id") == "language-select"  # focus stays on the menu
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "sign-out"


def test_a_missing_translation_falls_back_to_english(container, site, visit) -> None:  # noqa: F811
    source = (web.WEB_DIR / "i18n-es.js").read_text(encoding="utf-8")
    partial = re.sub(r'^    "onboarding\.name":.*\n', "", source, flags=re.M)
    assert partial != source
    url, token = site(container, "someone")
    page = visit(url, "/app/", token, language="es", before=lambda p: p.route(
        "**/i18n-es.js", lambda r: r.fulfill(body=partial, content_type="text/javascript")))
    page.get_by_test_id("display-name").wait_for()
    assert page.locator("label[for=display-name]").inner_text() == "What should we call you?"
    assert page.locator("label[for=minutes]").inner_text() == "¿Cuánto dura tu sesión de estudio habitual?"
    assert page.evaluate("String(I18N.tr('no.such.key'))") == "no.such.key"  # in no language: the key, not an error
    assert page.problems == []


# --- what a switch must leave alone ----------------------------------------------------------------------------------


def test_switching_keeps_the_route_and_what_was_typed(done, visit) -> None:
    url, token, _ = done
    page = visit(url, "/app/#/goal/new", token)
    page.get_by_test_id("level").select_option("B1")
    assert page.get_by_test_id("goal-title").input_value() == "Reach B1 Spanish"
    reads = []
    page.on("request", lambda r: reads.append(r.url))
    choose(page, "es")
    assert page.get_by_test_id("goal-title").input_value() == "Reach B1 Spanish"  # it becomes content: not translated
    page.get_by_test_id("goal-title").fill("Order food in Madrid")
    page.locator("#date").fill("2030-05-01")
    choose(page, "zh")
    assert page.locator("main h1").inner_text() == "新目标" and page.url.endswith("#/goal/new")
    assert page.get_by_test_id("goal-title").input_value() == "Order food in Madrid"
    assert page.get_by_test_id("level").input_value() == "B1" and page.locator("#date").input_value() == "2030-05-01"
    assert reads == []  # nothing was loaded again


@pytest.mark.parametrize("taught_in,suggested", [("en", "Reach C1 Spanish"), ("es-MX", "Alcanzar el nivel C1 de español"),
                                                 ("zh", "达到西班牙语 C1 水平"), ("fr", "Reach C1 Spanish")])
def test_a_new_goals_title_is_in_the_teaching_language(container, site, visit, taught_in, suggested) -> None:  # noqa: F811
    """The interface's language never decides the language of what is saved and taught from."""
    url, token = site(container, "someone")
    container.learner_service.upsert("someone", LearnerProfileInput(
        display_name="Ana", preferences=LearnerPreferences(language_of_instruction=taught_in)))
    page = visit(url, "/app/#/goal/new", token)
    page.get_by_test_id("goal-title").wait_for()
    for code in ("es", "zh", "en", "zh"):
        choose(page, code)
        page.get_by_test_id("level").select_option("C1")
        assert page.get_by_test_id("goal-title").input_value() == suggested, code
    page.get_by_test_id("save-goal").click()
    expect(page.locator("main h1")).to_contain_text("你好")
    [goal] = container.memory.goals("someone")
    assert goal.title == suggested
    assert container.memory.get("someone").preferences.language_of_instruction == taught_in
    choose(page, "es")  # and what is saved stays as it is
    expect(page.locator("main")).to_contain_text(suggested)


def test_switching_keeps_answers_and_an_open_dialog(cycle_env_at, site, visit) -> None:  # noqa: F811
    env = cycle_env_at("diagnostic")
    url, token = site(env.container, LEARNER)
    [cycle] = env.container.learning_cycle_service.repository.for_learner(LEARNER)
    page = visit(url, f"/app/#/cycle/{cycle.cycle_id}", token)
    first = page.get_by_test_id("sheet-answer").first
    first.fill("ayer comí paella")
    questions = page.locator(".question p").all_inner_texts()
    choose(page, "es")
    assert first.input_value() == "ayer comí paella"
    assert page.get_by_test_id("answered").inner_text().startswith("1 de ")
    assert page.locator(".question p").all_inner_texts() == questions  # the exercise is content
    page.get_by_test_id("cancel").click()
    page.evaluate("I18N.choose('zh')")  # another tab's choice arrives while the dialog is open
    assert page.locator("#dialog-title").inner_text() == "要停止本次学习吗？"
    page.get_by_test_id("dialog-cancel").click()
    assert first.input_value() == "ayer comí paella"
    assert page.problems == []


def test_switching_keeps_the_assignment_form(world, visit) -> None:  # noqa: F811
    class_id = overview.make_class(world, "3.º B – Español")
    page = visit(world.url, f"{TEACHER_PAGE}#/class/{class_id}/assignments/new", world.teacher)
    page.get_by_test_id("assignment-title").fill("Repasar el pretérito")
    page.get_by_test_id("assignment-description").fill("Read pages 4 to 6.")
    due = page.get_by_test_id("assignment-due-input").input_value()
    page.get_by_test_id("create-assignment").click()
    error = page.get_by_test_id("error")
    error.wait_for()
    choose(page, "zh")
    assert page.get_by_test_id("assignment-title").input_value() == "Repasar el pretérito"
    assert page.get_by_test_id("assignment-description").input_value() == "Read pages 4 to 6."
    assert page.get_by_test_id("assignment-due-input").input_value() == due
    assert "请选择课程。" in error.inner_text()  # what the form already said is translated too
    assert page.url.endswith("/assignments/new") and page.locator("main h1").inner_text() == "3.º B – Español"
    assert page.problems == []


def test_the_browsers_own_required_message_is_translated(container, site, visit) -> None:  # noqa: F811
    url, token = site(container, "someone")
    page = visit(url, "/app/", token, language="es")
    page.get_by_test_id("save-profile").click()
    name = page.get_by_test_id("display-name")
    assert name.evaluate("el => el.validationMessage") == "Completa este campo."
    name.fill("Ana")
    assert name.evaluate("el => el.validity.valid")
    page.get_by_test_id("save-profile").click()
    page.get_by_test_id("goal-title").wait_for()


def test_the_apis_sentences_and_formats_follow_the_language(world, visit) -> None:  # noqa: F811
    page = visit(world.url, TEACHER_PAGE, world.teacher, language="es")
    ready(page)
    said = lambda text: page.evaluate("text => String(I18N.server(text))", text)  # noqa: E731
    assert said('The spanish course has no topic called "x".') == 'El curso de español no tiene ningún tema llamado "x".'
    assert said("Something nobody translated.") == "Something nobody translated."
    reason = said("LEARN Past tense for goal 'Reach B1': mastery 0.20 is below the practice threshold 0.40; "
                  "no prerequisites; priority 0.512 (deficit 0.60, objective 0.50, goal 1.00, review 0.00, "
                  "deadline 0.00, failure 0.00, recency 1.00).")
    assert reason.startswith("Aprender: Past tense, para la meta 'Reach B1'. Motivo: el dominio (0.20)")
    for title in ("'Unit 3: Food'", '"Ana\'s goal: A2; then B1"'):  # as the API quotes a title, whatever is inside
        assert said(f"REVIEW Food words for goal {title}: mastered and due for review; no prerequisites; priority 0.900 "
                    "(deficit 0.00, objective 0.50, goal 1.00, review 1.00, deadline 0.00, failure 0.00, recency 0.00)."
                    ).startswith(f"Repasar: Food words, para la meta {title}. Motivo: dominado y pendiente de repaso; sin ")
    assert said('There is no course for "IELTS_prep".') == "No hay ningún curso de «IELTS_prep»."  # a subject without a label: its id
    formats = "() => [I18N.date('2030-05-04T12:00:00Z', { dateStyle: 'long' }), I18N.percent(0.5), " \
              "I18N.tr('count.learners', { n: 12345 }), I18N.tr('count.learners', { n: 1 })].map(String)"
    assert page.evaluate(formats) == ["4 de mayo de 2030", "50\u00a0%", "12.345 estudiantes", "1 estudiante"]
    choose(page, "zh")
    assert page.evaluate(formats) == ["2030年5月4日", "50%", "12,345 名学生", "1 名学生"]
    choose(page, "en")
    assert page.evaluate(formats) == ["May 4, 2030", "50%", "12,345 learners", "1 learner"]


def lang_of(locator) -> str:
    return locator.first.evaluate("el => el.closest('[lang]').lang")


def test_content_keeps_its_own_language_for_screen_readers(done, visit) -> None:
    url, token, routes = done
    page = visit(url, f"/app/{routes[-1]}", token, language="zh")
    lesson = page.get_by_test_id("lesson")
    lesson.wait_for()
    assert page.evaluate("document.documentElement.lang") == "zh-CN"
    assert lang_of(lesson.locator("h1")) == lang_of(lesson.locator(".lesson-intro")) == lang_of(lesson.locator("section p")) == "en"
    assert lang_of(lesson.locator(".lesson-goals h2")) == "zh-CN"
    choose(page, "es")
    assert lang_of(lesson.locator("section p")) == "en" and lang_of(lesson.locator(".lesson-goals h2")) == "es"


@pytest.mark.parametrize("stage,content", [("diagnostic", ".question p span:last-child"), ("session", ".bubble.teacher span:last-child")])
def test_questions_and_turns_keep_their_language_too(cycle_env_at, site, visit, stage, content) -> None:  # noqa: F811
    url, token = site(cycle_env_at(stage).container, LEARNER)
    page = visit(url, "/app/", token, language="es")
    page.get_by_test_id("continue").click()
    page.locator(content).first.wait_for()
    assert lang_of(page.locator(content)) == "en" and lang_of(page.locator("main h1")) == "es"


def test_the_dashboard_marks_a_lesson_with_its_language_and_claims_none_it_is_not_told(world, visit) -> None:  # noqa: F811
    overview.busy_world(world)
    page = visit(world.url, f"{TEACHER_PAGE}#/lessons", world.teacher, language="es")
    page.get_by_test_id("preview").click()
    assert lang_of(page.locator(".reading h3")) == lang_of(page.locator(".reading > p")) == "en"
    page.goto(f"{world.url}{TEACHER_PAGE}#/review")
    assert lang_of(page.locator(".question-text")) == lang_of(page.get_by_test_id("learner-answer")) == ""
    assert lang_of(page.locator("main h1")) == "es"


# --- the words of every page ------------------------------------------------------------------------------------------


def bracketed(page) -> None:
    """Serve the Chinese dictionary as the English one with every text between ⟦ and ⟧."""
    english = (web.WEB_DIR / "i18n-en.js").read_text(encoding="utf-8")
    body = """const BRACKETED = { register(language) {
      const wrap = (v) => (typeof v === "string" ? `⟦${v}⟧` : Object.fromEntries(Object.entries(v).map(([k, x]) => [k, wrap(x)])));
      I18N.register({ ...language, code: "zh", locale: "zh-CN", messages: wrap(language.messages) });
    } };\n""" + english.replace("I18N.register(", "BRACKETED.register(")
    page.route("**/i18n-zh.js", lambda r: r.fulfill(body=body, content_type="text/javascript"))

    def keep(response) -> None:
        if "application/json" in (response.headers.get("content-type") or ""):
            try:
                page.data.append(response.json())
            except Exception:  # noqa: BLE001 - the page was left before the body was read
                pass

    page.on("response", keep)


def strings(value, key: str = "") -> list[str]:
    """The texts of an API response that are content: not the API's own sentences, which must be translated."""
    if isinstance(value, dict):
        return [s for k, v in value.items() if k not in ("reason", "message", "detail") for s in strings(v, k)]
    if isinstance(value, list):
        return [s for v in value for s in strings(v, key)]
    return [value] if isinstance(value, str) else []


def untranslated(page) -> list[tuple[str, str]]:
    words = lambda s: re.sub(r"[^a-z]+", " ", s.lower()).strip()  # noqa: E731 - without markup, case and punctuation
    content = "\n".join(words(s) for d in page.data for s in strings(d))
    left = []
    for where, text in page.evaluate(TEXTS):
        while re.search(r"⟦[^⟦⟧]*⟧", text):
            text = re.sub(r"⟦[^⟦⟧]*⟧", "\n", text)
        text = re.sub(r"^[^⟦]*⟧|⟦[^⟧]*$", "\n", text)  # a sentence around a link is in several text nodes
        for part in re.split(r"\n| · |[:.] ", text):
            part = part.strip(" .,:;()\"'·→–+/0123456789")
            if re.search(r"[A-Za-z]{2,}", part) and part != "Teaching Agent" and words(part) not in content:
                left.append((where, part))
    return left


def test_no_student_page_shows_an_untranslated_string(done, visit) -> None:
    url, token, routes = done
    page = visit(url, "/app/", token, language="zh", before=bracketed)
    for route in routes:
        page.goto(f"{url}/app/{route}")
        ready(page)
        page.wait_for_load_state("networkidle")
        assert untranslated(page) == [], route
    page.goto(f"{url}/app/#/progress")
    page.get_by_test_id("open-delete").click()
    page.get_by_test_id("delete-data").click()
    page.get_by_test_id("error").wait_for()
    assert untranslated(page) == []
    assert page.problems == []


@pytest.mark.parametrize("stage", ["base", "diagnostic", "session"])
def test_no_study_page_shows_an_untranslated_string(cycle_env_at, site, visit, stage) -> None:  # noqa: F811
    env = cycle_env_at(stage)
    url, token = site(env.container, LEARNER)
    page = visit(url, "/app/", token, language="zh", before=bracketed)
    ready(page)
    page.wait_for_load_state("networkidle")
    assert untranslated(page) == []
    if stage == "base":
        page.get_by_test_id("plan").click()
        page.get_by_test_id("start").wait_for()
        assert untranslated(page) == []
        return
    page.get_by_test_id("continue").click()
    page.get_by_test_id("diagnostic" if stage == "diagnostic" else "chat").wait_for()
    page.get_by_test_id("submit-sheet" if stage == "diagnostic" else "ask").click()
    page.get_by_test_id("cancel" if stage == "diagnostic" else "stop").click()
    page.get_by_test_id("dialog").wait_for()
    assert untranslated(page) == []
    assert page.problems == []


def test_onboarding_and_sign_in_show_no_untranslated_string(container, site, visit) -> None:  # noqa: F811
    url, token = site(container, "someone")
    for path, who, seen in [("/app/", token, "display-name"), ("/app/", "no", "token"), (TEACHER_PAGE, "no", "token"),
                            (TEACHER_PAGE, token, "not-teacher")]:
        page = visit(url, path, who, language="zh", before=bracketed)
        page.get_by_test_id(seen).wait_for()
        assert untranslated(page) == [], (path, seen)


def teacher_views(world) -> list[str]:  # noqa: F811
    a, b, c = overview.busy_world(world)
    return [v.format(a=a, b=b, learner=world.learner_id, assignment=redesign.assignment_of(world, b))
            for v in redesign.VIEWS] + [f"#/class/{c}", f"#/class/{b}/assignments/new"]


def test_no_teacher_page_shows_an_untranslated_string(world, visit) -> None:  # noqa: F811
    views = teacher_views(world)
    page = visit(world.url, TEACHER_PAGE, world.teacher, language="zh", before=bracketed)
    for view in views:
        page.goto(f"{world.url}{TEACHER_PAGE}{view}")
        ready(page)
        page.wait_for_load_state("networkidle")
        assert untranslated(page) == [], view
    page.goto(f"{world.url}{TEACHER_PAGE}#/lessons")
    page.get_by_test_id("preview").click()
    page.locator(".reading").wait_for()
    page.get_by_test_id("reject").click()
    page.get_by_test_id("dialog-note").wait_for()
    assert untranslated(page) == []
    page.get_by_test_id("dialog-confirm").click()
    page.get_by_test_id("dialog").wait_for(state="detached")
    expect(page.get_by_test_id("pending-lesson")).to_have_count(0)
    page.get_by_test_id("lessons-decided").click()
    page.get_by_test_id("decided-lesson").wait_for()
    assert untranslated(page) == []
    page.goto(f"{world.url}{TEACHER_PAGE}#/review")
    page.get_by_test_id("override-partial").click()
    page.get_by_test_id("dialog").wait_for()
    assert untranslated(page) == []
    assert page.problems == []


def assert_switching_is_like_opening(page, base: str, routes: list[str]) -> None:
    """Opened in each language, then switched to it from the one before: the same texts, word for word."""
    for route in routes:
        opened = {}
        for code in ("en", "es", "zh"):
            choose(page, code)
            page.goto(f"{base}{route}")
            page.reload()
            ready(page)
            page.wait_for_load_state("networkidle")
            opened[code] = page.evaluate(TEXTS)
        assert opened["en"] != opened["es"] != opened["zh"]
        for code in ("es", "en", "zh"):
            choose(page, code)
            assert page.evaluate(TEXTS) == opened[code], (route, code)
    assert page.problems == []


def test_a_student_page_switched_reads_as_one_opened_in_the_language(done, visit) -> None:
    url, token, routes = done
    page = visit(url, "/app/", token)
    ready(page)
    assert_switching_is_like_opening(page, f"{url}/app/", routes)


def test_a_teacher_page_switched_reads_as_one_opened_in_the_language(world, visit) -> None:  # noqa: F811
    views = teacher_views(world)
    page = visit(world.url, TEACHER_PAGE, world.teacher)
    ready(page)
    assert_switching_is_like_opening(page, f"{world.url}{TEACHER_PAGE}", views)


def test_a_page_painted_after_a_switch_is_in_the_new_language(done, visit) -> None:
    """The heading of a session is built before its conversation is read: a switch in between must reach it."""
    url, token, routes = done
    page = visit(url, "/app/", token)
    ready(page)
    held = []
    page.route("**/goals/*/curriculum", lambda r: held.append(r))
    page.goto(f"{url}/app/#/progress")
    page.wait_for_timeout(500)
    choose(page, "es")
    for route in held:
        route.continue_()
    expect(page.locator("main h1")).to_have_text("Progreso")
    assert page.get_by_test_id("mastered").locator("h3").inner_text().startswith("Dominado")


# --- approving a lesson on a phone, in every language (the rules themselves: test_teacher_lesson_decisions.py) ---------

APPROVE = {"en": 'Approve "How things used to be" for Ben Okafor?',
           "es": "¿Aprobar «How things used to be» para Ben Okafor?",
           "zh": "要批准 Ben Okafor 的课时“How things used to be”吗？"}
REJECT = {"en": 'Reject "Finished actions in the past" for Ana Ruiz?',
          "es": "¿Rechazar «Finished actions in the past» para Ana Ruiz?",
          "zh": "要拒绝 Ana Ruiz 的课时“Finished actions in the past”吗？"}
OPEN_FIRST = {"en": "Open the preview to approve or reject this lesson.",
              "es": "Abre la vista previa para aprobar o rechazar esta lección.", "zh": "打开预览后即可批准或拒绝此课时。"}
ON_HOLD = {"en": "on hold", "es": "a la espera", "zh": "等待中"}
NOTE = "Repasar primero las terminaciones."


@pytest.fixture
def waiting(world, visit):  # noqa: F811
    """`waiting(width, language)`: the teacher's Lessons, three lessons waiting, their previews stubbed."""
    def opener(width, language=None, before=None):
        return decisions.open_lessons(world, lambda url, path, token, viewport: visit(
            url, path, token, width=viewport["width"], language=language, before=before), {"width": width, "height": 844})
    return opener


@pytest.mark.parametrize("width", [375, 390])
@pytest.mark.parametrize("code", ["en", "es", "zh"])
def test_on_a_phone_the_lesson_read_is_the_one_approved(world, lessons, waiting, width, code) -> None:  # noqa: F811
    page = waiting(width, code)
    expect(page.get_by_test_id("approve")).to_have_count(0)
    expect(decisions.card(page, "task-ben").locator(".hint")).to_have_text(OPEN_FIRST[code])
    decisions.read(page, "task-ana")
    decisions.read(page, "task-ben")
    decision = page.get_by_test_id("lesson-decision")
    assert decision.get_attribute("data-task") == "task-ben"
    expect(decision.get_by_test_id("decision-lesson")).to_have_text("How things used to be")
    expect(decision.get_by_test_id("decision-learner")).to_have_text("Ben Okafor")
    assert fits(page)
    decisions.first_approve_after_the_preview(page).click()
    dialog = page.get_by_test_id("dialog")
    expect(dialog.locator("h2")).to_have_text(APPROVE[code])
    assert "Ben Okafor" in dialog.locator("#dialog-text").inner_text() and "Ana" not in dialog.inner_text()
    assert set(lessons.statuses().values()) == {"PENDING"}
    page.get_by_test_id("dialog-confirm").click()
    expect(page.get_by_test_id("pending-lesson")).to_have_count(2)
    assert lessons.statuses() == {"task-ana": "PENDING", "task-ben": "APPROVED", "task-chi": "PENDING"}
    assert page.problems == []


def test_switching_keeps_the_question_its_note_and_its_lesson(world, lessons, waiting) -> None:  # noqa: F811
    page = waiting(390)
    choose(page, "es")  # before any preview: the decisions are not on the page yet
    decisions.read(page, "task-ana")
    decision = page.get_by_test_id("lesson-decision")
    assert decision.inner_text().replace("\n", " ").startswith("TU DECISIÓN SOBRE Finished actions in the past para Ana Ruiz")
    assert decision.get_by_role("button").all_inner_texts() == ["Aprobar", "Rechazar"]
    decision.get_by_test_id("reject").click()
    note = page.get_by_test_id("dialog-note")
    note.fill(NOTE)
    for code in ("zh", "en", "es"):
        page.evaluate("code => I18N.choose(code)", code)  # another tab's choice: the header is behind the dialog
        expect(page.get_by_test_id("dialog").locator("h2")).to_have_text(REJECT[code])
        expect(note).to_have_value(NOTE)
        assert page.url.endswith("#/lessons")
        assert decision.get_attribute("data-task") == "task-ana"
    assert decision.locator("strong").all_inner_texts() == ["Finished actions in the past", "Ana Ruiz"]
    page.route("**/reject", decisions.refuse)
    page.get_by_test_id("dialog-confirm").click()
    page.get_by_test_id("error").wait_for()
    choose(page, "zh")
    page.unroute("**/reject")
    decision.get_by_test_id("reject").click()
    expect(note).to_have_value(NOTE)
    page.get_by_test_id("dialog-confirm").click()
    expect(page.get_by_test_id("pending-lesson")).to_have_count(2)
    assert lessons.statuses() == {"task-ana": "REJECTED", "task-ben": "PENDING", "task-chi": "PENDING"}
    [stored] = world.container.lesson_releases.for_class(lessons.classroom, ReleaseStatus.REJECTED)
    assert (stored.task_id, stored.note) == ("task-ana", NOTE)
    assert page.problems == []


@pytest.mark.parametrize("width", WIDTHS)
def test_the_waiting_lessons_fit_in_every_language(world, lessons, waiting, width) -> None:  # noqa: F811
    for status in (TaskStatus.RUNNING, TaskStatus.WAITING, TaskStatus.PAUSED, TaskStatus.FAILED, TaskStatus.CANCELLED):
        decisions.hold(world, lessons.class_id, f"task-{status.value}", "learner-task-ana", "accents", utcnow(), status)
    page = waiting(width)
    decisions.read(page, "task-ben")
    for code in ("en", "es", "zh"):
        choose(page, code)
        assert fits(page) and page.evaluate(HEADER) == [], code
        expect(decisions.card(page, "task-WAITING").locator(".badge")).to_have_text(ON_HOLD[code])
        scope = decisions.card(page, "task-ben") if width >= 1024 else page.get_by_test_id("lesson-decision")
        for button in ("approve", "reject"):
            box = scope.get_by_test_id(button).bounding_box()
            assert box["x"] >= 0 and box["x"] + box["width"] <= width
        scope.get_by_test_id("reject").click()
        box = page.get_by_test_id("dialog").bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width
        page.get_by_test_id("dialog-cancel").click()
    assert page.problems == []


@pytest.mark.parametrize("width", [390, 1280])
def test_no_waiting_lesson_shows_an_untranslated_string(world, lessons, waiting, width) -> None:  # noqa: F811
    for status in (TaskStatus.RUNNING, TaskStatus.WAITING, TaskStatus.PAUSED, TaskStatus.FAILED, TaskStatus.CANCELLED):
        decisions.hold(world, lessons.class_id, f"task-{status.value}", "learner-task-ana", "accents", utcnow(), status)
    page = waiting(width, "zh", before=bracketed)
    assert untranslated(page) == []
    decisions.read(page, "task-ana")
    # the page can show the preview before `keep` has read the same response: its texts must be known as content first
    title = decisions.LESSONS["task-ana"][2]
    for _ in range(100):
        if any(title in strings(d) for d in page.data):
            break
        page.wait_for_timeout(50)
    assert untranslated(page) == []
    for button in ("approve", "reject"):
        if width < 1024 or button == "reject":  # on a desktop approving asks nothing
            page.locator(f"[data-testid={button}]:enabled").first.click()
            page.get_by_test_id("dialog").wait_for()
            assert untranslated(page) == []
            page.get_by_test_id("dialog-cancel").click()
    page.route("**/dashboard", decisions.refuse)
    page.reload()
    page.get_by_test_id("lessons-unknown").wait_for()
    assert untranslated(page) == []
    assert page.problems == []


# --- the headers -----------------------------------------------------------------------------------------------------

# The header's visible controls, left to right, and whether any two overlap or leave the screen.
HEADER = """() => {
  const boxes = [...document.querySelectorAll(".top > .brand, .top #nav a, #language, #menu-toggle, .top > #sign-out")]
    .filter((el) => el.checkVisibility() && getComputedStyle(el.closest("#nav") || el).position !== "fixed")
    .map((el) => [el.id || el.dataset.nav || "brand", el.getBoundingClientRect()]);
  const bad = boxes.filter(([, r]) => r.left < 0 || r.right > window.innerWidth).map(([n]) => `${n} is off the screen`);
  boxes.forEach(([a, r], i) => boxes.slice(i + 1).forEach(([b, q]) => {
    if (r.left < q.right - 1 && q.left < r.right - 1 && r.top < q.bottom - 1 && q.top < r.bottom - 1) bad.push(`${a} overlaps ${b}`);
  }));
  const menu = document.getElementById("language").getBoundingClientRect();
  if (menu.height < 44) bad.push("the menu is too small to touch");
  if (menu.left < window.innerWidth / 2) bad.push("the menu is not on the right");
  if (document.querySelector(".top").getBoundingClientRect().height > 72) bad.push("the header takes two lines");
  return bad;
}"""


@pytest.mark.parametrize("width", WIDTHS)
def test_the_student_app_fits_in_every_language(done, visit, width) -> None:
    url, token, routes = done
    page = visit(url, "/app/", token, width=width)
    for route in routes:
        page.goto(f"{url}/app/{route}")
        ready(page)
        for code in ("en", "es", "zh"):
            choose(page, code)
            assert fits(page), (route, code)
            assert page.evaluate(HEADER) == [], (route, code)
    page.get_by_test_id("nav-today").click()
    expect(page.locator("main h1")).to_contain_text("你好")
    page.locator("#sign-out").click()
    page.get_by_test_id("skip-link").wait_for(state="attached")
    assert page.problems == []


@pytest.mark.parametrize("width", WIDTHS)
def test_the_teacher_dashboard_fits_in_every_language(world, visit, width) -> None:  # noqa: F811
    views = teacher_views(world)
    page = visit(world.url, TEACHER_PAGE, world.teacher, width=width)
    for view in views:
        page.goto(f"{world.url}{TEACHER_PAGE}{view}")
        ready(page)
        for code in ("en", "es", "zh"):
            choose(page, code)
            assert fits(page), (view, code)
            assert page.evaluate(HEADER) == [], (view, code)
    if width < 1024:  # the menu still opens under the header
        page.get_by_test_id("menu-toggle").click()
        page.get_by_test_id("nav-all-review").click()
        expect(page.locator("main h1")).to_have_text("批阅")
    assert page.problems == []
