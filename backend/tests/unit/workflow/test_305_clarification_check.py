"""#305: code checks that what the user is asked for is not already in the question.
Behind CLARIFICATION_CHECK_ENABLED."""

import json
from itertools import combinations
from pathlib import Path
from typing import get_args

import pytest
from app.core.settings import get_settings
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.catalog.semantic_catalog import BUSINESS_TABLES
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import ClarificationSlot
from app.modules.analysis.data.sql_generation import available_metrics
from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS
from app.modules.analysis.planner.clarification import (
    GIVEN_FEEDBACK,
    given_slots,
    nothing_is_missing,
)
from app.modules.runtime.model_governance import ModelBudgetExceeded
from app.modules.workflow.orchestration.nodes import planner

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
SLOTS = get_args(ClarificationSlot)
# Names from the demo data generator.
ENTITY_VALUES = {
    "regions.name": ["华东", "华南", "华北", "西部"],
    "customers.customer_code": [f"CUST-{i:04d}" for i in range(1, 321)],
    "customers.name": ["华东精密制造有限公司", "华南新能源客户002"],
    "product_categories.name": [
        "工业自动化",
        "传动控制",
        "流体系统",
        "检测仪表",
        "安全防护",
    ],
    "products.name": ["工业自动化组件 001"],
    "suppliers.supplier_code": [f"SUP-{i:03d}" for i in range(1, 25)],
    "suppliers.name": ["宁波工业自动化供应有限公司"],
}


def _snapshot() -> dict:
    tables = {name: set(table.columns) for name, table in BUSINESS_TABLES.items()}
    # Every registered metric is open, so that none is missed for want of a column.
    needed = {c for m in METRIC_DEFINITIONS.values() for c in m.source_columns}
    for qualified in needed | set(ENTITY_VALUES):
        table, column = qualified.split(".")
        tables.setdefault(table, set()).add(column)
    return {
        "tables": {t: [{"name": c} for c in sorted(cs)] for t, cs in tables.items()},
        "entity_values": ENTITY_VALUES,
    }


SNAPSHOT = _snapshot()
CATALOG = SnapshotCatalog.from_snapshot(SNAPSHOT)
assert len(available_metrics(CATALOG, None)) == len(METRIC_DEFINITIONS)
QUESTION = "2025年8月华东区销售额是多少？"


# --- the rule -----------------------------------------------------------------


def _labelled(outcome: str) -> dict[str, list[str]]:
    """Every labelled question with this outcome, and the slots it really lacks."""
    found: dict[str, list[str]] = {}
    for folder in ("evaluation", "evaluation_scoreboard"):
        for path in sorted((FIXTURES / folder).glob("*.json")):
            for case in json.loads(path.read_text(encoding="utf-8")).get("cases") or []:
                if isinstance(case, dict) and case.get("expected_outcome") == outcome:
                    found[case["question"]] = (
                        case.get("expected_clarification_missing_fields") or []
                    )
    return found


def test_no_labelled_question_that_must_ask_is_ever_overruled() -> None:
    must_ask = _labelled("needs_clarification")
    assert len(must_ask) >= 100
    for question, lacks in must_ask.items():
        assert not given_slots(question, CATALOG) & set(lacks), question
        # Whatever the model may write, right or wrong.
        assert not any(
            nothing_is_missing(question, list(slots), CATALOG)
            for size in (1, 2, 3)
            for slots in combinations(SLOTS, size)
        ), question


def test_complete_questions_are_recognised() -> None:
    complete = _labelled("completed")
    hits = [q for q in complete if nothing_is_missing(q, ["time_range"], CATALOG)]
    assert len(hits) >= 60


