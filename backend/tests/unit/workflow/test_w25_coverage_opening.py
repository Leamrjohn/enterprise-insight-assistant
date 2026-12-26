"""W2-5 / #294: the report opens with which sources it used, and names any missing source."""

from types import SimpleNamespace

import pytest
from app.core.config.flags import FeatureFlags
from app.core.gateway import factory as gateway_factory
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.workflow import tasks as analysis_tasks
from app.modules.workflow.lifecycle.coverage import (
    with_coverage_limitations,
    with_coverage_opening,
    without_coverage_opening,
)
from app.modules.workflow.lifecycle.publication import decide_completion
from tests.unit.workflow.test_w12_coverage import REPORT
from tests.unit.workflow.test_worker_terminal_result import (
    FakeDb,
    FakeTaskRecord,
    _save,
)

GAP = {"code": "data_empty", "message": "无数据。", "next_step": "重试。"}
FACTS_ONLY = {
    **REPORT.model_dump(mode="json"),
    "document_findings": [],
    "document_citations": [],
}
DOCS_ONLY = {
    **REPORT.model_dump(mode="json"),
    "confirmed_facts": [],
    "data_evidence": [],
}
EMPTY = {**FACTS_ONLY, "confirmed_facts": [], "data_evidence": []}
READY = {"status": "ready"}
NO_ROWS = {"status": "insufficient_evidence", "error_code": "no_matching_records"}
DOWN = {"status": "failed", "error_code": "rag_search_unavailable"}


