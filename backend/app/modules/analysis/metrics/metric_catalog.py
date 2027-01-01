"""Versioned metric definitions for the managed demonstration business source.

Schema discovery can tell us a column exists.  It cannot tell us what that
column means, which filters are mandatory, or what unit it carries.  Those
facts live here as reviewed, source-controlled product configuration.
"""

import re
from dataclasses import dataclass
from typing import Literal

MetricUnit = Literal["CNY", "count", "days"]

# W2-0: (divisor, name) a result column may show instead of the metric's own unit.
UNIT_CONVERSIONS: dict[MetricUnit, tuple[tuple[int, str], ...]] = {
    "CNY": ((10_000, "万元"), (100_000_000, "亿元")),
}


def named_unit(column: str) -> str | None:
    """The converted unit a column name states; the tail of 百万元 is not one."""
    match = re.search(r"(?<![十百千万亿\d])(?:万元|亿元)", column)
    return match[0] if match else None


# Metric check results whose rows may be stated.  "unregistered" (W2-0) passed the
# checks but uses the model's own definition, so everything shown from it says so.
USABLE_METRIC_STATUSES = ("supported", "unregistered")


@dataclass(frozen=True)
class MetricDefinition:
    reference: str
    display_name: str
    unit: MetricUnit
    source_columns: frozenset[str]
    aggregate_source_column: str
    aggregate_function: Literal["SUM", "COUNT", "AVG"]
    time_column: str
    time_semantics: Literal["business_calendar_date"]
    mandatory_equals: tuple[tuple[str, str], ...] = ()
    rounding_scale: int = 0
    zero_denominator_policy: Literal["not_applicable", "insufficient"] = (
        "not_applicable"
    )
    # Accepted spellings when the aggregate argument is a formula, not one column.
    aggregate_expressions: tuple[str, ...] = ()
    # Explicit status-scope statement when the source table has a status column
    # and this version intentionally includes all statuses (no mandatory filter).
    status_scope_note: str = ""
    # Columns that would turn the figure into one this version does not define.
    forbidden_columns: frozenset[str] = frozenset()
    # A condition on time_column needs a start: "up to a day" is another figure.
    requires_start_date: bool = False
    # Shown only for a question that asks for it: listed elsewhere, it draws the
    # model into figures nobody asked for.  Looking it up by name always works.
    on_request: bool = False
    # shortcut: prompt-list only when this literal substring is in the question;
    # non-matching synonyms omit it from prompts until SQL replay cassettes refresh.
    listed_for: str = ""
    # Said in the answer only, never in a prompt.
    synonym_note: str = ""

    @property
    def column_name(self) -> str:
        """W2-6: the machine name a result column carries, revenue for revenue/v1."""
        return self.reference.split("/", 1)[0]

    @property
    def aggregate_display(self) -> str:
        argument = (
            self.aggregate_expressions[0]
            if self.aggregate_expressions
            else self.aggregate_source_column
        )
        return f"{self.aggregate_function}({argument})"


_LINE_AMOUNT = "sales_order_items.line_amount"
_UNIT_COST = "sales_order_items.unit_cost"
_QUANTITY = "sales_order_items.quantity"
# Summed per invoice in a subquery: joining payments would repeat an invoice.
_PAID_ON_INVOICE = (
    "COALESCE((SELECT SUM(payments.amount) "
    "FROM payments WHERE invoices.id = payments.invoice_id), 0)"
)

