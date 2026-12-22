import pytest

from quality_engine.evaluation import (
    EvidenceCase,
    Goal,
    Label,
    calibrate,
    calibration_report,
    freeze,
)


def test_sandbox_oracle() -> None:
    goal = Goal("demo", 5000, 2000, 1)
    assert goal.synthesize() == {
        "wrong_amount": "amount",
        "missing_approval": "grant",
        "wrong_owner": "grant",
        "stale": "grant",
        "duplicate_effect": "wrong_terminal_state",
        "retry": "accepted",
    }
    assert "retry" not in goal.synthesize(3)
    with pytest.raises(ValueError):
        Goal("demo", 5000, 0, 1)


def test_diagnostics() -> None:
    cases = [
        EvidenceCase("a", "development", frozenset(["a@2"]), frozenset(["a@1"])),
        EvidenceCase("b", "calibration", frozenset(["b@1"])),
        EvidenceCase("c", "validation", frozenset(["c@1", "d@1"])),
        EvidenceCase("e", "test", frozenset()),
    ]
    assert [r.stratum for r in cases] == ["conflict", "single", "multi", "unanswerable"]
    assert freeze(cases).startswith("sha256:")
    assert cases[2].compare(["c@1"], lambda docs: docs) == dict(
        retrieval=False, answer=False, gold_answer=True
    )
    assert not cases[3].compare(["decoy"], lambda docs: docs)["answer"]
    assert not cases[3].compare(["decoy"], lambda docs: docs)["retrieval"]
    assert cases[3].compare([], lambda docs: docs)["retrieval"]
    with pytest.raises(ValueError, match="Contaminated"):
        freeze([*cases, EvidenceCase("another", "test", frozenset(["a@3"]))])


def test_calibration() -> None:
    fit = [Label("a", 0.9, False), Label("b", 0.1, True)]
    result = calibrate(fit, [Label("x", 0.9, False), Label("y", 0.1, True, False)])
    assert result["scaled_brier"] < result["raw_brier"] and result["disputed"] == 1
    with pytest.raises(ValueError):
        calibrate(fit, fit)


def test_reliability_reports_include_empty_bins_and_disputed_counts() -> None:
    from typing import Any

    fit = [Label("a", 0.9, False), Label("b", 0.1, True)]
    labels = [
        Label("c", 1.0, True, True),
        Label("d", 0.0, False, False),
        Label("e", 0.6, False, True),
        Label("f", 0.5, True),
    ]
    result: dict[str, Any] = calibration_report(fit, labels)
    assert result["comparison"] == "raw"
    assert result["validation"] == dict(
        total=4, paired=3, scored=3, unpaired=1, matrix=[[1, 1], [0, 1]], agreement=2 / 3
    )
    assert result["fit"]["agreement"] is None
    for key in ("raw", "scaled"):
        assert len(result[key]) == 10
        assert sum(b["count"] for b in result[key]) == 3
    assert result["raw"][0]["observed"] == 0 and result["raw"][-1]["observed"] == 1
    assert result["raw"][5]["mean_probability"] == 0.5
    assert result["raw"][2]["observed"] is None
    assert calibration_report(fit, [Label("c", 0.9, False)])["comparison"] == "scaled"
    for row in [
        Label(" A ", 0.7, True),
        Label("c", True, True),
        Label("c", float("nan"), False),
        Label("c", 0.5, False, True),
    ]:
        with pytest.raises(ValueError):
            calibration_report(fit, [row])


def test_versioned_source_families() -> None:
    cases = [
        EvidenceCase("a", "development", frozenset({"policy@v1"})),
        EvidenceCase("b", "calibration", frozenset({"b@v1"})),
        EvidenceCase("c", "validation", frozenset({"c@v1"})),
    ]
    for bad in [
        EvidenceCase("d", "test", frozenset({"POLICY@v2"})),
        EvidenceCase(" A ", "test", frozenset()),
        EvidenceCase("d", "test", frozenset({"draft"})),
        EvidenceCase("d", "test", frozenset({"doc@v1"}), frozenset({"doc@v1"})),
    ]:
        with pytest.raises(ValueError):
            freeze([*cases, bad])
    with pytest.raises(ValueError):
        Goal("demo", 5000, 2000, 1).synthesize(True)


