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

### 2. 更新代码：先跑迁移，再启动新代码

**先记下旧版本，退回时要用。** 第一条命令应该没有输出；有输出说明检出目录里有没提交的改动，先停下弄清楚是谁的。

```powershell
git status --short --untracked-files=no
git rev-parse HEAD   # 旧提交号，记下来
foreach ($name in 'api', 'worker', 'tools', 'report-worker', 'beat') {
  docker tag (docker inspect "agent-$name-1" --format '{{.Image}}') "agent-${name}:before-r9"
}
```

正在跑的容器可能是用更早的提交构建的，所以要留住它正在用的镜像，不能只记提交号。留镜像只在重建容器之前做一次，重建后再做会把旧镜像换成新的。

**再更新到最新 `main`，构建，看清要跑哪些迁移：**

```powershell
git switch main
git pull --ff-only
docker compose build
docker compose run --rm --no-deps migrate python -m alembic current
docker compose run --rm --no-deps migrate python -m alembic history -r current:head
```

最后一条列出当前版本（在最下面）和它之后的迁移。从 `d5e6f7a8b9c1`（2026-12-23）到 `c7d8e9f0a1b2`（2026-12-31）这 7 个已经逐个看过：只加可空列和新表，或放宽状态的取值，旧代码能继续用。如果还列出了别的，先看它的内容，确认旧代码也能用，再往下走。

**然后执行迁移：**

```powershell
docker compose run --rm --no-deps migrate
docker compose run --rm --no-deps migrate python -m alembic current   # 末尾要有 (head)
```

迁移成功后才重建容器：新代码要读写 `document_chunks.meta` 和 `documents.parse_report` 两列，列还没加就启动，入库和检索都会报错。

重建后跑 `.\scripts\ops\verify-stack.ps1`。新代码起不来，按下面的“换回旧代码”做。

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
| 已停用 | 不挡切换。以后恢复它，要再跑一次回填。原因是“超过上限”的，回填也补不上，恢复后会搜不到 |

单篇重建会改变文档全文，所以要先确认没有未结束的任务在用它，并得到主人对这一篇的同意。引用过它的旧报告照常显示，但以后重新打分时，引用检查会失败。

### 4. 打开写入开关

这个开关不只管新分块，还会带来下面五个变化，打开前逐条确认：

- **网页：** 会同时放开从导入目录导入网页（`.html`、`.htm`），开关关着时是拒绝的。能导入的内容变多了，要让主人知道。暂时不想收，就从 `ALLOWED_DOCUMENT_EXTENSIONS` 里去掉这两个扩展名。
- **Word（`.docx`）：** 两个条件都满足就能从导入目录导入：`RAG_INDEX_PASSAGE_V2=true`，并且 `ALLOWED_DOCUMENT_EXTENSIONS` 里有 `.docx`。**代码默认的列表里已经有 `.docx`。所以开关早就打开、配置里又没写 `ALLOWED_DOCUMENT_EXTENSIONS` 的，更新到支持 Word 的代码并重建容器后马上就放开，不用再动任何开关**，要先让主人知道。不想收，就在重建容器之前，在 `backend/.env` 里写一行不含 `.docx` 的列表：

  ```dotenv
  ALLOWED_DOCUMENT_EXTENSIONS=[".txt", ".pdf", ".md", ".markdown", ".html", ".htm"]
  ```

  已经放开了想关掉，也是写这一行再重建容器。以前导入的 Word 资料不受影响，照样能搜到。
