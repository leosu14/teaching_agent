"""Regression tests for the shared stylesheet (app/api/web/app.css) in a real Chromium.

Each test loads the real app.css into a page holding the markup that app.js renders for the case (copied from the
`h(...)` calls named in each test) and measures the computed layout and styles: a phone-width page with a long
practice answer choice, the keyboard focus ring of form fields in forced colours, and a disabled danger button.

Design system v2 (issue #88) adds: the WCAG contrast of the token pairs in both themes, the teacher sidebar's width
at each breakpoint, no sideways scroll for either shell, and the new classes (.sm, the badge variants, .hint,
[aria-invalid], .notice.info, .empty-state, .skeleton, .eyebrow, .page-header), which PR 2 and PR 3 adopt."""

from __future__ import annotations

import pytest

from app.api.routes import web

playwright_api = pytest.importorskip("playwright.sync_api")

CSS = (web.WEB_DIR / "app.css").read_text(encoding="utf-8")
LONG_CHOICE = ("Porque el subjuntivo expresa una duda, un deseo o una emoción y no un hecho que el hablante "
               "considere cierto")


@pytest.fixture(scope="module")
def chromium():
    with playwright_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - Playwright is installed but its browser is not
            pytest.skip(f"Chromium for Playwright is not installed: {exc}")
        yield b
        b.close()


def page_with(chromium, body: str, body_class: str = "", **context):
    page = chromium.new_page(**context)
    page.set_content(f"<!doctype html><html><head><style>{CSS}</style></head>"
                     f"<body class=\"{body_class}\">{body}</body></html>")
    return page


# app.js practiceView: the answer choices are `button.secondary` (data-testid=choice) in a `div.row`, inside the chat card.
PRACTICE = (
    '<header class="top"><a class="brand" href="#/">Teaching Agent</a><nav><a href="#/" class="active">Today</a>'
    '<a href="#/progress">Progress</a><a href="#/history">History</a>'
    '<button type="button" class="link">Sign out</button></nav></header>'
    '<main><div class="card"><div class="chat" data-testid="chat"><div class="bubble teacher">¿Por qué?</div></div>'
    '<div class="row">'
    f'<button type="button" class="secondary" data-testid="choice">{LONG_CHOICE}</button>'
    '<button type="button" class="secondary" data-testid="choice">Sí</button>'
    '<button type="button" class="secondary" data-testid="choice">'
    'Supercalifragilisticexpialidociousanswerwithoutanyspacesatall</button>'
    '</div></div></main>'
)


@pytest.mark.parametrize("width", [320, 375, 768, 1280])
def test_long_answer_choices_wrap_inside_the_page(chromium, width) -> None:
    page = page_with(chromium, PRACTICE, viewport={"width": width, "height": 800})
    try:
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        main = page.locator("main .card").bounding_box()
        for button in page.get_by_test_id("choice").all():
            box = button.bounding_box()
            assert box["x"] >= main["x"] and box["x"] + box["width"] <= main["x"] + main["width"] + 0.5
        if width <= 375:  # the long label wraps onto several lines instead of widening the button
            assert page.get_by_test_id("choice").first.bounding_box()["height"] > 60
        short = page.get_by_test_id("choice").nth(1).bounding_box()
        assert short["height"] >= 44 and short["width"] < 120  # a short choice keeps its own size and the tap target
    finally:
        page.close()


# app.js / teacher.js: text inputs, selects and textareas.
FIELDS = ('<main><input type="text" id="reply"><select id="pick"><option>a</option></select>'
          '<textarea id="note"></textarea><input type="date" id="due"></main>')


