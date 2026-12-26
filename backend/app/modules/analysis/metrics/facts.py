"""Deterministically derive facts from controlled data evidence only."""

import re
from typing import NamedTuple

from app.modules.analysis.metrics.derived import derive_statements
from app.modules.analysis.metrics.metric_catalog import (
    METRIC_DEFINITIONS,
    USABLE_METRIC_STATUSES,
)
from app.modules.knowledge.rag.validity import business_today
from app.modules.reporting.schemas import ConfirmedFact, DataEvidence
from app.modules.runtime.context_budget import DERIVED_FACT_PREFIX, MODEL_FACT_ROWS

# Names any query may use; the SQL prompt lists them (sql_generation.py).
GENERAL_COLUMN_NAMES = {
    "month": "月份",
    "order_date": "下单日期",
    "region": "区域",
    "region_name": "区域",
    "customer": "客户",
    "customer_name": "客户",
    "customer_level": "客户等级",
    "product": "产品",
    "product_name": "产品",
    "product_category": "产品品类",
    "sales_rep": "销售代表",
    "status": "状态",
    "growth_rate": "增长率",
    "change_amount": "变化额",
    "share": "占比",
}
# Not offered to the model: a registered metric goes by its catalog name instead.
_METRIC_SYNONYMS = {
    "order_count": "订单数量",
    "total_orders": "订单数量",
    "total_sales": "销售额",
    "sales_amount": "销售额",
    "total_amount": "订单金额",
    "average_order_value": "平均订单金额",
    "avg_order_value": "平均订单金额",
}
_METRIC_NAMES = {
    definition.column_name: definition for definition in METRIC_DEFINITIONS.values()
}
_DISPLAY_NAMES = {metric.display_name for metric in METRIC_DEFINITIONS.values()}
# W2-0: names that read as a registered metric; a query that declares none may not
# use them.
REGISTERED_COLUMN_NAMES = {
    *(name.lower() for name in _DISPLAY_NAMES),
    *_METRIC_NAMES,
    *(name for name, label in _METRIC_SYNONYMS.items() if label in _DISPLAY_NAMES),
}
_UNREGISTERED = "（列名未登记）"
# No digits: the model chose the name, so a number in it is backed by nothing.
_PLAIN_NAME = re.compile(r"[a-z][a-z_]{0,39}")
# #281: a Chinese name reads as one when it ends in what a column holds.
# shortcut: word lists, none can be complete; an unlisted name shows as its position
# and a verdict worded as a noun (高风险客户数) stays. The machine names of #280 end it.
_COLUMN_UNIT = (
    r"[（(](?:%|％|百分点|元|千元|万元|亿元|天|件|个|笔|单|台|人|次|含税|不含税)[）)]"
)
_COLUMN_NOUN = (
    r"[额数量率值价费款度型类级名号码日期份年季周天比人员金]"
    r"|成本|费用|利润|毛利|净利|收入|支出|目标|预算|余额|库存"
    r"|比例|百分比|百分点|同比|环比|[同环]比(?:增长|变化|变动)|变化|差异|差距"
    r"|合计|总计|小计|排名|名次|指标|得分|评分|指数"
    r"|名称|姓名|ID|SKU|编号|标识|状态|情况|原因|类别|品类|品牌|规格|渠道|方式|来源"
    r"|地区|区域|大区|省份|城市|国家|部门|团队|公司|中心|行业|仓库"
    r"|客户|供应商|产品|商品|代表|经理|订单|发票|合同|工单|客诉|项目|时间|时长"
    r"|年[/-]?月|备注|描述"
)
_CHINESE_NAME = re.compile(
    rf"(?:是否[A-Za-z\u4e00-\u9fff]{{1,12}}"
    rf"|[A-Za-z\u4e00-\u9fff_/-]{{0,18}}(?:{_COLUMN_NOUN}))(?:{_COLUMN_UNIT})?"
)
_VERDICT = re.compile(
    r"(?<!原)因|由于|导致|造成|使得|所致|表明|显示|是(?!否)|应该|应当|必须|建议"
    r"|[了着]|来自|集中在|分之|[一二两三四五六七八九十半几]成(?![本品])"
)
_CHINESE_DIGITS = str.maketrans("0123456789", "〇一二三四五六七八九")


