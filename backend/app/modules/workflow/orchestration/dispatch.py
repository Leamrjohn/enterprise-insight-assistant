"""T9: the one place that decides which execution layer a node runs.

Planner facts and scope choose one of three layers before a node runs:
  - ``template``: exact parameterized SQL registered in code (0 model calls);
  - ``fixed``: single-pass controlled generation / retrieval;
  - ``model_chosen``: multi-round tool loop (T8) for exploratory or multi-hop work.

Adding a new fixed or template tool takes one ``DispatchRule`` row in
``DISPATCH_TABLE`` below.  The decision is final: a failed layer never moves
to a costlier one (T9b); failures go to the Reviewer repair loop as before.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal

from app.core.config.snapshot import runtime_settings
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.data_agent import _validated_evaluation_scope
from app.modules.analysis.data.data_request import DataRequest
from app.modules.analysis.data.template_matching import match_template_request
from app.modules.analysis.planner.facts import QuestionFacts, extract_question_facts

DispatchNode = Literal["data", "knowledge"]
DispatchLayer = Literal["template", "fixed", "model_chosen"]
# "off": model_chosen is decided and recorded but runs as fixed; "enforce" runs it.
DispatchMode = Literal["off", "enforce"]


@dataclass(frozen=True)
class DispatchContext:
    node: DispatchNode
    question: str
    plan: dict[str, Any]
    evaluation_scope: dict[str, object] | None
    facts: QuestionFacts
    catalog: SnapshotCatalog | None = None

    @classmethod
    def build(
        cls,
        node: DispatchNode,
        *,
        question: str,
        plan: dict[str, Any] | None,
        catalog: SnapshotCatalog | None = None,
        today: date | None = None,
    ) -> DispatchContext:
        plan_dict = plan if isinstance(plan, dict) else {}
        return cls(
            node=node,
            question=question,
            plan=plan_dict,
            evaluation_scope=_validated_evaluation_scope(plan_dict),
            facts=extract_question_facts(question, today or datetime.now(UTC).date()),
            catalog=catalog,
        )


@dataclass(frozen=True)
class DispatchRule:
    name: str
    node: DispatchNode
    layer: DispatchLayer
    # Truthy means hit; a template rule returns the DataRequest it matched.
    matches: Callable[[DispatchContext], object]
    tool: str | None = None


@dataclass(frozen=True)
class DispatchDecision:
    layer: DispatchLayer
    rule: str
    tool: str | None = None
    template_request: DataRequest | None = None

    def to_record(self, mode: DispatchMode, executed: DispatchLayer) -> dict[str, Any]:
        return {
            "mode": mode,
            "layer": self.layer,
            "executed": executed,
            "rule": self.rule,
            "tool": self.tool,
        }


def _matches_regional_template(ctx: DispatchContext) -> DataRequest | None:
    return match_template_request(
        ctx.question,
        plan=ctx.plan,
        evaluation_scope=ctx.evaluation_scope,
        catalog=ctx.catalog,
    )


def _period_unanchored(ctx: DispatchContext) -> bool:
    """No usable period: the data must be explored before a query can be written."""
    period = (ctx.evaluation_scope or {}).get("period")
    return period == "unspecified" or (period is None and ctx.facts.period_is_relative)


DISPATCH_TABLE: tuple[DispatchRule, ...] = (
    DispatchRule(
        name="regional_revenue_template",
        node="data",
        layer="template",
        matches=_matches_regional_template,
        tool="template_query",
    ),
    DispatchRule(
        name="period_unanchored",
        node="data",
        layer="model_chosen",
        matches=_period_unanchored,
    ),
    # Multi-step questions are not routed yet: the loop does not beat the fixed
    # path on them (T15 large results 1/6).  Add a rule here once R7 changes that.
)


def dispatch_mode(company_id: int | None) -> DispatchMode:
    """Whether the model_chosen layer may actually run for this company."""
    settings = runtime_settings()
    mode = settings.model_tool_mode
    if mode == "all":
        return "enforce"
    if mode == "allowlist" and company_id in settings.model_tool_company_ids:
        return "enforce"
    return "off"


def select_dispatch(
    ctx: DispatchContext,
    table: Sequence[DispatchRule] = DISPATCH_TABLE,
) -> DispatchDecision:
    """T9 补全练习（第 1 部分）：按顺序查分流表，返回第一条同节点且命中的规则决策；都没命中时回退默认 fixed。"""
    for rule in table:
        if rule.node != ctx.node:
            continue
        hit = rule.matches(ctx)
        if hit:
            return DispatchDecision(
                layer=rule.layer,
                rule=rule.name,
                tool=rule.tool,
                template_request=hit if isinstance(hit, DataRequest) else None,
            )
    default_tool = "sql_query" if ctx.node == "data" else "rag_search"
    return DispatchDecision(layer="fixed", rule="default_fixed", tool=default_tool)