@pytest.mark.parametrize(
    ("question", "given"),
    [
        (QUESTION, {"metric", "time_range", "region"}),
        (
            "华东区2025年7月与8月销售额对比",
            {"metric", "time_range", "comparison_period", "region"},
        ),
        ("cust-0024 的开票金额", {"metric", "customer", "object"}),
        ("SUP-003 2025年的采购金额", {"metric", "time_range", "object"}),
        ("传动控制品类的毛利率", {"product", "object"}),  # 毛利率 is not 毛利
        # Which year depends on today.
        ("华东区8月销售额", {"metric", "region"}),
        ("华东区去年销售额", {"metric", "region"}),
        ("华东区2025年的销售额情况", {"time_range", "region"}),
        # Inside a company's name it is no region.
        (
            "华东精密制造有限公司2025年销售额",
            {"metric", "time_range", "customer", "object"},
        ),
        # Named, but maybe not what is wanted.
        ("2025年8月销售额，不要分析华东区", set()),
        ("2025年8月除华东外的销售额", set()),
        ("剔除华东的2025年8月销售额", set()),
        ("2025年8月非华东区域的销售额", set()),
        ("2025年8月销售额看华东区还是华南区", set()),
        ("2025年8月华东或华南的销售额", set()),
        ("2025年8月华东和那个区的销售额", set()),
        ("2025年8月华东精密制造有限公司和另外两家的销售额", set()),
    ],
)
def test_only_what_is_written_out_counts(question, given) -> None:
    assert given_slots(question, CATALOG) == given


def test_a_change_over_one_period_still_lacks_the_other() -> None:
    asked = ["time_range"]
    assert not nothing_is_missing("2025年8月华东区销售额下降了多少", asked, CATALOG)
    assert nothing_is_missing("2025年7月与8月华东区销售额对比", asked, CATALOG)
    assert not nothing_is_missing(QUESTION, [], CATALOG)
    assert not nothing_is_missing(QUESTION, ["region"], None)


# --- the planner node ---------------------------------------------------------


def _ask(*slots: str) -> dict:
    return {
        "action": "needs_clarification",
        "route": None,
        "reason": "测试",
        "clarification_question": "请问要看哪个区域、哪段时间？",
        "clarification": {"missing_slots": list(slots), "examples": []},
        "response_message": None,
        "resolved_question": None,
        "intent": None,
        "evaluation_scope": None,
    }


ANALYZE = {
    **_ask("region"),
    "action": "analyze",
    "route": "data_only",
    "clarification_question": None,
    "clarification": None,
    "resolved_question": QUESTION,
    "evaluation_scope": {"entities": ["华东"], "period": "2025-08"},
}


@pytest.fixture
def run(monkeypatch):
    def _run(*replies, on=True, fits=True, question=QUESTION, **state):
        settings = get_settings().model_copy(
            update={
                "clarification_check_enabled": on,
                "direct_reply_check_enabled": True,
            }
        )
        contexts: list[dict] = []
        outputs = iter(replies)

        class FakePlanner:
            def run(self, input):
                contexts.append(input.context)
                reply = next(outputs)
                if isinstance(reply, Exception):
                    raise reply
                return AgentOutput(success=reply is not None, plan=reply, attempts={})

        def no_assumption(*_args):
            raise AssertionError("a stated period must not be assumed")

        monkeypatch.setattr(planner, "runtime_settings", lambda: settings)
        monkeypatch.setattr(planner, "PlannerAgent", FakePlanner)
        monkeypatch.setattr(planner, "extra_calls_fit", lambda *_args: fits)
        monkeypatch.setattr(planner, "build_toolset", no_assumption)
        result = planner.planner_node(_state(question=question, **state))
        return result, contexts

    return _run


def _state(**changes) -> dict:
    return {
        "question": QUESTION,
        "user_id": 7,
        "business_data_source": object(),
        "schema_catalog": SNAPSHOT,
        "document_ids": [1],
        **changes,
    }


@pytest.mark.parametrize("slots", [("region",), ("region", "time_range")])
def test_asked_only_for_what_is_written_it_plans_once_more(run, slots) -> None:
    result, contexts = run(_ask(*slots), ANALYZE)
    assert result["plan"]["action"] == "analyze"
    assert [c.get("feedback") for c in contexts] == [None, GIVEN_FEEDBACK]
    attempts = result["planner_result"]["attempts"]
    assert "before_clarification_check" in attempts


