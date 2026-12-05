"""V01-B 只读探针：S04 数据失败码 ↔ S09 终态/发布判定的交界。不连库、不调模型。

Q1 hybrid：数据被指标门禁拒（metric_contract_insufficient，不可重试），知识已给出带引用答案
   → Reviewer 出的报告 / 路由终态 / decide_completion。
Q2 对照 S09 probe2：同样“没有数据”，可重试码耗尽 → completed。
"""
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.workflow.lifecycle.publication import decide_completion
from app.modules.workflow.orchestration.node_outcome import NodeOutcome, stop_status
from app.modules.workflow.orchestration.nodes.smart_router import _smart_router_node
from app.modules.workflow.tasks import _deterministic_validation_result

KNOWLEDGE = {
    "status": "ready",
    "answer": "制度规定退货需在 7 天内申请[引用:5]。",
    "evidences": [{"chunk_id": 5, "document_id": 1, "content": "退货需在 7 天内申请。", "score": 0.9}],
}


def run(code: str, outcome_status: str, retry_hint: str | None, retries: int) -> None:
    data_result = {"status": "failed", "error_code": code}
    out = ReviewerAgent().run(
        AgentInput(
            question="上月退货率多少，制度怎么规定退货时限？",
            user_id=1,
            context={"plan": {"route": "hybrid"}, "data_result": data_result,
                     "knowledge_result": KNOWLEDGE},
        )
    )
    review = out.evidence[0]
    state = {
        "plan": {"route": "hybrid"},
        "data_result": data_result,
        "knowledge_result": KNOWLEDGE,
        "review_result": review,
        "data_outcome": NodeOutcome(status=outcome_status, retry_hint=retry_hint,
                                    error_code=code).model_dump(),
        "knowledge_outcome": NodeOutcome(status="succeeded").model_dump(),
        "reviewer_outcome": NodeOutcome(status="succeeded").model_dump(),
        "external_retry_count": retries,
        "max_external_retries": 2,
    }
    terminal = _smart_router_node(state).update.get("terminal_result")
    report = FinalAnalysisReport.model_validate(review["report"]) if review.get("report") else None
    dv = _deterministic_validation_result(review, report is not None)
    decision = decide_completion(
        final_answer=out.answer, terminal_outcome=(terminal or {}).get("outcome"),
        review_status=review.get("review_status"), report=report, company_id=1,
        deterministic_validation=dv)
    print(f"{code}: report.status={report.status if report else None} "
          f"doc_findings={len(report.document_findings) if report else 0} | terminal={terminal} "
          f"| decision={decision.task_status}/{decision.publication}/{decision.reason_code}")


run("metric_contract_insufficient", stop_status("metric_contract_insufficient"), "stop", 0)
run("business_db_execution_failed", "retryable_error", "retry", 2)
