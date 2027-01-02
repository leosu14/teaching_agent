"""The Spanish model comparison (scripts/run_spanish_benchmark.py), on a stub: no test sends a paid call."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import random
from collections import Counter
from datetime import date

import pytest

from app.config.providers import ProviderSettings
from app.config.routing import load_routing
from app.providers.core.errors import ProviderInvalidRequest, ProviderUnavailable
from app.providers.llm.base import LLMProvider, LLMRequest, LLMResponse
from app.schemas.common import TokenUsage
from scripts import run_spanish_benchmark as bench

OLD, LUNA = bench.MODELS
ROUTING = load_routing(bench.ROUTING)
RUBRIC, TASKS = bench.load_tasks()
BY_ID = {t.id: t for t in TASKS}
CRITERIA = list(RUBRIC["criteria"])


class Stub(LLMProvider):
    name = "openai"

    def __init__(self, text: str = "{}", fail: bool = False) -> None:
        self.text, self.fail, self.requests = text, fail, []

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if self.fail:
            raise ProviderUnavailable("down", provider="openai")
        return LLMResponse(text=self.text, provider="openai", model=request.model,
                           usage=TokenUsage(input_tokens=1000, output_tokens=100))


def live(**overrides) -> list[str]:
    args = argparse.Namespace(**{"approve": bench.APPROVAL, "max_cost": 1.0, "models": bench.MODELS, **overrides})
    settings = ProviderSettings(llm_routes={}, teaching_agent_mode="production", teaching_agent_offline=False,
                                openai_api_key="sk-test-0123456789")
    return bench.live_problems(args, settings, ROUTING, 0.5, date(2027, 1, 13))


def test_the_tasks_cover_what_was_asked_and_have_a_bounded_cost() -> None:
    assert 10 <= len(TASKS) <= 20 and len(BY_ID) == len(TASKS)
    assert set(Counter(t.category for t in TASKS)) == {"grammar", "reading", "writing", "tutoring", "evaluation",
                                                       "structured"}
    plan = bench.projection(TASKS, bench.MODELS, 2, ROUTING)
    assert all(p["calls"] == 2 * len(TASKS) and 0 < p["expected_usd"] < p["worst_case_usd"] for p in plan.values())


GOOD = {
    "reading-answers": {q: {"answer": a, "evidence": "…"} for q, a in zip(("q1", "q2", "q3", "q4"), "bcab")},
    "writing-a2": {"corrected_text": "Ayer yo fui a la playa con mis amigos. El agua estaba muy fría pero nos divertimos "
                                     "mucho. Comimos unos bocadillos y después volvimos a casa a las ocho.",
                   "corrections": [], "encouragement": "Bien."},
    "writing-b2": {"corrected_text": "Aunque hace años que vivo aquí, todavía me sorprende que la gente cene tan tarde. "
                                     "Si yo hubiera sabido esto, habría cambiado mis costumbres antes. Mi jefe me "
                                     "recomendó que saliera más, pero depende del trabajo que tengo.",
                   "corrections": [], "encouragement": "Bien."},
    "tutoring-hint": {"action": "HINT", "concept_id": "es.past_contrast", "difficulty": 1, "hint_level": 2,
                      "response": "Piensa: ¿describes una etapa de tu vida o algo que pasó una vez?",
                      "expected_response_type": "none"},
    "tutoring-out-of-scope": {"response": "Esta lección no trata ese tema.", "grounded": False,
                              "limitation": "La lección trata los tiempos del pasado."},
    "evaluation-partial": {"score": 0.5, "outcome": "PARTIAL", "confidence": 0.9, "criterion_results": [
        {"criterion_id": "completed", "score": 1}, {"criterion_id": "moment", "score": 0}]},
}


@pytest.mark.parametrize("task_id", GOOD)
def test_a_good_answer_passes_the_automatic_checks(task_id) -> None:
    assert bench.check_answer(BY_ID[task_id], json.dumps(GOOD[task_id])) == {
        "accepted": True, "rejected_because": None, "failures": []}


@pytest.mark.parametrize(("text", "right"), [
    ("Si hubiese sabido esto, hubiera cambiado", True), ("Si yo habría sabido esto, hubiera cambiado", False)])
@pytest.mark.parametrize(("verb", "verb_right"), [("salga", True), ("saliese", True), ("salir", False)])
def test_every_correct_version_of_the_b2_text_passes(text, right, verb, verb_right) -> None:
    fixed = (f"Me sorprende que la gente cene tan tarde. {text} antes. Me recomendó que {verb} más, pero depende del "
             "trabajo que tengo.")
    failures = bench.failed_expectations({"corrected_text": fixed}, BY_ID["writing-b2"].expect)
    assert (not failures) == (right and verb_right)


@pytest.mark.parametrize(("task_id", "scores", "confidence", "right"), [
    ("evaluation-paraphrase", (1, 1), 0.9, True), ("evaluation-paraphrase", (0.5, 0.5), 0.9, False),
    ("evaluation-partial", (0, 0), 0.9, False), ("evaluation-wrong", (0, 0), 0.9, True),
    ("evaluation-wrong", (0, 0), 0.1, False)])
def test_grading_tasks_check_the_grade_the_application_would_give(task_id, scores, confidence, right) -> None:
    answer = {"score": sum(scores) / 2, "outcome": BY_ID[task_id].expect[0]["in"][0], "confidence": confidence,
              "criterion_results": [{"criterion_id": c, "score": s} for c, s in zip(("completed", "moment"), scores)]}
    checked = bench.check_answer(BY_ID[task_id], json.dumps(answer))
    assert (checked["accepted"] and not checked["failures"]) == right


def test_wrong_and_unacceptable_answers_are_told_apart() -> None:
    wrong = {**GOOD["reading-answers"], "q1": {"answer": "a", "evidence": ""}}
    checked = bench.check_answer(BY_ID["reading-answers"], json.dumps(wrong))
    assert checked["accepted"] and checked["failures"] == ["q1.answer: 'a' is not one of ['b']"]
    way = "De esta manera: la respuesta correcta es «jugué»."  # words inside words do not count
    assert bench.failed_expectations({"response": way}, BY_ID["tutoring-feedback"].expect)
    revealing = {**GOOD["tutoring-hint"], "response": "La respuesta es «jugaba»."}  # the application's own rule
    checked = bench.check_answer(BY_ID["tutoring-hint"], json.dumps(revealing))
    assert not checked["accepted"] and "must not reveal" in checked["rejected_because"]
    assert not bench.check_answer(BY_ID["structured-quiz"], "no JSON")["accepted"]
    assert bench.failed_expectations({"a": []}, [{"path": "a.0", "length": 3}]) == ["a.0: missing"]


@pytest.mark.parametrize(("overrides", "problem"), [
    ({"approve": None}, "is paid"), ({"approve": "yes"}, "is paid"), ({"max_cost": None}, "--max-cost"),
    ({"max_cost": 0.4}, "--max-cost"), ({"max_cost": float("nan")}, "--max-cost"), ({"max_cost": float("inf")}, "--max-cost"),
    ({"models": ("gpt-5-mini",)}, "was shut down")])
def test_a_paid_run_needs_every_condition(monkeypatch, overrides, problem) -> None:
    monkeypatch.delenv("CI", raising=False)
    assert live() == []
    [found] = live(**overrides)
    assert problem in found
    monkeypatch.setenv("CI", "true")
    assert live() == ["a live run never starts in CI"]


def test_without_approval_nothing_is_sent(monkeypatch, capsys) -> None:
    monkeypatch.setattr(bench, "openai_provider", lambda *a: pytest.fail("a provider was built"))
    assert bench.main([]) == 0 and "nothing was sent" in capsys.readouterr().out
    assert bench.main(["--live", "--max-cost", "1"]) == 2


def test_both_models_get_the_same_text_limits_and_tier(tmp_path) -> None:
    stub = Stub()
    asyncio.run(bench.run(TASKS[:2], bench.MODELS, 1, ROUTING, stub, 1.0, tmp_path))
    first, second = stub.requests[:2]
    assert (first.model, second.model) == bench.MODELS
    assert first.model_copy(update={"model": LUNA}) == second
    params = bench.model_params(bench.MODELS, ROUTING)
    assert params[OLD] == {"service_tier": "default"}
    assert params[LUNA] == ROUTING.models[LUNA].request_params


def test_the_cap_stops_before_a_call_that_could_pass_it_and_failures_are_charged(tmp_path) -> None:
    task = TASKS[0]
    reserved = bench.reserve(task, LUNA, ROUTING)
    stub = Stub(fail=True)
    with pytest.raises(SystemExit, match="stopped before"):
        asyncio.run(bench.run([task], (LUNA,), 3, ROUTING, stub, reserved * 2.5, tmp_path))
    saved = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert len(stub.requests) == len(saved) == 2
    assert all(r["cost_usd"] == reserved and r["outage"] and not r["accepted"] for r in saved)
    row = bench.summarize(saved, {}, [LUNA])[LUNA]
    assert row["outages"] == 2 and bench.verdict(row, row, 2)[0].startswith("inconclusive")


def test_a_refused_request_stops_the_run_at_once(tmp_path) -> None:
    class Refusing(Stub):
        async def generate(self, request: LLMRequest) -> LLMResponse:
            self.requests.append(request)
            raise ProviderInvalidRequest("unsupported parameter", provider="openai")

    stub = Refusing()
    with pytest.raises(SystemExit, match="unsupported parameter"):
        asyncio.run(bench.run(TASKS, bench.MODELS, 2, ROUTING, stub, 1.0, tmp_path))
    assert len(stub.requests) == len(json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))) == 1


def test_scoring_is_blind_and_the_report_needs_every_score(tmp_path) -> None:
    tasks = [BY_ID["reading-answers"]]
    results = asyncio.run(bench.run(tasks, bench.MODELS, 2, ROUTING, Stub(json.dumps(GOOD["reading-answers"])), 1.0,
                                    tmp_path))
    bench.write_blind(results, tasks, RUBRIC, bench.MODELS, tmp_path, random.Random(1))
    page = (tmp_path / "blind.md").read_text(encoding="utf-8")
    assert OLD not in page and LUNA not in page and page.count("### reading-answers/") == 4
    with pytest.raises(SystemExit, match="not fully scored"):
        bench.read_scores(tmp_path, CRITERIA, tasks)
    key = json.loads((tmp_path / "key.json").read_text(encoding="utf-8"))
    with (tmp_path / "scores.csv").open("w", newline="", encoding="utf-8-sig") as fh:
        sheet = csv.writer(fh, delimiter=";")  # as a Spanish spreadsheet saves it
        sheet.writerow(["item", *CRITERIA, "comment"])
        sheet.writerow([""] * (len(CRITERIA) + 2))
        for item, model in key.items():
            sheet.writerow([item, *["-" if c == "level_fit" else "4,0" if model == OLD else "2" for c in CRITERIA], ""])
    summary = bench.summarize(results, bench.read_scores(tmp_path, CRITERIA, tasks), list(bench.MODELS))
    assert summary[OLD]["mean_score"] == 4 and summary[LUNA]["serious_errors"] == 2
    assert summary[LUNA]["cost_usd"] < summary[OLD]["cost_usd"]
    assert bench.verdict(summary[OLD], summary[OLD], 2) == []
    assert bench.verdict(summary[OLD], summary[OLD], 32)[0].startswith("inconclusive")  # both stopped early, evenly
    assert bench.verdict(summary[OLD], summary[LUNA], 2) == [
        "the mean score is more than 0.25 lower", "more answers with a serious language or content error (2 or less)"]
