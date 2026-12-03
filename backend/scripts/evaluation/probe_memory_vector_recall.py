"""Would vector recall help memory selection? (R4 M9, measured and not enabled.)

For each paraphrased question (few or no words shared with the fact it needs)
it prints the keyword relevance the selector uses and where the local
embedding model (the one document chunks use) ranks the needed memory.  The
2026-12-03 run: keywords missed 4 of 6; vectors ranked most of them 1st or 2nd,
but needed and unrelated memories scored in the same band (0.33-0.64), so no
cut-off keeps precision.  Rerun after a stronger model or a memory reranker.

Run (worker container; the model is only installed there):
    docker compose cp scripts/evaluation/probe_memory_vector_recall.py worker:/tmp/
    docker compose exec -T -w /app -e PYTHONPATH=/app worker \
        python /tmp/probe_memory_vector_recall.py
"""

import numpy as np  # pyright: ignore[reportMissingImports]
from app.modules.knowledge.rag.embeddings_local import LocalEmbeddingProvider
from app.modules.memory.service import memory_relevance

mem = {
    "receivable-0280": "西部客户CUST-0280已纳入重点催收，已到期未收余额56178.14元",
    "supplier-003": "供应商SUP-003的传感器批次曾记录稳定性异常",
    "east-cust-0001": "华东客户CUST-0001合同于2025年7月到期，暂停常规采购",
    "margin-oct": "传动控制品类2025年10月毛利率为16.54%",
    "policy-public": "售后方案规定：质保期内免费更换零部件",
    "new-1": "2025年9月华南区客户拜访计划已排期",
    "new-2": "2025年9月市场活动预算使用过半",
    "new-3": "2025年9月检测仪表品类新增两家客户",
    "new-4": "2025年9月物流仓储费用环比持平",
    "new-5": "2025年9月安全防护产品订单数稳定",
    "new-6": "2025年9月人力与行政费用无明显变化",
    "new-7": "2025年9月工业自动化品类价格未调整",
    "new-8": "2025年9月销售差旅费用略有上升",
}
qs = {
    "哪些客户欠款一直没还": "receivable-0280",
    "哪家供应商的零件质量不稳定": "supplier-003",
    "有没有客户停止下单": "east-cust-0001",
    "传动产品赚钱能力怎么样": "margin-oct",
    "保修期内坏了怎么处理": "policy-public",
    "九月推广花了多少钱": "new-2",
    "华东今年销售额": None,
}
e = LocalEmbeddingProvider()
keys = list(mem)
M = np.array(e.embed_batch([mem[k] for k in keys]))
M /= np.linalg.norm(M, axis=1, keepdims=True)
for q, want in qs.items():
    v = np.array(e.embed(q))
    v /= np.linalg.norm(v)
    s = M @ v
    order = np.argsort(-s)
    top = [(keys[i], round(float(s[i]), 2)) for i in order[:3]]
    kw = memory_relevance(q, mem[want]) if want else None
    rank = [keys[i] for i in order].index(want) + 1 if want else None
    print(
        q,
        "| want",
        want,
        "| kw",
        None if kw is None else round(kw, 2),
        "| vec rank",
        rank,
        "| top3",
        top,
    )
