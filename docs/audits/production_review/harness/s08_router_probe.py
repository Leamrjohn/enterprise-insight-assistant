"""S08 只读探针：choose_next_action 在 hybrid 下是否被上游状态短路。"""
from app.modules.workflow.orchestration.router import choose_next_action
from app.modules.workflow.orchestration.node_outcome import NodeOutcome


def oc(status, hint="stop", code=None):
    return NodeOutcome(status=status, retry_hint=hint, error_code=code).model_dump()


cases = {
    "A data=no_matching + knowledge=retryable": {
        "plan": {"route": "hybrid"},
        "data_outcome": oc("no_matching_records"),
        "knowledge_outcome": oc("retryable_error", "retry", "knowledge_retrieval_failed"),
        "data_result": {"status": "insufficient_evidence", "error_code": "no_matching_records"},
        "knowledge_result": {"status": "failed", "error_code": "knowledge_retrieval_failed"},
    },
    "B data=no_matching + reviewer=retryable": {
        "plan": {"route": "hybrid"},
        "data_outcome": oc("no_matching_records"),
        "knowledge_outcome": oc("succeeded"),
        "reviewer_outcome": oc("retryable_error", "retry", "model_timeout"),
        "data_result": {"status": "insufficient_evidence"},
        "knowledge_result": {"status": "ready"},
    },
    "C data=failed(non-retry) + knowledge=retryable": {
        "plan": {"route": "hybrid"},
        "data_outcome": oc("failed", "stop", "sql_validation_failed"),
        "knowledge_outcome": oc("retryable_error", "retry", "knowledge_retrieval_failed"),
    },
    "D data=succeeded + reviewer=retryable (对照)": {
        "plan": {"route": "data_only"},
        "data_outcome": oc("succeeded"),
        "reviewer_outcome": oc("retryable_error", "retry", "model_timeout"),
        "data_result": {"status": "ready"},
    },
}
for name, state in cases.items():
    print(name, "->", choose_next_action(state))
