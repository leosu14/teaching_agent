"""Compare text models on fixed Spanish teaching tasks (fixtures/benchmark_es/tasks.json).

    python scripts/run_spanish_benchmark.py                       # the plan and its cost: no network, no key needed
    python scripts/run_spanish_benchmark.py --live --max-cost 0.25 --approve "APPROVE PAID SPANISH BENCHMARK"
    python scripts/run_spanish_benchmark.py --report var/spanish-benchmark/<run>      # after scoring blind.md

A live run is paid, and starts only with the exact approval phrase, a cap that covers the worst case of every call,
TEACHING_AGENT_MODE=production and OPENAI_API_KEY; never in CI. Each call is sent once: no retries, so the cap holds
and a model's first answer is what is compared. Every call reserves its highest cost first, and a failed one is
charged that reservation.

Agent tasks use the application's own prompts, schemas and checks; the others use the fixed prompts in the file. Both
models get the same text and limits, and the request parameters config/routing.toml sets for them. The run writes:
  results.json  every answer with its model, tokens, cost, latency and automatic checks
  blind.md      the answers as A and B in a random order, without model names, for a person to score
  scores.csv    the scores to fill in, 1 to 5 per criterion ("-" where a criterion does not apply)
  key.json      which model A and B are: open it only after scoring
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import math
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.agents.assessment.agent import SemanticGraderAgent  # noqa: E402
from app.agents.base import Agent  # noqa: E402
from app.agents.interpreter.agent import RequestInterpreterAgent  # noqa: E402
from app.agents.teaching.agent import TeachingSessionAgent  # noqa: E402
from app.assessment import classification, rubric as rubrics  # noqa: E402
from app.config.providers import ProviderSettings  # noqa: E402
from app.config.routing import RoutingConfig, RoutingTarget, load_routing  # noqa: E402
from app.providers.core.errors import ProviderError, ProviderResponseError  # noqa: E402
from app.providers.core.http import HttpClient  # noqa: E402
from app.providers.llm.base import LLMMessage, LLMProvider, LLMRequest  # noqa: E402
from app.providers.llm.openai_compatible import OpenAICompatibleLLMProvider  # noqa: E402
from app.providers.llm.structured import extract_json, parse_structured  # noqa: E402
from app.providers.managed import CHARS_PER_TOKEN, llm_estimate, pricing_model  # noqa: E402
from app.schemas.assessment import AssessmentConfig, SemanticGradeCandidate, SemanticGradingRequest  # noqa: E402
from app.schemas.common import TokenUsage  # noqa: E402
from app.schemas.lesson import InterpreterInput  # noqa: E402
from app.schemas.teaching import GroundedAnswer  # noqa: E402

TASKS = REPO_ROOT / "fixtures" / "benchmark_es" / "tasks.json"
ROUTING = REPO_ROOT / "config" / "routing.toml"
OPENAI = "https://api.openai.com/v1"  # fixed: the prices and shutdown dates are OpenAI's own
MODELS = ("gpt-4.1-mini", "gpt-6-luna")  # the current model first, then the candidate
APPROVAL = "APPROVE PAID SPANISH BENCHMARK"
REPEATS = 2
EXPECTED_OUTPUT_TOKENS = 500  # an assumption, for the expected cost only; the cap uses the worst case
AGENTS: dict[str, type[Agent]] = {"teaching_session": TeachingSessionAgent, "semantic_grader": SemanticGraderAgent,
                                  "request_interpreter": RequestInterpreterAgent}


@dataclass(frozen=True)
class Task:
    """One task, ready to send: the same for every model."""

    id: str
    category: str
    system: str
    prompt: str
    schema: dict
    max_output_tokens: int
    expect: list[dict]
    judge_notes: str
    skip_criteria: tuple[str, ...]
    output: type[BaseModel] | dict
    agent: Agent | None = None
    source: BaseModel | None = None

    def request(self, model: str) -> LLMRequest:
        return LLMRequest(model=model, system=self.system, messages=[LLMMessage(role="user", content=self.prompt)],
                          response_schema=self.schema, max_output_tokens=self.max_output_tokens, agent_id="benchmark")


def load_tasks(path: Path = TASKS) -> tuple[dict, list[Task]]:
    """(the scoring rubric, the tasks)"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    tasks = []
    for t in raw["tasks"]:
        common = {"id": t["id"], "category": t["category"], "expect": t["expect"], "judge_notes": t["judge_notes"],
                  "skip_criteria": tuple(t.get("skip_criteria", ()))}
        if "agent" not in t:
            tasks.append(Task(**common, system=t["system"], prompt=t["prompt"], schema=t["schema"], output=t["schema"],
                              max_output_tokens=t["max_output_tokens"]))
            continue
        agent = AGENTS[t["agent"]]()
        # The interpreter's model input is not the input its run() takes (it looks the learner up first).
        source = (InterpreterInput if t["agent"] == "request_interpreter" else agent.spec.input_model).model_validate(
            t["input"])
        output = GroundedAnswer if getattr(source, "stage", None) == "answer" else agent.spec.output_model
        schema = output.model_json_schema()
        tasks.append(Task(**common, system=agent.system_prompt, output=output, schema=schema, agent=agent,
                          source=source, prompt=agent._render(source.model_dump(mode="json"), schema),
                          max_output_tokens=agent.spec.max_output_tokens))
    return raw["rubric"], tasks


