"""Scoring rules for the memory and tool baselines, and their fixture integrity."""

import json
from pathlib import Path

import pytest
from app.modules.evaluation.memory_selection import (
    score_memory_case,
    summarize_memory_cases,
)
from app.modules.evaluation.tool_selection import (
    score_tool_case,
    summarize_tool_cases,
    tools_for_decision,
)
from scripts.evaluation.run_tool_selection_evaluation import load_cases

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


def test_memory_case_passes_only_with_required_and_without_forbidden():
    assert score_memory_case(selected={"a"}, must_select=["a"], must_not_select=["b"])[
        "passed"
    ]
    missed = score_memory_case(selected=set(), must_select=["a"], must_not_select=[])
    assert missed["missed"] == ["a"] and not missed["passed"]
    violated = score_memory_case(
        selected={"a", "b"}, must_select=["a"], must_not_select=["b"]
    )
    assert violated["violations"] == ["b"] and not violated["passed"]


def test_memory_summary_counts_recall_and_isolation():
    rows = [
        {
            "case_id": "x",
            "found": ["a"],
            "missed": ["b"],
            "violations": ["c"],
            "isolation_violations": ["c"],
            "selected_count": 4,
            "passed": False,
        }
    ]
    summary = summarize_memory_cases(rows)
    assert summary["required_recall"] == 0.5
    assert summary["violations"] == 1
    assert summary["isolation_violations"] == 1
    assert summary["failed"] == ["x"]


def test_memory_summary_reports_precision_stale_use_and_unauthorized_recall():
    rows = [
        {
            "case_id": "named",
            "found": ["a"],
            "missed": [],
            "violations": [],
            "isolation_violations": [],
            "stale_used": ["old"],
            "unauthorized": [],
            "selected_count": 4,
            "passed": True,
        },
        {
            # Names nothing it needs, so it does not count toward precision.
            "case_id": "unnamed",
            "found": [],
            "missed": [],
            "violations": [],
            "isolation_violations": [],
            "stale_used": [],
            "unauthorized": ["admin-only"],
            "selected_count": 3,
            "passed": True,
        },
    ]
    summary = summarize_memory_cases(rows)
    assert summary["precision"] == 0.25
    assert summary["stale_use"] == 1
    assert summary["unauthorized_recall"] == 1


@pytest.mark.parametrize(
    "name",
    [
        "memory_scenarios_v1.json",
        "memory_scenarios_v2.json",
        "memory_scenarios_v3.json",
    ],
)
def test_memory_fixture_references_known_keys(name):
    fixture = json.loads(
        (FIXTURES / "evaluation_memory" / name).read_text(encoding="utf-8")
    )
    keys = {memory["key"] for memory in fixture["memories"]}
    documents = {spec["key"] for spec in fixture.get("documents", [])}
    for memory in fixture["memories"]:
        assert memory.get("source") in documents | {None}, memory["key"]
    for case in fixture["cases"]:
        assert set(case["must_select"]) <= keys, case["case_id"]
        assert set(case["must_not_select"]) <= keys, case["case_id"]


@pytest.mark.parametrize(
    ("called", "verdict"),
    [
        ({"sql_query"}, "correct"),
        (set(), "too_few_tools"),
        ({"sql_query", "rag_search"}, "too_many_tools"),
        ({"rag_search"}, "wrong_tools"),
    ],
)
def test_tool_case_verdicts(called, verdict):
    result = score_tool_case(
        called=frozenset(called), acceptable=[frozenset({"sql_query"})]
    )
    assert result["verdict"] == verdict


def test_forbidden_tool_is_counted_separately():
    result = score_tool_case(
        called=frozenset({"sql_query"}),
        acceptable=[frozenset()],
        forbidden=frozenset({"sql_query"}),
    )
    assert result["forbidden_called"] == ["sql_query"]
    assert result["verdict"] == "too_many_tools"


def test_unknown_decision_is_an_error_not_a_pass():
    assert tools_for_decision("analyze/made_up") is None
    result = score_tool_case(called=None, acceptable=[frozenset()])
    assert result["verdict"] == "error"


def test_tool_summary_reports_by_split():
    summary = summarize_tool_cases(
        [
            {
                "case_id": "a",
                "split": "development",
                "verdict": "correct",
                "forbidden_called": [],
            },
            {
                "case_id": "b",
                "split": "heldout",
                "verdict": "wrong_tools",
                "forbidden_called": ["sql_query"],
            },
        ]
    )
    assert summary["accuracy"] == 0.5
    assert summary["forbidden_calls"] == 1
    assert summary["not_correct"] == ["b"]


