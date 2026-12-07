"""Regression tests for the shared stylesheet (app/api/web/app.css) in a real Chromium.

Each test loads the real app.css into a page holding the markup that app.js renders for the case (copied from the
`h(...)` calls named in each test) and measures the computed layout and styles: a phone-width page with a long
practice answer choice, the keyboard focus ring of form fields in forced colours, and a disabled danger button."""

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


def page_with(chromium, body: str, **context):
    page = chromium.new_page(**context)
    page.set_content(f"<!doctype html><html><head><style>{CSS}</style></head><body>{body}</body></html>")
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
