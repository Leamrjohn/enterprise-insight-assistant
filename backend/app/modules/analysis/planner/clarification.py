"""#305: before asking the user for a condition, code checks it really is missing.

Precision over coverage: a condition counts as given only when the question states
it literally, so a miss keeps the question the Planner asked, as before.
"""

import re
from datetime import date

from app.modules.analysis.catalog.entity_values import resolve_entity_values
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_generation import available_metrics
from app.modules.analysis.planner.facts import extract_question_facts

_SLOT_COLUMNS = {
    "region": ("regions.name",),
    "customer": ("customers.name", "customers.customer_code"),
    "product": ("products.name", "product_categories.name"),
    "object": (
        "customers.name",
        "customers.customer_code",
        "products.name",
        "product_categories.name",
        "suppliers.name",
        "suppliers.supplier_code",
    ),
}
# What is named may not be what is wanted: "那个区" or "另外两家" beside it, "不看华东",
# "除华东外", "华东还是华南".
_NAMED_IS_UNSURE = re.compile(
    r"[不非没无除或]|排除|剔除|去掉|以外|之外|忽略|还是|要么"
    r"|[那这该某其他她它咱另]|我们|我负责|隔壁|别的|上次|上回|刚才|之前|前面|最早|开始|开头|同一|新[品款]"
    r"|[两几三四五\d]\s*[个家款类种]"
)
_VAGUE_MEASURE = re.compile(
    r"情况|表现|怎么样|怎样|如何|口径|整体|经营|业绩|数据|指标|好|差|靠谱"
)
# A change needs a second period, which one stated period does not give.
_CHANGE = re.compile(
    r"变化|变动|比|增|减|升|降|涨|跌|下滑|走[高低]|恶化|改善|差异|多了|少了"
)

# Trusted execution feedback for the second planning pass.  No values: those are
# database text.
GIVEN_FEEDBACK = {
    "already_given": {
        "rule": (
            "上一次选了 needs_clarification，但要用户补充的条件 question 里都已经写明。"
            "照 question 写的条件规划，不要再问已经写明的；"
            "确实还缺别的必要条件时仍选 needs_clarification。"
        )
    }
}


def stated_periods(question: str) -> tuple:
    """Periods written with their year: read the same whatever today is."""
    facts, later = (
        extract_question_facts(question, today)
        for today in (date(2000, 1, 1), date(2001, 7, 1))
    )
    if facts.period_is_relative or facts.periods != later.periods:
        return ()
    return facts.periods


def given_slots(question: str, catalog: SnapshotCatalog | None) -> set[str]:
    """The clarification slots the question itself fills, as far as code can tell."""
    if _NAMED_IS_UNSURE.search(question):
        return set()
    grounding = resolve_entity_values(catalog, question)
    columns = {column for column, _ in grounding.exact} | {
        short.column for short in grounding.short_matches
    }
    given = {slot for slot, named in _SLOT_COLUMNS.items() if columns & set(named)}
    periods = stated_periods(question)
    if periods:
        given.add("time_range")
    if len(periods) > 1:
        given.add("comparison_period")
    if (
        catalog is not None
        and not _VAGUE_MEASURE.search(question)
        and any(
            re.search(rf"{re.escape(metric.display_name)}(?!率)", question)
            for metric in available_metrics(catalog, question)
        )
    ):
        given.add("metric")
    return given


def nothing_is_missing(
    question: str, missing: list[str], catalog: SnapshotCatalog | None
) -> bool:
    """Every slot asked for is given, and so are a registered metric and a period."""
    given = given_slots(question, catalog)
    return (
        bool(missing)
        and {*missing, "metric", "time_range"} <= given
        and ("comparison_period" in given or not _CHANGE.search(question))
    )
