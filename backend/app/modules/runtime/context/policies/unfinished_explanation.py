"""What the unfinished-task explanation writer may see (W4-4, #325).

Only the asker's own truncated question, the code-written progress lines from
status/error codes, and the code-owned candidate advice options enter this
policy: never raw data, document or table names, counts or error messages.

Raise the version whenever a section, field or number here changes.
"""

from app.modules.runtime.context.engine import ContextPolicy, SectionRule

UNFINISHED_EXPLANATION = ContextPolicy(
    node="unfinished_explanation",
    version="unfinished_explanation/1",
    budget_tokens=1200,
    output_reserve_tokens=256,
    sections={
        "system": SectionRule(required=True),
        "question": SectionRule(required=True),
        "progress": SectionRule(fields=("done", "met", "stopped"), required=True),
        "advice_candidates": SectionRule(required=True),
    },
    on_over_budget="reject",
    tier="main",
)
# One primary call plus at most one fallback call when the primary fails or times out.
UNFINISHED_EXPLANATION_MAX_CALLS = 2
