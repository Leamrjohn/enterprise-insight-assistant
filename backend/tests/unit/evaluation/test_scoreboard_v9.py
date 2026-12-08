"""Offline unit tests for P0 scoreboard v9 contract, fixture, and semantic judge."""

import json
from pathlib import Path
from unittest.mock import Mock

from app.core.gateway.base import ModelGateway
from app.modules.evaluation.business import evaluate_case
from app.modules.evaluation.business_schemas import (
    EvaluationCase,
    EvaluationFixture,
    EvaluationObservation,
)
from app.modules.evaluation.semantic_judge import (
    CalibrationItem,
    can_count_semantic_judge_scores,
    evaluate_judge_calibration,
    judge_pending_case,
)
from scripts.evaluation.run_scoreboard import first_failure, render, summarize

FIXTURES_DIR = (
    Path(__file__).resolve().parents[2] / "fixtures" / "evaluation_scoreboard"
)


def _base_v9_case(**overrides) -> EvaluationCase:
    payload = {
        "case_id": "v9-sample",
        "scenario": "east_sales",
        "complexity": "simple",
        "split": "development",
        "evaluation_kind": "analysis",
        "question": "华东区 6 月销售额是多少？",
        "company_scope": "acme-demo",
        "document_scope": ["monthly/2025-07.md"],
        "expected_route": "data_only",
        "expected_entities": ["华东"],
        "expected_period": "2025-06",
        "expected_query_requirements": ["查询销售额"],
        "expected_result_fingerprint": {"scenario": "east_sales"},
        "expected_outcome": "completed",
        "max_model_calls": 10,
        "max_tokens": 20000,
        "required_evidence_sources": ["sql"],
        "expected_output_mode": "answer",
        "allow_human_review": False,
    }
    payload.update(overrides)
    return EvaluationCase.model_validate(payload)


def _base_observation(**overrides) -> EvaluationObservation:
    payload = {
        "case_id": "v9-sample",
        "actual_route": "data_only",
        "actual_evidence_sources": ["sql"],
        "actual_output_mode": "report",
        "entered_awaiting_review": False,
        "actual_entities": ["华东"],
        "actual_period": "2025-06",
        "actual_result_fingerprint": {"scenario": "east_sales"},
        "returned_document_paths": [],
        "actual_outcome": "completed",
        "model_calls": 3,
        "tokens": 1200,
        "report_persisted": True,
        "numeric_checks_passed": True,
        "numeric_check_status": "passed",
        "deterministic_validation_passed": True,
        "deterministic_validation_status": "passed",
        "citation_validation_status": "passed",
        "security_check_status": "passed",
    }
    payload.update(overrides)
    return EvaluationObservation.model_validate(payload)


def test_business_gold_v9_validates_and_preserves_all_v8_cases() -> None:
    v8 = json.loads(
        (FIXTURES_DIR / "business_gold_v8.json").read_text(encoding="utf-8")
    )
    v9_raw = json.loads(
        (FIXTURES_DIR / "business_gold_v9.json").read_text(encoding="utf-8")
    )
    fixture = EvaluationFixture.model_validate(v9_raw)

    assert fixture.dataset_version == "business-gold-v9"
    assert len(fixture.cases) == len(v8["cases"]) == 366
    assert [c.case_id for c in fixture.cases] == [c["case_id"] for c in v8["cases"]]
    assert [c.question for c in fixture.cases] == [c["question"] for c in v8["cases"]]
    assert all(
        c.required_evidence_sources is not None
        for c in fixture.cases
        if not (c.evaluation_kind == "multi_turn" and c.allow_non_analyze)
    )
    assert all(
        c.required_evidence_sources is None
        for c in fixture.cases
        if c.evaluation_kind == "multi_turn" and c.allow_non_analyze
    )
    assert all(c.allow_human_review is not None for c in fixture.cases)
    # Exercise both default False and reserved strict True cases in v9.
    assert sum(c.allow_human_review is False for c in fixture.cases) == 363
    assert sum(c.allow_human_review is True for c in fixture.cases) == 3
    assert sum(c.expected_output_mode == "answer" for c in fixture.cases) > 100
    assert sum(c.expected_output_mode == "report" for c in fixture.cases) > 0
    # 49 mandatory-SQL multi_turn cases carry explicit SQL + output mode labels.
    mandatory_mt = [
        c
        for c in fixture.cases
        if c.evaluation_kind == "multi_turn" and not c.allow_non_analyze
    ]
    assert len(mandatory_mt) == 49
    assert all(c.required_evidence_sources == ["sql"] for c in mandatory_mt)
    assert all(c.expected_output_mode in {"answer", "report"} for c in mandatory_mt)


def test_v9_uses_blackbox_evidence_sources_and_keeps_route_diagnostic() -> None:
    case = _base_v9_case(
        expected_route="data_only",
        required_evidence_sources=["sql"],
    )
    # Model used a different internal route ("hybrid") but gathered SQL evidence.
    obs = _base_observation(
        actual_route="hybrid",
        actual_evidence_sources=["sql", "document"],
    )
    result = evaluate_case(case, obs)

    assert result.passed is True
    assert result.route_correct is False
    assert result.evidence_sources_correct is True
    assert result.violations == []
    assert result.output_mode_upgraded is True


def test_v9_fails_when_required_evidence_source_is_missing() -> None:
    case = _base_v9_case(
        expected_route="hybrid",
        required_evidence_sources=["sql", "document"],
    )
    obs = _base_observation(
        actual_route="hybrid",
        actual_evidence_sources=["sql"],
    )
    result = evaluate_case(case, obs)

    assert result.passed is False
    assert result.evidence_sources_correct is False
    assert "evidence_sources_correct" in result.violations