METRIC_DEFINITIONS = {
    "revenue/v1": MetricDefinition(
        reference="revenue/v1",
        display_name="销售额",
        unit="CNY",
        source_columns=frozenset(
            {
                "sales_orders.total_amount",
                "sales_orders.order_date",
                "sales_orders.status",
            }
        ),
        aggregate_source_column="sales_orders.total_amount",
        aggregate_function="SUM",
        time_column="sales_orders.order_date",
        time_semantics="business_calendar_date",
        mandatory_equals=(("sales_orders.status", "delivered"),),
        rounding_scale=2,
        synonym_note="“收入”和“销售额”在系统里是同一指标",
    ),
    "ticket_count/v1": MetricDefinition(
        reference="ticket_count/v1",
        display_name="客诉数量",
        unit="count",
        source_columns=frozenset(
            {
                "service_tickets.id",
                "service_tickets.opened_date",
            }
        ),
        aggregate_source_column="service_tickets.id",
        aggregate_function="COUNT",
        time_column="service_tickets.opened_date",
        time_semantics="business_calendar_date",
    ),
    "delivered_order_count/v1": MetricDefinition(
        reference="delivered_order_count/v1",
        display_name="已交付订单数",
        unit="count",
        source_columns=frozenset(
            {
                "sales_orders.id",
                "sales_orders.order_date",
                "sales_orders.status",
            }
        ),
        aggregate_source_column="sales_orders.id",
        aggregate_function="COUNT",
        time_column="sales_orders.order_date",
        time_semantics="business_calendar_date",
        mandatory_equals=(("sales_orders.status", "delivered"),),
    ),
    "gross_profit/v1": MetricDefinition(
        reference="gross_profit/v1",
        display_name="毛利",
        unit="CNY",
        source_columns=frozenset(
            {
                "sales_order_items.line_amount",
                "sales_order_items.unit_cost",
                "sales_order_items.quantity",
                "sales_orders.order_date",
                "sales_orders.status",
            }
        ),
        aggregate_source_column="sales_order_items.line_amount",
        aggregate_function="SUM",
        time_column="sales_orders.order_date",
        time_semantics="business_calendar_date",
        mandatory_equals=(("sales_orders.status", "delivered"),),
        rounding_scale=2,
        aggregate_expressions=(
            f"{_LINE_AMOUNT} - {_UNIT_COST} * {_QUANTITY}",
            f"{_LINE_AMOUNT} - {_QUANTITY} * {_UNIT_COST}",
            f"{_LINE_AMOUNT} - ({_UNIT_COST} * {_QUANTITY})",
            f"{_LINE_AMOUNT} - ({_QUANTITY} * {_UNIT_COST})",
        ),
    ),
    "expense_amount/v1": MetricDefinition(
        reference="expense_amount/v1",
        display_name="费用金额",
        unit="CNY",
        source_columns=frozenset(
            {"expense_entries.amount", "expense_entries.expense_date"}
        ),
        aggregate_source_column="expense_entries.amount",
        aggregate_function="SUM",
        time_column="expense_entries.expense_date",
        time_semantics="business_calendar_date",
        rounding_scale=2,
    ),
    "revenue_target/v1": MetricDefinition(
        reference="revenue_target/v1",
        display_name="收入目标",
        unit="CNY",
        source_columns=frozenset(
            {"monthly_budgets.revenue_target", "monthly_budgets.month"}
        ),
        aggregate_source_column="monthly_budgets.revenue_target",
        aggregate_function="SUM",
        time_column="monthly_budgets.month",
        time_semantics="business_calendar_date",
        rounding_scale=2,
    ),
    "payment_amount/v1": MetricDefinition(
        reference="payment_amount/v1",
        display_name="回款金额",
        unit="CNY",
        source_columns=frozenset({"payments.amount", "payments.payment_date"}),
        aggregate_source_column="payments.amount",
        aggregate_function="SUM",
        time_column="payments.payment_date",
        time_semantics="business_calendar_date",
        rounding_scale=2,
    ),
    "invoice_amount/v1": MetricDefinition(
        reference="invoice_amount/v1",
        display_name="开票金额",
        unit="CNY",
        source_columns=frozenset({"invoices.invoice_amount", "invoices.invoice_date"}),
        aggregate_source_column="invoices.invoice_amount",
        aggregate_function="SUM",
        time_column="invoices.invoice_date",
        time_semantics="business_calendar_date",
        rounding_scale=2,
        status_scope_note="不按状态筛，含全部状态",
    ),
    "invoice_count/v1": MetricDefinition(
        reference="invoice_count/v1",
        display_name="发票数量",
        unit="count",
        source_columns=frozenset({"invoices.id", "invoices.invoice_date"}),
        aggregate_source_column="invoices.id",
        aggregate_function="COUNT",
        time_column="invoices.invoice_date",
        time_semantics="business_calendar_date",
        status_scope_note="不按状态筛，含全部状态",
    ),
    "discount_amount/v1": MetricDefinition(
        reference="discount_amount/v1",
        display_name="已交付订单折扣金额",
        unit="CNY",
        source_columns=frozenset(
            {
                "sales_orders.discount_amount",
                "sales_orders.order_date",
                "sales_orders.status",
            }
        ),
        aggregate_source_column="sales_orders.discount_amount",
        aggregate_function="SUM",
        time_column="sales_orders.order_date",
        time_semantics="business_calendar_date",
        mandatory_equals=(("sales_orders.status", "delivered"),),
        rounding_scale=2,
    ),
    "sales_quantity/v1": MetricDefinition(
        reference="sales_quantity/v1",
        display_name="已交付销售数量",
        unit="count",
        source_columns=frozenset(
            {
                "sales_order_items.quantity",
                "sales_orders.order_date",
                "sales_orders.status",
            }
        ),
        aggregate_source_column="sales_order_items.quantity",
        aggregate_function="SUM",
        time_column="sales_orders.order_date",
        time_semantics="business_calendar_date",
        mandatory_equals=(("sales_orders.status", "delivered"),),
    ),
    "order_item_amount/v1": MetricDefinition(
        reference="order_item_amount/v1",
        display_name="已交付订单明细销售额",
        unit="CNY",
        source_columns=frozenset(
            {
                "sales_order_items.line_amount",
                "sales_orders.order_date",
                "sales_orders.status",
            }
        ),
        aggregate_source_column="sales_order_items.line_amount",
        aggregate_function="SUM",
        time_column="sales_orders.order_date",
        time_semantics="business_calendar_date",
        mandatory_equals=(("sales_orders.status", "delivered"),),
        rounding_scale=2,
    ),
    "avg_ticket_resolution_days/v1": MetricDefinition(
        reference="avg_ticket_resolution_days/v1",
        display_name="客诉平均解决天数",
        unit="days",
        source_columns=frozenset(
            {"service_tickets.resolution_days", "service_tickets.opened_date"}
        ),
        aggregate_source_column="service_tickets.resolution_days",
        aggregate_function="AVG",
        time_column="service_tickets.opened_date",
        time_semantics="business_calendar_date",
        rounding_scale=2,
        status_scope_note="不按状态筛，含全部状态",
    ),
    "avg_order_amount/v1": MetricDefinition(
        reference="avg_order_amount/v1",
        display_name="已交付订单平均金额",
        unit="CNY",
        source_columns=frozenset(
            {
                "sales_orders.total_amount",
                "sales_orders.order_date",
                "sales_orders.status",
            }
        ),
        aggregate_source_column="sales_orders.total_amount",
        aggregate_function="AVG",
        time_column="sales_orders.order_date",
        time_semantics="business_calendar_date",
        mandatory_equals=(("sales_orders.status", "delivered"),),
        rounding_scale=2,
    ),
    "refund_amount/v1": MetricDefinition(
        reference="refund_amount/v1",
        display_name="退款金额",
        unit="CNY",
        source_columns=frozenset({"returns.refund_amount", "returns.return_date"}),
        aggregate_source_column="returns.refund_amount",
        aggregate_function="SUM",
        time_column="returns.return_date",
        time_semantics="business_calendar_date",
        rounding_scale=2,
        status_scope_note="不按状态筛，含全部状态",
    ),
    "return_count/v1": MetricDefinition(
        reference="return_count/v1",
        display_name="退货笔数",
        unit="count",
        source_columns=frozenset({"returns.id", "returns.return_date"}),
        aggregate_source_column="returns.id",
        aggregate_function="COUNT",
        time_column="returns.return_date",
        time_semantics="business_calendar_date",
        status_scope_note="不按状态筛，含全部状态",
    ),
    "purchase_order_count/v1": MetricDefinition(
        reference="purchase_order_count/v1",
        display_name="采购订单数",
        unit="count",
        source_columns=frozenset({"purchase_orders.id", "purchase_orders.order_date"}),
        aggregate_source_column="purchase_orders.id",
        aggregate_function="COUNT",
        time_column="purchase_orders.order_date",
        time_semantics="business_calendar_date",
        status_scope_note="不按状态筛，含全部状态",
    ),
    "purchase_order_amount/v1": MetricDefinition(
        reference="purchase_order_amount/v1",
        display_name="采购金额",
        unit="CNY",
        source_columns=frozenset(
            {"purchase_orders.total_cost", "purchase_orders.order_date"}
        ),
        aggregate_source_column="purchase_orders.total_cost",
        aggregate_function="SUM",
        time_column="purchase_orders.order_date",
        time_semantics="business_calendar_date",
        rounding_scale=2,
        status_scope_note="不按状态筛，含全部状态",
    ),
    "shipment_count/v1": MetricDefinition(
        reference="shipment_count/v1",
        display_name="发运单数",
        unit="count",
        source_columns=frozenset({"shipments.id", "shipments.shipped_date"}),
        aggregate_source_column="shipments.id",
        aggregate_function="COUNT",
        time_column="shipments.shipped_date",
        time_semantics="business_calendar_date",
        status_scope_note="不按状态筛，含全部状态",
    ),
    "purchase_order_item_amount/v1": MetricDefinition(
        reference="purchase_order_item_amount/v1",
        display_name="采购明细金额",
        unit="CNY",
        source_columns=frozenset(
            {
                "purchase_order_items.line_cost",
                "purchase_orders.order_date",
            }
        ),
        aggregate_source_column="purchase_order_items.line_cost",
        aggregate_function="SUM",
        time_column="purchase_orders.order_date",
        time_semantics="business_calendar_date",
        rounding_scale=2,
        status_scope_note="不按状态筛，含全部状态",
        # shortcut: literal "采购" trigger keeps existing SQL replay cassettes untouched;
        # remove when SQL replay cassettes are re-recorded in full.
        listed_for="采购",
    ),
    # Last: it is listed for balance questions only, after the shared prompt prefix.
    "open_receivable/v1": MetricDefinition(
        reference="open_receivable/v1",
        display_name="应收未收余额（未回款余额）",
        unit="CNY",
        source_columns=frozenset(
            {
                "invoices.id",
                "invoices.invoice_amount",
                "invoices.invoice_date",
                "payments.amount",
                "payments.invoice_id",
            }
        ),
        aggregate_source_column="invoices.invoice_amount",
        aggregate_function="SUM",
        time_column="invoices.invoice_date",
        time_semantics="business_calendar_date",
        rounding_scale=2,
        aggregate_expressions=(f"invoices.invoice_amount - {_PAID_ON_INVOICE}",),
        status_scope_note=(
            "不按状态筛，含全部状态；只算当前未收，不能用于逾期余额或截至某日的余额"
        ),
        # All payments are subtracted, so it is only right as of now.
        forbidden_columns=frozenset({"invoices.due_date", "payments.payment_date"}),
        requires_start_date=True,
        on_request=True,
    ),
}


def get_metric_definition(reference: str | None) -> MetricDefinition | None:
    if not isinstance(reference, str):
        return None
    return METRIC_DEFINITIONS.get(reference)
