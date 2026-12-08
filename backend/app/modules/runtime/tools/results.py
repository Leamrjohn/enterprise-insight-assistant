"""T8: a big tool result stays with the loop; the model gets a handle and a summary.

The store lives inside one run_tool_loop call and nowhere else, so a handle
from another loop run, task or company is simply not found: there is nothing
to look up across tasks.  The loop is not checkpointed mid-way (a crash reruns
the whole node), so handles never need to outlive it, and no table is needed
(design 01_tool_platform.md planned task_tool_results; user decision 2026-11-29).
Report evidence never comes from here: each node keeps its own full rows.
"""

from __future__ import annotations

import json
from typing import Any

from app.modules.runtime.tools.definition import ModelText, ToolDefinition
from pydantic import BaseModel, ConfigDict, Field

READ_LIMIT_MAX = 50
TEXT_PIECE_CHARS = 400
PREVIEW_ITEMS = 3
_SUMMARY_KEYS = (
    "evidence_id",
    "columns",
    "total_rows",
    "truncated",
    "statistics",
    "write_operation_id",
)


def _append_unique(items: list[Any], value: Any) -> None:
    if value not in items:
        items.append(value)


def _collect_refs(
    value: Any,
    *,
    evidence_ids: list[str],
    chunk_ids: list[int],
    fact_ids: list[str],
    write_ids: list[int | str],
    result_ids: list[str],
) -> None:
    if isinstance(value, dict):
        eid = value.get("evidence_id")
        if isinstance(eid, str) and eid:
            _append_unique(evidence_ids, eid)
        eids = value.get("evidence_ids")
        if isinstance(eids, list):
            for item in eids:
                if isinstance(item, str) and item:
                    _append_unique(evidence_ids, item)
        cid = value.get("chunk_id")
        if isinstance(cid, int) and not isinstance(cid, bool):
            _append_unique(chunk_ids, cid)
        cids = value.get("chunk_ids")
        if isinstance(cids, list):
            for item in cids:
                if isinstance(item, int) and not isinstance(item, bool):
                    _append_unique(chunk_ids, item)
        fid = value.get("fact_id")
        if isinstance(fid, str) and fid:
            _append_unique(fact_ids, fid)
        fids = value.get("fact_ids")
        if isinstance(fids, list):
            for item in fids:
                if isinstance(item, str) and item:
                    _append_unique(fact_ids, item)
        wid = value.get("write_operation_id")
        if isinstance(wid, (int, str)) and not isinstance(wid, bool) and wid != "":
            _append_unique(write_ids, wid)
        rid = value.get("result_id")
        if isinstance(rid, str) and rid:
            _append_unique(result_ids, rid)
        for nested_key in ("evidences", "facts", "result", "items"):
            if nested_key in value:
                _collect_refs(
                    value[nested_key],
                    evidence_ids=evidence_ids,
                    chunk_ids=chunk_ids,
                    fact_ids=fact_ids,
                    write_ids=write_ids,
                    result_ids=result_ids,
                )
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                _collect_refs(
                    item,
                    evidence_ids=evidence_ids,
                    chunk_ids=chunk_ids,
                    fact_ids=fact_ids,
                    write_ids=write_ids,
                    result_ids=result_ids,
                )


def extract_evidence_refs(content: Any) -> dict[str, Any]:
    """Deterministically pull evidence, chunk, fact and write IDs from a tool payload."""
    evidence_ids: list[str] = []
    chunk_ids: list[int] = []
    fact_ids: list[str] = []
    write_ids: list[int | str] = []
    result_ids: list[str] = []
    _collect_refs(
        content,
        evidence_ids=evidence_ids,
        chunk_ids=chunk_ids,
        fact_ids=fact_ids,
        write_ids=write_ids,
        result_ids=result_ids,
    )
    refs: dict[str, Any] = {}
    if len(evidence_ids) == 1:
        refs["evidence_id"] = evidence_ids[0]
    elif evidence_ids:
        refs["evidence_ids"] = evidence_ids
    if chunk_ids:
        refs["chunk_ids"] = chunk_ids
    if fact_ids:
        refs["fact_ids"] = fact_ids
    if len(write_ids) == 1:
        refs["write_operation_id"] = write_ids[0]
    elif write_ids:
        refs["write_operation_ids"] = write_ids
    if len(result_ids) == 1:
        refs["result_id"] = result_ids[0]
    elif result_ids:
        refs["result_ids"] = result_ids
    return refs