def render_evidence_purpose(purpose: object) -> str:
    """Never promote model-generated SQL purpose text into a business fact."""
    return "已授权经营数据"


def evidence_title(evidence: DataEvidence) -> str:
    """What a fact or an answer calls this result.  Read from the stored status, not
    the switch, so reports written while it was on stay marked."""
    title = render_evidence_purpose(evidence.purpose)
    return title + "（口径未登记）" if is_unregistered(evidence) else title


def is_unregistered(evidence: DataEvidence) -> bool:
    assessment = evidence.metric_assessment
    return assessment is not None and assessment.status == "unregistered"


def column_labels(
    columns: list[str], metric_ref: str | None, *, in_fact: bool = True
) -> list[str]:
    """W2-6: what the user reads for each result column.

    A metric's catalog name is used only when this evidence declared the metric.
    An unregistered name is shown as it is and marked, a Chinese one unmarked; inside
    a fact, one that is not a plain name is replaced by the column's position.
    """
    declared = {part.strip() for part in re.split("[,，、]", metric_ref or "")}
    labels: list[str] = []
    for index, column in enumerate(map(str, columns), start=1):
        position = f"第{str(index).translate(_CHINESE_DIGITS)}列"
        if any("\u4e00" <= char <= "\u9fff" for char in column):
            if in_fact and not _is_chinese_name(column.strip()):
                unit = re.search(rf"{_COLUMN_UNIT}$", column.strip())
                column = position + (unit[0] if unit else "") + _UNREGISTERED
            labels.append(column)
            continue
        name = column.strip().lower()
        metric = _METRIC_NAMES.get(name)
        if metric is not None and metric.reference in declared:
            label = metric.display_name
        else:
            label = GENERAL_COLUMN_NAMES.get(name) or _METRIC_SYNONYMS.get(name)
        if label is None:
            if in_fact and not _PLAIN_NAME.fullmatch(name):
                column = position
            label = column + _UNREGISTERED
        elif label in labels or label in columns:
            label = f"{label}（{name}）"
        labels.append(label)
    return labels


def _is_chinese_name(column: str) -> bool:
    return column in _DISPLAY_NAMES or (
        _CHINESE_NAME.fullmatch(column) is not None and not _VERDICT.search(column)
    )


def fact_labels(evidence: DataEvidence) -> list[str]:
    """What a fact, a computed sentence and a placeholder call each column.

    #281: "2025年退款金额" becomes "期间退款金额" when this query covered exactly 2025.
    Any other number in a name leaves only the column's position.
    """
    # Here, not above: asked_period reads unregistered.py, which reads this module.
    from app.modules.reporting.asked_period import without_asked_periods

    assessment = evidence.metric_assessment
    covered = {
        "evidence": [
            {
                "sql": evidence.sql,
                "metric_assessment": {
                    "time_column": assessment.time_column if assessment else None
                },
            }
        ]
    }
    columns = [
        without_asked_periods(name, name, covered, [])[0]
        if re.search(r"\d", name)
        else name
        for name in evidence.columns
    ]
    return column_labels(columns, _metric_ref(evidence))


def render_data_fields(labels: list[str], row: list[object]) -> str:
    return "，".join(
        f"{label}{'未返回' if value is None else f'为{value}'}"
        for label, value in zip(labels, row)
    )


def label_evidence_columns(data_evidence: list[DataEvidence]) -> list[DataEvidence]:
    """The report's table headers; facts are built from the names before this."""
    return [
        evidence.model_copy(
            update={
                "columns": column_labels(
                    evidence.columns, _metric_ref(evidence), in_fact=False
                )
            }
        )
        for evidence in data_evidence
    ]


def _metric_ref(evidence: DataEvidence) -> str | None:
    assessment = evidence.metric_assessment
    return assessment.metric_definition_ref if assessment is not None else None


