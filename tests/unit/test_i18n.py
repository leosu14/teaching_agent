"""The interface's dictionaries (app/api/web/i18n-*.js): every language has every text, with the same params; the pages
use only keys that exist, and hold no words themselves; and the `server.*` texts are the API's own sentences."""

from __future__ import annotations

import re

import pytest

from app.api.routes import web
from app.curriculum import next_action
from app.schemas import assignment, review
from app.schemas.events import LEARNER_EVENT_MESSAGES
from app.services import assignments, learning_cycles, releases

LANGUAGES = [n.removeprefix("i18n-").removesuffix(".js") for n in web.FILES if n.startswith("i18n-")]
PAGES = {"index.html": "app.js", "teacher.html": "teacher.js"}
STRING = r'"((?:[^"\\]|\\.)*)"'


def read(name: str) -> str:
    return (web.WEB_DIR / name).read_text(encoding="utf-8")


def dictionary(code: str) -> dict[str, dict[str, str]]:
    """key -> {plural form: text}; a text without plural forms is its `other`."""
    body = read(f"i18n-{code}.js").split("messages: {", 1)[1]
    out: dict[str, dict[str, str]] = {}
    for m in re.finditer(rf'^    {STRING}: (?:{STRING}|\{{(.*?)\}}),$', body, flags=re.M | re.S):
        assert m[1] not in out, f"{code}: {m[1]} is there twice"
        out[m[1]] = {"other": m[2]} if m[2] is not None else dict(re.findall(rf"(\w+): {STRING}", m[3]))
    assert len(out) == len(re.findall(r'^    "[^"]+":', body, flags=re.M))  # nothing was skipped
    return out


ENGLISH = dictionary("en")


def params(forms: dict[str, str]) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", " ".join(forms.values())))


def test_there_are_three_languages() -> None:
    assert LANGUAGES == ["en", "es", "zh"]


@pytest.mark.parametrize("code", [c for c in LANGUAGES if c != "en"])
def test_a_language_has_every_text_with_the_same_params(code) -> None:
    other = dictionary(code)
    assert list(other) == list(ENGLISH)  # the same keys in the same order, so the files read side by side
    for key, forms in other.items():
        assert "other" in forms and all(t.strip() for t in forms.values()), key
        if key.startswith("server.") or key == "goalform.suggestion":
            assert params(forms) <= params(ENGLISH[key]) | {"subject"}, key  # a detail may be left out
        elif key == "today.line_pending":
            assert params(forms) == {"n"}
        else:
            assert params(forms) == params(ENGLISH[key]), key


@pytest.mark.parametrize("page,script", PAGES.items())
def test_the_pages_use_only_keys_that_exist(page, script) -> None:
    js, html = read(script), read(page)
    used = set(re.findall(rf"\b(?:tr|rich)\({STRING}", js)) | set(re.findall(r'data-i18n(?:-label)?="([^"]+)"', html))
    assert used and used <= set(ENGLISH), used - set(ENGLISH)
    groups = set(re.findall(rf"\blabel\({STRING}", js)) | set(re.findall(r"tr\(`([\w.]+)\.\$\{", js))
    for group in groups:
        assert any(k.startswith(f"{group}.") for k in ENGLISH), group


def test_every_text_is_used() -> None:
    sources = "".join(read(n) for n in ("i18n.js", *PAGES, *PAGES.values()))
    quoted = set(re.findall(r'"([\w.]+)"', sources))
    groups = set(re.findall(rf"\blabel\({STRING}", sources)) | set(re.findall(r"`([\w.]+)\.\$\{", sources))
    unused = [k for k in ENGLISH if k not in quoted and k.rsplit(".", 1)[0] not in groups and not k.startswith("server.")]
    assert unused == []


@pytest.mark.parametrize("page,script", PAGES.items())
def test_the_markup_says_what_the_english_dictionary_says(page, script) -> None:
    """The page's own text is only there until the script runs: it must not drift from the dictionary."""
    html = read(page)
    pairs = re.findall(r'data-i18n="([^"]+)"[^>]*>([^<]+)<', html)
    pairs += [(k, v) for v, k in re.findall(r'aria-label="([^"]+)" data-i18n-label="([^"]+)"', html)]
    assert len(pairs) > 8 and [(k, v) for k, v in pairs if ENGLISH[k]["other"] != v] == []


