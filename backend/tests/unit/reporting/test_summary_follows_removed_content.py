"""M7: a summary retold after facts or findings were removed says nothing is left,
never "已确认…" about content the report no longer holds."""

from app.modules.reporting.reviewer_agent import _resummarized
from app.modules.reporting.schemas import FinalAnalysisReport


def test_a_report_emptied_by_review_no_longer_claims_confirmed_content():
    emptied = FinalAnalysisReport(
        executive_summary="已确认可引用的文档事实；未将其扩大为未经证实的因果结论。",
    )

    summary = _resummarized(emptied).executive_summary

    assert "已确认" not in summary
    assert summary == "未获得可确认的证据，无法形成答案。"
