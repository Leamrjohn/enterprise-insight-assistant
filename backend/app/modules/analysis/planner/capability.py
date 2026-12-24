"""W3-1 (decision 48): what each source of this task can answer, for the Planner.

Built only from what the task froze under the user's permissions.  A card never
names a table, a column or a document.
"""

from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_generation import available_metrics

# As many metric names as one sentence reads well with.
_SHOWN_METRICS = 4


def _has_data(catalog: SnapshotCatalog | None) -> bool:
    return catalog is not None and bool(catalog.tables)


def _has_documents(document_ids: list[int] | None) -> bool:
    return document_ids is None or bool(document_ids)


def capability_cards(
    question: str,
    *,
    catalog: SnapshotCatalog | None,
    document_ids: list[int] | None,
) -> list[dict]:
    """One card per source this task can reach; document_ids None means no limit."""
    cards = []
    if _has_data(catalog):
        metrics = "、".join(
            m.display_name for m in available_metrics(catalog, question)
        )
        listed = f"已登记、可核对的指标：{metrics}。" if metrics else ""
        cards.append(
            {
                "source": "data",
                "can_answer": "经营数字：查询、比较、排名、明细。"
                f"{listed}需要的经营数字没有列出时仍写 data，不要用资料代替。",
                "example": "2025年8月华东区销售额是多少",
                "cost": "较高",
            }
        )
    if _has_documents(document_ids):
        cards.append(
            {
                "source": "knowledge",
                "can_answer": "公司资料里写明的内容：制度、口径、纪要、复盘、报告，"
                "以及对变化原因的说明。",
                "example": "资料怎么解释华东区销售下降",
                "cost": "较低",
            }
        )
    return cards


def what_i_can_do(
    question: str,
    *,
    catalog: SnapshotCatalog | None,
    document_ids: list[int] | None,
) -> str:
    """W3-4: the same sources in words for the user; "" when there is none."""
    can, example = [], ""
    if _has_data(catalog):
        names = [m.display_name for m in available_metrics(catalog, question)]
        shown = "、".join(names[:_SHOWN_METRICS])
        can.append("查询经营数字" + (f"（如{shown}）" if shown else ""))
        if names:
            example = f"可以这样问：“2025年8月的{names[0]}是多少”。"
    if _has_documents(document_ids):
        can.append("查找公司资料里写明的制度、口径和说明")
    return f"我能帮你：{'；'.join(can)}。{example}" if can else ""
