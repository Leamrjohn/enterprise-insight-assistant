"""W2-5: a report no longer states its own status; older ones still open."""

import copy
from typing import Any

import pytest
from app.core.exceptions import StructuredOutputError
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import FinalAnalysisReport
from pydantic import ValidationError

GAP = {"code": "data_empty", "message": "无数据。", "next_step": "重试。"}
NOTE = {"code": "assumption", "message": "按自然月。", "next_step": "可改。"}


def _content(*limitations: dict, facts: bool = True) -> dict[str, Any]:
    return {
        "executive_summary": "结论。",
        "confirmed_facts": [
            {"fact_id": "f", "statement": "销售下降。", "data_evidence_ids": ["d"]}
        ]
        if facts
        else [],
        "data_evidence": [{"evidence_id": "d", "purpose": "销售"}],
        "limitations": list(limitations),
    }


@pytest.mark.parametrize(
    ("content", "complete"),
    [
        (_content(), True),
        (_content(NOTE), True),
        (_content(GAP), False),
        (_content(GAP, facts=False), False),
    ],
)
def test_completeness_follows_from_the_content(content, complete) -> None:
    report = FinalAnalysisReport.model_validate(content)
    assert report.complete is complete
    assert report.schema_version == "1.3"
    assert "status" not in report.model_dump() and "complete" not in report.model_dump()


def test_a_report_without_an_answer_says_why() -> None:
    with pytest.raises(ValidationError, match="没有结论的报告必须说明原因"):
        FinalAnalysisReport.model_validate(_content(NOTE, facts=False))


def test_a_new_report_may_not_state_a_status() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        FinalAnalysisReport.model_validate({**_content(), "status": "completed"})


@pytest.mark.parametrize("version", ["1.0", "1.1", "1.2"])
@pytest.mark.parametrize(
    ("status", "content"),
    [
        ("completed", _content(NOTE)),
        ("partial", _content(GAP)),
        ("failed", _content(GAP, facts=False)),
    ],
)
def test_an_older_report_opens_and_is_rewritten_without_its_status(
    version, status, content
) -> None:
    stored = {**content, "schema_version": version, "status": status}
    before = copy.deepcopy(stored)
    report = FinalAnalysisReport.model_validate(stored)
    assert stored == before  # it belongs to the task or the checkpoint
    assert report.complete is (status == "completed")
    rewritten = report.model_dump(mode="json")
    assert "status" not in rewritten and rewritten["schema_version"] == "1.3"
    assert FinalAnalysisReport.model_validate(rewritten) == report
    assert FinalAnalysisReport.model_validate(report) is report


@pytest.mark.parametrize(
    ("status", "content", "reason"),
    [
        ("completed", _content(GAP), "completed 状态不能包含限制"),
        ("partial", _content(NOTE), "partial 状态必须说明"),
        ("failed", _content(GAP), "failed 状态不能包含分析结论"),
        ("failed", _content(facts=False), "没有结论的报告必须说明原因"),
        ("done", _content(), "缺少有效的 status"),
        (None, _content(), "缺少有效的 status"),
    ],
)
def test_an_older_report_that_contradicts_itself_is_still_refused(
    status, content, reason
) -> None:
    with pytest.raises(ValidationError, match=reason):
        FinalAnalysisReport.model_validate(
            {**content, "schema_version": "1.2", "status": status}
        )


@pytest.mark.parametrize(
    ("data_result", "route", "status"),
    [
        ({"status": "ready"}, "data_only", "completed"),
        ({"status": "ready"}, "hybrid", "partial"),
        ({"status": "failed", "rows": []}, "hybrid", "failed"),
    ],
)
def test_the_review_model_reads_the_same_word_as_before(
    data_result, route, status
) -> None:
    seen: list[dict] = []

    class Reviewer:
        def review_evidence(self, **kwargs: Any) -> None:
            seen.append(kwargs["report"])
            raise StructuredOutputError("the review itself does not matter here")

    evidence = {
        "purpose": "销售额",
        "sql": "SELECT 1",
        "columns": ["sales"],
        "rows": [[100]],
    }
    agent = ReviewerAgent(semantic_reviewer=Reviewer())  # type: ignore[arg-type]
    agent.run(
        AgentInput(
            question="销售额是多少？",
            user_id=7,
            context={
                "semantic_review_enabled": True,
                "plan": {"route": route},
                "data_result": {**data_result, "evidence": [evidence | data_result]},
                "knowledge_result": {"status": "not_run"},
            },
        )
    )
    assert [report["status"] for report in seen] == [status]