def test_synthetic_search_and_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from quality_engine.evaluation import Transfer
    from quality_engine.synthesis import search

    goal = Goal("demo", 5000, 2000, 1)
    step = Transfer("demo", 2000, 1, True, "intent")
    proposals = [
        (replace(step, approved=False),),
        (replace(step, amount=20000),),
        (step, replace(step, key="other")),
    ]
    result = search(goal, proposals, budget=6, fanout=3)
    assert [r.feedback for r in result.attempts] == [
        "grant",
        "amount",
        "wrong_terminal_state",
        "accepted",
        "accepted",
    ]
    assert result.executions == 6 and result.request and result.selected == 3
    assert result == search(goal, proposals, budget=6, fanout=3)
    blocked = search(goal, proposals, budget=5, fanout=3)
    assert blocked.stop == "budget" and blocked.selected is None and not blocked.request
    denied = search(goal, [proposals[0], proposals[0]], budget=6)
    assert denied.stop == "no_progress" and denied.executions == 1 and not denied.request
    with pytest.raises(ValueError):
        search(goal, [(step,)], budget=0)
    with pytest.raises(ValueError):
        search(goal, [(replace(step, amount=True),)], budget=3)
    monkeypatch.setattr(Goal, "execute", lambda self, steps: (3000, 1, "accepted"))
    invalid = search(goal, [proposals[0]], budget=4)
    assert invalid.attempts[0].feedback == "invalid_preconditions" and not invalid.request
    states = iter([(3000, 1, "accepted"), (5000, 0, "accepted")])
    monkeypatch.setattr(Goal, "execute", lambda self, steps: next(states))
    with pytest.raises(ValueError, match="Unstable"):
        search(goal, [(step,)], budget=2)


def test_statistical_bounds_kappa_bootstrap_and_thresholds() -> None:
    import math

    from quality_engine.evaluation import (
        cohens_kappa,
        paired_family_bootstrap,
        safety_upper_bound,
        select_thresholds,
    )

    # Exact zero-failure 95% upper bound for n=300 is ~0.009936 (docs/evaluation.md).
    assert safety_upper_bound(0, 0) is None
    ub_zero = safety_upper_bound(0, 300, alpha=0.05)
    assert ub_zero is not None and math.isclose(ub_zero, 1.0 - 0.05 ** (1.0 / 300), rel_tol=1e-9)
    ub_one = safety_upper_bound(1, 100, alpha=0.05)
    assert ub_one is not None and 0.04 < ub_one < 0.05
    assert safety_upper_bound(5, 5) == 1.0
    assert safety_upper_bound(5000, 10001, alpha=0.5) == pytest.approx(0.5, abs=1e-10)
    assert safety_upper_bound(1, 2, alpha=0.9) == pytest.approx(math.sqrt(0.1))
    assert safety_upper_bound(0, 10**18) == pytest.approx(
        -math.log(0.05) / 10**18, rel=1e-10, abs=0
    )
    assert cohens_kappa([[10**15, 0], [0, 1]]) == 1.0
    for args in [(-1, 5), (6, 5), (0, -1)]:
        with pytest.raises(ValueError):
            safety_upper_bound(*args)
    with pytest.raises(ValueError):
        safety_upper_bound(0, 10, alpha=1.0)

    # Cohen's kappa: perfect agreement, partial agreement, and degenerate marginals.
    assert cohens_kappa([[10, 0], [0, 10]]) == 1.0
    assert cohens_kappa([[0, 0], [0, 0]]) is None
    assert cohens_kappa([[10, 0], [0, 0]]) is None
    kappa = cohens_kappa([[8, 2], [1, 9]])
    assert kappa is not None and 0.65 < kappa < 0.75
    with pytest.raises(ValueError):
        cohens_kappa([[-1, 0], [0, 1]])

    # Paired family bootstrap: deterministic, discordant counts, empty case.
    empty = paired_family_bootstrap([])
    assert empty["n_families"] == 0 and empty["point_delta"] is None
    pairs = [
        ("fam_1", 0.0, 1.0),
        ("fam_2", 0.0, 1.0),
        ("fam_3", 1.0, 1.0),
        ("fam_4", 0.0, 1.0),
        ("fam_5", 1.0, 0.0),
    ]
    boot = paired_family_bootstrap(pairs, iterations=500, seed=7)
    assert boot == paired_family_bootstrap(pairs, iterations=500, seed=7)
    assert boot == paired_family_bootstrap(pairs[::-1], iterations=500, seed=7)
    assert boot["n_families"] == 5
    assert boot["candidate_only"] == 3 and boot["baseline_only"] == 1 and boot["ties"] == 1
    assert isinstance(boot["point_delta"], float) and math.isclose(boot["point_delta"], 0.4)
    assert isinstance(boot["ci_low"], float) and isinstance(boot["ci_high"], float)
    assert boot["ci_low"] <= boot["point_delta"] <= boot["ci_high"]
    with pytest.raises(ValueError):
        paired_family_bootstrap([("fam_1", 0.0, 1.0), ("FAM_1", 0.0, 1.0)])

    # Threshold selection under false-allow ceiling & review capacity.
    rows = [
        Label("f1", 0.05, False, False),
        Label("f2", 0.10, False, False),
        Label("f3", 0.45, False, False),
        Label("f4", 0.55, True, True),
        Label("f5", 0.90, True, True),
        Label("f6", 0.95, True, True),
        Label("f7", 0.50, True, False),  # disputed -> excluded from scoring
    ]
    selected = select_thresholds(rows, max_false_allow=0.0, max_review_rate=0.40)
    assert selected["feasible"] is True
    assert selected["false_allow_upper_95"] == pytest.approx(1 - 0.05 ** (1 / 3))
    missing = select_thresholds(rows[:2])
    assert not missing["feasible"] and missing["reason"] == "missing_class"
    assert selected["disputed"] == 1 and selected["false_allows"] == 0
    assert isinstance(selected["policy_digest"], str)
    assert selected["policy_digest"].startswith("sha256:")
    # Infeasible when review, false-allow, and false-block budgets are 0 on overlapping classes.
    infeasible = select_thresholds(
        [Label("o1", 0.5, False), Label("o2", 0.5, True)],
        max_false_allow=0.0,
        max_false_block=0.0,
        max_review_rate=0.0,
    )
    assert infeasible["feasible"] is False and infeasible["policy_digest"] is None