@pytest.fixture(autouse=True)
def _block_model_gateway(monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("coverage opening must never call a model gateway")

    monkeypatch.setattr(gateway_factory, "_build_provider_gateway", forbidden)
    monkeypatch.setattr(gateway_factory, "get_model_gateway", forbidden)


def _points(**statuses: str) -> list[dict]:
    return [{"source": s, "status": v} for s, v in statuses.items()]


def _saved(
    monkeypatch,
    report: dict,
    *,
    enabled: bool | None = None,
    route: str = "hybrid",
    data: dict = READY,
    knowledge: dict = READY,
    review_status: str = "complete",
    reason: str | None = None,
    policy: tuple[str, str] = ("auto", "auto"),
    points: list[dict] | None = None,
) -> dict:
    flag = (
        FeatureFlags().report_coverage_opening_enabled if enabled is None else enabled
    )
    monkeypatch.setattr(
        analysis_tasks,
        "runtime_settings",
        lambda: SimpleNamespace(report_coverage_opening_enabled=flag),
    )
    monkeypatch.setattr(analysis_tasks, "persist_report_memory", lambda *_a, **_k: None)
    monkeypatch.setattr(analysis_tasks, "create_review_request", lambda *_a, **_k: None)
    monkeypatch.setattr(
        analysis_tasks, "_frozen_allowed_chunk_ids", lambda *_a, **_k: {1}
    )
    record = FakeTaskRecord()
    record.company_id = 3
    _save(
        FakeDb(),
        record,
        {
            "plan": {"action": "analyze", "route": route},
            "final_answer": "回答。",
            "data_result": data,
            "knowledge_result": knowledge,
            "points": points,
            "terminal_result": {"outcome": "completed", "reason": reason},
            "review_result": {"review_status": review_status, "report": dict(report)},
        },
        monkeypatch,
        output_settings=policy,
    )
    assert record.result_data is not None
    return record.result_data


BOTH = REPORT.model_dump(mode="json")


def test_the_switch_is_enabled_by_default(monkeypatch) -> None:
    assert FeatureFlags.model_fields["report_coverage_opening_enabled"].default is True
    saved = _saved(monkeypatch, BOTH)
    assert (
        saved["report"]["executive_summary"]
        == "本次用到的来源：经营数据、公司资料。\n结论。"
    )


@pytest.mark.parametrize(
    ("report", "case", "expected_summary", "kind"),
    [
        (
            BOTH,
            {},
            "本次用到的来源：经营数据、公司资料。\n结论。",
            "full_answer",
        ),
        (
            FACTS_ONLY,
            {"route": "data_only"},
            "本次用到的来源：经营数据。\n结论。",
            "full_answer",
        ),
        (
            DOCS_ONLY,
            {"route": "knowledge_only"},
            "本次用到的来源：公司资料。\n结论。",
            "full_answer",
        ),
        # The documents were found but dropped, and nothing in the report said so.
        (
            FACTS_ONLY,
            {},
            "本次用到的来源：经营数据。\n结论。",
            "partial_answer",
        ),
        (
            BOTH,
            {"reason": "model_budget_exhausted"},
            "本次用到的来源：经营数据、公司资料。\n结论。",
            "partial_answer",
        ),
        # No source contributed evidence to the report: do not claim any source was used.
        (
            {**EMPTY, "limitations": [GAP]},
            {"route": "data_only", "data": NO_ROWS},
            "结论。",
            "confirmed_none",
        ),
        (
            {**EMPTY, "limitations": [GAP]},
            {"data": NO_ROWS, "knowledge": DOWN},
            "结论。",
            "confirmed_none",
        ),
        (
            {**EMPTY, "limitations": [GAP]},
            {"route": "data_only"},
            "结论。",
            "cannot_answer",
        ),
    ],
)
def test_the_saved_report_opens_with_its_used_sources(
    monkeypatch, report, case, expected_summary, kind
) -> None:
    saved = _saved(monkeypatch, report, **case)
    summary = saved["report"]["executive_summary"]
    assert summary == expected_summary
    assert "已完整回答" not in summary
    assert "本次只回答了一部分" not in summary
    assert saved["answer_result"]["kind"] == kind


def test_an_unstated_missing_source_still_adds_coverage_gap(monkeypatch) -> None:
    saved = _saved(monkeypatch, FACTS_ONLY)
    assert [item["code"] for item in saved["report"]["limitations"]] == ["coverage_gap"]
    assert saved["answer_result"]["kind"] == "partial_answer"


def test_a_source_that_fell_short_is_named_once() -> None:
    report = FinalAnalysisReport.model_validate({**FACTS_ONLY, "limitations": [GAP]})
    points = _points(data="insufficient", knowledge="unavailable")
    named = with_coverage_limitations(report, points)
    assert [item.code for item in named.limitations] == ["data_empty", "coverage_gap"]
    assert "公司资料" in named.limitations[1].message
    covered = with_coverage_limitations(
        report, _points(data="evidence", knowledge="confirmed_none")
    )
    assert covered.limitations == report.limitations


def test_nothing_changes_while_the_switch_is_off(monkeypatch) -> None:
    saved = _saved(monkeypatch, FACTS_ONLY, enabled=False)
    assert saved["report"]["executive_summary"] == "结论。"
    assert saved["report"]["limitations"] == []
    assert saved["answer_result"]["kind"] == "full_answer"


def test_coverage_that_was_not_computed_adds_no_opening(monkeypatch) -> None:
    looped = {**READY, "attempts": {"action_loop": {}}}
    saved = _saved(monkeypatch, BOTH, data=looped)
    assert saved["report"]["executive_summary"] == "结论。"

    def broken(**_kwargs):
        raise RuntimeError("coverage")

    monkeypatch.setattr(analysis_tasks, "coverage_points", broken)
    saved = _saved(monkeypatch, BOTH)
    assert saved["report"]["executive_summary"] == "结论。"
    assert saved["answer_result"]["kind"] == "full_answer"


@pytest.mark.parametrize(
    ("report", "case", "expected_summary"),
    [
        (BOTH, {}, "本次用到的来源：经营数据、公司资料。\n结论。"),
        (
            BOTH,
            {"review_status": "partial"},
            "本次用到的来源：经营数据、公司资料。\n结论。",
        ),
        (
            BOTH,
            {"reason": "task_deadline_exceeded"},
            "本次用到的来源：经营数据、公司资料。\n结论。",
        ),
        (FACTS_ONLY, {}, "本次用到的来源：经营数据。\n结论。"),
    ],
)
def test_a_held_draft_lists_only_used_sources(
    monkeypatch, report, case, expected_summary
) -> None:
    saved = _saved(monkeypatch, report, policy=("report", "strict"), **case)
    assert "report" not in saved and saved["answer_result"] is None
    assert saved["report_draft"]["executive_summary"] == expected_summary


def test_report_search_sees_past_the_opening() -> None:
    duplicate_points = [
        {"position": 1, "source": "data", "status": "evidence"},
        {"position": 2, "source": "data", "status": "evidence"},
        {"position": 2, "source": "knowledge", "status": "evidence"},
    ]
    opened = with_coverage_opening(REPORT, duplicate_points)
    assert opened.executive_summary == "本次用到的来源：经营数据、公司资料。\n结论。"
    assert with_coverage_opening(opened, duplicate_points) == opened
    assert without_coverage_opening(opened.executive_summary) == "结论。"
    single = with_coverage_opening(REPORT, _points(data="evidence"))
    assert without_coverage_opening(single.executive_summary) == "结论。"
    for plain in (
        "本次没有得到答案，因为数据缺失。",
        "本次用到的来源包括外部统计数据。\n结论。",
    ):
        assert without_coverage_opening(plain) == plain


@pytest.mark.parametrize(
    ("review_status", "status"),
    [("failed", "incomplete"), ("partial", "awaiting_review")],
)
def test_only_a_report_of_two_failed_sources_skips_the_strict_review(
    review_status, status
) -> None:
    decision = decide_completion(
        final_answer="x",
        terminal_outcome="completed",
        review_status=review_status,
        report=FinalAnalysisReport.model_validate({**EMPTY, "limitations": [GAP]}),
        company_id=1,
        review_policy="strict",
        render_mode="report",
    )
    assert decision.task_status == status
