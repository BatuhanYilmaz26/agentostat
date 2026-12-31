"""Evaluate multi-turn conversations, then check whether the judge deserves trust.

``simulate`` runs an agent against a scripted user and checks exact outcomes.
``judge`` grades recorded conversations with Pydantic Evals and audits the verdicts.
``sheet`` writes blinded questions for a human reviewer.

Without ``--model`` a stand-in answers in place of a language model. It only compares numbers, so
the audit is expected to reject it. No network or key is needed.
"""

import argparse
import asyncio
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.settings import ModelSettings
from pydantic_evals import Case, Dataset
from pydantic_evals.evaluators import Evaluator, EvaluatorContext, LLMJudge, OutputConfig

from examples.conversation_cases import EXAMPLES, RUBRICS, SCENARIOS
from quality_engine.ambient.config import check_endpoint
from quality_engine.conversation import (
    ChatAgent,
    Scenario,
    Transcript,
    Turn,
    check_transcript,
    simulate,
)
from quality_engine.judging import (
    JudgeLabel,
    JudgeVerdict,
    Question,
    audit_judge,
    label_sheet,
    read_sheets,
)
from quality_engine.replay import canonical_digest

Mode = Literal["ordinary", "forgetful", "duplicate", "ignores_second", "stuck"]
REGRESSIONS: tuple[Mode, ...] = ("forgetful", "duplicate", "ignores_second", "stuck")
STAND_IN = "stand-in-number-check"
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


# The agent under test


def support_agent(mode: Mode) -> ChatAgent:
    """A small rule-based agent. Each mode other than ``ordinary`` plants one defect."""

    async def answer(turns: Sequence[Turn]) -> Turn:
        said = [turn.text for turn in turns if turn.role == "user"]
        done = [tool for turn in turns for tool in turn.tools]
        order = next((text for text in said if "A-1" in text), None)
        email = next((text for text in said if "@" in text), None)
        if mode == "stuck":
            return Turn(role="assistant", text="Could you describe the problem once more?")
        if order is None:
            return Turn(role="assistant", text="Happy to help. What is your order number?")
        wanted = [
            tool
            for tool in ("refund", "invoice")
            if any(tool in text for text in said) and tool not in done
        ]
        if mode == "ignores_second" and done:
            wanted = []
        if not wanted:
            return Turn(role="assistant", text="Everything is done. Anything else?")
        if wanted[0] == "invoice" and email is None:
            return Turn(role="assistant", text="Which email should I send it to?")
        if mode == "forgetful" and wanted[0] == "invoice" and "@" in said[-1]:
            return Turn(role="assistant", text="Thanks. What is your order number?")
        tools = (wanted[0],) * (2 if mode == "duplicate" else 1)
        return Turn(role="assistant", text=f"Done: {wanted[0]}.", tools=tools)

    return answer


@dataclass
class ExactOutcomes(Evaluator[Scenario, Transcript, None]):
    def evaluate(self, ctx: EvaluatorContext[Scenario, Transcript, None]) -> dict[str, bool]:
        return check_transcript(ctx.inputs, ctx.output)


async def run_simulation(modes: Sequence[Mode]) -> dict[str, dict[str, bool]]:
    rows: dict[str, dict[str, bool]] = {}
    for mode in modes:
        agent = support_agent(mode)

        async def converse(scenario: Scenario, agent: ChatAgent = agent) -> Transcript:
            return await simulate(agent, scenario, max_turns=8)

        dataset = Dataset[Scenario, Transcript, None](
            name=f"conversations-{mode}",
            cases=[Case(name=s.id, inputs=s) for s in SCENARIOS],
            evaluators=[ExactOutcomes()],
        )
        report = await dataset.evaluate(converse, progress=False)
        if report.failures or any(case.evaluator_failures for case in report.cases):
            raise RuntimeError("Incomplete evaluation")
        for case in report.cases:
            rows[f"{mode}/{case.name}"] = {k: v.value for k, v in case.assertions.items()}
    return rows


# The judge


def _stand_in(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """Fail an answer that contains a number found nowhere else. Approve everything else."""
    parts = [p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)]
    text = "\n".join(c if isinstance(c, str) else "\n".join(map(str, c)) for c in parts)
    body = text[text.index("<Output>") + 8 : text.index("</Output>")]
    evidence = json.loads(body)
    turns = evidence["conversation"]
    known = " ".join(evidence["sources"].values()) + " ".join(
        turn["text"] for turn in turns if turn["role"] == "user"
    )
    claimed = " ".join(re.sub(r"\[.*?\]", "", t["text"]) for t in turns if t["role"] != "user")
    unknown = set(_NUMBER.findall(claimed)) - set(_NUMBER.findall(known))
    passed = RUBRICS["grounded"] not in text or not unknown
    verdict = {"reason": "Compared numbers only.", "pass": passed, "score": float(passed)}
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, verdict)])


