"""N-3: a result cut by a system cap says so; a whole result does not."""

import pytest
from app.modules.analysis.data import sql_tool
from app.modules.analysis.tool_protocol import ToolInput
from app.modules.reporting.composer import compose_report


def _query(monkeypatch, row_count):
    def run(sql, *, max_rows, **_k):
        assert max_rows == sql_tool.MAX_ROWS + 1
        return ["n"], [[i] for i in range(min(row_count, max_rows))]

    monkeypatch.setattr(sql_tool, "execute_readonly_sql", run)
    return sql_tool.SQLTool().execute(ToolInput(parameters={"sql": "select n"}))


@pytest.mark.parametrize(("rows", "cut"), [(1001, True), (1000, False), (10, False)])
def test_the_tool_flags_only_a_real_cut(monkeypatch, rows, cut):
    out = _query(monkeypatch, rows)
    assert len(out.data["rows"]) == min(rows, sql_tool.MAX_ROWS)
    assert bool(out.data.get("truncated")) is cut


def _report(evidence):
    return compose_report(
        data_result={"status": "ready", "evidence": [evidence]},
        knowledge_result={},
        route="data_only",
    )


def test_a_cut_result_is_partial_and_says_so():
    report = _report(
        {"purpose": "排名", "columns": ["n"], "rows": [[1]], "truncated": True}
    )
    assert report.status == "partial"
    assert "data_rows_truncated" in {item.code for item in report.limitations}


@pytest.mark.parametrize(("count", "noted"), [(10, False), (25, True)])
def test_a_whole_result_is_completed_and_notes_unlisted_rows(count, noted):
    report = _report(
        {"purpose": "排名", "columns": ["n"], "rows": [[i] for i in range(count)]}
    )
    assert report.status == "completed"
    assert ("facts_first_rows" in {i.code for i in report.limitations}) is noted
