"""W2-3: the answer and the confirmed facts state the same rows, cut the same way."""

import pytest
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.analysis.metrics.facts import (
    FACT_CHARS,
    FACT_ROWS,
    build_confirmed_facts,
    build_data_evidence,
)
from app.modules.knowledge.agent import KnowledgeAgent
from app.modules.reporting.composer import compose_report
from app.modules.reporting.numeric_validation import validate_numbers
from app.modules.reporting.reviewer_agent import _format_data_result
from app.modules.runtime.context_budget import (
    EVIDENCE_REVIEW,
    MODEL_FACT_ROWS,
    assemble,
    first_facts,
)


def _data(*results):
    return {
        "status": "ready",
        "evidence": [
            {"columns": ["区域", "销售额"], "rows": rows, **extra}
            for rows, extra in results
        ],
    }


def _rows(count, text="区"):
    return [[f"{text}{chr(0x4E00 + i)}", i + 100] for i in range(count)]


def _compare(data):
    """(rows in the facts, rows in the answer, answer, limitation codes)"""
    facts = [
        fact.statement.split("：", 1)[1].rstrip("。")
        for fact in build_confirmed_facts(build_data_evidence(data))
    ]
    answer = _format_data_result(data) or ""
    listed = [
        row
        for line in answer.splitlines()
        if line.startswith("数据查询（") and "）：" in line
        for row in line.split("）：", 1)[1].split("；")
    ]
    report = compose_report(data_result=data, knowledge_result={}, route="data_only")
    assert [fact.statement for fact in report.confirmed_facts] == [
        f"已授权经营数据：{fact}。" for fact in facts
    ]
    return facts, listed, answer, {item.code for item in report.limitations}


@pytest.mark.parametrize(
    ("count", "stated"), [(1, 1), (12, 12), (FACT_ROWS, FACT_ROWS), (25, FACT_ROWS)]
)
def test_facts_and_answer_list_the_same_rows(count, stated):
    data = _data((_rows(count), {}))
    facts, listed, answer, codes = _compare(data)
    assert facts == listed
    assert len(facts) == stated
    cut = count > stated
    assert ("只列出了查询结果的前面一部分" in answer) is cut
    assert ("facts_first_rows" in codes) is cut
    assert validate_numbers(answer, data) == (True, [])


def test_the_character_limit_cuts_both_and_keeps_a_row_of_every_result():
    data = _data((_rows(15, "长" * 400), {}), (_rows(3, "长" * 400), {}))
    facts, listed, answer, codes = _compare(data)
    assert facts == listed
    assert len(answer) < FACT_CHARS + 1000
    assert "facts_first_rows" in codes
    sources = {
        fact.data_evidence_ids[0]
        for fact in build_confirmed_facts(build_data_evidence(data))
    }
    assert sources == {"data-1", "data-2"}


def test_a_system_cut_is_said_in_the_answer_and_the_report():
    data = _data((_rows(3), {"truncated": True}))
    _facts, _listed, answer, codes = _compare(data)
    assert "超过系统上限" in answer
    assert "data_rows_truncated" in codes
    assert validate_numbers(answer, data) == (True, [])


@pytest.mark.parametrize("rows", [[], [["只有一列"]]])
def test_a_result_with_nothing_to_list_still_has_an_answer_line(rows):
    facts, _listed, answer, _codes = _compare(_data((rows, {})))
    assert facts == []
    assert "未返回可展示的记录" in answer


def test_models_and_memories_keep_the_first_rows_of_each_result():
    data = _data((_rows(12), {}), (_rows(3), {}))
    facts = [
        fact.model_dump() for fact in build_confirmed_facts(build_data_evidence(data))
    ]
    kept = [fact["data_evidence_ids"][0] for fact in first_facts(facts)]
    assert kept == ["data-1"] * MODEL_FACT_ROWS + ["data-2"] * 3

    brief, _ = KnowledgeAgent._retrieval_brief(
        AgentInput(question="原因？", user_id=7, context={"confirmed_facts": facts})
    )
    assert len(brief.confirmed_fact_statements) == MODEL_FACT_ROWS + 3


def test_a_review_near_its_budget_gets_no_more_facts_than_before():
    data = _data((_rows(20, "很长的区域名称" * 12), {}))
    report = compose_report(data_result=data, knowledge_result={}, route="data_only")
    payload, decision = assemble(
        EVIDENCE_REVIEW,
        {"data_result": data, "deterministic_report": report.model_dump(mode="json")},
    )
    assert "deterministic_report" in decision.compressed
    assert len(payload["deterministic_report"]["confirmed_facts"]) == MODEL_FACT_ROWS
