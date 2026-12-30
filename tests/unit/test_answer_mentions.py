"""Short Spanish answers ("la", "a", "que") against ordinary Spanish: `reveals` with the question's language and prompt.

Before, any whole-word occurrence counted, so a tutor teaching in Spanish could hardly write a hint for "___ casa"."""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path

import pytest

from app.agents.base import OutputRejected
from app.agents.teaching.agent import TeachingSessionAgent
from app.assessment.validation import CandidateRejected, validate_candidate
from app.schemas.assessment import (
    AssessmentConfig,
    RubricCriterion,
    AssessmentRubric,
    ResponseType,
    SemanticGradingRequest,
    SemanticItemBrief,
)
from app.schemas.teaching import QuestionBrief, TeacherTurnOutput, TeachingAction, TeachingQuestion
from app.services.lesson_reading import _Filter, answer_questions
from app.utils.mentions import FUNCTION_WORDS
from app.utils.text import reveals
from tests.unit.test_teaching import CONCEPT, turn_input

CASA = "Completa: ___ casa"
VENTANA = "Escribe el artículo definido: ___ ventana"
BAILAR = "Completa: Nosotros vamos ___ bailar."
LIBRO = "Completa: Compré el libro ___ diez euros. (por/para)"
PRIMO = "Completa: El chico ___ vive aquí es mi primo."
PROFESOR = "Completa: Mi profesor ___ muy simpático. (ser/estar)"
MARIA = "Sustituye el nombre: Veo a María. → ___ veo."
CUADERNO = "Escribe el artículo definido: ___ cuaderno"
MADRID = "Completa: Soy ___ Madrid."


def es(text: str, answer: str, prompt: str) -> bool:
    return reveals(text, [answer], language="es", prompts={answer: [prompt]})


@pytest.mark.parametrize("answer,prompt,text", [
    ("la", CASA, "Piensa en el género de la palabra."),
    ("la", CASA, "Fíjate en la terminación del sustantivo."),
    ("la", CASA, "La terminación te da una pista."),
    ("la", CASA, "¿La palabra es masculina o femenina?"),
    ("la", CASA, "Mira la terminación."),
    ("la", MARIA, "¿Qué pronombre sustituye a la persona de la frase?"),
    ("el", CUADERNO, "Piensa en el género: ¿termina en -o o en -a?"),
    ("el", CUADERNO, "El sustantivo es masculino y singular."),
    ("de", MADRID, "Piensa en la preposición que indica el lugar de origen."),
    ("de", MADRID, "Se usa para hablar de tu ciudad."),
    ("a", BAILAR, "Falta una palabra muy corta: lee otra vez lo que va a hacer esa persona."),
    ("a", BAILAR, "Vuelve a leer la frase y mira a la derecha del hueco."),
    ("por", LIBRO, "Piensa por qué se habla de un precio."),
    ("que", PRIMO, "Necesitas la palabra que une las dos partes."),
    ("es", PROFESOR, "¿El carácter de una persona es permanente o temporal?"),
])
def test_ordinary_use_is_not_a_leak(answer, prompt, text) -> None:
    assert reveals(text, [answer])  # what the check saw before: the word is there
    assert not es(text, answer, prompt)


@pytest.mark.parametrize("answer,prompt,text", [
    # stated
    ("la", CASA, "La respuesta es la."),
    ("la", CASA, "La respuesta es: la"),
    ("la", CASA, "La respuesta correcta es la, porque es femenina."),
    ("la", CASA, "La"),
    ("la", CASA, "¡LA!"),
    ("a", BAILAR, "La preposición que falta es a."),
    ("de", MADRID, "Con el origen usamos de."),
    ("que", PRIMO, "La palabra que falta es que."),
    ("es", PROFESOR, "La forma correcta es «es»."),
    # quoted, marked, listed, in capitals
    ("la", CASA, "Usa «la» con nombres femeninos."),
    ("la", CASA, 'Usa "la" con nombres femeninos.'),
    ("la", CASA, "Usa 'la' con nombres femeninos."),
    ("la", CASA, "Usa **la** con nombres femeninos."),
    ("la", CASA, "Usa _la_ con nombres femeninos."),
    ("la", CASA, "Usa LA con nombres femeninos."),
    ("la", CASA, "Aquí va LA delante."),
    ("la", CASA, "Elige entre la/el según el género."),
    # named, or left without what must follow it
    ("la", CASA, "El artículo la acompaña a nombres femeninos."),
    ("a", BAILAR, "Escribe la preposición a entre los dos verbos."),
    ("la", CASA, "Usa la con nombres femeninos."),
    ("la", CASA, "Escribe la delante de la palabra."),
    ("a", BAILAR, "Pon a antes del infinitivo."),
    ("la", CASA, "La es el artículo femenino."),
    # used where the blank is
    ("la", CASA, "Decimos la casa."),
    ("la", CASA, "Por ejemplo: La casa es grande."),
    ("la", VENTANA, "Abre la ventana y piensa."),
    ("a", BAILAR, "Se dice vamos a bailar."),
    ("a", BAILAR, "Mañana vamos a cenar."),
    ("por", LIBRO, "Lo compré por diez euros."),
    ("que", PRIMO, "Conozco al chico que vive aquí."),
    ("es", PROFESOR, "Mi profesor es alto."),
    ("la", MARIA, "¿Y si dices la veo?"),
    ("de", MADRID, "Soy de Lima."),
])
def test_giving_the_answer_away_is_still_a_leak(answer, prompt, text) -> None:
    assert es(text, answer, prompt)


