"""T14: name, in the report's limitations, the labelled data a report used."""

from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError


def evidence_sql(data_result: Any) -> list[str]:
    """The SQL behind the answer, also when it is "no such records" (#361)."""
    result = data_result if isinstance(data_result, dict) else {}
    items = list(result.get("evidence") or [])
    if result.get("error_code") == "no_matching_records":
        items += [result.get("candidate"), *(result.get("other_candidates") or [])]
    return [
        item["sql"]
        for item in items
        if isinstance(item, dict) and isinstance(item.get("sql"), str)
    ]


def tables_read(sql_texts: list[str]) -> set[str]:
    tables: set[str] = set()
    for text in sql_texts:
        try:
            tables |= {
                table.name for table in sqlglot.parse_one(text).find_all(exp.Table)
            }
        except ParseError:
            continue  # validated SQL parses; an unparsable one names no table
    return tables


def suspected_limitations(
    marks: list[dict[str, Any]], sql_texts: list[str]
) -> list[dict[str, str]]:
    """One limitation per labelled cell whose table the evidence SQL read."""
    used = tables_read(sql_texts)
    return [
        {
            "code": "suspected_data",
            "message": (
                f"{mark['table']} 表 {mark['key_column']}={mark['key_value']} 的 "
                f"{mark['column']} 被标记为疑似错误（{mark['note']}），尚未确认；"
                "涉及它的数字仅供参考。"
            ),
            "next_step": "请数据负责人核实该值；确认有误后可走数据修正流程更正。",
        }
        for mark in marks
        if mark.get("table") in used
    ]
