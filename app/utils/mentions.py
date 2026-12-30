"""Is a short Spanish function word in a Spanish text the answer being given away, or just Spanish?

`reveals` (app/utils/text.py) treats every whole-word occurrence of an answer as giving it away. That is right for a
word that carries meaning, but some answers are articles, pronouns, prepositions or forms of *ser*: "la" is the answer
to "___ casa" and also in nearly every Spanish sentence ("Piensa en el género de la palabra"). For those words only
(`FUNCTION_WORDS`), and only in Spanish prose, an occurrence gives the answer away when the word is

- mentioned, not used: between quotes, marks or punctuation («la», "la/el", "**la**"), written in capitals, named by its
  category ("el artículo la"), or left without what must follow it ("se usa la.", "usa la con nombres femeninos"); or
- used where the question left its blank: beside the same neighbour ("___ casa" -> "la casa").

Anything unclear counts as giving it away.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator

ARTICLES = frozenset("el la los las un una unos unas".split())
CLITICS = frozenset("lo le les se me te nos os".split())
POSSESSIVES = frozenset("mi mis tu tus su sus".split())
PREPOSITIONS = frozenset("a al de del en con por para sin".split())
FREE = frozenset("que es son está están hay más no si como cómo muy y o".split())  # need nothing after them
BOUND = ARTICLES | CLITICS | POSSESSIVES | PREPOSITIONS  # always followed by a noun, a verb, an infinitive...
FUNCTION_WORDS = BOUND | FREE

# What cannot follow a BOUND word that is being used.
_NO_COMPLEMENT = frozenset(
    "a al con para por en sin y e o u pero porque cuando si como antes después delante detrás aquí ahí siempre "
    "también nunca ya entonces solo sólo no pues".split())
# Pairs of the above that are ordinary Spanish: "para con", "de por", "por si", "para cuando"...
_COMPLEMENT_AFTER = {"por": frozenset({"si"}), "para": frozenset({"no", "siempre", "cuando"}),
                     "de": frozenset({"no", "antes", "siempre", "por"}), "en": frozenset({"cuando"}),
                     "sin": frozenset({"a"}), "con": frozenset({"o"})}
# The noun that names a word's category just before it: "el artículo la", "la preposición a".
_NAMED = {"artículo": ARTICLES, "pronombre": ARTICLES | CLITICS, "posesivo": POSSESSIVES, "preposición": PREPOSITIONS,
          "palabra": ARTICLES, "respuesta": ARTICLES, "solución": ARTICLES, "opción": ARTICLES,
          "verbo": frozenset({"es", "son", "está", "están", "hay"}), "conjunción": frozenset({"que", "si", "y", "o"})}
_ENDS_MENTIONED = FREE - {"más", "no", "así"}  # "..., una vez más." is ordinary
_ENGLISH = frozenset("the of to and is in with for that this it as an are be not or you your use uses used instead "
                     "should before after when which".split())
_TOKEN = re.compile(r"[^\W_]+|[^\w\s]|_+")
_BLANK = re.compile(r"_{2,}|…|\.{3}")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(unicodedata.normalize("NFKC", text))


def _is_word(token: str) -> bool:
    return token[0].isalnum()


def _spanish(words: list[str], answer: str) -> bool:
    """Spanish prose, as far as its other function words tell? An English sentence about a Spanish word is not."""
    others = [w for w in words if w != answer]
    spanish = sum(w in FUNCTION_WORDS for w in others)
    english = sum(w in _ENGLISH for w in others)
    return english == 0 or spanish > english


def _neighbours(prompt: str) -> Iterator[tuple[tuple[str, ...], tuple[str, ...]]]:
    """(left, right) words around each blank, each up to and including its first content word, in its own clause."""
    parts = _BLANK.split(unicodedata.normalize("NFKC", prompt))
    for before, after in zip(parts, parts[1:]):
        yield (tuple(reversed(_reach([t.lower() for t in reversed(_tokens(before))]))),
               tuple(_reach([t.lower() for t in _tokens(after)])))


def _reach(tokens: list[str]) -> list[str]:
    out: list[str] = []
    for t in tokens:
        if not _is_word(t):
            break
        out.append(t)
        if t not in FUNCTION_WORDS:
            break
    return out


def _mentioned(tokens: list[str], i: int, answer: str) -> bool:
    before = tokens[i - 1] if i else None
    after = tokens[i + 1] if i + 1 < len(tokens) else None
    closed = after is None or not _is_word(after)
    if closed and (before is None or not _is_word(before)):
        return True
    if closed and (answer in BOUND or (answer in _ENDS_MENTIONED and after != ":")):
        return True
    word = tokens[i]
    if len(word) > 1 and word.isupper() and not all(t.isupper() for t in tokens if _is_word(t)):
        return True
    if before is not None and answer in _NAMED.get(before.lower(), ()):
        return True
    if after is None or answer not in BOUND:
        return False
    following = after.lower()
    if following in ("es", "son") and answer in ARTICLES | PREPOSITIONS:
        return True
    return following in _NO_COMPLEMENT and following not in _COMPLEMENT_AFTER.get(answer, ())


def gives_away(text: str, answer: str, prompts: Iterable[str]) -> bool:
    """Does this Spanish text give away `answer`, one of FUNCTION_WORDS, to a learner facing one of `prompts`?"""
    tokens = _tokens(text)
    lowered = [t.lower() for t in tokens]
    at = [i for i, t in enumerate(lowered) if t == answer]
    if not at:
        return False
    if not _spanish([t for t in lowered if _is_word(t)], answer):
        return True
    if any(_mentioned(tokens, i, answer) for i in at):
        return True
    for left, right in (n for p in prompts for n in _neighbours(p)):
        for i in at:
            if (left and tuple(lowered[max(0, i - len(left)):i]) == left) \
                    or (right and tuple(lowered[i + 1:i + 1 + len(right)]) == right):
                return True
    return False
