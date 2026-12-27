"""What the post-task content check may see (plan-moderation.md)."""

from app.modules.runtime.context.engine import ContextPolicy, SectionRule

CONTENT_CHECK = ContextPolicy(
    node="content_check",
    version="content_check/1",
    budget_tokens=4000,
    output_reserve_tokens=256,
    sections={
        "system": SectionRule(required=True),
        "items": SectionRule(required=True),
    },
    on_over_budget="reject",
    tier="main",
)
# Dedicated post-task allowance: 1 call for the user question + 1 call for chunks.
CONTENT_CHECK_MAX_CALLS = 2
