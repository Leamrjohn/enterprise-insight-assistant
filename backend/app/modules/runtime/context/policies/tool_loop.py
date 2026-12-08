"""What one round of a model-chosen tool loop may send (design 02_context_engine.md, 2.3).

T8: the loop measures the system rules, the user question and every assistant
or tool message since, before each round.  Near the budget it swaps the
earliest tool results for handles (runtime/tool_loop.py); still over, the loop
stops with stop_reason "context_budget" and nothing is sent.

Raise the version whenever a section, field or number here changes.
"""

from app.modules.runtime.context.engine import ContextPolicy, SectionRule

TOOL_LOOP = ContextPolicy(
    node="tool_loop",
    version="tool_loop/1",
    budget_tokens=6000,
    output_reserve_tokens=512,
    sections={
        # Shrunk by the loop itself, never by the engine: see compact_oldest_results.
        "history": SectionRule(),
        "system": SectionRule(required=True),
        "user": SectionRule(required=True),
    },
    on_over_budget="reject",
)

# P2a: cross-source action-observation loop consolidates planner + data + knowledge.
# Cumulative loop tokens stay carved from the task budget (default 16000 / 20000).
ACTION_LOOP = ContextPolicy(
    node="action_loop",
    version="action_loop/1",
    budget_tokens=8000,
    output_reserve_tokens=1024,
    sections={
        "history": SectionRule(),
        "system": SectionRule(required=True),
        "user": SectionRule(required=True),
    },
    on_over_budget="reject",
)
