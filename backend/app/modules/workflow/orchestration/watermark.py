"""W3-8 (decisions 19, 61): how far the business data reached when a task read it.

Read before the data, so the date in the report is never later than its figures.
A continued task reuses figures an earlier attempt read; the worker then reads the
watermark again and the report says whether the data changed.  Only the newest date
and the row count are compared: a value edited in place is not noticed.
"""

from typing import Any

from app.modules.analysis.catalog.semantic_catalog import TIME_COLUMNS
from app.modules.analysis.tool_protocol import Toolset
from app.modules.reporting.suspicions import evidence_sql, tables_read
from app.modules.workflow.orchestration.state import WorkflowState

# Two more rounds of two queries and one document search; an extra may not cost those.
CALLS_KEPT = 6


def measure(tools: Toolset) -> dict[str, dict[str, Any]]:
    """Each dated table's newest date and row count; {} when it cannot be read."""
    reply = tools.call("data_watermark", {})
    return reply.data["tables"] if reply.success else {}


def task_watermark(state: WorkflowState, tools: Toolset) -> dict | None:
    """The watermark to keep with this attempt's data; read once per attempt."""
    runtime = state.get("tool_runtime")
    if (
        runtime is None
        or state.get("business_data_source") is None
        or "data_watermark" not in tools.names()  # the tool service is off
    ):
        return None
    known = state.get("data_watermark")
    if known and known["attempt_id"] == runtime.attempt_id:
        return known
    # Kept when empty too: a later attempt must know these figures are not its own.
    return {
        "attempt_id": runtime.attempt_id,
        "tables": measure(tools) if runtime.calls_left() > CALLS_KEPT else {},
    }


def dated_tables(data_result: Any) -> list[str]:
    """The dated tables behind the answer, also when it is "no such records"."""
    result = data_result if isinstance(data_result, dict) else {}
    if result.get("error_code") == "no_matching_records":
        # The action loop may have run several such queries (#272).
        result = {"evidence": result.get("candidates") or [result.get("candidate")]}
    used = tables_read(evidence_sql(result))
    return [table for table in TIME_COLUMNS if table in used]


def _labels(tables: list[str]) -> str:
    return "、".join(TIME_COLUMNS[table][1] for table in tables)


def _as_of(table: str, latest: str | None) -> str:
    column, label = TIME_COLUMNS[table]
    if latest is None:
        return f"{label} 暂无记录"
    # A monthly table dates each row on the 1st, which stands for the whole month.
    return f"{label} {latest[:7] if column == 'month' else latest[:10]}"


def watermark_limitations(
    used: list[str], then: dict[str, dict], now: dict[str, dict] | None
) -> list[dict[str, str]]:
    """The report's notes; ``now`` is None when this attempt read the data itself."""
    notes = []
    if dated := [table for table in used if table in then]:
        dates = "、".join(_as_of(table, then[table]["latest"]) for table in dated)
        notes.append(
            {
                "code": "data_as_of",
                "message": f"经营数据截至（各表最晚的业务日期）：{dates}。",
                "next_step": "更晚的数据入库后，可以重新提问。",
            }
        )
    if now is None:
        return notes
    checked = [table for table in dated if table in now]
    if changed := [table for table in checked if then[table] != now[table]]:
        notes.append(
            {
                "code": "data_changed",
                "message": (
                    f"分析中断后继续时，经营数据已有更新：{_labels(changed)}。"
                    "本报告用的是中断前查到的数字，可能不是最新。"
                ),
                "next_step": "需要最新数字时，请重新提问。",
            }
        )
    if unknown := [table for table in used if table not in checked]:
        notes.append(
            {
                "code": "data_not_rechecked",
                "message": (
                    f"本报告用的是分析中断前查到的数字；{_labels(unknown)}"
                    "数据之后有没有更新，未能确认。"
                ),
                "next_step": "需要最新数字时，请重新提问。",
            }
        )
    return notes
