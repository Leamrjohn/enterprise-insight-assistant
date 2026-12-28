import pytest
from app.modules.analysis.planner.planner_decision import PlannerDecision
from pydantic import ValidationError


def test_analyze_decision_requires_a_resolved_question() -> None:
    with pytest.raises(ValidationError, match="resolved_question"):
        PlannerDecision(
            action="analyze",
            route="hybrid",
            reason="需要数据和资料。",
            clarification_question=None,
            response_message=None,
            resolved_question=None,
        )


def test_analyze_decision_keeps_a_standalone_resolved_question() -> None:
    decision = PlannerDecision(
        action="analyze",
        route="hybrid",
        reason="需要数据和资料。",
        clarification_question=None,
        response_message=None,
        resolved_question="分析华南区 2025 年 8 月相较 7 月销售额的变化及原因。",
    )

    assert decision.resolved_question == (
        "分析华南区 2025 年 8 月相较 7 月销售额的变化及原因。"
    )


def test_non_analysis_decision_must_not_include_a_resolved_question() -> None:
    with pytest.raises(ValidationError, match="resolved_question"):
        PlannerDecision(
            action="needs_clarification",
            route=None,
            reason="缺少时间范围。",
            clarification_question="请补充需要比较的月份。",
            response_message=None,
            resolved_question="分析华东区销售额。",
        )


def test_document_question_does_not_overwrite_a_route_at_schema_boundary() -> None:
    decision = PlannerDecision.model_validate(
        {
            "action": "analyze",
            "route": "hybrid",
            "reason": "需要检索已授权合同资料。",
            "clarification_question": None,
            "response_message": None,
            "resolved_question": "有哪些资料支持 CUST-0001 暂停采购？",
            "intent": {
                "kind": "document_question",
                "required_capabilities": ["合同资料"],
                "specified_slots": ["customer"],
            },
        }
    )

    assert decision.route == "hybrid"


@pytest.mark.parametrize(
    ("payload", "expected_action"),
    [
        (
            {
                "action": "needs_clarification",
                "reason": "缺少时间范围。",
                "clarification_question": "请问您要查询哪个月份的销售额？",
                "clarification": {"missing_slots": ["time_range"], "examples": []},
            },
            "needs_clarification",
        ),
        (
            {
                "action": "analyze",
                "route": "data_only",
                "reason": "条件齐全。",
                "resolved_question": "2025年8月华东区销售额是多少？",
            },
            "analyze",
        ),
        (
            {
                "action": "refuse",
                "reason": "要求访问其他公司数据。",
                "response_message": "无法查询其他公司的数据。",
            },
            "refuse",
        ),
    ],
)
def test_omitted_inapplicable_nullable_fields_default_to_null(
    payload: dict, expected_action: str
) -> None:
    decision = PlannerDecision.model_validate(payload)
    dumped = decision.model_dump()

    assert decision.action == expected_action
    assert set(dumped) >= {
        "action",
        "route",
        "reason",
        "clarification_question",
        "response_message",
        "resolved_question",
        "clarification",
        "intent",
        "evaluation_scope",
    }
    if expected_action == "needs_clarification":
        assert dumped["response_message"] is None
        assert dumped["route"] is None
        assert dumped["resolved_question"] is None


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        (
            {
                "action": "analyze",
                "reason": "缺少路线。",
                "resolved_question": "华东区销售额是多少？",
            },
            "analyze action requires route",
        ),
        (
            {
                "action": "needs_clarification",
                "reason": "缺少结构化追问槽位。",
                "clarification_question": "请补充时间范围。",
            },
            "needs_clarification requires clarification",
        ),
        (
            {
                "action": "refuse",
                "reason": "越权请求。",
            },
            "refuse requires response_message",
        ),
    ],
)
def test_omitted_action_required_fields_still_fail_validation(
    payload: dict, match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        PlannerDecision.model_validate(payload)


def test_the_schema_still_asks_the_model_for_every_nullable_field() -> None:
    assert PlannerDecision.model_json_schema()["required"] == [
        "action",
        "route",
        "reason",
        "clarification_question",
        "response_message",
        "resolved_question",
    ]