- **PDF（[#533](https://github.com/Leamrjohn/enterprise-insight-assistant/issues/533)）：** 新导入和重建的 PDF 会改用新解析器，有几种版面会读错顺序，而且没有警告。已入库的 PDF 不受影响，回填只用已存的文字。以后要导入或重建 PDF 的，先拿几份真实文件对照原文看顺序对不对；没抽查之前，不导入、不重建 PDF。

  ```powershell
  docker compose exec worker python -c "import sys; from pathlib import Path; from app.utils.pdf_blocks import parse_pdf; from app.utils.document_blocks import render_blocks; blocks, report = parse_pdf(Path(sys.argv[1])); print(report); print(render_blocks(blocks)[:5000])" storage/import/<公司编号>/<文件名>.pdf
  ```

- **扫描件：** PDF 里没有文字的页会在 `worker` 里用 Tesseract（本地的文字识别程序）识别，不联网、不花钱。整份都是图片的 PDF 从此也能导入，开关关着时是当场拒绝的。**开关早就打开的，更新到支持扫描识别的代码并重建容器后马上就放开，不用再动任何开关**，要先让主人知道。另外：
  - 一份最多识别 20 页、合计约 3 分钟，这段时间 `worker` 不能做别的分析。实测一页约 1～8 秒，字越多越慢。
  - 图片占了大半页、页面自带的文字不到 50 个字母或汉字的页（例如扫描后盖了一行字），也当扫描页识别。识别不出更多内容的，保留自带的文字，并列入没读到的页。只有标题和大图的封面、带整页背景图的短通知也会被列入，文字都在，属正常。
  - 看不清的页、超过 20 页的部分不收录，资料页会列出是哪几页。一页都没读出来、也没有自带文字的，资料显示“处理失败”和原因。盖了字又认不出来的扫描件会显示处理完成，但只收录盖的字，要看没读到的页。
  - 识别会认错字，引用处会标“扫描识别，数字请核对原件”。分栏的表单可能先读完左栏再读右栏。
  - **多半是扫描页的 PDF 不能直接替换旧版本**（错误码 `import_scan_as_new_version`）：能不能读出字，要等后台识别完才知道，那时旧版本已经停用了。先当新文档导入，看到处理完成、内容没问题，再停用旧的那份。判断办法：自带文字不到 50 个字母或汉字的页（完全没字的也算）超过总页数一半，就拒绝。多数页上重复的行不计字数，所以很短的普通 PDF、每页只有数字不同的月报也会被拒绝，同样先当新文档导入。扫描页不超过一半的仍能替换，替换后到资料页看有没有没读到的页，有问题就撤销这次操作。
  - 重新索引时如果有以前识别好的页这次没读出来，会保留原来的内容，资料下面显示“重建时扫描识别没有完成”，过会儿再试。
  - 不想收扫描件，就在 `backend/.env` 里设 `INPUT_ARTIFACT_OCR_MINIMUM_CONFIDENCE=100` 并重建容器，扫描页会一律按“看不清”处理。以前识别好的照样能搜到，重新索引也会保留原来的内容。
- **大的文字和表格文件（[#535](https://github.com/Leamrjohn/enterprise-insight-assistant/issues/535)）：** 审批导入或重建时要当场检查一遍，审批的人一直等着。5 MB 的文件实测：中文正文 0.8 秒、中文列表 1.1 秒、英文正文 3.1 秒、中文表格 4.3 秒、英文表格 5.4 秒；接近 20 MB 要几秒到几十秒。上传上限保持 20 MB，**但修好 #535 之前，先不导入、不重建几 MB 以上的 `.md`、`.txt` 和网页。** Word 文件是压缩过的，要看正文多长：100 万字（文件 2 MB）和 2 万格的表都约 1.7 秒，再长就先拆开。PDF 的大小主要来自图片，不受这一条影响。

在 `backend/.env` 里设 `RAG_INDEX_PASSAGE_V2=true`，重建容器，再核对三个容器的值：

```powershell
foreach ($name in 'api', 'worker', 'tools') {
  docker compose exec $name python -c "from app.core.settings import get_settings; s = get_settings(); print('$name', {k: getattr(s, k) for k in ('rag_index_passage_v2', 'rag_retrieval_policy', 'rag_parent_mode', 'rag_retrieval_top_k', 'rag_retrieval_min_score', 'rag_rerank_top_k', 'rag_rerank_min_score', 'rag_rrf_k', 'allowed_document_extensions', 'max_upload_size_mb', 'tool_service_enabled')})"
}
```

三行除了名字应该完全一样。

### 5. 回填

```powershell
docker compose exec worker python -m scripts.ops.backfill_chunks_v2
```

一篇一提交。中断了再跑一次，会接着没做完的继续。写入开关没打开时它会拒绝执行（退出码 2）。

一篇文档的全部向量会先放在内存里（[#530](https://github.com/Leamrjohn/enterprise-insight-assistant/issues/530)），特别大的文档可能把内存用满。回填时用 `docker stats` 留意 `agent-worker-1`。

### 6. 确认可以切换

```powershell
docker compose exec worker python -m scripts.ops.backfill_chunks_v2 --dry-run
$LASTEXITCODE
```

**只有退出码是 0、最后一行是“可以切换”才往下走。** 退出码 1 表示还有文档缺新分块（切换后它们会搜不到），或者写入开关没打开。

### 7. 切换

1. 用 `.\scripts\ops\inspect-queue.ps1` 看 `analysis_tasks_inflight_total`，等它变成 0。不等也不会丢数据，但进行中的任务会前半段用旧分块、后半段用新分块，任务里冻结的配置记录也和实际对不上。
2. 再做一遍第 6 步。
3. 在 `backend/.env` 里设 `RAG_RETRIEVAL_POLICY=passage_v2_jieba_rrf_rerank_v1`，重建容器，再用第 4 步的命令核对三个容器的值。

### 8. 切换后检查

免费自检，只用本地模型。放在 `worker` 里跑，因为 `tools` 有内存上限，再加载一份模型可能不够。问题换成这家公司文档里确实有答案的一句：

```powershell
docker compose exec worker python -c "from app.main import app; from app.tool_service.server import _rag_search as search; d = search({'company_id': <公司编号>, 'question': '<问题>', 'expand_parents': True}).data or {}; print(d.get('status'), d.get('retrieval_policy_id'), [(e['document_id'], e['chunk_strategy']) for e in d.get('evidences', [])])"
```

应看到 `ready`、`passage_v2_jieba_rrf_rerank_v1`，分块类型只有 `passage_v2` 和 `section_v1`。它只说明新策略能搜到东西；有没有文档缺新分块，以第 6 步为准。端到端冒烟会调用付费模型，要另外征得主人同意。

检索门禁在开发检出里跑（一次性测试库，免费）：把 `RAG_RETRIEVAL_POLICY` 设成新策略后运行 `backend/scripts/evaluation/behavior_gate.sh retrieval`。基线文件只登记了旧策略，所以脚本会报 `has no baseline`；这时人工比较它打印的数字：前 1 ≥56、前 3 ≥60、候选 ≥62、进提示词 ≥43、旧版本陷阱 12 且错误排在前面的为 0。

## 退回

### 改回开关

服务能正常启动，但检索结果不好或入库出问题时，用这个办法。

1. 把 `RAG_RETRIEVAL_POLICY` 改回 `passage_jieba_rrf_rerank_v1`，重建容器，用第 4 步的命令核对。数据不动。
2. 写入开关平时留着不动，这样随时能再切回来。只有新解析器或入库本身出问题，才在第 1 步生效之后把 `RAG_INDEX_PASSAGE_V2` 改成 `false` 并重建容器。
3. 写入开关关过一次，期间编辑或重建过的文档就没有新分块了。再切换要从第 3 步重新做。

### 换回旧代码

新代码起不来，或者新代码本身有问题时，用这个办法。

1. 先改 `backend/.env`。旧代码遇到不认识的配置名或策略名会拒绝启动，所以：
   - `RAG_RETRIEVAL_POLICY` 改回 `passage_jieba_rrf_rerank_v1`。
   - `RAG_INDEX_PASSAGE_V2` 和 `RAG_PARENT_MODE` **整行删掉，不是改成 `false` 或 `off`**。

   重建容器后，日志里如果还报 `Unknown configuration keys`，把它列出的那几行也删掉，再重建一次。删之前记下来，以后换回新代码时要加回去。
2. 检出第 2 步记下的旧提交，换回留住的旧镜像，重建容器：

   ```powershell
   git switch --detach <旧提交号>
   foreach ($name in 'api', 'worker', 'tools', 'report-worker', 'beat') {
     docker tag "agent-${name}:before-r9" "agent-$name"
   }
   docker compose up -d --no-deps --no-build --force-recreate api worker tools report-worker beat
   ```

   没留旧镜像的，检出旧提交后先跑 `docker compose build api worker tools report-worker beat`。这样得到的是那个提交的代码，不一定和原来跑的完全一样。
3. 用 `docker compose ps` 和 `Invoke-RestMethod http://127.0.0.1:8000/health/ready` 检查。

**换回旧代码后不要跑 `migrate`，也不要漏掉 `--no-deps`：** 旧代码不认识更新的迁移版本，会报 `Can't locate revision`。`verify-stack.ps1` 也会因此停在读迁移版本那一步，不代表服务坏了。

**旧代码还不支持 Word 的，换回去以后不要对 Word 资料点“重新索引”（`doc_reindex`）：** 旧代码会把 `.docx` 当成纯文字读，会报错，这份资料可能变成“处理失败”，就搜不到了。不去动它，已有的分块照常能搜。换回新代码后重新索引就能恢复。

**有扫描页的 PDF 也一样：** 不支持扫描识别的旧代码读不了扫描页，不要对这些 PDF 点“重新索引”。整份扫描的会失败；**只有部分页是扫描的会显示成功，但识别出来的那几页会丢掉，没有提示。** 不去动它，已有的分块照常能搜。

数据库留在新版本，已补的新分块也留着，旧策略不会搜到它们。问题修好后回到 `main`，从第 2 步的“再更新到最新 `main`”接着做，不要重新留镜像。

### 不要降级迁移

退回不需要降级。降级会删掉新加的列和里面的内容，属于删除数据，要先问主人。真要降级，顺序是先照上一节把所有服务换回旧代码，最后才用新代码的 `migrate` 镜像降级。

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
