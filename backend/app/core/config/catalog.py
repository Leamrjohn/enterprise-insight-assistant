"""Configuration catalog: every setting the platform reads, by domain (K2).

    python -m app.core.config.catalog --check   # CI: .env.example matches
    python -m app.core.config.catalog --write   # regenerate .env.example

The catalog is built from the Settings domains (K1), so a new field appears in
the example file as soon as it is declared, and CI fails until the file is
regenerated.  ``unknown_keys`` finds names in the env file or the process
environment that no setting declares: a misspelt ``RAG_RERANK_TOPK`` would
otherwise be ignored and the default would apply silently.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from pathlib import Path

from pydantic import SecretStr

from app.core.config.base import BACKEND_DIR
from app.core.config.settings import DOMAINS

EXAMPLE_FILE = BACKEND_DIR / ".env.example"

# Example values that differ from the code default: placeholders for secrets
# and the values a local setup is expected to start from.
EXAMPLE_VALUES = {
    "LOG_DIR": "./logs",
    "STORAGE_DIR": "./storage",
    "CORS_ORIGINS": '["http://localhost:5173","http://127.0.0.1:5173"]',
    "JWT_SECRET": "replace_with_a_long_random_secret",
    "TOOL_CONTEXT_SIGNING_KEY": "replace_with_a_long_random_secret",
    "DATABASE_PASSWORD": "replace_with_your_project_password",
    "BUSINESS_DATABASE_PASSWORD": "replace_with_readonly_password",
    "MODEL_PRICE_TABLE_VERSION": "deepseek-minimax-2027-01-01",
    # deepseek-flash is DeepSeek-V4.1-Flash-1214; the retired name deepseek-v4-flash
    # is still served and billed at the Flash price, so it keeps its entry. One price
    # for all hours: the peak, cache-miss one, so a cap never stops too late.
    "MODEL_PRICE_TABLE": (
        '[{"price_id":"deepseek-flash-v4.1-1214-peak-cache-miss","provider":"deepseek",'
        '"model_name":"deepseek-flash","parameters":{},'
        '"prompt_per_1k":"0.0003","completion_per_1k":"0.0012"},'
        '{"price_id":"deepseek-v4.1-flash-peak-cache-miss","provider":"deepseek",'
        '"model_name":"deepseek-v4-flash","parameters":{},'
        '"prompt_per_1k":"0.0003","completion_per_1k":"0.0012"},'
        '{"price_id":"minimax-m3.1-flash-standard-2026-12","provider":"minimax",'
        '"model_name":"MiniMax-M3.1-Flash","parameters":{},'
        '"prompt_per_1k":"0.00015","completion_per_1k":"0.0006"}]'
    ),
}

COMMENTS = {
    "COMPLETE_HISTORY_WINDOW_ENABLED": [
        "历史窗口是否只按 token 划，并在更早消息都已进摘要时告诉 Planner 没有遗漏（#302）；默认关",
        "长会话要同时设 CONVERSATION_SUMMARY_MODE=enforce 才起作用；打开前先做 02_context_engine.md 2.6 列的评测",
    ],
    "DATA_DEAD_END_DOCUMENT_FALLBACK_ENABLED": [
        "查数走到死路（缺表或指标契约不适用）且任务有可见文档时，是否最多转查一次文档；混合路线下的文档题已查到文档时遇到可修复查数错误是否直接停止保留部分回答（B3b）；默认关",
        "打开前先付费评测，确认答对变多且没有把数据题错答成完整回答",
    ],
    "MODEL_SPEND_LAYERS_ENABLED": [
        "模型花费是否再按平台、公司自己和成员的月度额度拦截（W4-3）；默认关，只看单任务和全局公司上限",
        "公司和成员的额度存在库里，只会比全局公司上限更紧；改后重启 API 和 Worker 生效",
    ],
    "PLATFORM_MONTHLY_MODEL_MAX_COST": [
        "全部公司加起来的每月模型花费上限（美元）；上面的开关打开后才起作用",
    ],
    "TASK_BUDGET_EXTENSION_ENABLED": [
        "单任务预算用完且有进展时，是否停下来让用户选择“继续尝试”（W4-3，#341）；默认关",
        "每次多给一份单任务预算，最多两次，所以单任务最多花到上限的 3 倍；仍受月度上限约束",
    ],
    "TASK_BUDGET_APPROVAL_ENABLED": [
        "“继续尝试”超过成员本月额度时，是否改为向公司管理员或所有者申请（W4-3，#341）；默认关，直接拒绝",
        "要同时打开 TASK_BUDGET_EXTENSION_ENABLED 和 MODEL_SPEND_LAYERS_ENABLED；批准不超过公司和平台上限，24 小时没人处理按未完成结束",
    ],
    "RAG_RETRIEVAL_POLICY": [
        (
            "已有部署切换前，先确认每篇文档都有所选策略的切块"
            "（passage 用 passage_v1，passage_v2 用 passage_v2）："
            "缺的文档会被检索跳过，全缺时检索失败"
        ),
        "切到 passage_v2 和退回的步骤见 docs/operations/rag_passage_v2_switch.md；改后重建 API、Worker 和工具服务的容器生效",
    ],
    "RAG_INDEX_PASSAGE_V2": [
        "入库时是否另外写新分块（passage_v2 子块和 section_v1 父块）；默认关，旧分块照常写",
        "打开后，新入库的 PDF 改用 pdfplumber 解析（认标题和有框表格），存下的正文是 Markdown；读不了时退回原来的按页文字",
        "打开后才能从导入目录导入网页（.html、.htm）和 Word（.docx），关着时按不支持的类型拒绝；ALLOWED_DOCUMENT_EXTENSIONS 里也要有这些扩展名",
        "打开后，PDF 的扫描页由 Worker 用本地 Tesseract 识别，一份最多 20 页，看不清的不收录；整份扫描件能作为新文档导入，但不能直接替换旧版本",
        "切到 passage_v2 检索策略前必须先打开并补齐存量（scripts/ops/backfill_chunks_v2.py）",
        "回退：先把 RAG_RETRIEVAL_POLICY 改回旧策略，再改成 false，重建 API、Worker 和工具服务的容器；已写的新分块留着，不影响旧策略",
    ],
    "RAG_PARENT_MODE": [
        "整题检索后是否用整个小节（父块）换下命中的分块；off 为不换",
        "默认 room；shared 为同一小节命中两块以上、或命中被切开的表格和列表时才换；room 为放得下就换（R8 实测）",
        "只对 passage_v2 检索策略有效；改后重启 API、Worker 和工具服务生效，回退改回 off",
    ],
    "REVIEW_QUALIFICATION_MODE": [
        (
            "证据复核标出文档限定条件的方式：sentence_ref（默认）让模型只返回句子编号；"
            "text 让模型抄写原句"
        ),
        (
            "回退：改成 text 并重启 worker。注意：按 text 录制的回放"
            "（如 run_memory_flag_evaluation）在 sentence_ref 下会找不到录音"
        ),
    ],
    "SQL_ENTITY_GROUNDING_ENABLED": [
        "生成 SQL 时是否给出问题里提到的库中真实名称（如客户名、供应商名）；默认关",
        "打开前：重新发现已有数据源的结构，并重录 SQL 回放，否则回放会找不到录音",
    ],
    "SQL_REPAIR_DETAIL_ENABLED": [
        "SQL 没通过指标检查而重试时，是否把被拒的具体原因告诉模型；默认关",
        "打开前：重录 SQL 回放，否则回放会找不到录音",
    ],
    "SQL_MULTI_METRIC_ENABLED": [
        "是否在提示词里告诉模型一条 SQL 可以声明多个登记指标（最多 3 个）；默认关",
        "打开前：重录 SQL 回放，否则回放会找不到录音",
    ],
    "SQL_JOIN_RULES_ENABLED": [
        "是否在提示词里提前说明关联后重复计算、改写登记指标会被拒；默认关",
        "打开前：重录 SQL 回放，否则回放会找不到录音",
    ],
    "SQL_MACHINE_COLUMN_NAMES_ENABLED": [
        "是否让模型用英文机器名（如 revenue）作结果列名，中文名由代码按指标目录显示；默认关",
        "打开前：重录 SQL 回放，否则回放会找不到录音；并对比打开前后的 SQL 准确率",
    ],
    "INFERENCE_WRITER_ENABLED": [
        "诊断类问题是否让模型写可能原因和待验证方向；公司资料里没说到的原因不写，只写待验证方向；默认关",
        "打开后每个诊断题多一次模型调用；打开前先付费对比，看推断是否可靠、复核是否受影响",
        "打开并发布过报告后，回退只关开关，不要回退代码：旧代码打不开只有待验证方向的报告",
    ],
    "NUMBER_PLACEHOLDERS_ENABLED": [
        "文档回答和推断里的经营数字是否只写占位符、由代码填值，其余数字连同单位照抄所引原文；默认关",
        "打开后数字对不上的句子会重写一次（多一次模型调用），仍不对就删掉；打开前先付费对比误删比例",
    ],
    "REPORT_COVERAGE_OPENING_ENABLED": [
        "报告开头是否列出本次用到的来源，并为未说明的缺失来源补一条限制（按覆盖表生成）；默认开",
        "回退：改成 false 并重启 API 和 Worker（新建任务按配置快照生效，已保存报告无需迁移）",
    ],
    "PLANNER_POINTS_ENABLED": [
        "Planner 是否先看各来源的能力卡片，再把问题拆成要回答的点，路线包含每个点要的来源；默认关",
        "打开前：重录 Planner 回放，并付费对比选路准确率和查询次数",
    ],
    "KNOWLEDGE_BY_POINT_ENABLED": [
        "问题里有几个点要从公司资料回答时，是否每个点各检索一次，并在逐句核对时记下每句话回答了哪一点；没答到的点写进报告限制；默认关",
        "要和 PLANNER_POINTS_ENABLED 一起打开才有作用；模型调用次数不变，本机检索和重排次数按点数增加",
        "打开前：付费对比漏答比例、句子归错点的比例和耗时",
    ],
    "DIRECT_REPLY_CHECK_ENABLED": [
        "不查数据的直接回复里出现数字或经营结论时，是否重新规划一次、仍有就改成反问；超范围和拒答是否附上能查什么；问“你能做什么”是否由代码按可用来源回答；默认关",
        "动作循环没查数据就直接写文字时，是否退回一次让模型用工具提交",
        "打开后命中的题多一次规划调用（动作循环在原有轮数内继续）；打开前先付费评测，统计无害的话被误判的比例",
    ],
    "PARTIAL_CLARIFICATION_ENABLED": [
        "问题只有一部分缺条件时，是否先答写清楚的部分，再请用户补充其余部分；默认关",
        "打开后 Planner 提示词会变，录好的回放要重录；打开前先付费评测清楚的部分被误当含糊、含糊的部分被漏掉的比例",
    ],
    "CLARIFICATION_CHECK_ENABLED": [
        "反问用户之前，是否由代码核对指标、时间、区域、对象等条件问题里是不是已经写明；默认关",
        "打开后，要的条件全都写明时多一次规划调用（额度不够就照旧反问）；只写明一部分时不多调用，只在反问末尾说明哪些不用再补",
        "打开前先付费评测：重新规划后直接分析的题里，计划对不对",
    ],
    "METRIC_GATE_RELAXED_ENABLED": [
        "没有登记指标的明细、名单和其他统计是否放行并标“口径未登记”，百分比、占比和万元换算是否放宽；默认关",
        "只改指标口径检查：可查的表、列和只读限制不变；打开后 SQL 相关提示词会变，录好的回放要重录",
        "打开前先付费评测，核对放行的错误数字；打开过之后回退只关开关，不要回退代码，已存的报告带新状态",
    ],
    "PLAN_PERIOD_ENABLED": [
        "文档有效期是否改用计划里的期间（和数据查询同一个来源；动作循环用每次检索时写的期间），规划时是否告诉模型今天的日期，重新规划后是否保留假设的时间；默认关",
        "打开前：付费对比期间是否填对、文档是否取对版本、该追问时间的题是否还追问",
    ],
    "RETRY_ESTIMATE_FROM_USAGE_ENABLED": [
        "判断剩余额度够不够重试一轮时，是否按本任务已发生的调用实际用了多少 token 来估，且不再重复计算复核；默认关",
        "打开后小任务能多重试一轮（多花模型调用），大任务会更早停下，保留已复核通过的结果；打开前先付费对比通过率、花费和重试中途耗尽的比例",
        "节点里要不要多做一次可选的调用（重新规划、补列重写、数字重写、写推断）也按它估，但不低于原来写死的数，只会更严",
        "先不要和 MODEL_TOOL_MODE 一起打开：规划走工具循环时一轮有多次调用，这里只按一次估",
    ],
    "DIAGNOSTIC_DEPTH_ENABLED": [
        "问原因的题是否由代码记为诊断题（Planner 提示词没提这个字段）；默认关",
        "打开后诊断题自动出报告，严格审核的公司会因此转人工审批（用户说“不要报告”只改展示，仍要审批）",
        "打开前：和 INFERENCE_WRITER_ENABLED 一起付费评测；回放不用重录",
    ],
    "UNFINISHED_EXPLANATION_ENABLED": [
        "任务未完成、失败或取消时，页面是否显示“想做什么、做了什么、遇到什么、为什么停、建议”五部分说明；默认关",
        "打开后新任务会单独预留说明额度，由模型概括“想做什么”并从候选里选建议（超时换备用，失败或额度不足退回代码模板）；不进对话历史",
    ],
    "ANALYSIS_TASK_MODEL_MAX_CALLS": [
        (
            "Server-owned limits, frozen into each task at admission. "
            "Clients cannot raise them."
        ),
    ],
    "MINIMAX_API_KEY": [
        "Set your MiniMax API key to automatically enable DeepSeek -> MiniMax fallback",
        "(or set LLM_PROVIDER=minimax to use MiniMax directly).",
    ],
    "LLM_SMALL_MODEL": [
        "会话摘要和会话状态提议用的小模型，写成 供应商:模型名（deepseek、minimax、litellm）；默认空，用主模型",
        "打开后会话消息、已有条件和旧摘要每次都会发给这家供应商；小模型失败时由主模型重做",
        "只对打开后新建的任务生效；清空并重启服务后停用，已建的任务也不再使用；模型要先登记在 MODEL_PRICE_TABLE",
    ],
    "LLM_CHECK_MODEL": [
        "核对文档回答每句话有没有依据用的模型，不能和主模型同一家（litellm 除外），写法同上；默认空，用主模型",
        "打开后每次文档回答的正文、片段、问题和已确认的经营事实都会发给这家供应商；打开前先付费对比误删比例",
    ],
    "MODEL_PRICE_TABLE_VERSION": [
        "Conservative cache-miss USD rates for DeepSeek and MiniMax fallback models.",
        "Revalidate against the provider price pages before changing models or prices.",
    ],
    "DATA_SOURCE_CREDENTIAL_ENV_ALLOWLIST": [
        (
            "Credential names tenant data sources may read "
            "(JSON list; platform settings are always refused)."
        ),
        (
            "Adding a name lets every company admin use it until A11b binds "
            "credentials to companies."
        ),
    ],
    "MEMORY_RETRIEVAL_VISIBLE_DAYS": [
        (
            "How many days active memories remain retrievable in archival search "
            "(decoupled from MEMORY_SOFT_DELETE_RETENTION_DAYS physical purge)."
        ),
    ],
    "TOOL_SERVER_TIMEOUT_SECONDS": [
        "工具服务默认基础超时（秒）；未单独配置快读/写分类超时或未声明专属超时的工具默认沿用此值",
    ],
    "TOOL_FAST_TIMEOUT_SECONDS": [
        "快读类工具（fast_read）超时覆盖（秒）；留空时沿用 TOOL_SERVER_TIMEOUT_SECONDS",
    ],
    "TOOL_SLOW_TIMEOUT_SECONDS": [
        "慢读与大报告工具（slow_read / slow_report，且未声明专属 timeout_ms）默认超时（秒）",
    ],
    "TOOL_WRITE_TIMEOUT_SECONDS": [
        "写操作工具（write）超时覆盖（秒）；留空时沿用 TOOL_SERVER_TIMEOUT_SECONDS",
    ],
    "CONTENT_CHECK_MODE": [
        "任务发布后是否异步检测提问与 rag_search 片段的提示词注入和违规内容；默认 off（关闭），shadow 为只记录不拦截",
        "回退步骤：先设 CONTENT_CHECK_MODE=off 并重启 → 等 content_check.requested 事件清空 → 再从 .env 删掉该行 → 再退代码",
    ],
    "PROMPT_VERSION_OVERRIDES": [
        '按 prompt_id 覆盖提示词版本用于单条或整套一键回滚（JSON 对象，如 {"sql.generation_snapshot_system":"1.0.0"}）；默认空 {}',
        "所选旧版本必须在 app/prompts/manifest.json 的 versions 中登记且变量占位符与当前版本一致；改后重启 API 和 Worker 生效",
    ],
}

# Data-source credentials are read by the names DATA_SOURCE_CREDENTIAL_ENV_ALLOWLIST
# lists, not by Settings fields.  The demo connections use these two.
CREDENTIAL_EXAMPLES = {
    "ACME_DEMO_DATABASE_PASSWORD": "acme_demo_readonly_password",
    "BETA_DEMO_DATABASE_PASSWORD": "beta_demo_readonly_password",
}

# Retired setting names accepted with a warning so existing .env files do not
# break startup; mapped to the replacement setting name.
DEPRECATED_KEYS = {
    "MEMORY_TTL_DAYS": "MEMORY_RETRIEVAL_VISIBLE_DAYS",
}


@dataclass(frozen=True)
class ConfigItem:
    env: str
    domain: str
    secret: bool
    example: str


def _render(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, SecretStr):
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, list | dict):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, Decimal | Path):
        return str(value)
    return str(value)


def catalog() -> list[ConfigItem]:
    items = []
    for domain in DOMAINS:
        name = domain.__name__.removesuffix("Config")
        for field_name, field in domain.model_fields.items():
            env = field_name.upper()
            annotation = str(field.annotation)
            secret = "SecretStr" in annotation
            default = field.get_default(call_default_factory=True)
            example = EXAMPLE_VALUES.get(env, _render(default))
            items.append(ConfigItem(env, name, secret, example))
    return items


def declared_names() -> set[str]:
    return {item.env for item in catalog()}


def _prefixes(names: Iterable[str]) -> set[str]:
    return {name.split("_", 1)[0] + "_" for name in names}


def setting_prefixes(credential_names: Iterable[str] = ()) -> tuple[str, ...]:
    """How a name must start to be recognizably ours, misspelt or not."""
    return tuple(
        _prefixes(declared_names() | set(credential_names) | set(DEPRECATED_KEYS))
    )


def deprecated_keys(
    env_file_keys: Iterable[str],
    environ: Mapping[str, str],
) -> list[str]:
    """Retired setting names present in the env file or process environment."""
    present = {key.upper() for key in env_file_keys} | {key.upper() for key in environ}
    return sorted(present & set(DEPRECATED_KEYS))


def unknown_keys(
    env_file_keys: Iterable[str],
    environ: Mapping[str, str],
    *,
    credential_names: Iterable[str] = (),
) -> list[str]:
    """Names no setting declares: every key of the env file, and process
    variables that share a prefix with a declared name (PATH, HOME and the
    like are not the platform's to judge)."""
    declared = declared_names() | set(credential_names) | set(DEPRECATED_KEYS)
    prefixes = setting_prefixes(credential_names)
    candidates = {key.upper() for key in env_file_keys} | {
        key.upper() for key in environ if key.upper().startswith(prefixes)
    }
    return sorted(candidates - declared)


def render_example() -> str:
    lines = [
        "# Generated by `python -m app.core.config.catalog --write` from the",
        "# settings in app/core/config/ (K2).  Edit the settings, not this file.",
    ]
    current = None
    for item in catalog():
        if item.domain != current:
            lines += ["", f"# --- {item.domain} ---"]
            current = item.domain
        lines += [f"# {line}" for line in COMMENTS.get(item.env, [])]
        lines.append(f"{item.env}={item.example}")
    lines += ["", "# --- data source credentials (names listed in the allowlist) ---"]
    lines += [f"{name}={value}" for name, value in CREDENTIAL_EXAMPLES.items()]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    expected = render_example()
    if args.write:
        EXAMPLE_FILE.write_text(expected, encoding="utf-8", newline="\n")
        print(f"wrote {EXAMPLE_FILE.name} ({len(catalog())} settings)")
        return 0
    actual = EXAMPLE_FILE.read_text(encoding="utf-8").replace("\r\n", "\n")
    if actual != expected:
        print(
            f"{EXAMPLE_FILE.name} does not match the settings catalog; run "
            "`python -m app.core.config.catalog --write` and commit it.",
            file=sys.stderr,
        )
        return 1
    print(f"{EXAMPLE_FILE.name} matches the catalog ({len(catalog())} settings).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
