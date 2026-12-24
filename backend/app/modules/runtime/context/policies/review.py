"""What plan review and SQL review may see (design 02_context_engine.md, 2.3).

Both shrink nothing yet: the engine measures each call and refuses one that
cannot fit.  Every payload key is a section, so none is left out.

Raise the version whenever a section, field or number here changes.
"""

from app.modules.runtime.context.engine import ContextPolicy, SectionRule

# P1: plan/SQL semantic review gets calls of its own, so one review round no
# longer pushes a normal hybrid path (10 answer calls) over max_calls.  Its
# tokens and cost still count against the task's one token and cost ceiling.
SEMANTIC_REVIEW_NODE = "semantic_review"
SEMANTIC_REVIEW_MAX_CALLS = 4

REVIEW_PLAN = ContextPolicy(
    node="review_plan",
    version="review_plan/3",
    budget_tokens=4000,
    output_reserve_tokens=256,
    sections={
        "schema_snapshot": SectionRule(),
        "filter_value_definitions": SectionRule(),
        "registered_metrics": SectionRule(),
        "current_scope": SectionRule(),
        "conversation_history": SectionRule(),
        "proposed_plan": SectionRule(required=True),
        "system": SectionRule(required=True),
        "question": SectionRule(required=True),
    },
    on_over_budget="reject",
)

# W2-3: the call that proposes causes.  Refused rather than shortened: a cause
# must not rest on facts the model saw only half of.
WRITE_INFERENCES = ContextPolicy(
    node="write_inferences",
    version="write_inferences/1",
    budget_tokens=4000,
    output_reserve_tokens=1024,
    sections={
        "facts": SectionRule(required=True),
        "passages": SectionRule(),
        "document_answer": SectionRule(),
        "system": SectionRule(required=True),
        "question": SectionRule(required=True),
    },
    on_over_budget="reject",
)

REVIEW_SQL = ContextPolicy(
    node="review_sql",
    version="review_sql/2",
    budget_tokens=4000,
    output_reserve_tokens=256,
    sections={
        "schema_snapshot": SectionRule(),
        "filter_value_definitions": SectionRule(),
        "registered_metrics": SectionRule(),
        "plan": SectionRule(),
        "candidate": SectionRule(required=True),
        "system": SectionRule(required=True),
        "question": SectionRule(required=True),
    },
    on_over_budget="reject",
)
