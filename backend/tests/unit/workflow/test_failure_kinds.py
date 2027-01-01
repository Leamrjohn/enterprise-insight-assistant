"""W1-1 (minimal): every error code a node emits has a failure kind."""

import re
from pathlib import Path

import pytest
from app.modules.workflow.orchestration.failure_kinds import failure_kind

APP = Path(__file__).resolve().parents[3] / "app" / "modules"
# Where node results come from: data, knowledge, planning, review, tools.
NODE_SOURCES = (
    "analysis",
    "knowledge",
    "reporting",
    "runtime",
    "workflow/orchestration",
)
LITERAL = re.compile(r"error_code=\"([a-z0-9_]+)\"")
METRIC_STATUSES = ("incomplete", "insufficient", "irrelevant")
# The whole task stops on these; they are not one side's failure.
TASK_STOP = {
    "model_budget_exhausted",
    "task_cancelled",
    "execution_fence_lost",
    "task_deadline_exceeded",
}


def _emitted_codes() -> set[str]:
    codes: set[str] = set()
    for source in NODE_SOURCES:
        for path in (APP / source).rglob("*.py"):
            codes.update(LITERAL.findall(path.read_text(encoding="utf-8")))
    codes.discard("metric_contract_")
    return codes | {f"metric_contract_{status}" for status in METRIC_STATUSES}


def test_every_emitted_code_has_a_kind():
    unknown = sorted(
        code for code in _emitted_codes() - TASK_STOP if failure_kind(code) is None
    )
    assert unknown == [], f"register these in failure_kinds.py: {unknown}"


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("tool_document_scope_denied", "denied"),
        ("business_db_execution_failed", "source_failed"),
        ("knowledge_no_supported_claim", "insufficient_evidence"),
        ("knowledge_explicit_empty_citations", "insufficient_evidence"),
        ("sql_statement_timeout", "timeout"),
        ("task_cancelled", None),
        ("never_registered", None),
    ],
)
def test_the_four_kinds(code, kind):
    assert failure_kind(code) == kind
