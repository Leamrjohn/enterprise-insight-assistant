"""How long the production memory selector takes for a user with many memories (R4 M4).

Writes COUNT memories for one user into the isolated test database inside one
transaction, times select_planner_memories, and rolls everything back.  No
model is called.  Acceptance: median under 50 ms at 10,000 memories.

Run (agent_platform_test):
    python -m scripts.evaluation.run_memory_selection_benchmark [count]
"""

from __future__ import annotations

import json
import statistics
import sys
import time

from app.db.session import engine, set_tenant_scope
from app.main import app  # noqa: F401 - registers every model for the mapper
from app.modules.identity.models import User
from app.modules.memory.models import AnalysisMemory
from app.modules.memory.service import (
    memory_search_vector,
    search_words,
    select_planner_memories,
)
from app.modules.memory.sources import MemorySource
from app.modules.organizations.models import Company, CompanyMember
from app.modules.workflow.models import AnalysisTask
from sqlalchemy import bindparam, insert, select, text
from sqlalchemy.orm import Session

EXPECTED_DATABASE = "agent_platform_test"
RUNS = 20
TOPICS = ("回款风险", "销售额", "毛利率", "库存周转", "坏账准备", "交付延迟")
REGIONS = ("华东", "华北", "华南", "西部")
QUESTION = "客户CUST-0280的回款风险怎么样"


def _statement(i: int) -> str:
    return (
        f"客户CUST-{i:04d}在{REGIONS[i % 4]}2025年{i % 12 + 1}月"
        f"{TOPICS[i % len(TOPICS)]}为{i * 7 % 1000}万元。"
    )


def _seed(db: Session, count: int) -> tuple[int, int]:
    company = Company(name="memory-benchmark")
    db.add(company)
    db.flush()
    user = User(name="memory-benchmark", api_key="memory-benchmark-key")
    db.add(user)
    db.flush()
    db.add(
        CompanyMember(
            user_id=user.id, company_id=company.id, role="analyst", status="approved"
        )
    )
    db.flush()
    set_tenant_scope(db, company.id)
    task_ids = db.scalars(
        insert(AnalysisTask).returning(AnalysisTask.id),
        [
            {
                "user_id": user.id,
                "company_id": company.id,
                "question": "benchmark",
                "status": "completed",
                "stage": "completed",
            }
            for _ in range(count)
        ],
    ).all()
    source_ids = db.scalars(
        insert(MemorySource).returning(MemorySource.id),
        [
            {
                "company_id": company.id,
                "source_task_id": task_id,
                "source_type": "validated_report",
                "idempotency_key": f"memory-benchmark:{task_id}",
            }
            for task_id in task_ids
        ],
    ).all()
    # The same words persist_report_memory stores (M4).
    db.execute(
        insert(AnalysisMemory.__table__).values(
            search_vector=memory_search_vector(
                bindparam("identifying"), bindparam("other")
            )
        ),
        [
            {
                "company_id": company.id,
                "user_id": user.id,
                "source_task_id": task_id,
                "memory_source_id": source_id,
                "memory_type": "validated_report_facts",
                "layer": "fact",
                "content": {
                    "confirmed_facts": [{"statement": _statement(i)}],
                    "limitations": [],
                },
                "source_document_ids": [],
                **dict(zip(("identifying", "other"), search_words(_statement(i)))),
            }
            for i, (task_id, source_id) in enumerate(zip(task_ids, source_ids))
        ],
    )
    db.flush()
    # Fresh rows have no planner statistics yet; autovacuum would gather them.
    db.execute(text("ANALYZE analysis_memories, memory_sources"))
    return company.id, user.id


def _median_ms(call) -> float:
    call()  # warm-up: first jieba load and plan caching are not what we measure
    times = []
    for _ in range(RUNS):
        start = time.perf_counter()
        call()
        times.append((time.perf_counter() - start) * 1000)
    return round(statistics.median(times), 1)


def main() -> None:
    if engine.url.database != EXPECTED_DATABASE:
        print(f"refusing to run outside {EXPECTED_DATABASE}", file=sys.stderr)
        raise SystemExit(2)
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 10_000
    connection = engine.connect()
    transaction = connection.begin()
    db = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        company_id, user_id = _seed(db, count)
        stored = db.scalar(
            select(AnalysisMemory.id).where(AnalysisMemory.user_id == user_id).limit(1)
        )
        assert stored is not None

        def with_question():
            return select_planner_memories(
                db, company_id=company_id, user_id=user_id, question=QUESTION
            )

        def without_question():
            return select_planner_memories(db, company_id=company_id, user_id=user_id)

        selected, _ = with_question()
        print(
            json.dumps(
                {
                    "memories": count,
                    "with_question_median_ms": _median_ms(with_question),
                    "without_question_median_ms": _median_ms(without_question),
                    "selected_with_question": [
                        m["content"]["confirmed_facts"][0]["statement"]
                        for m in selected
                    ][:3],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    finally:
        db.close()
        transaction.rollback()
        connection.close()


if __name__ == "__main__":
    main()