@pytest.mark.parametrize("field", ["reply", "pick", "note", "due"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_form_fields_show_keyboard_focus_in_forced_colours(chromium, field, scheme) -> None:
    page = page_with(chromium, FIELDS, forced_colors="active", color_scheme=scheme, reduced_motion="reduce")
    try:
        for _ in range(["reply", "pick", "note", "due"].index(field) + 1):
            page.keyboard.press("Tab")
        style = page.evaluate("""() => { const s = getComputedStyle(document.activeElement);
            return {id: document.activeElement.id, style: s.outlineStyle, width: parseFloat(s.outlineWidth),
                    color: s.outlineColor}; }""")
        assert style["id"] == field
        assert style["style"] != "none" and style["width"] >= 2
        assert not style["color"].endswith(", 0)") and style["color"] != "transparent"  # forced to a visible colour
    finally:
        page.close()


def test_form_fields_keep_the_box_shadow_ring_without_forced_colours(chromium) -> None:
    page = page_with(chromium, FIELDS, reduced_motion="reduce")
    try:
        page.keyboard.press("Tab")
        shadow = page.evaluate("getComputedStyle(document.activeElement).boxShadow")
        assert "3px" in shadow and shadow != "none"
    finally:
        page.close()


# app.js dataCard: "Delete everything" is `button.danger` (data-testid=delete-data), disabled while the request runs.
DANGER = ('<main><div class="card danger"><form><div class="row">'
          '<button type="submit" class="danger" data-testid="delete-data" disabled>Delete everything</button>'
          '<button type="button" class="secondary">Keep my data</button></div></form></div></main>')


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_a_disabled_danger_button_stays_red(chromium, scheme) -> None:
    page = page_with(chromium, DANGER, color_scheme=scheme, reduced_motion="reduce")
    try:
        got = page.evaluate("""() => {
            const b = document.querySelector('[data-testid=delete-data]'), s = getComputedStyle(b);
            const probe = document.createElement('span');
            probe.style.color = getComputedStyle(document.documentElement).getPropertyValue('--bad');
            document.body.append(probe);
            return {bg: s.backgroundColor, bad: getComputedStyle(probe).color, opacity: parseFloat(s.opacity)}; }""")
        assert got["bg"] == got["bad"]
        assert got["opacity"] < 1  # still visibly disabled
        page.hover("[data-testid=delete-data]")
        assert page.evaluate("getComputedStyle(document.querySelector('[data-testid=delete-data]')).backgroundColor") \
            == got["bad"]
    finally:
        page.close()


# --- design system v2 (issue #88) -----------------------------------------------------------------------------------

# The WCAG 2 contrast ratio of two computed colours (rgb() strings), in the page: tokens are read off :root through
# a probe element so `var()` aliases resolve exactly as the stylesheet uses them.
CONTRAST_JS = """(pairs) => {
    const probe = document.createElement('span'); document.body.append(probe);
    const rgb = (token) => { probe.style.color = `var(${token})`;
        return getComputedStyle(probe).color.match(/[\\d.]+/g).slice(0, 3).map(Number); };
    const lum = (c) => { const [r, g, b] = c.map((v) => { v /= 255;
        return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }); return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
    return pairs.map(([fg, bg]) => { const [a, b] = [lum(rgb(fg)), lum(rgb(bg))].sort((x, y) => y - x);
        return [fg, bg, (a + 0.05) / (b + 0.05)]; }); }"""

TEXT_PAIRS = [  # text on the surfaces it is used on: WCAG 1.4.3, 4.5:1
    ("--text", "--surface"), ("--text", "--bg"), ("--text-strong", "--surface"),
    ("--muted", "--surface"), ("--muted", "--bg"), ("--muted", "--bg-subtle"),
    ("--on-primary", "--primary"), ("--on-primary", "--primary-hover"), ("--on-danger", "--danger"),
    ("--primary", "--surface"), ("--primary", "--bg"),
    ("--success", "--success-soft"), ("--warning", "--warning-soft"), ("--danger", "--danger-soft"),
    ("--teal-text", "--teal-soft"), ("--teal-text", "--surface"), ("--violet-text", "--violet-soft"),
]
UI_PAIRS = [  # control borders and the focus ring: WCAG 1.4.11, 3:1
    ("--line-strong", "--surface"), ("--focus", "--surface"), ("--focus", "--bg"),
]


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_token_pairs_meet_wcag_contrast(chromium, scheme) -> None:
    page = page_with(chromium, "<main></main>", color_scheme=scheme)
    try:
        low = [(fg, bg, round(r, 2)) for fg, bg, r in page.evaluate(CONTRAST_JS, TEXT_PAIRS) if r < 4.5]
        low += [(fg, bg, round(r, 2)) for fg, bg, r in page.evaluate(CONTRAST_JS, UI_PAIRS) if r < 3]
        assert low == []
        # the primary text on its tint, as badges, nav and secondary buttons use it in each theme
        tint = "--primary-hover" if scheme == "light" else "--primary"
        [(_, _, ratio)] = page.evaluate(CONTRAST_JS, [(tint, "--primary-soft")])
        assert ratio >= 4.5
    finally:
        page.close()


# teacher.html's shell, as teacher.js fills it inside a class (renderNav, navLink). Deliberately not one real state:
# Roster is marked as a parent (aria-current="true") and Assignments as the page at once, so one fixture covers both
# kinds of marked link (teacher.js gives each class="active"); the real sidebar marks only one of them at a time.
TEACHER_SHELL = (
    '<a class="skip-link" href="#main">Skip to content</a>'
    '<header class="top"><a class="brand" href="#/">Teaching Agent <span class="muted small">for teachers</span></a>'
    '<button type="button" class="secondary menu-toggle" aria-expanded="false" aria-controls="nav">Menu</button></header>'
    '<nav id="nav" class="sidebar" aria-label="Dashboard"><ul class="side-list">'
    '<li><a href="#/" data-nav="classes">Overview</a></li></ul>'
    '<div class="side-group"><p class="side-title">A class with a rather long name for the sidebar</p>'
    '<ul class="side-list"><li><a href="#/c" class="active" aria-current="true">Roster</a></li>'
    '<li><a href="#/c/a" class="active" aria-current="page">Assignments</a></li>'
    '<li><a href="#/c/r">Answers to review</a></li></ul></div>'
    '<div class="side-foot"><button type="button" class="link">Sign out</button></div></nav>'
    '<main id="main" class="wide" tabindex="-1"><h1>Overview</h1>'
    '<ul class="tiles"><li class="tile"><span class="tile-value">12</span><span class="tile-label">learners</span></li>'
    '<li class="tile"><span class="tile-value">3</span><span class="tile-label">lessons to approve</span></li></ul>'
    '<div class="card"><div class="table-wrap"><table><thead><tr><th>Learner</th><th>Goal progress</th>'
    '<th>Mastery</th><th>Needs work</th><th>Due</th><th>Last active</th></tr></thead><tbody><tr><td><a href="#">Ana</a></td>'
    '<td>Reach B1 Spanish</td><td>59%</td><td>2</td><td>1</td><td>Dec 15, 2026, 10:24 PM</td></tr></tbody></table></div></div>'
    '</main><footer class="foot"><a href="privacy.html">Privacy notice</a></footer>'
)


@pytest.mark.parametrize("width, expected", [(1024, 264), (1280, 264), (1440, 280), (1920, 280)])
def test_the_teacher_sidebar_is_persistent_from_1024px(chromium, width, expected) -> None:
    page = page_with(chromium, TEACHER_SHELL, "teacher", viewport={"width": width, "height": 900})
    try:
        side = page.locator(".sidebar").bounding_box()
        assert side["x"] == 0 and round(side["width"]) == expected
        assert page.locator(".menu-toggle").is_hidden()
        main = page.locator("main").bounding_box()
        assert main["x"] >= expected and main["width"] <= 1200
        # navLink marks the current page and its parent with class="active": both get the tint and the bar;
        # a link that is not current gets neither
        links = page.evaluate("""() => [...document.querySelectorAll('.side-group a')].map((a) => ({
            bg: getComputedStyle(a).backgroundColor, bar: getComputedStyle(a, '::before').width,
            height: a.getBoundingClientRect().height}))""")
        assert [(x["bar"], x["bg"] != "rgba(0, 0, 0, 0)") for x in links] == [("3px", True), ("3px", True), ("auto", False)]
        assert all(x["height"] >= 44 for x in links)
    finally:
        page.close()


@pytest.mark.parametrize("width", [390, 768, 1023])
def test_below_1024px_the_teacher_sidebar_waits_behind_the_menu(chromium, width) -> None:
    page = page_with(chromium, TEACHER_SHELL, "teacher", viewport={"width": width, "height": 900})
    try:
        assert page.locator(".sidebar").is_hidden() and page.locator(".menu-toggle").is_visible()
        page.evaluate("document.querySelector('.sidebar').classList.add('open')")
        box = page.locator(".sidebar").bounding_box()
        assert page.locator(".sidebar").is_visible() and box["x"] == 0 and round(box["width"]) == width
    finally:
        page.close()


STUDENT_SHELL = (
    '<header class="top"><a class="brand" href="#/">Teaching Agent</a><nav id="nav">'
    '<a href="#/" class="active">Today</a><a href="#/progress">Progress</a><a href="#/history">History</a>'
    '<button type="button" class="link">Sign out</button></nav></header>'
    '<main><h1>Hello, Ana</h1><div class="card highlight"><span class="badge">Next</span><h2>Learn something new</h2>'
    '<p>Use the preterite and the imperfect accurately and independently</p><a class="button" href="#/">Start</a></div>'
    '<ol class="steps"><li class="done">Lesson</li><li class="current">Practice with the teacher</li><li>Check</li></ol>'
    '<div class="card"><div class="meter"><span></span></div></div></main>'
    '<footer class="foot"><a href="privacy.html">Privacy notice</a></footer>'
)


@pytest.mark.parametrize("width", [360, 390, 768, 1024, 1280, 1440])
@pytest.mark.parametrize("shell, body_class", [(STUDENT_SHELL, ""), (TEACHER_SHELL, "teacher")])
def test_neither_shell_scrolls_sideways(chromium, width, shell, body_class) -> None:
    page = page_with(chromium, shell, body_class, viewport={"width": width, "height": 900})
    try:
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert page.evaluate("getComputedStyle(document.querySelector('.top')).minHeight") == ("56px" if width < 600 else "64px")
    finally:
        page.close()


COMPONENTS = (
    '<main><p class="eyebrow" id="eyebrow">Class</p>'
    '<div class="page-header" id="page-header"><div><h1>Overview</h1><p>Three classes</p></div>'
    '<button type="button" class="sm" id="sm">Small</button></div>'
    '<span class="badge info" id="b-info">Info</span><span class="badge violet" id="b-violet">New</span>'
    '<span class="badge neutral" id="b-neutral">Draft</span>'
    '<label for="f">Class name</label><input type="text" id="f" aria-invalid="true"><span class="hint" id="hint">Required</span>'
    '<p class="notice info" id="n-info">Lessons wait for you.</p>'
    '<div class="empty-state" id="empty"><h3>No classes yet</h3><p>Create one to get a join code.</p>'
    '<a class="button" href="#/">New class</a></div>'
    '<span class="skeleton" id="sk" aria-hidden="true"></span>'
    '<button type="button" id="p-dis" disabled>Primary</button>'
    '<button type="button" class="secondary" id="s-dis" disabled>Secondary</button></main>'
)


def colours(page, selector: str) -> dict:
    return page.evaluate(f"""() => {{ const s = getComputedStyle(document.querySelector('{selector}'));
        return {{color: s.color, bg: s.backgroundColor, border: s.borderTopColor, left: s.borderLeftColor}}; }}""")


def token(page, name: str) -> str:
    return page.evaluate(f"""() => {{ const p = document.createElement('span'); p.style.color = 'var({name})';
        document.body.append(p); return getComputedStyle(p).color; }}""")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_new_components_use_their_tokens(chromium, scheme) -> None:
    page = page_with(chromium, COMPONENTS, color_scheme=scheme, reduced_motion="reduce",
                     viewport={"width": 1280, "height": 900})
    try:
        for selector, fg, bg in [("#b-info", "--teal-text", "--teal-soft"), ("#b-violet", "--violet-text", "--violet-soft"),
                                 ("#b-neutral", "--muted", "--bg-subtle"), ("#n-info", "--teal-text", "--teal-soft")]:
            got = colours(page, selector)
            assert (got["color"], got["bg"]) == (token(page, fg), token(page, bg)), selector
        assert colours(page, "#f")["border"] == token(page, "--danger")
        page.focus("#f")
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Tab")  # keyboard focus: the invalid field's ring is the danger colour
        assert token(page, "--danger").removeprefix("rgb(").rstrip(")") in page.evaluate(
            "getComputedStyle(document.querySelector('#f')).boxShadow").replace("rgb(", "").replace(")", "")
        assert colours(page, "#hint")["color"] == token(page, "--muted")
        assert colours(page, "#eyebrow")["color"] == token(page, "--primary")
        empty = page.evaluate("""() => { const s = getComputedStyle(document.querySelector('#empty'));
            return {style: s.borderTopStyle, align: s.textAlign, radius: s.borderTopLeftRadius}; }""")
        assert empty == {"style": "dashed", "align": "center", "radius": "20px"}
        assert page.evaluate("getComputedStyle(document.querySelector('#sk')).animationName") == "none"  # reduced motion
        header = page.locator("#page-header").bounding_box()
        assert page.locator("#sm").bounding_box()["y"] < header["y"] + header["height"]  # the action sits beside the title
    finally:
        page.close()


def test_the_skeleton_shimmers_without_reduced_motion(chromium) -> None:
    page = page_with(chromium, COMPONENTS)
    try:
        assert page.evaluate("getComputedStyle(document.querySelector('#sk')).animationName") == "shimmer"
    finally:
        page.close()


@pytest.mark.parametrize("width, height", [(1280, 36), (1023, 44), (390, 44)])
def test_a_small_button_is_a_full_touch_target_below_1024px(chromium, width, height) -> None:
    page = page_with(chromium, COMPONENTS, viewport={"width": width, "height": 900})
    try:
        assert round(page.locator("#sm").bounding_box()["height"]) == height
    finally:
        page.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("button", ["#p-dis", "#s-dis"])
def test_a_disabled_button_does_not_react_to_hover(chromium, scheme, button) -> None:
    page = page_with(chromium, COMPONENTS, color_scheme=scheme, reduced_motion="reduce",
                     viewport={"width": 1280, "height": 900})
    try:
        before = colours(page, button)
        assert float(page.evaluate(f"getComputedStyle(document.querySelector('{button}')).opacity")) < 1
        page.hover(button, force=True)
        assert colours(page, button) == before
    finally:
        page.close()


# app.js renderCycle: "Stop this session" is a `button.link` inside `p.small`; buttons take their text size from where
# they sit, so it stays as small as the text around it (#89 review, F1), while a button in body text is 16 px.
SIZES = ('<main><p class="small"><button type="button" class="link" id="stop">Stop this session</button></p>'
         '<p><button type="button" id="plain">Start</button></p></main>')


def test_a_button_takes_the_text_size_of_where_it_sits(chromium) -> None:
    page = page_with(chromium, SIZES)
    try:
        size = "(s) => getComputedStyle(document.querySelector(s)).fontSize"
        assert page.evaluate(size, "#stop") == "14px"
        assert page.evaluate(size, "#plain") == "16px"
    finally:
        page.close()
