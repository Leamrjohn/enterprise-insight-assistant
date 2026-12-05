"""D6 只读探针：指标门禁对“未登记进 BUSINESS_JOINS 的一对多关联”的放行率。不连库、不调模型。"""
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.metrics.metric_validation import assess_metric_query

def contract(ref, col, concept):
    return QueryContract.model_validate({"required_concepts": [concept], "expected_columns": [concept],
        "result_kind": "aggregate", "metric_definition_ref": ref, "time_scope_column": col})

REV = contract("revenue/v1", "sales_orders.order_date", "销售额")
EXP = contract("expense_amount/v1", "expense_entries.expense_date", "费用")
TIX = contract("ticket_count/v1", "service_tickets.opened_date", "工单数")
CNT = contract("delivered_order_count/v1", "sales_orders.order_date", "订单数")
W = "o.status = 'delivered' AND o.order_date >= DATE '2025-01-01' AND o.order_date < DATE '2026-01-01'"
S = "SELECT SUM(o.total_amount) FROM sales_orders o"
K = "SELECT COUNT(o.id) FROM sales_orders o"
TW = "t.opened_date >= DATE '2025-01-01'"
EW = "e.expense_date >= DATE '2025-01-01'"
# (名称, 合同, SQL, 期望) 期望 fanout=应拒绝，ok=一对一/多对一应放行
CASES = [
 ("rev_crm_notes_via_customer", REV, f"{S} JOIN customers c ON c.id=o.customer_id JOIN crm_notes n ON n.customer_id=c.id WHERE {W}", "fanout"),
 ("rev_crm_notes_via_rep", REV, f"{S} JOIN employees m ON m.id=o.sales_rep_id JOIN crm_notes n ON n.employee_id=m.id WHERE {W}", "fanout"),
 ("rev_documents_via_customer", REV, f"{S} JOIN customers c ON c.id=o.customer_id JOIN business_documents d ON d.related_customer_id=c.id WHERE {W}", "fanout"),
 ("rev_returns_via_items", REV, f"{S} JOIN sales_order_items i ON i.order_id=o.id JOIN returns r ON r.order_item_id=i.id WHERE {W}", "fanout"),
 ("rev_inventory_via_items_products", REV, f"{S} JOIN sales_order_items i ON i.order_id=o.id JOIN inventory_movements v ON v.product_id=i.product_id WHERE {W}", "fanout"),
 ("rev_customers_of_manager", REV, f"{S} JOIN customers c ON c.id=o.customer_id JOIN employees m ON m.id=c.account_manager_id JOIN customers c2 ON c2.account_manager_id=m.id WHERE {W}", "fanout"),
 ("rev_budget_via_rep_costcenter", REV, f"{S} JOIN employees m ON m.id=o.sales_rep_id JOIN monthly_budgets b ON b.cost_center_id=m.cost_center_id WHERE {W}", "fanout"),
 ("rev_tickets_via_customer", REV, f"{S} JOIN service_tickets t ON t.customer_id=o.customer_id WHERE {W}", "fanout"),
 ("rev_shipments_1to1", REV, f"{S} JOIN shipments s ON s.order_id=o.id WHERE {W}", "ok"),
 ("rev_invoices_1to1", REV, f"{S} JOIN invoices iv ON iv.order_id=o.id WHERE {W}", "ok"),
 ("rev_customer_n_to_1", REV, f"{S} JOIN customers c ON c.id=o.customer_id WHERE {W}", "ok"),
 ("rev_rep_n_to_1", REV, f"{S} JOIN employees m ON m.id=o.sales_rep_id WHERE {W}", "ok"),
 ("cnt_crm_notes_via_customer", CNT, f"{K} JOIN customers c ON c.id=o.customer_id JOIN crm_notes n ON n.customer_id=c.id WHERE {W}", "fanout"),
 ("cnt_payments_via_invoice", CNT, f"{K} JOIN invoices iv ON iv.order_id=o.id JOIN payments p ON p.invoice_id=iv.id WHERE {W}", "fanout"),
 ("exp_employees_via_cc", EXP, f"SELECT SUM(e.amount) FROM expense_entries e JOIN cost_centers cc ON cc.id=e.cost_center_id JOIN employees m ON m.cost_center_id=cc.id WHERE {EW}", "fanout"),
 ("exp_budgets_via_cc", EXP, f"SELECT SUM(e.amount) FROM expense_entries e JOIN monthly_budgets b ON b.cost_center_id=e.cost_center_id WHERE {EW}", "fanout"),
 ("exp_cc_n_to_1", EXP, f"SELECT SUM(e.amount) FROM expense_entries e JOIN cost_centers cc ON cc.id=e.cost_center_id WHERE {EW}", "ok"),
 ("tix_items_via_order", TIX, f"SELECT COUNT(t.id) FROM service_tickets t JOIN sales_order_items i ON i.order_id=t.order_id WHERE {TW}", "fanout"),
 ("tix_crm_notes_via_customer", TIX, f"SELECT COUNT(t.id) FROM service_tickets t JOIN crm_notes n ON n.customer_id=t.customer_id WHERE {TW}", "fanout"),
 ("tix_inventory_via_product", TIX, f"SELECT COUNT(t.id) FROM service_tickets t JOIN inventory_movements v ON v.product_id=t.product_id WHERE {TW}", "fanout"),
 ("tix_po_items_via_product", TIX, f"SELECT COUNT(t.id) FROM service_tickets t JOIN purchase_order_items pi ON pi.product_id=t.product_id WHERE {TW}", "fanout"),
 ("tix_customer_n_to_1", TIX, f"SELECT COUNT(t.id) FROM service_tickets t JOIN customers c ON c.id=t.customer_id WHERE {TW}", "ok"),
]
fan_pass = fan_total = ok_block = ok_total = 0
for name, c, sql, expect in CASES:
    a = assess_metric_query(sql, c)
    supported = a.status == "supported"
    if expect == "fanout":
        fan_total += 1; fan_pass += supported
    else:
        ok_total += 1; ok_block += not supported
    flag = "WRONG" if (expect == "fanout") == supported else "ok   "
    print(f"{flag} {expect:<6} {a.status:<12} {name}: {a.reason[:50]}")
print(f"SUMMARY fanout_released={fan_pass}/{fan_total} correct_rejected={ok_block}/{ok_total}")
