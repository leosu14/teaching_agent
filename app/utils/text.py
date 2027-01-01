"""Text normalisation shared by answer grading and answer-leak checks."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable, Mapping

from app.utils.mentions import FUNCTION_WORDS, gives_away


def normalize(text: str) -> str:
    """Case-folded, punctuation-free, whitespace-collapsed text (accents are kept: they can be part of an answer)."""
    text = unicodedata.normalize("NFKC", text).lower().strip()
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# Words that say nothing about what a picture shows, in the languages lessons are written in most.
PICTURE_STOPWORDS = frozenset("a an and the of in on for with to by at is are about from "
                              "el la los las un una unos unas de del al en con por para y o es son sobre se".split())


def picture_words(text: str) -> set[str]:
    """The words a picture is found by. Accents are ignored ("cafe" finds "café"), but ñ is a letter of its own."""
    folded = "".join(c if c == "ñ" else "".join(p for p in unicodedata.normalize("NFKD", c) if not unicodedata.combining(p))
                     for c in unicodedata.normalize("NFKC", text).lower())
    return set(re.findall(r"\w+", folded)) - PICTURE_STOPWORDS


def reveals(text: str, answers: Iterable[str], *, language: str | None = None,
            prompts: Mapping[str, Collection[str]] | None = None) -> bool:
    """Does the text state one of the answers, as whole words?

    `language` is the language the text is written in and `prompts` the question(s) each answer belongs to. With both,
    an answer that is a Spanish function word ("la", "a", "que") is not found in every Spanish sentence that merely
    uses it: see app/utils/mentions.py. Without either, any whole-word occurrence counts."""
    haystack = f" {normalize(text)} "
    spanish = (language or "").split("-")[0].lower() == "es"
    for answer in answers:
        key = normalize(answer)
        asked = (prompts or {}).get(answer)
        if spanish and asked and key in FUNCTION_WORDS and not (len(key) == 1 and answer.isupper()):
            if gives_away(text, key, asked) is not False:  # None: it cannot tell
                return True
        elif key and f" {key} " in haystack:
            return True
    return False
