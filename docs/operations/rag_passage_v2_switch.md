# 切换到新分块（passage_v2）和退回

给已入库的文档补上新分块，再让检索改用新分块。只新增分块行，不改文档正文，不删旧分块。

**执行前提：** 主人同意回填和切换；代码已合并。命令用 PowerShell 7，在启动那组容器的检出目录里、从仓库根目录执行。

两个开关都写在 `backend/.env`：

| 开关 | 作用 |
|---|---|
| `RAG_INDEX_PASSAGE_V2` | 以后入库、编辑、重建的文档是否带新分块 |
| `RAG_RETRIEVAL_POLICY` | 检索用哪一套分块 |

**改完开关必须重建容器。** `docker restart`、`scripts/ops/up.ps1` 和 `down.ps1` 都不会重新读 `.env`，后两个也不管 `tools` 容器。下文的“重建容器”都指这一条：

```powershell
docker compose up -d --no-deps --force-recreate api worker tools report-worker beat
```

重建会打断正在跑的任务（之后由恢复机制接着跑），尽量挑没有任务的时候做。

`tools` 不能漏：`TOOL_SERVICE_ENABLED` 默认打开，检索在 `tools` 里跑，读的是 `tools` 自己的环境变量。漏掉它，切换和退回都不生效。

## 切换

### 1. 备份

按[单机运行手册](single_node_runbook.md)的“数据、权限与恢复”一节用 `backup-postgres.ps1` 备份，并跑一次恢复演练。

### 2. 先跑迁移，再启动新代码

新代码要读写 `document_chunks.meta` 和 `documents.parse_report` 两列。列还没加就启动新代码，入库和检索都会报错。反过来没事：两列可空，旧代码不受影响。

```powershell
docker compose build
docker compose run --rm --no-deps migrate
docker compose run --rm --no-deps migrate python -m alembic current   # 末尾要有 (head)
```

迁移成功后才重建容器。然后跑 `.\scripts\ops\verify-stack.ps1`。

### 3. 预演

```powershell
docker compose exec worker python -m scripts.ops.backfill_chunks_v2 --dry-run
```

不写任何数据。第一次退出码是 1（还没回填），看它列出的文档：

| 列出的原因 | 怎么办 |
|---|---|
| 超过新分块的总量上限 | 回填和重建都会拒绝它。征得主人同意后，拆成几份重新导入，再停用原来那份；或者不切换 |
| 没有存正文 | 有原文件的，打开写入开关后单篇重建（`doc_reindex`） |
| 正在入库 | 等它完成。卡住的，15 分钟后系统会自动重新排队 |
| 表格可能被压成一行 | 只是嫌疑，不挡切换，空格子多的表也会被列出。真坏了：有原文件的单篇重建，没有的重新贴入 |
| 已停用 | 不挡切换。以后恢复它，要再跑一次回填 |

单篇重建会改变文档全文，所以要先确认没有未结束的任务在用它，并得到主人对这一篇的同意。引用过它的旧报告照常显示，但以后重新打分时，引用检查会失败。

### 4. 打开写入开关

打开后，新导入和重建的 PDF 也会改用新解析器，审批导入时的检查会变慢。所以先处理这两件事：

