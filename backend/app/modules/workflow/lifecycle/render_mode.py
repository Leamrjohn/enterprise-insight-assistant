"""P0.5: decide whether a finished task shows a short answer or a full report.

Code decides, never the model. The order is fixed (first match wins):

1. the user asked this turn (plan.requested_output_mode answer|report)  -> explicit_request
2. the user turned on deep analysis this turn and there is a report       -> explicit_request
3. the user's saved preference (default_output_mode answer|report)      -> user_preference
4. no validated report                                                    -> answer, auto_default_answer
5. the evidence read data marked as suspected                             -> report, auto_anomaly
6. the Planner judged the task diagnostic (plan.analysis_depth)           -> report, auto_diagnostic
7. facts + document citations >= EVIDENCE_VOLUME_THRESHOLD                -> report, auto_evidence_volume
8. otherwise                                                              -> answer, auto_default_answer
"""

from typing import Literal

from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.runtime.context_budget import DERIVED_FACT_PREFIX

RenderMode = Literal["answer", "report"]
RenderReason = Literal[
    "explicit_request",
    "user_preference",
    "auto_anomaly",
    "auto_diagnostic",
    "auto_evidence_volume",
    "auto_default_answer",
]

# shortcut: one fixed threshold for every question type; tune it from the v9
# scoreboard's simple_report_upgrade_rate once P0.5 runs.
EVIDENCE_VOLUME_THRESHOLD = 5


def resolve_render_mode(
    *,
    requested_output_mode: str | None,
    default_output_mode: str | None,
    analysis_depth: str | None,
    report: FinalAnalysisReport | None,
    suspected_data_present: bool,
    requested_analysis_depth: str | None = None,
) -> tuple[RenderMode, RenderReason]:
    """Return (render_mode, render_reason) by the 8 rules in the module docstring.

    Unknown or missing values (None, "auto", anything else) never force a mode.
    Reference version; the user rewrites it from the tests as a 补全 exercise.
    """
    # TODO(user, 补全): delete the body below and rewrite rules 1-8 from the tests.
    # Run: pytest -q tests/unit/workflow/test_render_mode.py
    if requested_output_mode == "answer" or requested_output_mode == "report":
        return requested_output_mode, "explicit_request"
    if requested_analysis_depth == "diagnostic" and report is not None:
        return "report", "explicit_request"
    if default_output_mode == "answer" or default_output_mode == "report":
        return default_output_mode, "user_preference"
    if report is None:
        return "answer", "auto_default_answer"
    if suspected_data_present:
        return "report", "auto_anomaly"
    if analysis_depth == "diagnostic":
        return "report", "auto_diagnostic"
    if (
        # Not the facts computed from the rows: they add no evidence.
        sum(
            not fact.fact_id.startswith(DERIVED_FACT_PREFIX)
            for fact in report.confirmed_facts
        )
        + len(report.document_citations)
        >= EVIDENCE_VOLUME_THRESHOLD
    ):
        return "report", "auto_evidence_volume"
    return "answer", "auto_default_answer"