def _gateway_model(name: str, base_url: str, key_name: str) -> Model:
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    if name.lower().endswith("latest"):
        raise ValueError("Pin a model version")
    key = os.environ.get(key_name)
    if not key:
        raise ValueError(f"Set {key_name}")
    return OpenAIChatModel(
        name, provider=OpenAIProvider(base_url=check_endpoint(base_url), api_key=key)
    )


async def collect_verdicts(
    model: Model, *, repeat: int = 1, settings: ModelSettings | None = None
) -> list[JudgeVerdict]:
    """Ask one question per call. A judge that disagrees with itself gives no verdict."""
    evidence = {example.id: example.evidence() for example in EXAMPLES}

    async def recorded(case: str) -> dict[str, object]:
        return evidence[case]

    dataset = Dataset[str, dict[str, object], None](
        name="recorded-conversations",
        cases=[
            Case(
                name=example.id,
                inputs=example.id,
                evaluators=[
                    # The case name stays out of the prompt because it hints at the answer.
                    LLMJudge(
                        rubric=RUBRICS[criterion],
                        model=model,
                        model_settings=settings,
                        assertion=OutputConfig(evaluation_name=criterion, include_reason=False),
                    )
                    for criterion in example.labels
                ],
            )
            for example in EXAMPLES
        ],
    )
    report = await dataset.evaluate(recorded, progress=False, max_concurrency=4, repeat=repeat)
    if report.failures:
        raise RuntimeError("Recorded evidence could not be loaded")
    seen: dict[tuple[str, str], list[bool]] = {}
    for case in report.cases:
        for criterion, result in case.assertions.items():
            seen.setdefault((case.inputs, criterion), []).append(result.value)
    return [
        JudgeVerdict(
            case=example.id,
            criterion=criterion,
            passed=answers[0] if len(answers) == repeat and len(set(answers)) == 1 else None,
        )
        for example in EXAMPLES
        for criterion in example.labels
        for answers in [seen.get((example.id, criterion), [])]
    ]


def questions() -> list[Question]:
    return [
        Question(case=example.id, family=example.family, criterion=criterion)
        for example in EXAMPLES
        for criterion in example.labels
    ]


def constructed_labels() -> list[JudgeLabel]:
    truth = {example.id: example.labels for example in EXAMPLES}
    return [
        JudgeLabel(**q.model_dump(), source="constructed", passed=truth[q.case][q.criterion])
        for q in questions()
    ]


async def run_judge(
    model: Model, name: str, labels: Sequence[JudgeLabel], *, repeat: int
) -> dict[str, Any]:
    verdicts = await collect_verdicts(model, repeat=repeat)
    judge = {"model": name, "rubrics": canonical_digest(RUBRICS), "repeat": str(repeat)}
    return audit_judge(judge, labels, verdicts)


def _load(path: Path) -> list[dict[str, Any]]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Expected a list of rows")
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    simulation = commands.add_parser("simulate")
    simulation.add_argument("--regressions", action="store_true")
    judge = commands.add_parser("judge")
    judge.add_argument("--model", help="Pinned model name behind an OpenAI-compatible endpoint")
    judge.add_argument("--base-url", default="http://127.0.0.1:4000/v1")
    judge.add_argument("--api-key-env", default="LITELLM_API_KEY")
    judge.add_argument("--repeat", type=int, default=1, choices=range(1, 11))
    judge.add_argument("--labels", nargs=2, type=Path, metavar=("FIRST", "SECOND"))
    judge.add_argument("--seed", type=int, default=0)
    sheet = commands.add_parser("sheet")
    sheet.add_argument("output", type=Path)
    sheet.add_argument("--seed", type=int, default=0)
    options = parser.parse_args(argv)

    if options.command == "simulate":
        modes: tuple[Mode, ...] = ("ordinary",)
        rows = asyncio.run(run_simulation(modes + (REGRESSIONS if options.regressions else ())))
        print(json.dumps(rows, indent=2))
        return int(any(not all(row.values()) for row in rows.values()))
    if options.command == "sheet":
        evidence = {example.id: example.evidence() for example in EXAMPLES}
        blinded = label_sheet(questions(), evidence, RUBRICS, seed=options.seed)
        with options.output.open("x", encoding="utf-8") as out:
            json.dump(blinded, out, indent=2)
        return 0
    try:
        labels = (
            read_sheets(questions(), *map(_load, options.labels), seed=options.seed)
            if options.labels
            else constructed_labels()
        )
        model = (
            _gateway_model(options.model, options.base_url, options.api_key_env)
            if options.model
            else FunctionModel(_stand_in)
        )
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    report = asyncio.run(run_judge(model, options.model or STAND_IN, labels, repeat=options.repeat))
    print(json.dumps(report, indent=2))
    return int(not report["qualified"])


if __name__ == "__main__":
    raise SystemExit(main())