@pytest.mark.parametrize(
    "second",
    [
        _ask("metric"),
        {**ANALYZE, "action": "direct_response", "response_message": "是1200万元。"},
        None,
        ModelBudgetExceeded("用完了"),
    ],
)
def test_anything_but_an_analysis_keeps_the_first_question(run, second) -> None:
    first = _ask("region")
    result, contexts = run(first, second)
    assert result["plan"] == first
    assert len(contexts) == 2


@pytest.mark.parametrize(
    "options",
    [
        {"on": False},
        {"fits": False},
        {"routing_feedback": {"target": "planner"}},
        {"question": "2025年8月销售额是多少？"},  # the region really is missing
        {"business_data_source": None},
    ],
)
def test_otherwise_one_call_and_the_same_question(run, options) -> None:
    first = _ask("region")
    result, contexts = run(first, **options)
    assert result["plan"] == first
    assert len(contexts) == 1


@pytest.mark.parametrize(
    "question",
    [
        "2025年哪类产品的利润最拖后腿？",
        # Unsure what is wanted, but the period is there all the same.
        "2025年除华东外，哪类产品的利润最拖后腿？",
    ],
)
def test_a_stated_period_is_never_replaced_by_an_assumed_one(run, question) -> None:
    first = _ask("time_range")
    # tool_runtime set: without the check this would read data_freshness.
    result, contexts = run(first, question=question, tool_runtime=object())
    assert result["plan"] == first
    assert len(contexts) == 1


# --- what the user is told ----------------------------------------------------


@pytest.fixture
def terminal(monkeypatch):
    def _terminal(plan: dict, on: bool = True, **state) -> dict:
        settings = get_settings().model_copy(update={"clarification_check_enabled": on})
        monkeypatch.setattr(planner, "runtime_settings", lambda: settings)
        return planner._planner_terminal_node(_state(plan=plan, **state))

    return _terminal


def test_a_partly_answered_question_says_what_is_there(terminal) -> None:
    plan = _ask("region", "time_range")
    update = terminal(plan, question="华东区销售额是多少？")
    asked = plan["clarification_question"] + "（区域已在问题里写明，不用再补充。）"
    assert update["final_answer"] == asked
    assert update["terminal_result"]["missing_fields"] == ["time_range"]
    assert update["plan"]["clarification"]["missing_slots"] == ["time_range"]
    assert update["plan"]["clarification_question"] == asked


@pytest.mark.parametrize(
    ("question", "on"),
    [
        ("华东区销售额是多少？", False),
        ("销售额是多少？", True),  # nothing of what is asked for is there
        (QUESTION, True),  # all of it is: no words of ours can fix that
    ],
)
def test_otherwise_the_question_stays_as_it_was(terminal, question, on) -> None:
    plan = _ask("region", "time_range")
    assert terminal(plan, on, question=question) == planner._terminal(plan)


def test_ambiguous_short_name_is_never_treated_as_given(monkeypatch) -> None:
    ambiguous_snapshot = {
        **SNAPSHOT,
        "entity_values": {
            **ENTITY_VALUES,
            "customers.name": ["华东精密制造有限公司", "华东精密仪器有限公司"],
        },
    }
    ambiguous_catalog = SnapshotCatalog.from_snapshot(ambiguous_snapshot)
    question = "华东精密2025年销售额是多少？"
    assert "customer" not in given_slots(question, ambiguous_catalog)
    assert "region" not in given_slots(question, ambiguous_catalog)
    assert not nothing_is_missing(question, ["customer"], ambiguous_catalog)
    assert nothing_is_missing(question, ["customer"], CATALOG)

    # End-to-end planner_node passes entity_grounding into context for ambiguous/short names.
    captured: list[dict] = []

    class FakePlanner:
        def run(self, input):
            captured.append(input.context)
            return AgentOutput(success=True, plan=_ask("customer"), attempts={})

    monkeypatch.setattr(planner, "PlannerAgent", FakePlanner)
    planner.planner_node(_state(question=question, schema_catalog=ambiguous_snapshot))
    assert captured and "entity_grounding" in captured[0]
    assert captured[0]["entity_grounding"].ambiguous[0].alias == "华东精密"