def build_data_evidence(data_result: dict) -> list[DataEvidence]:
    evidence_list: list[DataEvidence] = []
    for index, evidence in enumerate(data_result.get("evidence") or [], start=1):
        # W2-1: the action loop also hands over confirmed-empty results; no fact there.
        assessment = evidence.get("result_assessment")
        if isinstance(assessment, dict) and assessment.get("status") != "supported":
            continue
        evidence_list.append(
            DataEvidence(
                evidence_id=f"data-{index}",
                purpose=render_evidence_purpose(evidence.get("purpose")),
                sql=evidence.get("sql"),
                columns=[str(column) for column in evidence.get("columns") or []],
                rows=[list(row) for row in evidence.get("rows") or []],
                truncated=bool(evidence.get("truncated")),
                metric_assessment=evidence.get("metric_assessment"),
                claim_assessment=evidence.get("claim_assessment"),
            )
        )
    return evidence_list


# W2-3: how much of the results a report states, in its facts and in its answer.
# The row number equals the default of context_max_rows_when_compressed, which is
# what the evidence review sees of a long result; nothing keeps the two in step.
FACT_ROWS = 20
FACT_CHARS = 4000


class StatedRows(NamedTuple):
    evidence: DataEvidence
    rows: list[str]
    cut: bool  # the result has more rows than are stated
    derived: list[str]  # sentences code computed from all of the rows


def stated_rows(data_evidence: list[DataEvidence]) -> list[StatedRows]:
    """The rows a report states, for each result that may be stated at all.

    Facts and answer text both read this, so they never list different rows.
    """
    stated: list[StatedRows] = []
    used = 0
    for evidence in data_evidence:
        if (
            evidence.metric_assessment is not None
            and evidence.metric_assessment.status not in USABLE_METRIC_STATUSES
        ):
            continue
        if (
            evidence.claim_assessment is not None
            and evidence.claim_assessment.status in {"refuted", "irrelevant"}
        ):
            continue
        whole = [
            row
            for row in evidence.rows
            if evidence.columns and len(row) == len(evidence.columns)
        ]
        labels = fact_labels(evidence)
        rows: list[str] = []
        for row in whole[:FACT_ROWS]:
            text = render_data_fields(labels, row)
            # shortcut: each result states its first rows even past the limit, so
            # huge cells can exceed it; cut cells if such columns appear.
            if len(rows) >= MODEL_FACT_ROWS and used + len(text) > FACT_CHARS:
                break
            used += len(text)
            rows.append(text)
        derived: list[str] = []
        # A share or an extreme needs every row, and the reader must see them all.
        if len(rows) == len(evidence.rows) and not evidence.truncated:
            for text in derive_statements(
                evidence.sql,
                evidence.columns,
                labels,
                whole,
                today=business_today(),
            ):
                if is_unregistered(evidence):
                    text = f"口径未登记：{text}"
                if used + len(text) <= FACT_CHARS:
                    used += len(text)
                    derived.append(text)
        stated.append(StatedRows(evidence, rows, len(rows) < len(whole), derived))
    return stated


def build_confirmed_facts(data_evidence: list[DataEvidence]) -> list[ConfirmedFact]:
    """No LLM is involved: a fact renders one result row, or what code computed."""
    facts: list[ConfirmedFact] = []
    derived_facts: list[ConfirmedFact] = []
    for evidence, rows, _cut, derived in stated_rows(data_evidence):
        for text in rows:
            facts.append(
                ConfirmedFact(
                    fact_id=f"fact-{len(facts) + 1}",
                    statement=f"{evidence_title(evidence)}：{text}。",
                    data_evidence_ids=[evidence.evidence_id],
                )
            )
        for text in derived:
            derived_facts.append(
                ConfirmedFact(
                    fact_id=f"{DERIVED_FACT_PREFIX}{len(derived_facts) + 1}",
                    statement=text,
                    data_evidence_ids=[evidence.evidence_id],
                )
            )
    return facts + derived_facts