PROMPTS = {
    "más": "Complete: Ana es ___ alta que Luis.", "que": "Complete: El chico ___ vive aquí es mi primo.",
    "es": "Complete: Mi profesor ___ muy simpático. (ser/estar)", "está": "Complete: Hoy la sopa ___ fría.",
    "son": "Complete: Ellos ___ médicos.", "hay": "Complete: ___ dos sillas en la cocina.",
    "cómo": "Complete: ¿___ te llamas?", "por": "Complete: Compré el libro ___ diez euros.",
    "para": "Complete: Este regalo es ___ ti.", "la": "Write the definite article: ___ casa",
    "a": "Complete: Nosotros vamos ___ bailar.", "le": "Complete: ___ doy un regalo a mi madre.",
    "mis": "Complete: ___ hermanos viven en Lima."}


@pytest.mark.parametrize("answer", PROMPTS)
@pytest.mark.parametrize("hint", [
    "La respuesta es {}.", "La palabra que falta es {}.", "Usa {} porque encaja.", "Usa {} para completar la frase.",
    "Escribe {} en el hueco.", "Necesitas {} aquí.", "Aquí va {} porque encaja.", "La opción {} es la correcta."])
def test_naming_any_function_word_without_quotes_is_a_leak(answer, hint) -> None:
    assert reveals(hint.format(answer), [answer], language="es", prompts={answer: [PROMPTS[answer]]})


@pytest.mark.parametrize("answer", PROMPTS)
@pytest.mark.parametrize("hint", [
    "{} se usa en este caso.", "{} va en el hueco.", "{} es la palabra que falta.", "{} completa la frase.",
    "{} es correcto porque encaja con la frase.", "La respuesta era {} y no otra.", "Has olvidado {} en el hueco.",
    "Lo correcto es {} en este caso.", "La solución es {} porque encaja.", "Prueba con {} en el hueco.",
    "Deberías decir {} aquí.", "Decimos {} en este caso."])
def test_the_word_as_a_subject_or_after_any_verb_is_a_leak(answer, hint) -> None:
    text = hint.format(answer)
    assert reveals(text[0].upper() + text[1:], [answer], language="es", prompts={answer: [PROMPTS[answer]]})


def test_rarer_function_words_are_as_strict_as_any_answer() -> None:
    for answer, text in (("más", "Mira más de cerca."), ("hay", "Hay dos opciones."), ("está", "¿Dónde está?"),
                         ("son", "¿Cuáles son?"), ("cómo", "¿Cómo se dice?"), ("le", "¿A quién le hablas?")):
        assert reveals(text, [answer], language="es", prompts={answer: [PROMPTS[answer]]})


@pytest.mark.parametrize("answer,text", [
    ("más", "Para comparar usamos más."), ("más", "Se forma con más + adjetivo + que."),
    ("más", "Falta el adverbio más delante del adjetivo."), ("más", "Se forma con más y que."),
    ("que", "Usa el pronombre relativo que para unir las frases."), ("que", "Recuerda: que se usa para personas."),
    ("es", "Usa es porque es una característica permanente."), ("es", "Confunde es con está."),
    ("es", "La forma es va con él o ella."), ("es", "Él es simpático."),
    ("está", "Aquí necesitas está y no es."), ("está", "La sopa hoy está muy fría."),
    ("son", "La forma son corresponde a ellos."), ("hay", "Usa hay para expresar existencia."),
    ("hay", "En la cocina hay sillas."), ("hay", "La palabra hay sirve para singular y plural."),
    ("cómo", "Usa cómo para preguntar por la manera."), ("cómo", "Se pregunta con cómo cuando no lo sabes."),
    ("por", "Por expresa precio."), ("por", "Por se usa con precios."), ("por", "Usa por si hablamos de un precio."),
    ("por", "Lo compré por 10 euros."), ("para", "Para indica el destinatario."),
    ("para", "Usa para cuando hay un destinatario."), ("para", "Usa para siempre que haya un destinatario."),
    ("la", "La se usa con nombres femeninos."), ("la", "El artículo definido la se usa con femeninos."),
    ("la", "El pronombre femenino la sustituye a María."), ("la", "La bonita casa."),
    ("la", "Pon la junto al nombre."), ("a", "La estructura es ir a + infinitivo."),
    ("le", "Le se usa para una persona."), ("mis", "Mis se usa con plurales.")])