- **PDF（[#533](https://github.com/Leamrjohn/enterprise-insight-assistant/issues/533)）：** 有几种版面会读错顺序，而且没有警告。已入库的 PDF 不受影响，回填只用已存的文字。以后要导入或重建 PDF 的，先拿几份真实文件对照原文看顺序对不对；没抽查之前，不导入、不重建 PDF。

  ```powershell
  docker compose exec worker python -c "import sys; from pathlib import Path; from app.utils.pdf_blocks import parse_pdf; from app.utils.document_blocks import render_blocks; blocks, report = parse_pdf(Path(sys.argv[1])); print(report); print(render_blocks(blocks)[:5000])" storage/import/<公司编号>/<文件名>.pdf
  ```

- **大文件（[#535](https://github.com/Leamrjohn/enterprise-insight-assistant/issues/535)）：** 5 MB 约 1～3 秒，接近 20 MB 要几秒到几十秒，审批的人一直等着。修好之前，建议把 `MAX_UPLOAD_SIZE_MB` 从 20 改成 5。

在 `backend/.env` 里设 `RAG_INDEX_PASSAGE_V2=true`，重建容器，再核对三个容器的值：

```powershell
foreach ($name in 'api', 'worker', 'tools') {
  docker compose exec $name python -c "from app.core.settings import get_settings; s = get_settings(); print('$name', {k: getattr(s, k) for k in ('rag_index_passage_v2', 'rag_retrieval_policy', 'rag_parent_mode', 'rag_retrieval_top_k', 'rag_retrieval_min_score', 'rag_rerank_top_k', 'rag_rerank_min_score', 'rag_rrf_k', 'max_upload_size_mb', 'tool_service_enabled')})"
}
```

三行除了名字应该完全一样。

### 5. 回填

```powershell
docker compose exec worker python -m scripts.ops.backfill_chunks_v2
```

一篇一提交。中断了再跑一次，会接着没做完的继续。写入开关没打开时它会拒绝执行（退出码 2）。

### 6. 确认可以切换

```powershell
docker compose exec worker python -m scripts.ops.backfill_chunks_v2 --dry-run
$LASTEXITCODE
```

**只有退出码是 0、最后一行是“可以切换”才往下走。** 退出码 1 表示还有文档缺新分块，切换后它们会搜不到。

### 7. 切换

1. 用 `.\scripts\ops\inspect-queue.ps1` 看 `analysis_tasks_inflight_total`，等它变成 0。不等也不会丢数据，但进行中的任务会前半段用旧分块、后半段用新分块，任务里冻结的配置记录也和实际对不上。
2. 再做一遍第 6 步。
3. 在 `backend/.env` 里设 `RAG_RETRIEVAL_POLICY=passage_v2_jieba_rrf_rerank_v1`，重建容器，再用第 4 步的命令核对三个容器的值。

### 8. 切换后检查

免费自检，只用本地模型。放在 `worker` 里跑，因为 `tools` 有内存上限，再加载一份模型可能不够。问题换成这家公司文档里确实有答案的一句：

```powershell
docker compose exec worker python -c "from app.main import app; from app.tool_service.server import _rag_search as search; d = search({'company_id': <公司编号>, 'question': '<问题>', 'expand_parents': True}).data or {}; print(d.get('status'), d.get('retrieval_policy_id'), d.get('unindexed_document_ids'), [(e['document_id'], e['chunk_strategy']) for e in d.get('evidences', [])])"
```

应看到 `ready`、`passage_v2_jieba_rrf_rerank_v1`、`None`，分块类型只有 `passage_v2` 和 `section_v1`。端到端冒烟会调用付费模型，要另外征得主人同意。

检索门禁在开发检出里跑（一次性测试库，免费）：把 `RAG_RETRIEVAL_POLICY` 设成新策略后运行 `backend/scripts/evaluation/behavior_gate.sh retrieval`。基线文件只登记了旧策略，所以脚本会报 `has no baseline`；这时人工比较它打印的数字：前 1 ≥56、前 3 ≥60、候选 ≥62、进提示词 ≥43、旧版本陷阱 12 且错误排在前面的为 0。

## 退回

1. 把 `RAG_RETRIEVAL_POLICY` 改回 `passage_jieba_rrf_rerank_v1`，重建容器，用第 4 步的命令核对。数据不动。
2. 写入开关平时留着不动，这样随时能再切回来。只有新解析器或入库本身出问题，才在第 1 步生效之后把 `RAG_INDEX_PASSAGE_V2` 改成 `false` 并重建容器。
3. 写入开关关过一次，期间编辑或重建过的文档就没有新分块了。再切换要从第 3 步重新做。

**不要为了退回去降级迁移：** 降级会删掉两列里的内容，属于删除数据，要先问主人。真要降级，顺序是先改回上面两个开关，再把所有服务换回旧代码，最后才降级。

## 切换后实际生效的数值

| 项 | 值 | 在哪里定 |
|---|---|---|
| 子块长度 | 128 词元，不重叠 | 代码 `documents/ingestion.py`，写进分块后就固定；要改得换策略名 |
| 父块（整节）长度 | 600 字 | 同上 |
| 父块回填 | `RAG_PARENT_MODE=room`，合计最多 2700 字 | 配置；2700 在代码里 |
| 候选 / 留下 | 10 / 6 | `RAG_RETRIEVAL_TOP_K` / `RAG_RERANK_TOP_K` |
| 最低分 | 检索 0.1，重排 0.5 | `RAG_RETRIEVAL_MIN_SCORE` / `RAG_RERANK_MIN_SCORE` |
| 关键词分词 | `jieba_v2`，编号（如 `CUST-0153`）另走一路 | 随检索策略 |

- **以容器里的环境变量为准。** 旧的 `.env` 可能写着 `RAG_PARENT_MODE=off` 或别的候选数，会盖掉代码里的默认值，所以第 4 步要核对。
- **`room` 只在“整题检索一次”时起作用。** 默认配置走的就是这条路。打开 `KNOWLEDGE_BY_POINT_ENABLED`、`MODEL_TOOL_MODE` 或 `ACTION_LOOP_MODE` 后，按要点检索、模型自己检索和分析循环都不换父块；重排失败降级时也不换。
- **从哪里读：** `TOOL_SERVICE_ENABLED=true`（默认）时，检索读 `tools` 容器当前的值，不读任务创建时冻结的配置，所以切换和退回对进行中的任务也立刻生效。设成 `false` 时检索在 `worker` 里跑，读任务冻结的配置，只影响之后新建的任务。
