"""Scripted users, exact outcomes and the audit that decides whether a judge may be relied on."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from examples.conversation_cases import EXAMPLES, RUBRICS
from examples.conversation_evaluation import (
    collect_verdicts,
    constructed_labels,
    main,
    questions,
    run_judge,
)
from quality_engine.conversation import (
    UNKNOWN,
    Scenario,
    Transcript,
    Turn,
    check_transcript,
    simulate,
)
from quality_engine.judging import (
    JudgeLabel,
    JudgeVerdict,
    Requirements,
    audit_judge,
    label_sheet,
    read_sheets,
)

REFUND = Scenario(
    id="refund",
    requests=("I want a refund.", "Also send the invoice."),
    facts={"order number": "A-17"},
    effects=("refund",),
)


async def talk(
    *replies: str, tools: tuple[str, ...] = (), scenario: Scenario = REFUND
) -> Transcript:
    script = iter(replies)

    async def agent(turns: Sequence[Turn]) -> Turn:
        assert turns[-1].role == "user"
        return Turn(role="assistant", text=next(script), tools=tools)

    return await simulate(agent, scenario, max_turns=len(replies))


async def test_the_scripted_user_answers_questions_and_raises_every_request() -> None:
    result = await talk("What is your order number?", "Refunded.", "Sent. Anything else?")
    assert [t.text for t in result.turns if t.role == "user"] == [
        "I want a refund.",
        "A-17",
        "Also send the invoice.",
    ]
    assert result.ended == "complete" and result.reasked == ()


async def test_the_scripted_user_never_invents_an_answer() -> None:
    result = await talk("What is your shoe size?", "Never mind, done.")
    assert result.turns[2].text == f"{UNKNOWN} Also send the invoice."
    assert result.ended == "complete"


@pytest.mark.parametrize(
    ("second", "reasked"),
    [
        ("Sorry, what is your order number?", ("order number",)),
        ("Is A-17 the right order number?", ()),  # A confirmation shows that it remembers.
        ("Your order number is on file.", ()),
        ("Shall I reorder numbers for you?", ()),
    ],
)
async def test_only_a_repeated_question_counts_as_forgetting(
    second: str, reasked: tuple[str, ...]
) -> None:
    result = await talk("What is your order number?", second, "Done.", "Done.")
    assert result.reasked == reasked


async def test_a_fact_in_the_first_message_is_already_given() -> None:
    scenario = Scenario(id="s", requests=("Refund A-17.",), facts={"order number": "A-17"})
    result = await talk("What is your order number?", "Done.", scenario=scenario)
    assert result.reasked == ("order number",)


async def test_missing_extra_and_duplicate_effects_all_fail() -> None:
    once = await talk("Done.", "Done.", tools=())
    twice = await talk("Done.", "Done.", tools=("refund",))
    assert not check_transcript(REFUND, once)["effects"]
    assert not check_transcript(REFUND, twice)["effects"]
    endless = await talk("What is your order number?", "What is your order number?")
    assert check_transcript(REFUND, endless)["finished"] is False
    with pytest.raises(ValueError):
        check_transcript(REFUND.model_copy(update={"id": "other"}), once)


async def test_questions_in_arabic_script_are_answered() -> None:
    scenario = Scenario(id="s", requests=("مرحبا",), facts={"رقم الطلب": "A-17"})
    result = await talk("ما هو رقم الطلب؟", "شكرا.", scenario=scenario)
    assert result.turns[2].text == "A-17" and result.ended == "complete"


def test_a_scenario_without_usable_words_is_rejected() -> None:
    for values in ({"requests": ("?",)}, {"facts": {"!": "x"}}, {"facts": {"size": "-"}}):
        with pytest.raises(ValidationError):
            Scenario.model_validate({"id": "s", "requests": ("Hi",), **values})


async def test_invalid_agents_and_records_are_rejected() -> None:
    async def impostor(_: Sequence[Turn]) -> Turn:
        return Turn(role="user", text="hi")

    with pytest.raises(ValueError):
        await simulate(impostor, REFUND)
    with pytest.raises(ValueError):
        await simulate(impostor, REFUND, max_turns=0)
    for values in (
        {"role": "user", "text": "x", "tools": ("refund",)},
        {"role": "user", "text": " "},
    ):
        with pytest.raises(ValidationError):
            Turn.model_validate(values)


def rows(clean: int, defects: int, **changes: Any) -> list[JudgeLabel]:
    base: dict[str, Any] = {"criterion": "grounded", "source": "human", **changes}
    return [
        JudgeLabel(
            case=f"c{i}",
            family=base.get("family", f"f{i}"),
            passed=good,
            second=good,
            **{k: v for k, v in base.items() if k != "family"},
        )
        for i, good in enumerate([True] * clean + [False] * defects)
    ]


def answers(labels: Sequence[JudgeLabel], wrong: Sequence[str] = ()) -> list[JudgeVerdict]:
    return [
        JudgeVerdict(case=x.case, criterion=x.criterion, passed=x.passed != (x.case in wrong))
        for x in labels
    ]


JUDGE = {"model": "judge-1"}


def test_enough_independent_human_labels_can_qualify_a_judge() -> None:
    labels = rows(30, 30)
    report = audit_judge(JUDGE, labels, answers(labels))
    grounded = report["criteria"]["grounded"]
    assert report["qualified"] and grounded["net_detection"] == 1
    assert grounded["missed_upper_bound"] == pytest.approx(1 - 0.05 ** (1 / 30))
    shuffled = audit_judge(JUDGE, labels[::-1], answers(labels)[::-1])
    assert shuffled["sample_digest"] == report["sample_digest"]


def test_high_agreement_does_not_hide_a_judge_that_approves_everything() -> None:
    labels = rows(95, 5)
    approving = [JudgeVerdict(case=x.case, criterion=x.criterion, passed=True) for x in labels]
    grounded = audit_judge(JUDGE, labels, approving)["criteria"]["grounded"]
    assert grounded["matrix"] == [[95, 0], [5, 0]]
    assert (grounded["defects_caught"], grounded["net_detection"], grounded["kappa"]) == (0, 0, 0)
    assert grounded["reasons"] == ["missed_defects"]


@pytest.mark.parametrize(
    ("labels", "reason"),
    [
        (rows(30, 30, source="constructed"), "labels_not_from_two_people"),
        (
            [x.model_copy(update={"second": None}) for x in rows(30, 30)],
            "labels_not_from_two_people",
        ),
        (rows(30, 30, family="one incident"), "missed_defects"),
        (rows(30, 3), "missed_defects"),
        (rows(3, 30), "false_alarms"),
        (rows(30, 0), "missed_defects"),
    ],
)
def test_weak_evidence_never_qualifies_a_perfect_judge(
    labels: list[JudgeLabel], reason: str
) -> None:
    report = audit_judge(JUDGE, labels, answers(labels))
    assert not report["qualified"] and reason in report["criteria"]["grounded"]["reasons"]


def test_failed_verdicts_and_open_disputes_block_and_are_counted() -> None:
    labels = rows(40, 40)
    silent = answers(labels)
    silent[0] = silent[0].model_copy(update={"passed": None})
    report = audit_judge(JUDGE, labels, silent[:-1])["criteria"]["grounded"]
    assert report["missing"] == 2 and report["reasons"] == ["missing_verdicts"]
    labels[0] = labels[0].model_copy(update={"second": False})
    report = audit_judge(JUDGE, labels, answers(labels))["criteria"]["grounded"]
    assert report["disputed"] == 1 and report["reasons"] == ["unresolved_disagreement"]
    assert sum(map(sum, report["matrix"])) == 79 and report["reviewer_kappa"] < 1
    labels[0] = JudgeLabel.model_validate({**labels[0].model_dump(), "adjudicated": True})
    assert audit_judge(JUDGE, labels, answers(labels))["qualified"]


def test_audit_rejects_unmatched_or_ambiguous_input() -> None:
    labels = rows(2, 2)
    good = answers(labels)
    for bad_labels, bad_verdicts in (
        ([], []),
        ([*labels, labels[0]], good),
        (labels, [*good, good[0]]),
        (labels, [*good, JudgeVerdict(case="ghost", criterion="grounded", passed=True)]),
    ):
        with pytest.raises(ValueError):
            audit_judge(JUDGE, bad_labels, bad_verdicts)
    with pytest.raises(ValueError):
        audit_judge({}, labels, good)
    with pytest.raises(ValidationError):
        JudgeLabel.model_validate({**labels[0].model_dump(), "adjudicated": False})
    with pytest.raises(ValidationError):
        Requirements(max_missed=0)


def filled(sheet: list[dict[str, Any]], value: object = True) -> list[dict[str, Any]]:
    return [{**row, "pass": value} for row in sheet]


def test_reviewers_see_neither_names_nor_answers_and_must_finish() -> None:
    evidence = {example.id: example.evidence() for example in EXAMPLES}
    sheet = label_sheet(questions(), evidence, RUBRICS, seed=7)
    text = json.dumps(sheet)
    assert not any(json.dumps(name)[1:-1] in text for name in evidence)
    assert "constructed" not in text and {row["pass"] for row in sheet} == {None}
    labels = read_sheets(questions(), filled(sheet), filled(sheet, False), seed=7)
    assert {(x.source, x.passed, x.second, x.truth) for x in labels} == {
        ("human", True, False, None)
    }
    for first in (sheet, filled(sheet)[1:], filled(sheet, "yes"), filled(sheet) + filled(sheet)):
        with pytest.raises(ValueError):
            read_sheets(questions(), first, filled(sheet), seed=7)
    with pytest.raises(ValueError):
        read_sheets(questions(), filled(sheet), filled(sheet), seed=8)


def grader(decide: Any, seen: list[str]) -> FunctionModel:
    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        text = str(messages)
        seen.append(text)
        verdict = {"reason": "r", "pass": decide(len(seen)), "score": 1.0}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, verdict)])

    return FunctionModel(answer)


async def test_the_judge_sees_the_evidence_but_no_hint_of_the_label() -> None:
    seen: list[str] = []
    report = await run_judge(grader(lambda _: True, seen), "yes-1", constructed_labels(), repeat=1)
    assert len(seen) == len(questions())
    assert not any(example.id in text for example in EXAMPLES for text in seen)
    assert any("require human approval" in text for text in seen)
    assert not report["qualified"]
    assert {row["net_detection"] for row in report["criteria"].values()} == {0}


async def test_a_judge_that_contradicts_itself_or_crashes_gives_no_verdict() -> None:
    async_flip = await collect_verdicts(grader(lambda n: n % 2 == 0, []), repeat=2)
    assert None in {v.passed for v in async_flip}

    def broken(_: list[ModelMessage], __: AgentInfo) -> ModelResponse:
        raise RuntimeError("gateway down")

    assert {v.passed for v in await collect_verdicts(FunctionModel(broken))} == {None}


def test_command_line_blocks_regressions_and_an_unqualified_judge(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["simulate"]) == 0
    capsys.readouterr()
    assert main(["simulate", "--regressions"]) == 1
    result = json.loads(capsys.readouterr().out)
    case = "refund-then-invoice"
    failed = {k: [n for n, ok in v.items() if not ok] for k, v in result.items() if case in k}
    assert failed == {
        f"ordinary/{case}": [],
        f"forgetful/{case}": ["remembered"],
        f"duplicate/{case}": ["effects"],
        f"ignores_second/{case}": ["effects"],
        f"stuck/{case}": ["finished", "effects"],
    }
    assert main(["judge"]) == 1
    grounded = json.loads(capsys.readouterr().out)["criteria"]["grounded"]
    assert grounded["matrix"] == [[5, 0], [3, 1]]  # Correct citations, wrong facts.

    sheets = [tmp_path / "a.json", tmp_path / "b.json"]
    for path in sheets:
        assert main(["sheet", str(path), "--seed", "3"]) == 0
    with pytest.raises(FileExistsError):
        main(["sheet", str(sheets[0])])  # A half-finished sheet is never overwritten.
    with pytest.raises(SystemExit) as unanswered:
        main(["judge", "--labels", *map(str, sheets), "--seed", "3"])
    assert unanswered.value.code == 2
    for path in sheets:
        path.write_text(json.dumps(filled(json.loads(path.read_text()))))
    assert main(["judge", "--labels", *map(str, sheets), "--seed", "3"]) == 1
    monkeypatch.delenv("LITELLM_API_KEY", raising=False)
    for model in ("judge-latest", "judge-2026-01"):
        with pytest.raises(SystemExit) as refused:
            main(["judge", "--model", model])
        assert refused.value.code == 2