def evidence_id_tags(content: Any) -> frozenset[str]:
    """Canonical set of business evidence IDs that condensation must never drop."""
    evidence_ids: list[str] = []
    chunk_ids: list[int] = []
    fact_ids: list[str] = []
    write_ids: list[int | str] = []
    result_ids: list[str] = []
    _collect_refs(
        content,
        evidence_ids=evidence_ids,
        chunk_ids=chunk_ids,
        fact_ids=fact_ids,
        write_ids=write_ids,
        result_ids=result_ids,
    )
    tags: set[str] = set()
    tags.update(f"evidence:{eid}" for eid in evidence_ids)
    tags.update(f"chunk:{cid}" for cid in chunk_ids)
    tags.update(f"fact:{fid}" for fid in fact_ids)
    tags.update(f"write:{wid}" for wid in write_ids)
    return frozenset(tags)


class ReadResultArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_id: str = Field(pattern=r"^R[0-9]+$", description="句柄编号，如 R1")
    offset: int = Field(default=0, ge=0, description="从第几项开始，从 0 数")
    limit: int = Field(default=20, ge=1, le=READ_LIMIT_MAX, description="读几项")


READ_RESULT = ToolDefinition(
    name="read_result",
    contract_version="read_result/v1",
    input_model=ReadResultArgs,
    kind="capability",  # reads this loop's own results; no tool runs
    model_text=ModelText(
        purpose="分页读取之前某次工具调用的大结果。结果太大时对话里只留句柄编号和摘要。",
        when_to_use="摘要不够回答问题、需要看句柄里更多内容时。",
        when_not_to_use="摘要已经够用时；不要一页一页读完全部内容。",
        example={"result_id": "R1", "offset": 0, "limit": 20},
        common_errors=("句柄编号不是本次对话里给出的", "offset 超过总项数"),
    ),
)


def _items(content: Any) -> list:
    """What to page through: the rows/evidences when present, otherwise text pieces."""
    if isinstance(content, dict):
        for key in ("rows", "evidences", "result"):
            value = content.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict) and isinstance(value.get("rows"), list):
                return value["rows"]
    text = json.dumps(content, ensure_ascii=False)
    return [
        text[start : start + TEXT_PIECE_CHARS]
        for start in range(0, len(text), TEXT_PIECE_CHARS)
    ]


class ToolResultStore:
    """One loop run's big results, keyed R1, R2, … in the order they arrived."""

    def __init__(self) -> None:
        self._items: dict[str, list] = {}

    def __len__(self) -> int:
        return len(self._items)

    def put(self, tool: str, content: Any) -> dict:
        """Keep the content; return the handle the model sees in its place."""
        result_id = f"R{len(self._items) + 1}"
        items = _items(content)
        self._items[result_id] = items
        handle: dict = {
            "result_id": result_id,
            "tool": tool,
            "total_items": len(items),
            "preview": items[:PREVIEW_ITEMS],
            "note": "结果较大，已移出对话。需要更多内容时用 read_result 分页读取。",
        }
        if isinstance(content, dict):
            for key in _SUMMARY_KEYS:
                if key in content:
                    handle[key] = content[key]
        for key, value in extract_evidence_refs(content).items():
            if key != "result_id" and key not in handle:
                handle[key] = value
        return handle

    def read(self, args: ReadResultArgs) -> tuple[dict, str | None]:
        """One page, or an error the model can repair: (content, error_code)."""
        items = self._items.get(args.result_id)
        if items is None:
            return (
                {"error": "没有这个句柄。", "available": sorted(self._items)},
                "result_unknown",
            )
        if args.offset >= len(items) and items:
            return (
                {"error": "offset 超过总项数。", "total_items": len(items)},
                "result_offset_out_of_range",
            )
        page = items[args.offset : args.offset + args.limit]
        return (
            {
                "result_id": args.result_id,
                "offset": args.offset,
                "items": page,
                "total_items": len(items),
                "has_more": args.offset + len(page) < len(items),
            },
            None,
        )
