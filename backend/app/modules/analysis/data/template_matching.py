"""T10: deterministic Layer-1 template matching and evidence assembly.

When a question and its frozen Planner scope are an exact fit for a registered
parameterized template, DataAgent runs ``template_query`` through the toolset
with zero model calls and validates the result through the same deterministic
metric and shape contracts as generated SQL.  Permission, scope or circuit
failures stop immediately and never fall back to generated SQL.
"""

from __future__ import annotations

import re
from datetime import date

from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.data_request import DataRequest, RegionCode
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.data.query_registry import render_compiled_sql
from app.modules.analysis.data.query_validation import assess_query_result
from app.modules.analysis.metrics.claim_validation import assess_numeric_assertion
from app.modules.analysis.metrics.metric_validation import assess_metric_query
from app.modules.analysis.tool_protocol import Toolset

_COMPARISON_PERIOD = re.compile(
    r"^(20\d{2})-(0[1-9]|1[0-2])\s+compared_to\s+(20\d{2})-(0[1-9]|1[0-2])$"
)
_REGION_MAP: dict[str, RegionCode] = {
    "华东": "EAST",
    "华东区": "EAST",
    "EAST": "EAST",
    "华南": "SOUTH",
    "华南区": "SOUTH",
    "SOUTH": "SOUTH",
    "华北": "NORTH",
    "华北区": "NORTH",
    "NORTH": "NORTH",
    "华西": "WEST",
    "华西区": "WEST",
    "WEST": "WEST",
}
_ALL_REGIONS_PHRASES = (
    "各区域",
    "各个区域",
    "全部区域",
    "所有区域",
    "每个区域",
    "分区域",
)
_EXCLUDED_TERMS = (
    "客户",
    "产品",
    "品类",
    "类别",
    "销售代表",
    "渠道",
    "毛利",
    "利润",
    "退款",
    "退货",
    "客诉",
    "工单",
    "回款",
    "逾期",
    "发票",
    "库存",
    "周转",
    "订单数",
    "笔数",
    "客单价",
    "费用",
    "为什么",
    "原因",
    "如果",
    "若",
    "能否",
    "为空",
)
_REQUIRED_SALES_ORDER_COLS = frozenset(
    {"id", "customer_id", "order_date", "status", "total_amount"}
)
_REQUIRED_CUSTOMER_COLS = frozenset({"id", "region_code"})


def _schema_supports_regional_revenue(catalog: SnapshotCatalog | None) -> bool:
    if catalog is None:
        return False
    orders = set(catalog.tables.get("sales_orders") or ())
    customers = set(catalog.tables.get("customers") or ())
    return _REQUIRED_SALES_ORDER_COLS.issubset(
        orders
    ) and _REQUIRED_CUSTOMER_COLS.issubset(customers)


def _intent_compatible(plan: object) -> bool:
    if not isinstance(plan, dict):
        return True
    intent = plan.get("intent")
    if not isinstance(intent, dict):
        return True
    kind = intent.get("kind")
    if kind is not None and kind not in ("business_comparison", "business_metric"):
        return False
    caps = [
        str(item)
        for item in (intent.get("required_capabilities") or [])
        if item != "document_evidence"
    ]
    return not any(term in cap for cap in caps for term in _EXCLUDED_TERMS)