@pytest.mark.parametrize("script", PAGES.values())
def test_no_words_are_left_in_a_page_script(script) -> None:
    code = "\n".join(re.sub(r"(^|\s)//.*$", "", line) for line in read(script).split('"use strict";', 1)[1].splitlines())
    phrases = [s for s in re.findall(STRING, code) if re.match(r"[A-Z][a-z]+[ .,?!…]", s) or re.fullmatch(r"[A-Z][a-z]{2,}", s)]
    assert set(phrases) <= {"Accept", "Authorization", "Enter", "Escape", "Tab"}, phrases


def test_the_language_files_follow_the_pages_rules() -> None:
    for name in ("i18n.js", *(f"i18n-{c}.js" for c in LANGUAGES)):
        js = read(name)
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
            assert sink not in js, (name, sink)
        assert not re.search(r"https?://", js) and "fetch(" not in js and "sessionStorage" not in js, name
    for page, script in PAGES.items():
        assert re.findall(r'<script src="([^"]+)" defer>', read(page)) == [
            "i18n.js", *(f"i18n-{c}.js" for c in LANGUAGES), script]


# --- the API's sentences ---------------------------------------------------------------------------------------------


def matches(sentence: str) -> bool:
    for key, forms in ENGLISH.items():
        if key.startswith("server."):
            template = forms["other"].replace('\\"', '"')
            pattern = "".join("(.+?)" if i % 2 else re.escape(p) for i, p in enumerate(re.split(r"\{(\w+)\}", template)))
            if re.fullmatch(pattern, sentence, flags=re.S):
                return True
    return False


def test_the_apis_fixed_sentences_are_translated() -> None:
    fixed = [*LEARNER_EVENT_MESSAGES.values(), review.HELD_MESSAGE, review.REJECTED_MESSAGE, review.WITHDRAWN_MESSAGE,
             learning_cycles.TEACHER_FAILURE_MESSAGE, learning_cycles.BUDGET_FAILURE_MESSAGE,
             learning_cycles.DAILY_BUDGET_FAILURE_MESSAGE, learning_cycles.MONTHLY_BUDGET_FAILURE_MESSAGE]
    assert [s for s in fixed if not matches(s)] == []


@pytest.mark.parametrize("module,error", [(assignments, "InvalidAssignment"), (assignments, "AssignmentConflict"),
                                          (assignment, "ValueError"), (releases, "ReleaseConflict")])
def test_what_the_api_refuses_a_teacher_is_translated(module, error) -> None:
    """Every sentence raised as `error` in the module, its {values} filled in."""
    source = open(module.__file__, encoding="utf-8").read()
    raised = re.findall(rf"raise {error}\(((?:\s*f?(?:\"[^\"\n]*\"|'[^'\n]*'))+)\)", source)
    sentences = ["".join(a or b for a, b in re.findall(r"\"([^\"\n]*)\"|'([^'\n]*)'", r)) for r in raised]
    sentences = [re.sub(r"\{[^{}]+\}", "approved" if "already" in s else "x", s) for s in sentences]
    # the form asks for a title before it sends anything, and sends only a framework the API listed
    never = {"Give the assignment a title.", "unknown level framework x"}
    assert sentences and [s for s in sentences if not matches(s) and s not in never] == []


def test_the_reasons_for_the_next_action_are_translated() -> None:
    source = open(next_action.__file__, encoding="utf-8").read()
    for piece in ("is below the practice threshold ", "incorrect answers in a row: reteach", "is close to the target ",
                  "reaches the target but only ", "pieces of evidence: assess it", "mastered and due for review",
                  "prerequisites ready (", "no prerequisites", "No active goal has a curriculum.",
                  "No active goal: nothing to learn now.", "Nothing is due now.",
                  "Every remaining objective waits on a prerequisite that is not ready.", " Next review due "):
        assert piece in source and any(piece.strip() in f["other"] for k, f in ENGLISH.items() if k.startswith("server.")), piece
    assert matches("REVIEW Past tense for goal 'Reach B1': mastered and due for review; prerequisites ready (a, b); "
                   "priority 0.900 (deficit 0.00, objective 0.50, goal 1.00, review 1.00, deadline 0.00, failure 0.00, "
                   "recency 0.00).")
    assert matches("Every required objective of 'Reach B1' is mastered (4/4): the goal is complete.")
