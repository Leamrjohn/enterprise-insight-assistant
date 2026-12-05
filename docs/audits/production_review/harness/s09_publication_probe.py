"""S09 只读探针：不连库、不调模型，只调用纯函数验证发布判定路径。"""

from app.core.exceptions import RetryableModelError
from app.modules.reporting.numeric_validation import validate_numbers
from app.modules.reporting.reviewer_agent import ReviewerAgent
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reporting.suspicions import suspected_limitations
from app.modules.reporting.validation import ReportValidationError, validate_report
from app.modules.analysis.agent_protocol import AgentInput
from app.modules.workflow.lifecycle.publication import decide_completion
from app.modules.workflow.orchestration.node_outcome import NodeOutcome
from app.modules.workflow.orchestration.nodes.smart_router import _smart_router_node
from app.modules.workflow.tasks import _deterministic_validation_result

EVIDENCE = {
    "sql": "SELECT region, revenue FROM sales_orders",
    "purpose": "区域销售额",
    "columns": ["region", "revenue"],
    "rows": [["华东", 100], ["华南", 120]],
}


def probe1_suspected_on_completed():
    agent = ReviewerAgent()
    out = agent.run(
        AgentInput(
            question="各区域销售额",
            user_id=1,
            context={
                "plan": {"route": "data_only"},
                "data_result": {"status": "ready", "evidence": [EVIDENCE]},
                "knowledge_result": {},
            },
        )
    )
    raw = out.evidence[0]["report"]
    print("P1 reviewer report.status =", raw["status"])
    marks = [{"table": "sales_orders", "key_column": "id", "key_value": 7,
              "column": "revenue", "note": "疑似录入错误"}]
    raw["limitations"] = [*raw["limitations"],
                          *suspected_limitations(marks, [EVIDENCE["sql"]])]
    try:
        validate_report(raw, allowed_chunk_ids=set())
        print("P1 validate_report: OK")
    except ReportValidationError as exc:
        print("P1 validate_report raised ReportValidationError:",
              "completed 状态不能包含限制" in str(exc))


def probe2_retryable_data_failure_exhausted():
    data_result = {"status": "failed", "error_code": "business_db_execution_failed"}
    out = ReviewerAgent().run(
        AgentInput(question="各区域销售额", user_id=1,
                   context={"plan": {"route": "data_only"},
                            "data_result": data_result, "knowledge_result": {}})
    )
    review = out.evidence[0]
    state = {
        "plan": {"route": "data_only"},
        "data_result": data_result,
        "review_result": review,
        "data_outcome": NodeOutcome(status="retryable_error", retry_hint="retry",
                                    error_code="business_db_execution_failed").model_dump(),
        "reviewer_outcome": NodeOutcome(status="repairable_error").model_dump(),
        "external_retry_count": 2,
        "max_external_retries": 2,
    }
    step = _smart_router_node(state)
    terminal = step.update["terminal_result"]
    report = FinalAnalysisReport.model_validate(review["report"])
    dv = _deterministic_validation_result(review, True)
    decision = decide_completion(
        final_answer=out.answer, terminal_outcome=terminal["outcome"],
        review_status=review["review_status"], report=report, company_id=1,
        deterministic_validation=dv)
    print("P2 report.status =", report.status, "| terminal =", terminal,
          "| det =", dv["status"], "| decision =", decision)


class _FailingReviewer:
    def review_evidence(self, **_):
        raise RetryableModelError("timeout")


def probe3_semantic_review_failure_data_only():
    out = ReviewerAgent(_FailingReviewer()).run(
        AgentInput(question="各区域销售额", user_id=1,
                   context={"plan": {"route": "data_only"},
                            "data_result": {"status": "ready", "evidence": [EVIDENCE]},
                            "knowledge_result": {}, "semantic_review_enabled": True})
    )
    review = out.evidence[0]
    report = FinalAnalysisReport.model_validate(review["report"])
    dv = _deterministic_validation_result(review, True)
    decision = decide_completion(
        final_answer=out.answer, terminal_outcome="completed",
        review_status=review["review_status"], report=report, company_id=1,
        deterministic_validation=dv)
    print("P3 semantic_review_error =", review["semantic_review_error"],
          "| report.limitations =", [l.code for l in report.limitations],
          "| decision =", decision.task_status, decision.reason_code)


def probe4_pooled_numbers():
    ok, errs = validate_numbers(
        "文档说明：华东区销售额为 120。",
        {"evidence": [EVIDENCE]},
    )
    print("P4 '华东 120'（实为华南的值）通过数字校验 =", ok, errs)
    ok2, errs2 = validate_numbers(
        "文档说明：三季度华东增长 8%。",
        None,
        knowledge_evidences=[{"chunk_id": 1, "content": "华南三季度增长8%，华东持平。"}],
    )
    print("P4b 文档里 8% 属于华南却被安到华东 =", ok2, errs2)


def probe5_partial_with_hypothesis():
    report = FinalAnalysisReport.model_validate({
        "status": "partial",
        "executive_summary": "x",
        "confirmed_facts": [{"fact_id": "fact-1", "statement": "s", "data_evidence_ids": ["data-1"]}],
        "data_evidence": [{"evidence_id": "data-1", "purpose": "p", "sql": "SELECT 1",
                           "columns": ["a"], "rows": [[1]]}],
        "document_citations": [{"chunk_id": 1, "document_id": 1, "excerpt": "e", "score": 0.5}],
        "hypotheses": [{"hypothesis_id": "hypothesis-1", "statement": "可能原因（未证实）：促销取消",
                        "related_fact_ids": ["fact-1"], "citation_chunk_ids": [1],
                        "support_level": "low"}],
        "limitations": [{"code": "semantic_support_insufficient", "message": "m", "next_step": "n"}],
    })
    decision = decide_completion(final_answer="a", terminal_outcome="completed",
                                 review_status="completed", report=report, company_id=1,
                                 deterministic_validation={"status": "passed"})
    print("P5 partial+hypothesis decision =", decision.task_status, decision.publication)


for probe in (probe1_suspected_on_completed, probe2_retryable_data_failure_exhausted,
              probe3_semantic_review_failure_data_only, probe4_pooled_numbers,
              probe5_partial_with_hypothesis):
    try:
        probe()
    except Exception as exc:  # noqa: BLE001
        print(probe.__name__, "ERROR", type(exc).__name__, str(exc)[:300])