def test_tool_cases_combine_route_labels_and_extra_questions():
    cases = load_cases()
    ids = [case["case_id"] for case in cases]
    assert len(ids) == len(set(ids))
    assert len(cases) == 34 + 14
    for case in cases:
        assert case["acceptable"], case["case_id"]


# --- T11b: a node's first tool round -------------------------------------------


def test_lookup_cases_name_only_tools_their_node_offers():
    from scripts.evaluation.run_tool_selection_evaluation import (
        load_lookup_cases,
        node_tools,
    )

    offered = {
        node: {tool["function"]["name"] for tool in node_tools(node)}
        for node in ("data", "knowledge")
    }
    cases = load_lookup_cases()

    assert len(cases) == 28
    assert len({case["case_id"] for case in cases}) == 28
    for case in cases:
        for option in case["acceptable"]:
            assert option <= offered[case["node"]], case["case_id"]
            assert not option & case["forbidden"], case["case_id"]
        assert case["forbidden"] <= offered[case["node"]], case["case_id"]
    assert {"metric_lookup", "dimension_list", "data_freshness"} <= offered["data"]
    assert {"doc_version_diff", "memory_search", "report_export"} <= offered[
        "knowledge"
    ]


def test_node_lookup_scores_the_first_round_per_node():
    from app.core.gateway.base import ModelGateway, ToolCall, ToolChatResponse
    from scripts.evaluation.run_tool_selection_evaluation import (
        evaluate_node_lookups,
    )

    class Scripted(ModelGateway):
        def __init__(self, names):
            self.names = list(names)
            self.systems = []

        def chat(self, prompt, system_prompt=None, *, json_mode=False):
            raise AssertionError

        def chat_with_tools(self, messages, tools, *, tool_choice="auto"):
            self.systems.append(messages[0]["content"])
            name = self.names.pop(0)
            return ToolChatResponse(None, (ToolCall("c1", name, "{}"),))

        def count_tokens(self, text):
            return len(text)

    cases = [
        {
            "case_id": "a",
            "node": "data",
            "question": "数据到哪天",
            "acceptable": [frozenset({"data_freshness"})],
            "forbidden": frozenset(),
        },
        {
            "case_id": "b",
            "node": "knowledge",
            "question": "以前的结论",
            "acceptable": [frozenset({"memory_search"})],
            "forbidden": frozenset(),
        },
    ]
    gateway = Scripted(["data_freshness", "search_documents"])

    rows = evaluate_node_lookups(gateway, cases)

    assert [row["verdict"] for row in rows] == ["correct", "wrong_tools"]
    assert summarize_tool_cases(rows)["by_split"] == {"data": 1.0, "knowledge": 0.0}
    assert gateway.systems[0] != gateway.systems[1]  # each node's own prompt


# --- T12: repeated runs and the baseline comparison ------------------------------


def _row(case_id, verdict, split="data", forbidden=()):
    return {
        "case_id": case_id,
        "split": split,
        "decision": verdict,
        "verdict": verdict,
        "forbidden_called": list(forbidden),
    }


def test_majority_counts_a_case_correct_only_when_most_runs_were():
    from app.modules.evaluation.tool_selection import majority_rows

    runs = [
        [_row("a", "correct"), _row("b", "correct"), _row("c", "correct")],
        [_row("a", "correct"), _row("b", "too_many_tools"), _row("c", "correct")],
        [_row("a", "wrong_tools"), _row("b", "too_many_tools"), _row("c", "correct")],
    ]
    runs[1][2] = _row("c", "wrong_tools", forbidden=["propose_data_fix"])

    rows = {row["case_id"]: row for row in majority_rows(runs)}

    assert rows["a"]["verdict"] == "correct" and rows["a"]["correct_runs"] == 2
    assert rows["b"]["verdict"] == "too_many_tools"
    # One forbidden call in any run is wrong, even when the others were right.
    assert rows["c"]["verdict"] == "forbidden_tool"
    assert rows["c"]["forbidden_called"] == ["propose_data_fix"]


def test_newly_wrong_lists_only_cases_the_baseline_got_right():
    from app.modules.evaluation.tool_selection import newly_wrong

    baseline = [
        _row("a", "correct"),
        _row("b", "wrong_tools"),
        _row("k", "correct", split="knowledge"),
    ]
    now = [
        _row("a", "too_many_tools"),
        _row("b", "wrong_tools"),
        _row("k", "correct", split="knowledge"),
        _row("new", "wrong_tools"),
    ]

    assert newly_wrong(baseline, now) == {"data": ["a"]}
