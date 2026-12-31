"""Is a short Spanish function word in a Spanish text the answer being given away, or just Spanish?

`reveals` (app/utils/text.py) treats every whole-word occurrence of an answer as giving it away. That is right for a
word that carries meaning, but some answers are articles, pronouns, prepositions or forms of *ser*: "la" is the answer
to "___ casa" and also in nearly every Spanish sentence ("Piensa en el género de la palabra"). For those words only
(`FUNCTION_WORDS`), only in Spanish prose, and only when each question has a blank with a word beside it, an occurrence
is ordinary when nothing says otherwise. It gives the answer away when the word is

- mentioned, not used: between quotes, marks or punctuation («la», "la/el", "**la**"), in capitals, named by its
  category ("el artículo la"), the object of "usa", "escribe", "necesitas"..., or in a place where the grammar does
  not allow it as itself ("se usa la.", "usa la con nombres femeninos", "con está", "por indica la causa"); or
- used where the question left its blank: next to the same word ("___ casa" -> "la casa").

Anything else (another subject's yes/no or letter, a question without a blank, an English sentence about the word)
counts as giving it away. What stays possible is an example with another word ("la mesa"): that is ordinary Spanish.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

ARTICLES = frozenset("el la los las un una unos unas".split())
CLITICS = frozenset("lo le les se me te nos os".split())
POSSESSIVES = frozenset("mi mis tu tus su sus".split())
PREPOSITIONS = frozenset("a al de del en con por para sin".split())
VERBS = frozenset("es son está están hay".split())
OTHERS = frozenset("que más cómo".split())
_ALL = ARTICLES | CLITICS | POSSESSIVES | PREPOSITIONS | VERBS | OTHERS
# The answers judged by their use: the words that nearly every Spanish text needs. The rest of _ALL ("más", "hay",
# "está", "le"...) can be stated in too many ways that look like ordinary use, so any occurrence of them counts.
FUNCTION_WORDS = ARTICLES | {"lo", "se"} | POSSESSIVES | PREPOSITIONS | {"es", "que"}

# Words that are not the noun, verb or infinitive an article, pronoun, possessive or preposition needs after it.
_LOOSE = frozenset("y e o u pero porque cuando si como antes después delante detrás aquí ahí allí siempre también "
                   "nunca ya entonces solo sólo no pues muy donde mientras aunque además junto".split())
_LINKS = _ALL | _LOOSE
# What a sentence about a word says of it: "por indica la causa", "la acompaña a nombres femeninos".
_ABOUT = frozenset("es son va van indica indican expresa expresan significa sirve acompaña sustituye reemplaza "
                   "introduce marca une concuerda corresponde lleva funciona encaja aparece completa falta viene queda "
                   "suena equivale describe señala".split())
# Verbs whose object is the word itself: "usa es porque...", "confundes por con para".
_CUES = frozenset(
    "usa use uses usas usamos usan usar usando utiliza utilizas utilizamos utilizar emplea empleamos escribe escribes "
    "escribir escribimos pon pones poner ponemos necesitas necesita necesitamos elige eliges elegir elegimos escoge "
    "escoger selecciona coloca colocamos añade añadimos confunde confundes confundir falta faltan prueba lleva sería "
    "requiere pide va".split())
_SKIPPED = frozenset("aquí siempre solo sólo también mejor entonces simplemente".split())  # "usa siempre la"
_CATEGORIES = {
    "artículo": ARTICLES, "pronombre": ARTICLES | CLITICS | {"que"}, "relativo": frozenset({"que"}),
    "posesivo": POSSESSIVES, "preposición": PREPOSITIONS, "conjunción": frozenset({"que"}),
    "palabra": ARTICLES | CLITICS | POSSESSIVES | {"por", "para"}, "respuesta": ARTICLES | CLITICS | POSSESSIVES,
    "solución": ARTICLES, "opción": FUNCTION_WORDS}
_ASKED = frozenset("cómo quién dónde cuál qué".split())  # "¿Cómo es?"
_ENGLISH = frozenset("the of to and is in with for that this it as an are be not or you your use uses used instead "
                     "should before after when which here takes take try add put goes write choose".split())
_TOKEN = re.compile(r"[^\W_]+|[^\w\s]|_+")
_WRAP = frozenset("«»“”‘’\"'`*()[]¿¡")
_BLANK = re.compile(r"_+(?:\s+_+)+|_+|…|\.{3}|-{2,}|\[\s*\]|\(\s*\)")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(unicodedata.normalize("NFKC", text))


def _is_word(token: str | None) -> bool:
    return token is not None and token[0].isalnum()


def _spanish(words: list[str], answer: str) -> bool:
    """Spanish prose, as far as its other function words tell? An English sentence about a Spanish word is not."""
    others = [w for w in words if w != answer]
    spanish = sum(w in _LINKS for w in others)
    english = sum(w in _ENGLISH for w in others)
    return english == 0 or spanish > english


def _content(tokens: Iterable[str], most: int = 1) -> list[str]:
    """The first words that carry meaning, in the same clause (marks around a word are not a clause's end)."""
    found: list[str] = []
    for t in tokens:
        if t in _WRAP:
            continue
        if not _is_word(t) or len(found) == most:
            break
        if t.lower() not in _ALL and t.lower() != "muy" and not t.isdigit():
            found.append(t.lower())
    return found


def _beside_blanks(prompt: str) -> tuple[set[str], set[str]]:
    """The words of meaning to the left and to the right of the prompt's blanks."""
    parts = [_tokens(p) for p in _BLANK.split(unicodedata.normalize("NFKC", prompt))]
    left = {w for p in parts[:-1] for w in _content(reversed(p))}
    right = {w for p in parts[1:] for w in _content(p, 2)}  # "___ dos sillas": "hay sillas" too
    return left, right


def _mentioned(tokens: list[str], i: int, answer: str) -> bool:
    before = tokens[i - 1] if i else None
    after = tokens[i + 1] if i + 1 < len(tokens) else None
    word, following = tokens[i], after.lower() if _is_word(after) else None
    if following is None:  # alone between marks, or left without what follows it
        return not (answer == "es" and after == "?" and _is_word(before) and before.lower() in _ASKED)
    starts = before is None or not _is_word(before)
    if word.isupper() and (len(word) > 1 or not starts) and not all(t.isupper() for t in tokens if _is_word(t)):
        return True
    if starts:
        if answer == "que":  # "que une las frases", but ", que es femenino"
            return before != "," or following in _ABOUT - {"es", "son"} or following == "se"
        return _misplaced(answer, following)
    said = [t.lower() for t in tokens[max(0, i - 3):i]]
    if answer in ("es", "que") and _governed(answer, said[-1], following):
        return True
    if answer in PREPOSITIONS - {"de", "en"} and said[-1] in ARTICLES:  # "falta la a"
        return True
    if answer in _CATEGORIES.get(said[-1], ()) or (
            len(said) > 1 and said[-1] not in _LINKS and answer in _CATEGORIES.get(said[-2], ())):
        return True  # "el artículo la", "el artículo definido la"
    cue = said[-2] if said[-1] in _SKIPPED and len(said) > 1 else said[-1]
    if cue in _CUES:
        passive = len(said) > 1 and "se" in said[:-1]  # "se usa para hablar de..."
        if answer in ("que", "se") or (answer == "es" and cue not in ("falta", "faltan")):  # "lo que falta es..."
            return True
        if answer in PREPOSITIONS and not passive and not (cue in ("va", "falta", "faltan") and answer == "a"):
            return True
    if answer == "es" and said[-1] in ARTICLES | PREPOSITIONS:  # "el es", "con está"
        return True
    return _misplaced(answer, following)


def _governed(answer: str, before: str, following: str) -> bool:
    """Is "es" or "que" what another verb asks for ("decimos es", "has olvidado que", "lo correcto es que")? Words that
    end like those verbs count, so a few ordinary uses do too ("vemos que")."""
    if before.endswith(("mos", "ado", "ido", "ar", "er", "ir")) or before in ("es", "era", "sería", "con"):
        return True
    if answer == "que":
        return following in ("como", "y", "con", "antes", "después", "delante", "porque", "cuando", "aquí")
    return before.endswith(("an", "en")) or following in PREPOSITIONS - {"de", "del", "para"}


def _misplaced(answer: str, following: str) -> bool:
    """Does the next word show that this one is not used as itself?"""
    if answer in ARTICLES:  # "la falta" and "la marca" are nouns
        return (following in _LINKS and following not in ("que", "de", "más")) or (
            following in _ABOUT and following not in ("falta", "marca"))
    if answer in POSSESSIVES:
        return following in _LINKS or following in _ABOUT
    if answer == "lo":
        return following in _LINKS | _ABOUT and following not in ("que", "más")
    if answer == "se":
        return following in _LINKS and following not in CLITICS | ARTICLES
    if answer in PREPOSITIONS:
        ordinary = {"por": {"qué", "que"}, "para": {"que", "no"}, "de": {"que", "no"}, "sin": {"que"}, "en": {"que"},
                    "con": {"que"}, "a": {"que"}}.get(answer, set())
        if following in ("se", "me", "te", "le", "les") or (answer == "a" and following in ("infinitivo", "seguido")):
            return True
        return following in _ABOUT or (
            following in PREPOSITIONS | VERBS | OTHERS | _LOOSE and following not in ordinary)
    if answer == "es":
        return following in CLITICS or (
            following in _ABOUT | _LOOSE - {"muy", "como", "siempre", "también", "nunca", "solo", "sólo"})
    return False


def gives_away(text: str, answer: str, prompts: Iterable[str]) -> bool | None:
    """Does this Spanish text give away `answer`, one of FUNCTION_WORDS, to a learner facing one of `prompts`? None:
    it cannot be told (a prompt has no blank with a word beside it, or the text is not Spanish)."""
    tokens = _tokens(text)
    lowered = [t.lower() for t in tokens]
    at = [i for i, t in enumerate(lowered) if t == answer]
    if not at:
        return False
    left: set[str] = set()
    right: set[str] = set()
    for prompt in prompts:
        beside = _beside_blanks(prompt)
        if not any(beside):
            return None
        left |= beside[0]
        right |= beside[1]
    if not _spanish([t for t in lowered if _is_word(t)], answer):
        return None
    return any(_mentioned(tokens, i, answer) or not right.isdisjoint(_content(tokens[i + 1:i + 6], 2))
               or not left.isdisjoint(_content(reversed(tokens[max(0, i - 5):i]))) for i in at)
