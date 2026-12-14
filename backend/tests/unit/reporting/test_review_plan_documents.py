"""The document rule reaches only questions that mention documents."""

import pytest
from app.modules.reporting.semantic_review_service import _REVIEW_DOCUMENT_NOTE
from tests.unit.reporting.test_review_context import PLAN
from tests.unit.reporting.test_review_plan_history import _review


@pytest.mark.parametrize(
    "question",
    [
        "根据公司资料，7月销售额是多少？",
        "7月销售额是多少？并根据公司资料说明原因。",
        "按季度简报，第二季度销售额是多少？",
        "客服月度分析里说5月有多少张工单？",
        "CRM记录里客户希望交付时间缩短到多少？",
    ],
)
def test_a_question_that_mentions_documents_gets_the_rule(question):
    system, _, _ = _review(None, question=question)
    assert system.count(_REVIEW_DOCUMENT_NOTE) == 1


def test_a_follow_up_is_recognised_by_the_question_the_plan_resolved():
    plan = PLAN | {"resolved_question": "根据公司资料，华南区7月销售额是多少？"}
    assert _REVIEW_DOCUMENT_NOTE in _review(None, question="那华南区呢？", plan=plan)[0]


@pytest.mark.parametrize(
    "question",
    [
        "不存在的测试区域在2025年8月销售额是多少？",
        "A区域和B区域的销售额哪个高？",
        "2025年7月有多少条付款记录？",
        "给我出个经营分析。",
    ],
)
def test_other_questions_are_reviewed_exactly_as_before(question):
    plain, _, _ = _review(None)
    system, _, _ = _review(
        None, question=question, plan=PLAN | {"resolved_question": question}
    )
    assert system == plain
    assert _REVIEW_DOCUMENT_NOTE not in system
