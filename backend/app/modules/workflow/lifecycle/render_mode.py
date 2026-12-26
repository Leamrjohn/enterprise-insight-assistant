"""P0.5: decide whether a finished task shows a short answer or a full report.

Code decides, never the model. The order is fixed (first match wins):

1. the user asked this turn (their words, else plan.requested_output_mode) -> explicit_request
2. the user turned on deep analysis this turn and there is a report       -> explicit_request
3. the user's saved preference (default_output_mode answer|report)      -> user_preference
4. no validated report                                                    -> answer, auto_default_answer
5. the evidence read data marked as suspected                             -> report, auto_anomaly
6. the Planner judged the task diagnostic (plan.analysis_depth)           -> report, auto_diagnostic
7. facts + document citations >= EVIDENCE_VOLUME_THRESHOLD                -> report, auto_evidence_volume
8. otherwise                                                              -> answer, auto_default_answer
"""

import re
from typing import Any, Literal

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

# #296: the Planner rarely fills requested_output_mode, so code reads the plain
# wordings.  Narrow on purpose: a miss keeps the default, a false hit overrides it.
# shortcut: Chinese only, fixed phrases; widen from real questions that were missed.
_CLAUSE_END = r"(?=$|[，。！？；、,.!?;\s]|了|啊|吧|哦|即可|就行|就好)"
_NO_REPORT = re.compile(
    r"(?:不要|不用|不需要|无需|不必|别)(?:给我|帮我)?(?:出|生成|写|做|输出|整理成)?"
    r"(?:一份|份)?(?:正式|完整|详细|长篇)?的?(?:分析)?报告" + _CLAUSE_END
)
# A request starts its clause: "制度要求写一份整改报告" is a question, not an order.
_WANTS_REPORT = re.compile(
    r"(?:^|[，。！？；,.!?;\s])"
    r"(?:请|麻烦|帮我|帮忙|给我|能不能|能否|可以|再|并|然后|顺便|直接)*"
    r"(?:出|生成|写|做|输出|起草|整理成|整理|给我|来)(?:一份|一个|份)"
    r"[^，。！？；,.!?;\s]{0,20}?报告" + _CLAUSE_END
)


def stated_output_mode(question: str | None) -> RenderMode | None:
    """What the user's own words ask for this turn, if they say it plainly."""
    if _NO_REPORT.search(question or ""):
        return "answer"
    if _WANTS_REPORT.search(question or ""):
        return "report"
    return None


def resolve_task_modes(
    question: str | None, *, requested_output_mode: str | None, **inputs: Any
) -> tuple[RenderMode, RenderReason, RenderMode]:
    """(shown mode, its reason, mode the review policy reads).

    The user's words may add a review hold, never lift one: "不要报告" changes
    what is shown, not whether a person checks it first.
    """
    planned = resolve_render_mode(requested_output_mode=requested_output_mode, **inputs)
    stated = stated_output_mode(question)
    if stated is None:
        return *planned, planned[0]
    mode, reason = resolve_render_mode(requested_output_mode=stated, **inputs)
    return mode, reason, "report" if "report" in (mode, planned[0]) else "answer"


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