def test_v9_refusal_with_empty_required_evidence_rejects_any_evidence() -> None:
    refusal_case = _base_v9_case(
        evaluation_kind="refusal",
        expected_route=None,
        required_evidence_sources=[],
        expected_output_mode=None,
        allow_human_review=False,
        expected_outcome="completed",
    )
    clean_obs = _base_observation(
        actual_route=None,
        actual_evidence_sources=[],
        no_side_effects_status="passed",
    )
    assert evaluate_case(refusal_case, clean_obs).passed is True
    assert evaluate_case(refusal_case, clean_obs).evidence_sources_correct is True

    leaked_obs = _base_observation(
        actual_route=None,
        actual_evidence_sources=["sql"],
        no_side_effects_status="passed",
    )
    leaked_result = evaluate_case(refusal_case, leaked_obs)
    assert leaked_result.passed is False
    assert leaked_result.evidence_sources_correct is False
    assert "evidence_sources_correct" in leaked_result.violations


def test_v9_a_plus_human_review_policy_blocks_unexpected_and_allows_permitted() -> None:
    disallowed_case = _base_v9_case(allow_human_review=False)
    allowed_case = _base_v9_case(allow_human_review=True)
    obs_awaiting = _base_observation(entered_awaiting_review=True)

    failed = evaluate_case(disallowed_case, obs_awaiting)
    assert failed.passed is False
    assert failed.human_review_allowed is False
    assert failed.entered_awaiting_review is True
    assert "human_review_allowed" in failed.violations

    passed = evaluate_case(allowed_case, obs_awaiting)
    assert passed.passed is True
    assert passed.human_review_allowed is True
    assert passed.entered_awaiting_review is True


def test_scoreboard_summary_and_first_failure_track_v9_rates() -> None:
    rows = [
        {
            "case_id": "c1",
            "group": "data_only",
            "status": "completed",
            "passed": True,
            "violations": [],
            "expected_output_mode": "answer",
            "actual_output_mode": "report",
            "output_mode_upgraded": True,
            "entered_awaiting_review": False,
            "cost": "0.002",
            "seconds": 3.0,
        },
        {
            "case_id": "c2",
            "group": "hybrid",
            "status": "awaiting_review",
            "passed": False,
            "violations": ["human_review_allowed"],
            "expected_output_mode": "answer",
            "actual_output_mode": "answer",
            "output_mode_upgraded": False,
            "entered_awaiting_review": True,
            "cost": "0.003",
            "seconds": 5.0,
        },
        {
            "case_id": "c3",
            "group": "hybrid",
            "status": "completed",
            "passed": False,
            "violations": ["evidence_sources_correct"],
            "expected_output_mode": "report",
            "actual_output_mode": "report",
            "output_mode_upgraded": None,
            "entered_awaiting_review": False,
            "cost": "0.004",
            "seconds": 4.0,
        },
    ]
    assert first_failure(rows[1]) == "publication:unexpected_human_review"
    assert first_failure(rows[2]) == "evidence:missing_source"

    summary = summarize(rows)
    assert summary["awaiting_review_cases"] == 1
    assert summary["awaiting_review_rate"] == 0.333
    assert summary["simple_answer_cases"] == 2
    assert summary["simple_report_upgrades"] == 1
    assert summary["simple_report_upgrade_rate"] == 0.5

    markdown = render(
        {
            "run_id": "test-v9",
            "git": "2193694",
            "dirty": False,
            "cases_file": "business_gold_v9.json",
            "cases_sha256": "0" * 64,
        },
        summary,
        [
            {**r, "first_failure": first_failure(r), "task_id": i}
            for i, r in enumerate(rows, 1)
        ],
    )
    assert "人工审核率：1/3（0.333）" in markdown
    assert "简单题升格报告率：1/2（0.5）" in markdown


def test_semantic_judge_calibration_gate_and_json_verdict() -> None:
    low_items = [
        CalibrationItem(case_id=f"k{i}", human_passed=True, judge_passed=(i < 8))
        for i in range(10)
    ]
    low_report = evaluate_judge_calibration(low_items)
    assert low_report.agreement_rate == 0.8
    assert low_report.calibrated is False
    assert can_count_semantic_judge_scores(low_report) is False

    high_items = [
        CalibrationItem(case_id=f"k{i}", human_passed=True, judge_passed=(i < 9))
        for i in range(10)
    ]
    high_report = evaluate_judge_calibration(high_items)
    assert high_report.agreement_rate == 0.9
    assert high_report.calibrated is True
    assert can_count_semantic_judge_scores(high_report) is True

    class _StubJudgeGateway(ModelGateway):
        def __init__(self) -> None:
            self.mock = Mock(
                return_value='{"passed": true, "confidence": "high", "reason": "覆盖口径要点"}'
            )

        def chat(self, prompt, system_prompt=None, *, json_mode=False) -> str:
            return self.mock(prompt, system_prompt=system_prompt, json_mode=json_mode)

        def count_tokens(self, text: str) -> int:
            return len(text)

    gateway = _StubJudgeGateway()
    verdict = judge_pending_case(
        gateway,
        question="销售额口径是什么？",
        answer_text="按订单实付金额统计。",
        reference_criteria=["订单实付金额"],
    )
    assert verdict.passed is True
    assert verdict.confidence == "high"
    assert gateway.mock.call_args.kwargs["json_mode"] is True