# --- automatic checks ------------------------------------------------------------------------------------------


def _at(data: Any, path: str) -> Any:
    for part in path.split("."):
        data = data[int(part)] if isinstance(data, list) else data[part]
    return data


def failed_expectations(data: dict, expect: list[dict]) -> list[str]:
    failures = []
    for e in expect:
        try:
            value = _at(data, e["path"])
        except (KeyError, IndexError, ValueError, TypeError):
            failures.append(f"{e['path']}: missing")
            continue
        if isinstance(value, str):
            value = value.strip()
        if "in" in e and value not in e["in"]:
            failures.append(f"{e['path']}: {value!r} is not one of {e['in']}")
        if "length" in e and len(value) != e["length"]:
            failures.append(f"{e['path']}: {len(value)} items, not {e['length']}")
        if e.get("distinct") and len(set(value)) != len(value):
            failures.append(f"{e['path']}: repeats an item")
        if "in_path" in e and value not in _at(data, e["in_path"]):
            failures.append(f"{e['path']}: {value!r} is not in {e['in_path']}")
        failures += [f"{e['path']}: does not match {p!r}" for p in e.get("matches", ())
                     if not re.search(p, str(value), re.IGNORECASE)]
        failures += [f"{e['path']}: matches {p!r}" for p in e.get("excludes", ())
                     if re.search(p, str(value), re.IGNORECASE)]
    return failures


def final_grade(candidate: SemanticGradeCandidate, source: SemanticGradingRequest) -> str:
    """The grade the application gives: recomputed from the criterion scores and the confidence, as the assessment
    engine does. The model's own `outcome` is only advisory there."""
    if candidate.insufficient_context:
        return "UNCERTAIN"
    config = AssessmentConfig()
    total = rubrics.aggregate(source.rubric, {r.criterion_id: r.score for r in candidate.criterion_results})
    return classification.classify(total.fraction, candidate.confidence, config=config, scale=source.rubric.scale,
                                   correct_threshold=source.rubric.passing_threshold,
                                   required_unmet=bool(total.required_unmet)).outcome.value