def test_words_said_about_or_used_like_the_answer_are_leaks(answer, text) -> None:
    assert reveals(text, [answer], language="es", prompts={answer: [PROMPTS[answer]]})


@pytest.mark.parametrize("answer,prompt,text", [
    ("se", "Which pronoun replaces 'le' before 'lo': se or le?", "Se lo doy."),
    ("la", "¿Qué artículo definido lleva «casa»?", "Piensa en la casa de tu abuela."),
    ("por", "¿Qué preposición usamos con «gracias»?", "Gracias por tu ayuda."),
    ("la", "___", "Piensa en la mesa."), ("la", "___ (casa)", "La casa es grande."),
    ("la", "[ ] casa", "La casa es grande."), ("la", "_ _ _ casa", "La casa es grande."),
    ("No", "¿Es 9 un número primo?", "El 9 no es un número primo."), ("no", "La ballena ___ es un pez.", "No es un pez."),
    ("O", "El símbolo del oxígeno es ___ en la tabla.", "En H2O, la O representa el oxígeno."),
    ("A", "La zanahoria tiene vitamina ___ en su raíz.", "La vitamina A ayuda a la vista."),
    ("y", "El eje vertical es ___ en la gráfica.", "Mira el eje y con calma.")])
def test_no_usable_blank_or_another_subject_is_strict(answer, prompt, text) -> None:
    assert reveals(text, [answer], language="es", prompts={answer: [prompt]})


def test_letters_inside_longer_words_were_never_a_match() -> None:
    for text in ("Escuela, sala, lado.", "Modelo papel del hotel.", "Donde, grande, dentro.", "Casa, agua."):
        for answer in ("la", "el", "de", "a"):
            assert not reveals(text, [answer]) and not es(text, answer, CASA)


def test_case_accents_and_unicode_forms() -> None:
    prompt = "Completa: Lima ___ en Perú. (estar)"
    for form in ("NFC", "NFD"):
        def f(text: str) -> str:
            return unicodedata.normalize(form, text)
        assert es(f("Lima ESTÁ en Perú."), "está", prompt) and es(f("La forma es «está»."), "está", prompt)
        assert es(f("Lima está en Perú."), unicodedata.normalize("NFD", "está"), prompt)
        assert es(f("Usa «él» aquí"), "él", prompt) and not es(f("La acción está aquí."), "esta", prompt)
        assert not es(f("Fíjate en la terminación."), "la", f("Escribe el artículo: ___ canción"))
        assert es(f("Es la canción."), "la", f("Escribe el artículo: ___ canción"))
        assert not es(f("Esta ciudad tiene mar."), "está", prompt)  # another word: the accent carries meaning
        assert not es(f("Piensa en él y en ella."), "el", CUADERNO)
        assert es(f("Usa «él» aquí."), "él", "Completa: ___ es mi hermano.")


def test_words_that_carry_meaning_and_longer_answers_are_as_strict_as_before() -> None:
    assert es("Piensa en cuando fui al cine.", "fui", "Completa: Anoche yo ___ al cine. (ir)")
    assert es("Hoy él ha hablado con calma.", "ha hablado", "Completa: Hoy ella ___ con su jefe.")
    assert es("Mira la casa del dibujo.", "la casa", "¿Cómo se dice 'the house'?")


def test_without_the_language_or_the_prompt_every_occurrence_counts() -> None:
    text = "Piensa en el género de la palabra."
    assert reveals(text, ["la"], language="es") and reveals(text, ["la"], prompts={"la": [CASA]})
    assert reveals(text, ["la"], language="en", prompts={"la": [CASA]})
    assert reveals(text, ["la", "palabra"], language="es-MX", prompts={"la": [CASA], "palabra": [CASA]})
    assert not reveals(text, ["la"], language="es-MX", prompts={"la": [CASA]})


@pytest.mark.parametrize("text", ["Use la with feminine nouns.", "confuses la with el", "uses el instead of la",
                                  "The article la is feminine."])
def test_an_english_sentence_about_the_word_is_a_leak(text) -> None:
    assert es(text, "la", CASA)