def match_template_request(
    question: str,
    *,
    plan: object,
    evaluation_scope: dict[str, object] | None,
    catalog: SnapshotCatalog | None,
) -> DataRequest | None:
    """T10 补全练习：当问题与范围精确命中 regional_revenue_comparison 模板时返回 DataRequest，否则返回 None。

    输入：
      question          有效问题文本（如 "比较华南区2025年9月与8月已交付订单销售额。"）。
      plan              Planner 输出字典（可能为 None 或空字典）。
      evaluation_scope  已校验的 {"entities": [...], "period": "..."} 或 None。
      catalog           当前公司数据源的表结构快照，可能为 None。
    命中必须同时满足：
      1. _schema_supports_regional_revenue(catalog) 与 _intent_compatible(plan) 均为 True。
      2. question 同时包含 "已交付" 和 "销售额"，且不包含 _EXCLUDED_TERMS 中的任何词。
      3. evaluation_scope 非空，其 "period" 匹配 _COMPARISON_PERIOD，提取出两个不同的
         月初 date（current_month 和 comparison_month）。
      4. 区域判定（看 evaluation_scope["entities"]）：
         - 若有 1 个实体且去空白后在 _REGION_MAP 中 → region = _REGION_MAP[该实体]；
         - 若实体列表为空（或只含 _ALL_REGIONS_PHRASES 里的词），且 question 含其中任一词 → region = None；
         - 其余情况（多个实体、未知实体、未提及各区域的空实体）→ 返回 None。
    输出：DataRequest(query_id="regional_revenue_comparison", region=..., current_month=..., comparison_month=...) 或 None。
    """
    if not _schema_supports_regional_revenue(catalog) or not _intent_compatible(plan):
        return None
    if (
        "已交付" not in question
        or "销售额" not in question
        or any(term in question for term in _EXCLUDED_TERMS)
    ):
        return None
    if not isinstance(evaluation_scope, dict):
        return None
    period = evaluation_scope.get("period")
    match = _COMPARISON_PERIOD.fullmatch(period) if isinstance(period, str) else None
    if match is None:
        return None
    current_month = date(int(match.group(1)), int(match.group(2)), 1)
    comparison_month = date(int(match.group(3)), int(match.group(4)), 1)
    if current_month == comparison_month:
        return None
    entities = evaluation_scope.get("entities")
    if not isinstance(entities, list):
        return None
    # The Planner sometimes writes "各区域" as the entity instead of leaving it empty.
    if entities and all(str(e).strip() in _ALL_REGIONS_PHRASES for e in entities):
        entities = []
    region: RegionCode | None
    if len(entities) == 1:
        mapped = _REGION_MAP.get(str(entities[0]).strip())
        if mapped is None:
            return None
        region = mapped
    elif len(entities) == 0 and any(
        phrase in question for phrase in _ALL_REGIONS_PHRASES
    ):
        region = None
    else:
        return None
    return DataRequest(
        query_id="regional_revenue_comparison",
        region=region,
        current_month=current_month,
        comparison_month=comparison_month,
    )


def template_contract(request: DataRequest) -> QueryContract:
    expected = (
        ["月份", "销售额"] if request.region is not None else ["区域", "月份", "销售额"]
    )
    return QueryContract(
        required_concepts=["已交付订单销售额"],
        expected_columns=expected,
        result_kind="comparison",
        empty_result_policy="no_matching_records",
        metric_definition_ref="revenue/v1",
        time_scope_column="sales_orders.order_date",
    )


def execute_template_route(
    request: DataRequest,
    *,
    tools: Toolset,
    evaluation_scope: dict[str, object] | None,
    build_evidence,
) -> AgentOutput | None:
    """Run ``template_query`` and build evidence identical in shape to fixed SQL.

    Returns ``None`` only when the template ID itself is unimplemented so the
    caller can fall back to fixed SQL; permission, scope and infrastructure
    errors return a failed ``AgentOutput`` immediately without escalation.
    """
    attempts = {"model_attempts": 0, "sql_attempts": 0, "template_attempts": 1}
    result = tools.call("template_query", request.model_dump(mode="json"))
    if not result.success:
        if result.error_code == "template_query_not_implemented":
            return None
        return AgentOutput(
            success=False,
            attempts=attempts,
            error=result.error or "经营数据模板查询失败。",
            error_code=result.error_code or "template_query_execution_failed",
        )
    columns = result.data.get("columns") if result.data else []
    rows = result.data.get("rows") if result.data else []
    sql = render_compiled_sql(request)
    contract = template_contract(request)
    metric_assessment = assess_metric_query(
        sql, contract, evaluation_scope=evaluation_scope
    )
    assessment = assess_query_result(columns=columns, rows=rows, contract=contract)
    claim_assessment = assess_numeric_assertion(
        None, columns=columns, rows=rows, metric_status=metric_assessment.status
    )
    evidence = build_evidence(
        sql=sql,
        purpose="按已登记模板比较区域月度已交付订单销售额",
        contract=contract,
        columns=columns,
        rows=rows,
        assessment=assessment,
        claim_assessment=claim_assessment,
        metric_assessment=metric_assessment,
    )
    if metric_assessment.status != "supported":
        return AgentOutput(
            success=False,
            attempts=attempts,
            error=metric_assessment.reason,
            error_code="metric_contract_" + metric_assessment.status,
            evidence=[evidence],
        )
    if assessment.status != "supported":
        return AgentOutput(
            success=False,
            attempts=attempts,
            error=assessment.reason,
            error_code=assessment.status,
            evidence=[evidence],
        )
    return AgentOutput(
        success=True, answer=None, attempts=attempts, evidence=[evidence]
    )
