"""V01-B 只读探针：P0-d 修复后 assess_metric_query 对 fan-out / 伪筛选的残余放行。

不连库、不调模型。在 backend 目录用 runvenv.py 运行。
"""
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.metric_validation import assess_metric_query

C = QueryContract.model_validate(
    {
        "required_concepts": ["销售额"],
        "expected_columns": ["销售额"],
        "result_kind": "aggregate",
        "metric_definition_ref": "revenue/v1",
        "time_scope_column": "sales_orders.order_date",
    }
)
W = "o.status = 'delivered' AND o.order_date >= DATE '2025-08-01'"
CASES = {
    "plain_ok": f"SELECT SUM(o.total_amount) FROM sales_orders o WHERE {W}",
    "join_items_direct": f"SELECT SUM(o.total_amount) FROM sales_orders o JOIN sales_order_items i ON i.order_id=o.id WHERE {W}",
    "cte_fanout": f"WITH x AS (SELECT o.* FROM sales_orders o JOIN sales_order_items i ON i.order_id=o.id WHERE {W}) SELECT SUM(x.total_amount) FROM x",
    "derived_fanout": f"SELECT SUM(t.total_amount) FROM (SELECT o.total_amount, o.status FROM sales_orders o JOIN sales_order_items i ON i.order_id=o.id WHERE {W}) t",
    "not_filter": "SELECT SUM(o.total_amount) FROM sales_orders o WHERE NOT (o.status = 'delivered')",
    "or_filter": "SELECT SUM(o.total_amount) FROM sales_orders o WHERE o.status = 'delivered' OR o.status='cancelled'",
    "case_filter": "SELECT SUM(o.total_amount), SUM(CASE WHEN o.status='delivered' THEN 1 ELSE 0 END) FROM sales_orders o",
    "filter_in_cte_only": "WITH d AS (SELECT * FROM sales_orders o WHERE o.status='delivered') SELECT SUM(o.total_amount) FROM sales_orders o",
    "left_join_tickets": f"SELECT SUM(o.total_amount) FROM sales_orders o LEFT JOIN service_tickets s ON s.order_id=o.id WHERE {W}",
    "join_shipments": f"SELECT SUM(o.total_amount) FROM sales_orders o JOIN shipments s ON s.order_id=o.id WHERE {W}",
    "join_returns": f"SELECT SUM(o.total_amount) FROM sales_orders o JOIN returns r ON r.order_id=o.id WHERE {W}",
    "join_unknown_lookup": f"SELECT SUM(o.total_amount) FROM sales_orders o JOIN order_notes n ON n.order_id=o.id WHERE {W}",
}
for name, sql in CASES.items():
    a = assess_metric_query(sql, C)
    print(f"{a.status:<12} {name}: {a.reason[:60]}")

# 未登记在 BUSINESS_JOINS 的一对多表（shortcut 注释承认“不判”）
EXTRA = {
    "crm_notes_via_customer": f"SELECT SUM(o.total_amount) FROM sales_orders o JOIN customers c ON c.id=o.customer_id JOIN crm_notes n ON n.customer_id=c.id WHERE {W}",
    "employees_via_cost_center": "SELECT SUM(e.amount) FROM expense_entries e JOIN cost_centers cc ON cc.id=e.cost_center_id JOIN employees m ON m.cost_center_id=cc.id WHERE e.expense_date >= DATE '2025-08-01'",
}
for name, sql in EXTRA.items():
    ref, col = ("expense_amount/v1", "expense_entries.expense_date") if "expense" in sql else ("revenue/v1", "sales_orders.order_date")
    c = QueryContract.model_validate({**C.model_dump(), "metric_definition_ref": ref, "time_scope_column": col})
    a = assess_metric_query(sql, c)
    print(f"{a.status:<12} {name}: {a.reason[:60]}")
