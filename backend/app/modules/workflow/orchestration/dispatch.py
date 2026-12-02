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
_EXPLORATION_PHRASES = (
    "表现最差",
    "流失迹象",
    "拖后腿",
    "主要集中",
    "整体怎么样",
    "重点关注",
)
_REPORT_DEPENDENCY_PHRASES = (
    "下游结论",
    "重新审核",
    "版本差异",
    "历史报告",
)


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


def _has_any(text: str, words: Sequence[str]) -> bool:
    return any(word in text for word in words)


def _matches_regional_template(ctx: DispatchContext) -> DataRequest | None:
    return match_template_request(
        ctx.question,
        plan=ctx.plan,
        evaluation_scope=ctx.evaluation_scope,
        catalog=ctx.catalog,
    )


def _needs_data_exploration(ctx: DispatchContext) -> bool:
    period = (ctx.evaluation_scope or {}).get("period")
    if period == "unspecified":
        return True
    if period is None and ctx.facts.period_is_relative:
        return True
    return _has_any(ctx.question, _EXPLORATION_PHRASES)


def _is_multi_step_data_query(ctx: DispatchContext) -> bool:
    # Phrases come from development cases only; held-out cases must not tune rules.
    # shortcut: keyword phrases, not Planner facts; replace when R7 adds plan-level signals.
    q = ctx.question
    if _has_any(q, ("每个月都比上个月", "逐月下降", "逐月上升")):
        return True
    if _has_any(q, ("退款", "退货")) and "客诉" in q:
        return True
    return (
        _has_any(q, ("最高", "最多"))
        and "笔" in q
        and _has_any(q, ("哪些区域", "每个区域", "各区域"))
    )


def _needs_knowledge_lookup(ctx: DispatchContext) -> bool:
    return _has_any(ctx.question, _REPORT_DEPENDENCY_PHRASES)


DISPATCH_TABLE: tuple[DispatchRule, ...] = (
    DispatchRule(
        name="regional_revenue_template",
        node="data",
        layer="template",
        matches=_matches_regional_template,
        tool="template_query",
    ),
    DispatchRule(
        name="vague_needs_exploration",
        node="data",
        layer="model_chosen",
        matches=_needs_data_exploration,
    ),
    DispatchRule(
        name="multi_step_large_result",
        node="data",
        layer="model_chosen",
        matches=_is_multi_step_data_query,
    ),
    DispatchRule(
        name="dependency_invalidation",
        node="knowledge",
        layer="model_chosen",
        matches=_needs_knowledge_lookup,
    ),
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