def test_every_short_answer_of_the_course_can_still_be_caught() -> None:
    """Each function-word answer of the bundled course, stated in the ways a careless hint would."""
    course = json.loads((Path(__file__).parents[2] / "courses" / "spanish-a1-b1.json").read_text(encoding="utf-8"))
    pairs = set()

    def walk(value) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("prompt"), str) and isinstance(value.get("answer"), str):
                pairs.update((a, value["prompt"]) for a in [value["answer"], *value.get("accepted", [])])
            value = list(value.values())
        if isinstance(value, list):
            for v in value:
                walk(v)

    walk(course)
    short = {(a, p) for a, p in pairs if a.lower() in FUNCTION_WORDS}
    assert {a.lower() for a, _ in short} >= {"la", "los", "una", "a", "es", "por", "para", "que", "se"}
    for answer, prompt in short:
        for text in (answer, f"La respuesta es «{answer}».", f'Escribe "{answer}" en el hueco.',
                     f"La respuesta: {answer}.", f"Es {answer.upper()} lo correcto" if len(answer) > 1 else f"({answer})"):
            assert es(text, answer, prompt), (answer, text)
        if "___" in prompt:
            filled = prompt.split(":", 1)[-1].split("→")[-1].replace("___", answer)
            assert es(f"Mira: {filled}", answer, prompt), (answer, filled)


# --- the three checks that use it ----------------------------------------------------------------------------------


def hint(text: str) -> TeacherTurnOutput:
    return TeacherTurnOutput(action=TeachingAction.HINT, concept_id=CONCEPT, difficulty=2, hint_level=1,
                             response=text, expected_response_type="none")


def test_the_teacher_can_hint_in_spanish_but_not_give_the_article_away() -> None:
    agent = TeachingSessionAgent()
    asked = turn_input(language="es", question=QuestionBrief(kind="short_answer", prompt=CASA, expected_answer="la",
                                                             difficulty=2))
    agent.check(hint("Piensa en el género de la palabra."), asked)
    for leak in ("La respuesta es «la».", "Usa la con nombres femeninos.", "Se dice la casa."):
        with pytest.raises(OutputRejected, match="must not reveal"):
            agent.check(hint(leak), asked)
    with pytest.raises(OutputRejected):  # a lesson taught in English is checked as strictly as before
        agent.check(hint("Piensa en el género de la palabra."), asked.model_copy(update={"language": "en"}))


def test_a_question_in_spanish_may_use_the_word_it_asks_for() -> None:
    def ask(prompt: str) -> None:
        TeachingSessionAgent().check(
            TeacherTurnOutput(action=TeachingAction.ASK, concept_id=CONCEPT, difficulty=2, response="Completa la frase.",
                              question=TeachingQuestion(kind="short_answer", prompt=prompt, expected_answer="la"),
                              expected_response_type="free_text"),
            turn_input(TeachingAction.ASK, language="es", question=None))

    ask("Completa la frase: ___ casa")
    with pytest.raises(OutputRejected, match="its own answer"):
        ask("Completa: ___ casa. Es la casa de Ana.")


def test_the_graders_spanish_feedback_is_checked_the_same_way() -> None:
    request = SemanticGradingRequest(
        language="es", learner_answer="el", rubric=AssessmentRubric(
            rubric_id="r", name="r", criteria=[RubricCriterion(criterion_id="c", description="d", weight=1)]),
        item=SemanticItemBrief(prompt=CASA, expected_answer="la", response_type=ResponseType.FREE_TEXT,
                               concept_id=CONCEPT, difficulty=0.5))

    def candidate(explanation: str) -> dict:
        return {"criterion_results": [{"criterion_id": "c", "score": 0.0, "rationale": ""}], "score": 0.0,
                "outcome": "INCORRECT", "confidence": 0.9, "feedback": {"explanation": explanation}}

    validate_candidate(candidate("Revisa el género de la palabra."), request, AssessmentConfig())
    with pytest.raises(CandidateRejected, match="answer_revealed"):
        validate_candidate(candidate("El artículo correcto es la."), request, AssessmentConfig())


def test_the_reading_keeps_ordinary_spanish_and_holds_the_answer_back() -> None:
    text = "Los nombres tienen género. Mira la terminación de la palabra. Decimos la casa. Usa «la» aquí."
    f = _Filter([("la", CASA)], language="es")
    assert f.sentences(text) == ["Los nombres tienen género.", "Mira la terminación de la palabra."]
    assert f.withheld == 2
    # an open question whose prompt is not known: every occurrence counts, as before
    assert _Filter([("la", CASA), ("la", None)], language="es").sentences(text) == ["Los nombres tienen género."]
    assert _Filter([("la", CASA)]).sentences(text) == ["Los nombres tienen género."]


def test_an_answer_is_paired_with_its_own_records_prompt() -> None:
    record = {"prompt": "sheet", "questions": [{"prompt": CASA, "expected_answer": "la", "accepted_answers": ["La"]},
                                               {"expected_answer": "el"}]}
    assert answer_questions(record) == [("la", CASA), ("La", CASA), ("el", None)]
