"""What the rewrite of a document answer's wrong numbers may see (#313).

number_repair/1 shrinks nothing: a shortened passage could hide the very number
a sentence needs.  A rewrite that cannot fit is refused, and its sentences are
removed as after any failed rewrite.  The budget matches support_check: the
passages the answer already fitted in, plus the answer's sentences.

Raise the version whenever a section, field or number here changes.
"""

from app.modules.runtime.context.engine import ContextPolicy, SectionRule

NUMBER_REPAIR = ContextPolicy(
    node="number_repair",
    version="number_repair/1",
    budget_tokens=4000,
    output_reserve_tokens=512,
    sections={
        "facts": SectionRule(),
        "passages": SectionRule(),
        "system": SectionRule(required=True),
        "question": SectionRule(required=True),
        "sentences": SectionRule(required=True),
    },
    on_over_budget="reject",
)
