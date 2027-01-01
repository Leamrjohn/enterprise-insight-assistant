"""Frozen, machine-enforced contracts for workflow tool access."""

from datetime import date
from typing import Literal

from app.core.text import strip_invisible_if_str
from app.modules.analysis.data.data_request import DataRequest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)


class RAGSearchInputSchema(BaseModel):
    company_id: int
    document_ids: list[int] | None = None
    question: str = Field(min_length=1)
    # Set by code from the user's question; RAGTool defaults to "valid today" without it.
    validity_window: list[str] | None = None
    # Set by code: whether whole sections may replace the passages found (RAG R5).
    expand_parents: bool = False

    @model_serializer(mode="wrap")
    def _omit_defaults(self, handler):
        dumped = handler(self)
        if dumped.get("validity_window") is None:
            dumped.pop("validity_window", None)
        if not dumped.get("expand_parents"):
            dumped.pop("expand_parents", None)
        return dumped


class SQLQueryInputSchema(BaseModel):
    sql: str = Field(min_length=1)


class TemplateQueryInputSchema(DataRequest):
    """Runtime contract for the registered-query tool."""


# T11a: lookups the data model calls itself; the task's own source is implied.
class MetricLookupInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=50,
        description="指标中文名或编号，如 销售额、revenue/v1；不填返回全部指标",
    )


class DimensionListInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str = Field(
        min_length=3, max_length=80, description="表名.列名，如 customers.region_code"
    )


class DataFreshnessInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    metric: str | None = Field(
        default=None,
        min_length=1,
        max_length=50,
        description="指标中文名或编号；不填返回全部指标",
    )


class DataWatermarkInputSchema(BaseModel):
    """Worker-only: every dated table of the task's source (never shown to the model)."""

    model_config = ConfigDict(extra="forbid")


def _registered_tool_names() -> tuple[str, ...]:
    # Imported here: the catalog itself imports the input schemas above.
    from app.modules.runtime.tools.registry import default_registry

    return default_registry().names()


class ToolPolicy(BaseModel):
    """The allowlist and scope rules frozen when an analysis task is created."""

    allowed_tools: tuple[str, ...] = Field(default_factory=_registered_tool_names)
    require_company_scope: bool = True
    require_frozen_document_scope: bool = True
    sql_statement_timeout_ms: int = Field(default=10_000, ge=100, le=60_000)
    rag_database_timeout_ms: int = Field(default=10_000, ge=100, le=60_000)

    @field_validator("allowed_tools")
    @classmethod
    def no_empty_or_duplicate_tool_names(
        cls, value: tuple[str, ...]
    ) -> tuple[str, ...]:
        if (
            not value
            or any(not name.strip() for name in value)
            or len(set(value)) != len(value)
        ):
            raise ValueError("tool policy requires unique non-empty tool names")
        return value


class ToolBudget(BaseModel):
    """Bound each task before a Tool is invoked, rather than after damage is done."""

    max_calls: int = Field(default=12, ge=1)
    max_calls_per_tool: int = Field(default=6, ge=1)


class ToolBudgetUsage(BaseModel):
    calls: int = Field(default=0, ge=0)
    calls_by_tool: dict[str, int] = Field(default_factory=dict)


class DocListInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DocReadInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: int = Field(ge=1, description="doc_list 返回的文档编号")
    offset: int = Field(default=0, ge=0, description="从第几个字开始读，首次为 0")


# T11b: the second batch; a version, a memory or a report is named, never a scope.
class DocVersionDiffInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: int = Field(ge=1, description="较早版本的文档编号")
    other_document_id: int = Field(ge=1, description="较新版本的文档编号")


class MemorySearchInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=200, description="要找的结论关键词")


class MemoryRerankInputSchema(BaseModel):
    """Worker-only: score recalled memories against the question (never shown to the model)."""

    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    passages: list[str] = Field(min_length=1, max_length=8)


class ReportSearchInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=200, description="要找的报告关键词")


class ReportExportInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: int = Field(
        ge=1, description="报告所属任务编号，如 memory_search 的 source_task_id"
    )


class ReportSaveInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: int = Field(ge=1, description="要收藏的报告所属任务编号")
    title: str = Field(min_length=1, max_length=100, description="收藏时用的标题")


class FeedbackSubmitInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: int = Field(ge=1, description="反馈针对的报告所属任务编号")
    kind: Literal["useful", "wrong_number", "wrong_citation", "other"] = Field(
        description="反馈类型：有用、数字错误、引用错误、其他"
    )
    comment: str = Field(default="", max_length=500, description="用户的原话或说明")


# T11d: document and memory writes.  Company scope comes from the context, and
# a file can only be named, never given as a path.
_IMPORT_FILE = Field(
    min_length=1,
    max_length=255,
    pattern=r"^[^/\\]+$",
    description="本公司导入目录里的文件名，不能带路径",
)
_VIEW_ROLE = Literal["any", "admin", "owner"]


class DocIngestInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_name: str = _IMPORT_FILE
    min_view_role: _VIEW_ROLE = Field(default="any", description="最低可见角色")


class DocUpdateInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: int = Field(ge=1, description="要更新的文档编号")
    file_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        pattern=r"^[^/\\]+$",
        description="给出时：用导入目录里的这个文件登记为该文档的新版本",
    )
    name: str | None = Field(default=None, min_length=1, max_length=255)
    min_view_role: _VIEW_ROLE | None = None
    effective_from: date | None = Field(default=None, description="生效日期")
    effective_to: date | None = Field(default=None, description="失效日期")
    document_kind: str | None = Field(default=None, max_length=50)
    applies_to: str | None = Field(default=None, max_length=200)

    @field_validator("name", mode="before")
    @classmethod
    def clean_name(cls, value: object) -> object:
        return strip_invisible_if_str(value)

    @model_validator(mode="after")
    def _changes_something(self) -> "DocUpdateInputSchema":
        if not self.model_dump(exclude={"document_id"}, exclude_none=True):
            raise ValueError("doc_update needs at least one field to change")
        return self


class DocRetireInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: int = Field(ge=1, description="要下线的文档编号")
    reason: str = Field(min_length=1, max_length=500, description="下线原因")


class DocRestoreInputSchema(BaseModel):
    """N-4: bring a retired document back; proposed from the documents page."""

    model_config = ConfigDict(extra="forbid")
    document_id: int = Field(ge=1, description="要恢复启用的文档编号")
    reason: str = Field(min_length=1, max_length=500, description="恢复原因")


class DocReindexInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: int = Field(ge=1, description="要重新切块、建索引的文档编号")


class MemoryWriteInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_task_id: int = Field(
        ge=1, description="你自己的一份已完成报告的任务编号；事实由代码从中抽取"
    )
    reason: str = Field(min_length=1, max_length=500, description="为什么要记住")


class MemoryForgetInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    memory_id: int = Field(ge=1, description="memory_search 返回的记忆编号")
    reason: str = Field(min_length=1, max_length=500, description="为什么要遗忘")


_CORE_MEMORY_BLOCK_KEY = Literal[
    "user_preferences", "standing_constraints", "domain_notes"
]
_CORE_MEMORY_OP = Literal["append", "replace", "delete"]


class CoreMemoryEditInputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: _CORE_MEMORY_OP = Field(
        description="编辑操作：append 追加、replace 替换、delete 删除"
    )
    block_key: _CORE_MEMORY_BLOCK_KEY = Field(
        description="核心记忆槽位：user_preferences、standing_constraints 或 domain_notes"
    )
    entry: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="append 时追加的单条内容（不超过 120 字）",
    )
    old_text: str | None = Field(
        default=None,
        min_length=1,
        max_length=300,
        description="replace 时待替换的原文本（须在槽位内唯一命中）",
    )
    new_text: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="replace 后的新文本（不超过 120 字）",
    )
    target_text: str | None = Field(
        default=None,
        min_length=1,
        max_length=300,
        description="delete 时待删除的原文本（须在槽位内唯一命中）",
    )
    reason: str = Field(min_length=1, max_length=500, description="提出本次修改的原因")

    @model_validator(mode="after")
    def _validate_op_fields(self) -> "CoreMemoryEditInputSchema":
        if self.op == "append":
            if self.entry is None or any(
                value is not None
                for value in (self.old_text, self.new_text, self.target_text)
            ):
                raise ValueError("append requires only entry")
        elif self.op == "replace":
            if (
                self.old_text is None
                or self.new_text is None
                or any(value is not None for value in (self.entry, self.target_text))
            ):
                raise ValueError("replace requires only old_text and new_text")
        elif self.op == "delete" and (
            self.target_text is None
            or any(
                value is not None
                for value in (self.entry, self.old_text, self.new_text)
            )
        ):
            raise ValueError("delete requires only target_text")
        return self


# T14: one cell of the task's business data; table and columns must be in the
# task's schema snapshot, so the model can name a cell but never write SQL.
class _DataCellInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    table: str = Field(min_length=1, max_length=128, description="业务表名")
    key_column: str = Field(
        min_length=1, max_length=128, description="能唯一定位一行的列，如 customer_code"
    )
    key_value: str = Field(min_length=1, max_length=200, description="这一行的键值")
    column: str = Field(min_length=1, max_length=128, description="疑似错误的列")


class DataFlagSuspectInputSchema(_DataCellInput):
    note: str = Field(min_length=1, max_length=500, description="为什么怀疑这个值有错")


class ProposeDataFixInputSchema(_DataCellInput):
    expected_value: str | None = Field(
        default=None,
        max_length=500,
        description="现在库里的值（查询看到的），空值写 null",
    )
    new_value: str | None = Field(
        default=None, max_length=500, description="修正后的值，空值写 null"
    )
    reason: str = Field(
        min_length=1, max_length=500, description="依据：哪份文档或哪次查询"
    )
