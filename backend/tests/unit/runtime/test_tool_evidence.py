from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from app.modules.analysis.tool_protocol import ToolOutput
from app.modules.runtime.tool_runtime import ToolRuntime
from app.modules.runtime.tools import catalog
from app.modules.runtime.tools.definition import ModelText
from app.modules.runtime.tools.errors import ErrorClass, classify
from app.modules.runtime.tools.evidence import (
    DOCUMENT_TOOLS,
    EARLIER_RESULT_TOOLS,
    Evidence,
    sources_read,
)
from app.modules.runtime.tools.registry import validate_definitions


class _Named:
    def __init__(self, name: str) -> None:
        self.name = name


SQL_RESULT = {
    "columns": ["region", "revenue", "day"],
    # The driver returns tuples with Decimal and date values.
    "rows": [("华东", Decimal("12.50"), date(2025, 8, 1))],
}
RAG_RESULT = {
    "status": "ready",
    "retrieval_policy_id": "paragraph_jieba_rrf_rerank_v1",
    "degraded": True,
    "evidences": [
        {
            "chunk_id": 7,
            "document_id": 3,
            "content": "坏账准备按账龄计提。",
            "score": 0.82,
            "document_name": "财务制度",
        }
    ],
}


def _with_evidence(name: str, data) -> ToolOutput:
    return ToolRuntime._with_evidence(_Named(name), ToolOutput(success=True, data=data))


def test_sql_result_becomes_one_table_and_keeps_its_data():
    result = _with_evidence("sql_query", SQL_RESULT)

    assert result.success
    assert result.data is SQL_RESULT  # validation never rewrites what agents read
    assert result.evidence == [
        Evidence(
            kind="table",
            source_tool="sql_query",
            columns=["region", "revenue", "day"],
            rows=[["华东", Decimal("12.50"), date(2025, 8, 1)]],
        )
    ]


def test_template_result_becomes_one_table():
    data = {**SQL_RESULT, "query_id": "east_revenue", "parameters": {"region": "华东"}}

    (evidence,) = _with_evidence("template_query", data).evidence or []

    assert (evidence.kind, evidence.source_tool) == ("table", "template_query")


def test_each_rag_passage_becomes_one_document_evidence():
    result = _with_evidence("rag_search", RAG_RESULT)

    assert result.evidence == [
        Evidence(
            kind="document",
            source_tool="rag_search",
            document_id=3,
            chunk_id=7,
            excerpt="坏账准备按账龄计提。",
            score=0.82,
        )
    ]


def test_rag_without_evidence_gives_an_empty_list():
    data = {"status": "insufficient_evidence", "answer": "资料不足", "evidences": []}

    assert _with_evidence("rag_search", data).evidence == []


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("sql_query", {"rows": []}),  # columns missing
        ("sql_query", {"columns": "region", "rows": []}),
        ("rag_search", {"status": "ready"}),  # evidences missing
        ("rag_search", {"status": "unknown", "evidences": []}),
        ("rag_search", None),
    ],
)
def test_a_result_that_breaks_its_contract_becomes_an_infra_failure(name, data):
    result = _with_evidence(name, data)

    assert not result.success
    assert result.error_code == "tool_output_contract_invalid"
    assert classify(result.error_code) is ErrorClass.INFRA


@pytest.mark.parametrize(
    ("name", "data", "kept"),
    [
        ("rag_search", RAG_RESULT, {"document_ids": [3]}),
        ("rag_search", {"evidences": []}, {"document_ids": []}),
        # One passage of an unknown document: what was read is unknown.
        ("rag_search", {"evidences": [{"document_id": 3}, {"chunk_id": 8}]}, {}),
        (
            "doc_list",
            {"documents": [{"document_id": 5}, {"document_id": 4}]},
            {"document_ids": [4, 5]},
        ),
        ("doc_read", {"document_id": 4, "content": "x"}, {"document_ids": [4]}),
        (
            "doc_version_diff",
            {"document_id": 4, "other_document_id": 5},
            {"document_ids": [4, 5]},
        ),
        (
            "report_search",
            {"reports": [{"task_id": 9}, {"task_id": 8}]},
            {"source_task_ids": [8, 9]},
        ),
        ("report_export", {"task_id": 9, "text": "x"}, {"source_task_ids": [9]}),
        (
            "memory_search",
            {"memories": [{"memory_id": 1, "source_task_id": 9}]},
            {"source_task_ids": [9]},
        ),
        ("sql_query", SQL_RESULT, {}),
    ],
)
def test_a_call_keeps_only_the_ids_of_what_was_read(name, data, kept):
    assert sources_read(name, data) == kept


def test_every_read_tool_is_known_to_carry_documents_or_not():
    # A new tool that returns document text must join DOCUMENT_TOOLS (or
    # EARLIER_RESULT_TOOLS) and sources_read; otherwise reports built on it are
    # open to colleagues who may not read the document.
    carries_none = {
        "sql_query",
        "template_query",
        "metric_lookup",
        "dimension_list",
        "data_freshness",
        "data_watermark",
        "memory_rerank",
    }
    names = {d.name for d in catalog.TOOLS if d.side_effect == "read"}
    assert names == carries_none | DOCUMENT_TOOLS | EARLIER_RESULT_TOOLS


def test_every_registered_runtime_tool_declares_its_contract():
    for definition in catalog.TOOLS:
        assert definition.kind == "runtime"
        assert definition.output_model is not None
        assert definition.to_evidence is not None


SQL = next(d for d in catalog.TOOLS if d.name == "sql_query")


@pytest.mark.parametrize(
    ("definitions", "why"),
    [
        ((replace(SQL, output_model=None),), "runtime without output model"),
        ((replace(SQL, to_evidence=None),), "runtime without evidence"),
        ((replace(SQL, backed_by="rag_search"),), "runtime backed by another"),
        (
            (
                SQL,
                replace(
                    SQL,
                    name="run_sql",
                    contract_version="run_sql/v1",
                    kind="capability",
                    backed_by="missing_tool",
                ),
            ),
            "capability backed by nothing",
        ),
        (
            (
                SQL,
                replace(
                    SQL,
                    name="submit_result",
                    contract_version="submit_result/v1",
                    kind="control",
                    backed_by="sql_query",
                ),
            ),
            "control tool backed by a runtime tool",
        ),
    ],
)
def test_kind_rules_refuse_startup(definitions, why):
    assert validate_definitions(definitions), why


def test_a_capability_backed_by_a_runtime_tool_is_valid():
    run_sql = replace(
        SQL,
        name="run_sql",
        contract_version="run_sql/v1",
        kind="capability",
        backed_by="sql_query",
        output_model=None,
        to_evidence=None,
        # T7: sql_query, which it is backed_by, carries the permission check.
        permission=None,
        data_class=None,
        # T3b-2: a model-facing tool must also say what the model reads.
        model_text=ModelText(
            purpose="p", when_to_use="w", when_not_to_use="n", example={}
        ),
    )

    assert validate_definitions((SQL, run_sql)) == []