def check_answer(task: Task, text: str) -> dict:
    """Whether the application would accept the answer (schema, then the agent's own rules), and what it got wrong."""
    try:
        parsed = parse_structured(text, task.output)
        if task.agent is not None and task.source is not None:
            task.agent.check(parsed, task.source)
    except ValueError as exc:  # pydantic's ValidationError and the agents' OutputRejected are ValueErrors
        return {"accepted": False, "rejected_because": str(exc)[:500], "failures": []}
    data = parsed.model_dump(mode="json") if isinstance(parsed, BaseModel) else parsed
    if isinstance(parsed, SemanticGradeCandidate) and isinstance(task.source, SemanticGradingRequest):
        data["@grade"] = final_grade(parsed, task.source)
    return {"accepted": True, "rejected_because": None, "failures": failed_expectations(data, task.expect)}


# --- cost --------------------------------------------------------------------------------------------------------


def reserve(task: Task, model: str, routing: RoutingConfig) -> float:
    cost = llm_estimate(task.request(model), routing.cost).cost_usd
    if cost is None:
        raise SystemExit(f"{model} has no price in {ROUTING}")
    return cost


def projection(tasks: list[Task], models: tuple[str, ...], repeats: int, routing: RoutingConfig) -> dict[str, dict]:
    out = {}
    for model in models:
        tokens_in = sum(-(-(len(t.system) + len(t.prompt) + len(json.dumps(t.schema))) // CHARS_PER_TOKEN)
                        for t in tasks) * repeats
        tokens_out = sum(min(EXPECTED_OUTPUT_TOKENS, t.max_output_tokens) for t in tasks) * repeats
        out[model] = {"calls": len(tasks) * repeats, "expected_input_tokens": tokens_in,
                      "expected_output_tokens": tokens_out,
                      "expected_usd": routing.cost(model, TokenUsage(input_tokens=tokens_in,
                                                                     output_tokens=tokens_out)),
                      "worst_case_usd": sum(reserve(t, model, routing) for t in tasks) * repeats}
    return out


# --- the live run -----------------------------------------------------------------------------------------------


def live_problems(args: argparse.Namespace, settings: ProviderSettings, routing: RoutingConfig, worst_case: float,
                  today: date) -> list[str]:
    problems = []
    if args.approve != APPROVAL:
        problems.append(f'a live run is paid: pass --approve "{APPROVAL}" once the run is approved')
    if args.max_cost is None or not math.isfinite(args.max_cost) or args.max_cost < worst_case:
        problems.append(f"--max-cost must cover the worst case of every call, ${worst_case:.4f}")
    if os.environ.get("CI"):
        problems.append("a live run never starts in CI")
    if settings.offline:
        problems.append("offline mode: set TEACHING_AGENT_MODE=production")
    if settings.openai_api_key is None:
        problems.append("OPENAI_API_KEY is not set")
    for model in args.models:
        profile = routing.profile(RoutingTarget(provider="openai", model=model))
        if profile is not None and profile.shutdown is not None and today >= profile.shutdown:
            problems.append(f"{model} was shut down on {profile.shutdown}: it can no longer be compared")
    return problems


def openai_provider(settings: ProviderSettings, models: tuple[str, ...], routing: RoutingConfig) -> LLMProvider:
    assert settings.openai_api_key is not None
    key = settings.openai_api_key.get_secret_value()
    http = HttpClient(provider="openai", base_url=OPENAI, headers={"Authorization": f"Bearer {key}"}, secrets=(key,),
                      timeout_seconds=settings.llm_timeout_seconds, offline=settings.offline)
    return OpenAICompatibleLLMProvider(http, model_params=model_params(models, routing))


def model_params(models: tuple[str, ...], routing: RoutingConfig) -> dict[str, dict]:
    """What the application sends each model, and the Standard tier for all: the configured prices are Standard's."""
    profiles = {m: routing.profile(RoutingTarget(provider="openai", model=m)) for m in models}
    return {m: {**(p.request_params if p else {}), "service_tier": "default"} for m, p in profiles.items()}


def save(out: Path, results: list[dict]) -> None:
    """Replace results.json in one step, ASCII only: a crash or an odd character never costs the paid answers."""
    part = out / "results.json.part"
    part.write_text(json.dumps(results, indent=1), encoding="utf-8")
    part.replace(out / "results.json")


async def run(tasks: list[Task], models: tuple[str, ...], repeats: int, routing: RoutingConfig, provider: LLMProvider,
              max_cost: float, out: Path) -> list[dict]:
    """Every task on every model, one call at a time, saved after each: a stopped run keeps what was paid for."""
    results: list[dict] = []
    spent = 0.0
    (out / "run.json").write_text(json.dumps({"models": models, "calls_per_model": len(tasks) * repeats}),
                                  encoding="utf-8")
    for repeat in range(1, repeats + 1):
        for task in tasks:
            for model in models:
                reserved = reserve(task, model, routing)
                if spent + reserved > max_cost:
                    raise SystemExit(f"stopped before {task.id} on {model}: ${spent:.4f} is charged and the next call "
                                     f"could pass ${max_cost}. The answers so far are in {out}")
                row: dict = {"task": task.id, "category": task.category, "repeat": repeat, "model": model,
                             "outage": False}
                hopeless = False
                started = time.perf_counter()
                try:
                    answer = await provider.generate(task.request(model))
                except ProviderError as exc:
                    # A refusal or an unusable reply is the model's own failure; other errors say nothing about it.
                    row |= {"error": str(exc)[:500], "accepted": False, "failures": [], "cost_usd": reserved,
                            "outage": not isinstance(exc, ProviderResponseError)}
                    hopeless = row["outage"] and not exc.transient  # a bad key or request: the next calls fail too
                else:
                    priced = pricing_model(model, answer.model) if answer.usage.input_tokens else None
                    cost = routing.cost(model, answer.usage) if priced else reserved
                    row |= {"text": answer.text, "reported_model": answer.model, "stop_reason": answer.stop_reason,
                            "input_tokens": answer.usage.input_tokens, "output_tokens": answer.usage.output_tokens,
                            "cost_usd": cost, **check_answer(task, answer.text)}
                row["latency_s"] = round(time.perf_counter() - started, 2)
                spent += row["cost_usd"]
                results.append(row)
                save(out, results)
                if hopeless:
                    raise SystemExit(f"stopped: {task.id} on {model} was refused ({row['error']}). Fix that before "
                                     "another run")
    return results


# --- blind scoring ---------------------------------------------------------------------------------------------


def _uniform(text: str) -> str:
    """The same layout for every model: how an answer is formatted would give its author away."""
    try:
        return json.dumps(json.loads(extract_json(text)), ensure_ascii=False, indent=1)
    except ValueError:
        return text


def write_blind(results: list[dict], tasks: list[Task], rubric: dict, models: tuple[str, ...], out: Path,
                rng: random.Random) -> None:
    by_id = {t.id: t for t in tasks}
    answers = {(r["task"], r["repeat"], r["model"]): r for r in results}
    criteria = rubric["criteria"]
    key: dict[str, str] = {}
    page = ["# Spanish benchmark: blind scoring", "", "Score every empty cell of scores.csv, and leave each \"-\" (the criterion does not apply). "
            f"{rubric['scale']}", ""]
    page += [f"- **{name}**: {text}" for name, text in criteria.items()]
    with (out / "scores.csv").open("w", newline="", encoding="utf-8-sig") as fh:  # a spreadsheet then reads the accents
        sheet = csv.writer(fh)
        sheet.writerow(["item", *criteria, "comment"])
        for task_id, repeat in dict.fromkeys((r["task"], r["repeat"]) for r in results):
            task = by_id[task_id]
            asked = (json.dumps(task.source.model_dump(mode="json"), ensure_ascii=False, indent=1)
                     if task.source is not None else task.prompt)
            shown = f"{task.system.strip()}\n\n{asked}"
            page += ["", f"## {task_id}, round {repeat}", "", f"Look for: {task.judge_notes}", "", "````", shown,
                     "````"]
            for label, model in zip("ABCDEFGH", rng.sample(models, len(models))):
                row = answers.get((task_id, repeat, model))
                if row is None or "text" not in row:  # nothing to read: it counts as not accepted, not as a score
                    continue
                item = f"{task_id}/{repeat}/{label}"
                key[item] = model
                sheet.writerow([item, *["-" if c in task.skip_criteria else "" for c in criteria], ""])
                page += ["", f"### {item}", "", "````", _uniform(row["text"]), "````"]
    (out / "blind.md").write_text("\n".join(page) + "\n", encoding="utf-8", errors="replace")
    (out / "key.json").write_text(json.dumps(key, indent=1), encoding="utf-8")


def read_scores(out: Path, criteria: list[str], tasks: list[Task]) -> dict[str, list[dict[str, float]]]:
    """Model -> its scored answers. Every answer must be scored on every criterion of its task: a gap would favour a
    model. Accepts what a spreadsheet saves: commas or semicolons, decimal commas, a byte order mark."""
    skipped = {t.id: t.skip_criteria for t in tasks}
    key = json.loads((out / "key.json").read_text(encoding="utf-8"))
    scores: dict[str, list[dict[str, float]]] = {m: [] for m in key.values()}
    seen = set()
    raw = (out / "scores.csv").read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:  # an older spreadsheet on Windows
        text = raw.decode("cp1252", errors="replace")
    sheet = io.StringIO(text, newline="")
    for line in csv.DictReader(sheet, delimiter=";" if ";" in text.split("\n", 1)[0] else ","):
        item = (line.get("item") or "").strip()
        if not item:
            continue
        if item not in key or item in seen:
            raise SystemExit(f"scores.csv: {item} is {'there twice' if item in seen else 'not an answer of this run'}")
        wanted = [c for c in criteria if c not in skipped[item.split("/")[0]]]
        try:
            row = {c: float((line.get(c) or "").replace(",", ".")) for c in wanted}
        except ValueError:
            raise SystemExit(f"scores.csv: {item} is not fully scored") from None
        if not all(1 <= v <= 5 for v in row.values()):
            raise SystemExit(f"scores.csv: {item} has a score outside 1 to 5")
        scores[key[item]].append(row)
        seen.add(item)
    if missing := sorted(key.keys() - seen):
        raise SystemExit(f"scores.csv: no row for {missing}")
    return scores


def summarize(results: list[dict], scores: dict[str, list[dict[str, float]]], models: list[str]) -> dict[str, dict]:
    out = {}
    for model in models:
        rows = [r for r in results if r["model"] == model]
        marks = scores.get(model, [])
        unusable = sum("error" in r and not r["outage"] for r in rows)
        means = {c: [m[c] for m in marks if c in m] for c in dict.fromkeys(c for m in marks for c in m)}
        out[model] = {
            "calls": len(rows), "outages": sum(r["outage"] for r in rows),
            "accepted": sum(r["accepted"] for r in rows),
            "accepted_and_right": sum(r["accepted"] and not r["failures"] for r in rows),
            "mean_score": sum(sum(m.values()) / len(m) for m in marks) / len(marks) if marks else None,
            "by_criterion": {c: round(sum(v) / len(v), 2) for c, v in means.items()},
            "serious_errors": sum(min(m["correctness"], m["accuracy"]) <= 2 for m in marks) + unusable,
            "input_tokens": sum(r.get("input_tokens", 0) for r in rows),
            "output_tokens": sum(r.get("output_tokens", 0) for r in rows),
            "cost_usd": round(sum(r["cost_usd"] for r in rows), 6),
            "mean_latency_s": round(sum(r["latency_s"] for r in rows) / len(rows), 2) if rows else None}
    return out


def verdict(current: dict, candidate: dict, planned: int) -> list[str]:
    """Why the candidate does not pass the thresholds fixed before the run (an empty list: it passes)."""
    reasons = []
    if {candidate["calls"], current["calls"]} != {planned} or candidate["outages"] or current["outages"]:
        return ["inconclusive: the run stopped early, or calls failed for reasons outside the models (see `error` in "
                "results.json)"]
    if candidate["accepted"] < current["accepted"]:
        reasons.append("fewer answers the application accepts")
    if candidate["accepted_and_right"] < current["accepted_and_right"] - 1:
        reasons.append("more than one fewer answer passes the automatic checks")
    if candidate["mean_score"] is None or current["mean_score"] is None:
        reasons.append("a model has no scored answer")
    elif candidate["mean_score"] < current["mean_score"] - 0.25 - 1e-9:
        reasons.append("the mean score is more than 0.25 lower")
    if candidate["serious_errors"] > current["serious_errors"]:
        reasons.append("more answers with a serious language or content error (2 or less)")
    return reasons


# --- command line ----------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare text models on fixed Spanish teaching tasks.")
    parser.add_argument("--models", nargs="+", default=list(MODELS), help="the current model, then the candidates")
    parser.add_argument("--repeats", type=int, default=REPEATS, choices=range(1, 6))
    parser.add_argument("--live", action="store_true", help="send the calls (paid)")
    parser.add_argument("--max-cost", type=float, help="USD this run may be charged")
    parser.add_argument("--approve", help="the approval phrase of a paid run")
    parser.add_argument("--report", type=Path, metavar="RUN", help="summarize a scored run")
    args = parser.parse_args(argv)
    rubric, tasks = load_tasks()
    if args.report is not None:
        results = json.loads((args.report / "results.json").read_text(encoding="utf-8"))
        planned = json.loads((args.report / "run.json").read_text(encoding="utf-8"))
        models = planned["models"]
        summary = summarize(results, read_scores(args.report, list(rubric["criteria"]), tasks), models)
        print(json.dumps(summary, indent=1))
        for model in models[1:]:
            reasons = verdict(summary[models[0]], summary[model], planned["calls_per_model"])
            print(f"{model} against {models[0]}: " + ("passes" if not reasons else "does not pass: " + "; ".join(reasons)))
        return 0

    args.models = tuple(dict.fromkeys(args.models))
    routing = load_routing(ROUTING)
    plan = projection(tasks, args.models, args.repeats, routing)
    worst_case = sum(p["worst_case_usd"] for p in plan.values())
    for t in tasks:
        print(f"{t.category:<11}{t.id:<24}max {t.max_output_tokens} output tokens")
    for model, p in plan.items():
        print(f"{model}: {p['calls']} calls, about {p['expected_input_tokens']} input and "
              f"{p['expected_output_tokens']} output tokens: expected ${p['expected_usd']:.4f}, "
              f"at most ${p['worst_case_usd']:.4f}")
    print(f"total: expected ${sum(p['expected_usd'] for p in plan.values()):.4f}, at most ${worst_case:.4f}")
    if not args.live:
        print("plan only: nothing was sent")
        return 0
    settings = ProviderSettings(llm_routes={})
    if problems := live_problems(args, settings, routing, worst_case, datetime.now(timezone.utc).date()):
        print("not started:\n  - " + "\n  - ".join(problems), file=sys.stderr)
        return 2
    out = REPO_ROOT / "var" / "spanish-benchmark" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True)
    try:
        asyncio.run(run(tasks, args.models, args.repeats, routing, openai_provider(settings, args.models, routing),
                        args.max_cost, out))
    finally:  # an interrupted run can still be read and scored
        if (out / "results.json").exists():
            results = json.loads((out / "results.json").read_text(encoding="utf-8"))
            write_blind(results, tasks, rubric, args.models, out, random.SystemRandom())
    print(f"charged ${sum(r['cost_usd'] for r in results):.4f}. Score {out / 'blind.md'} in scores.csv, then run "
          f"--report {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