def test_evidence_first_rag_suite_synthesis() -> None:
    from quality_engine.replay import run_replay_suite
    from quality_engine.schemas.replay import RevisionSet
    from quality_engine.synthesis import CorpusDocument, synthesize_rag_suite

    revs = RevisionSet(agent="a1", policy="p1", prompt="pr1", corpus="kb1", adapter="bm25")
    docs = [
        CorpusDocument("refund", "v2", True, "fam_conflict", "development"),
        CorpusDocument("refund", "v1", False, "fam_conflict", "development"),
        CorpusDocument("shipping", "v1", True, "fam_single", "calibration"),
        CorpusDocument("billing", "v1", True, "fam_multi", "validation"),
        CorpusDocument("tax", "v1", True, "fam_multi", "validation"),
        CorpusDocument("legacy_sla", "v1", False, "fam_unanswerable", "test"),
    ]
    clean_cases, manifest, ev_cases = synthesize_rag_suite(
        docs, partition=("demo", "rag", "ci"), revisions=revs
    )
    assert len(clean_cases) == 4 and len(ev_cases) == 4
    assert {c.stratum for c in ev_cases} == {"single", "multi", "conflict", "unanswerable"}
    assert set(manifest.required_cases) == {c.case_id for c in clean_cases}
    clean_report = run_replay_suite(clean_cases)
    assert clean_report.exit_code == 0 and clean_report.passed == 4

    bad_cases, _, _ = synthesize_rag_suite(
        docs,
        partition=("demo", "rag", "ci"),
        revisions=revs,
        include_counterexamples=True,
    )
    bad_report = run_replay_suite(bad_cases)
    assert bad_report.exit_code == 1 and bad_report.failed == 2

    with pytest.raises(ValueError, match="Duplicate"):
        synthesize_rag_suite([*docs, docs[0]], partition=("demo", "rag", "ci"), revisions=revs)
    # Cross-split document lineage contamination must be rejected.
    with pytest.raises(ValueError, match="Contaminated"):
        synthesize_rag_suite(
            [*docs, CorpusDocument("refund", "v3", True, "fam_leak", "test")],
            partition=("demo", "rag", "ci"),
            revisions=revs,
        )
