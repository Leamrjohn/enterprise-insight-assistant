"""Decision 59: the final error is the event that stopped the loop, not an
earlier failure the model already moved past."""

import pytest
from app.modules.analysis.tool_protocol import ToolOutput
from tests.unit.analysis.test_tool_calling_data_agent import (
    SQL,
    _agent,
    _input,
    _run_sql,
    _Scripted,
    _SqlTool,
)

REJECTED = ToolOutput(
    success=False,
    error="经营数据查询暂时无法完成。",
    error_code="business_db_execution_failed",
    model_feedback='invalid input syntax for type date: "2025-08"',
)


class _RejectsThenCrashes(_SqlTool):
    def execute(self, input):
        if self.outputs:
            return super().execute(input)
        raise RuntimeError("driver crashed")


def _repaired_then(stopping_tool):
    gateway = _Scripted([_run_sql(), _run_sql("c2", sql=SQL + " WHERE 1=1")])
    return _agent(gateway, stopping_tool).run(_input())


def test_a_crash_after_a_repaired_rejection_reports_the_crash() -> None:
    output = _repaired_then(_RejectsThenCrashes([REJECTED]))

    assert output.success is False
    trace = output.attempts["tool_loop"]["trace"]
    assert trace[0]["error_code"] == "business_db_execution_failed"  # history kept
    assert output.error_code == trace[-1]["error_code"] == "tool_handler_failed"
    assert "2025-08" not in (output.error or "")


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("tool_budget_exhausted", "用完"),
        ("tool_current_authorization_denied", "无权"),
    ],
)
def test_a_tool_stop_keeps_its_own_code_and_reason(code, error) -> None:
    stop = ToolOutput(success=False, error=error, error_code=code)
    output = _repaired_then(_SqlTool([REJECTED, stop]))

    assert output.error_code == code
    assert output.error == error
