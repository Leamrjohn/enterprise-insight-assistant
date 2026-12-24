"""W3-1 (decision 48): what each source of this task can answer, for the Planner.

Built only from what the task froze under the user's permissions.  A card never
names a table, a column or a document.
"""

from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_generation import available_metrics


def capability_cards(
    question: str,
    *,
    catalog: SnapshotCatalog | None,
    document_ids: list[int] | None,
) -> list[dict]:
    """One card per source this task can reach; document_ids None means no limit."""
    cards = []
    if catalog is not None and catalog.tables:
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
    if document_ids is None or document_ids:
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
