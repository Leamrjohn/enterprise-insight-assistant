# RAG 多格式与长小节评测样本集（R2）

本目录存放 RAG 改造第 R2 批引入的虚构企业文档样本、解析标准答案与检索评测题库。

## 目录结构

- `manifest.json`：11 份样本（P1–P4、H1–H3、M1–M4）的清单。
- `samples/`：实际评测样本文件。
  - `P1_policy_hierarchy.pdf`：4 页多级标题制度 PDF，带页眉页脚与页码。
  - `P2_bordered_tables.pdf`：4 页有框表 PDF，含合并单元格、空格子及 60 行跨 3 页表（第 2–4 页）。
  - `P3_borderless_twocol.pdf`：2 页 PDF，无框表与双栏排版各一页（已知弱项对照）。
  - `P4_mixed_scanned.pdf`：5 页 PDF，其中第 2、4 页为纯扫描图片页（无文字层）。
  - `H1_news_article.html`：UTF-8 资讯网页，含导航、页脚、侧边栏、脚本及多种隐藏文字。
  - `H2_spec_comparison.html`：UTF-8 参数对比网页，含 `rowspan`/`colspan` 与两行表头。
  - `H3_gbk_notice.html`：GBK 编码通知网页（在 `.gitattributes` 标记为 `binary`）。
  - `M1_east_north_handbook.md`：长小节手册（每节 895–987 字），含重名小节“华东区 > 退货”和“华北区 > 退货”。
  - `M2_project_delivery_manual.md`：长小节交付验收手册（每节 966–1058 字）。
  - `M3_wide_long_tables.md`：10 列超宽表头表（表头 187 字）、80 行长表（1066 空格词）、表前同段带单位说明。
  - `M4_crlf_quote_code.md`：Windows CRLF 换行（`\r\n`）、引用块（`>`）、带 `#` 注释的代码块。
- `sources/`：生成 P1–P4 PDF 用的 HTML 源文件与可复现脚本 `generate_pdfs.py`（使用开源 Noto Sans SC 字体，单份 PDF ≤ 300 KB）。
- `expected/`：每份样本对应的 `*.expected.json` 解析标准答案（标题路径、表格格子、正文保留与杂音禁用清单）。
- `questions_dev.json`：49 道开发题（已齐）。
- `questions_heldout.json`：29 道留出（封存）题的占位文件，留给未参与分块规则编写的独立会话补齐。

## 留出题补齐说明（给另一会话）

请直接编辑 `questions_heldout.json` 的 `cases` 数组，共补齐 **29 道** 留出题，配额如下：

| 类别 (`category`) | 留出题数 | `span_mode` |
|---|---:|---|
| `pdf_prose` | 4 | `any_prompt` |
| `pdf_table` | 5 | `same_evidence` |
| `html_prose` | 3 | `any_prompt` |
| `html_table` | 3 | `same_evidence` |
| `wide_long_table` | 4 | `same_evidence` |
| `long_section_single` | 2 | `any_prompt` |
| `long_section_cross_paragraph` | 8 | `any_prompt` |
| **合计** | **29** | — |

补齐后将 `status` 改为 `"ready"`，并运行 `pytest tests/unit/evaluation/test_rag_formats_fixtures.py` 核对全部约束（原文逐字存在、跨段题分属不同段落、题号唯一、与开发题和旧题库无重复问法）。
