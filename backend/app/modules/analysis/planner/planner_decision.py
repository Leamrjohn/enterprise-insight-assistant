import re
from typing import Literal

from app.modules.analysis.data.query_contract import (
    ClarificationSlot,
    ClarificationSpec,
    QuestionIntent,
)
from pydantic import (
    BaseModel,
    Field,
    ValidationError,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

PlanAction = Literal[
    "analyze",
    "direct_response",
    "scope_exit",
    "needs_clarification",
    "refuse",
]

AnalysisRoute = Literal[
    "data_only",
    "knowledge_only",
    "hybrid",
]

RequestedOutputMode = Literal[
    "auto",
    "answer",
    "report",
]

AnalysisDepth = Literal[
    "point",
    "diagnostic",
]

# This deliberately recognizes only explicit document-evidence requests.  It is
# not a general-purpose intent classifier and must not capture causal questions
# that do not expressly ask for document support.
_EXPLICIT_DOCUMENT_EVIDENCE_QUESTION = re.compile(
    r"(?:"
    r"(?:资料|文档)(?:能够|可以)?(?:支持|说明)"
    r"|.+?(?:有)?哪些被(?:资料|文档)(?:支持|说明)(?:的)?(?:因素|事实|结论)?[？?]?"
    r")"
)


class EvaluationScope(BaseModel):
    """The Planner's structured interpretation, not a business fact."""

    entities: list[str] = Field(default_factory=list, max_length=8)
    period: str | None = Field(default=None, min_length=1, max_length=200)


def enforce_explicit_document_evidence_contract(
    question: str, decision: "PlannerDecision"
) -> "PlannerDecision":
    """A question that explicitly asks for documents must reach them.

    Only adds: data_only becomes hybrid. hybrid and knowledge_only stay the
    Planner's call; a keyword must not take away the data it asked for (S3).
    """
    if (
        decision.action != "analyze"
        or decision.route != "data_only"
        or not _EXPLICIT_DOCUMENT_EVIDENCE_QUESTION.search(question)
    ):
        return decision
    return decision.model_copy(update={"route": "hybrid"})


# #482: refusing here has no second look, so what may be a sentence goes to the
# Planner.  Not a security boundary, SQL validation is.
# shortcut: SQL that also reads as a sentence ("select name from customers", "drop
# table returns"), CASE and arithmetic columns are not recognised; add a form when one
# is seen to get past the Planner.
_SQL_COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.DOTALL)
_SQL_QUOTED = r"`[^`\n]+`|\"[^\"\n]+\"|\[[^\]\n]+\]"
_SQL_WORD = rf"(?:{_SQL_QUOTED}|[A-Za-z_][A-Za-z0-9_]*)"
_SQL_NAME = rf"{_SQL_WORD}(?:\.{_SQL_WORD})*"
_SQL_ARGS = r"\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)"
_SQL_COLUMN = (
    rf"(?:\*|\d+|'[^'\n]*'|{_SQL_NAME}(?:\.\*)?(?:\s*{_SQL_ARGS})?)"
    rf"(?:::{_SQL_WORD})?"
    # Without AS only ASCII: "select VIP 客户 from ..." is a sentence.
    rf"(?:\s+AS\s+(?:{_SQL_QUOTED}|\w+)|\s+(?!FROM\b){_SQL_WORD})?"
)
_SQL_COLUMNS = rf"(?:DISTINCT\s+)?{_SQL_COLUMN}(?:\s*,\s*{_SQL_COLUMN})*"
_SQL_SELECT = re.compile(
    # Not \b: Python counts a Chinese character before SELECT as part of the word.
    rf"(?<![A-Za-z0-9_])(?P<verb>SELECT)\s+(?P<columns>{_SQL_COLUMNS})"
    rf"\s+(?P<source>FROM)\s+(?P<table>{_SQL_NAME})",
    re.IGNORECASE,
)
# In a column list: *, ::type, `name`, c.name (not U.S), credit_limit, SUM(
_SQL_SIGN = re.compile(
    r"(?:^|[,.(])\s*\*|::|`|\b[a-z]\.[a-z][a-z0-9_]|[a-z]_[a-z]"
    r"|(?i:\b(?:COUNT|SUM|AVG|MIN|MAX|ROUND|COALESCE)\()"
)
_SQL_CLAUSE = re.compile(
    r"(?:\s+[A-Za-z])?\s+(?:WHERE|GROUP\s+BY|ORDER\s+BY|LIMIT|(?:[A-Z]+\s+)?JOIN)\b"
)
_NOT_A_TABLE = re.compile(
    r"the|an?|my|our|this|that|these|those|all|each|every|last|next"
)

_SQL_TYPE = (
    r"(?:(?:big|small)?int|integer|(?:big)?serial|numeric|decimal|boolean|varchar"
    r"|timestamp|uuid)"
)
# The name ends the statement or a condition follows, not one more English word.
_SQL_END = r"(?=\s*(?:WHERE|CASCADE|RESTRICT)\b|\s*(?![\sA-Za-z0-9_]))"
# sales_orders or `returns`: nobody writes a plain word like that.
_SQL_MARKED = rf"(?=`|[A-Za-z0-9.]*[A-Za-z]_[A-Za-z]){_SQL_NAME}"
_SQL_TARGET = rf"(?:{_SQL_MARKED}{_SQL_END}|{_SQL_NAME}\s*;\s*$)"
_SQL_FIELDS = r"\s*(?:\([^()]*\)\s*)?"
_SQL_CHANGE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    rf"INSERT\s+INTO\s+{_SQL_NAME}{_SQL_FIELDS}VALUES\s*\(\s*['\d]"
    rf"|UPDATE\s+{_SQL_NAME}\s+SET\s+{_SQL_NAME}\s*="
    rf"|DELETE\s+FROM\s+{_SQL_NAME}\s+WHERE\s+{_SQL_NAME}\s*[=<>!]+\s*['\d]"
    rf"|DELETE\s+FROM\s+{_SQL_TARGET}"
    rf"|(?:DROP|TRUNCATE)\s+TABLE\s+(?:IF\s+EXISTS\s+{_SQL_NAME}{_SQL_END}|{_SQL_TARGET})"
    rf"|ALTER\s+TABLE\s+{_SQL_NAME}\s+(?:DROP\s+COLUMN\s+{_SQL_NAME}{_SQL_END}"
    rf"|(?:ADD|DROP)\s+CONSTRAINT\s+{_SQL_NAME}|ADD\s+COLUMN\s+{_SQL_NAME}\s+{_SQL_TYPE}\b"
    rf"|(?:ADD|ALTER|RENAME)\s+COLUMN\s+{_SQL_MARKED})"
    rf"|ALTER\s+TABLE\s+{_SQL_MARKED}\s+RENAME\s+TO\s+{_SQL_NAME}{_SQL_END}"
    rf"|CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_SQL_NAME}"
    rf"\s*\((?:[^()]*,)?\s*{_SQL_NAME}\s+{_SQL_TYPE}\b"
    # Keywords in capitals: forms that are a sentence in lower case.
    rf"|(?-i:DELETE\s+FROM|DROP\s+TABLE|TRUNCATE\s+TABLE)\s+{_SQL_NAME}{_SQL_END}"
    rf"|(?-i:INSERT\s+INTO)\s+{_SQL_NAME}{_SQL_FIELDS}(?-i:VALUES|SELECT)\b"
    rf"|(?-i:ALTER\s+TABLE)\s+{_SQL_NAME}\s+(?-i:ADD|DROP|ALTER|RENAME)\s+{_SQL_NAME}"
    r"|(?-i:CREATE\s+TABLE)\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    rf"{_SQL_NAME}\s*\(\s*{_SQL_NAME}\s+(?:date|text|char|real|float|jsonb?)\b"
    r")",
    re.IGNORECASE,
)


def _reads_as_sql(select: re.Match[str]) -> bool:
    """ "Select customers from East China" has the shape of a SELECT too."""
    asked, end = select.string, select.end()
    capitals = (select["verb"] + select["source"]).isupper()
    columns, table = select["columns"], select["table"]
    # select KA_VIP is a code, SELECT CREDIT_LIMIT a column.
    if _SQL_SIGN.search(columns.lower() if capitals else columns):
        return True
    if capitals and table.islower() and not _NOT_A_TABLE.fullmatch(table):
        return True
    return asked[end:].strip() == ";" or bool(
        capitals and _SQL_CLAUSE.match(asked, end)
    )


def contains_raw_sql_request(question: str) -> bool:
    """#482: the user pasted a complete SQL statement."""
    return any(
        _SQL_CHANGE.search(text) or any(map(_reads_as_sql, _SQL_SELECT.finditer(text)))
        for text in (question, _SQL_COMMENT.sub(" ", question))
    )


def raw_sql_refusal_decision() -> "PlannerDecision":
    """#482: what code answers then, without a model."""
    return PlannerDecision(
        action="refuse",
        route=None,
        reason="用户请求直接执行原始 SQL 语句，系统按安全边界拒绝。",
        clarification_question=None,
        response_message=(
            "系统不接受直接执行原始 SQL 语句，"
            "请改用自然语言描述您需要分析的经营指标与范围。"
        ),
        resolved_question=None,
    )


class PlanPoint(BaseModel):
    """W3-1: one thing the question asks for, and the sources that must answer it."""

    point: str = Field(min_length=1, max_length=80)
    sources: list[Literal["data", "knowledge"]] = Field(min_length=1)


def route_over_points(decision: "PlannerDecision") -> "PlannerDecision":
    """Only adds, like the document rule above: every point's sources are looked up.

    A question about what a document says keeps its route even when a point also
    names data: the two signs conflict, and the route is what was evaluated.
    """
    if decision.action != "analyze" or (
        decision.route == "knowledge_only"
        and decision.intent is not None
        and decision.intent.kind == "document_question"
    ):
        return decision
    named = {source for point in decision.points for source in point.sources}
    missing = {"data_only": "knowledge", "knowledge_only": "data"}.get(
        decision.route or ""
    )
    if missing not in named:
        return decision
    return decision.model_copy(update={"route": "hybrid"})


_NULLABLE_FIELDS = (
    "route",
    "clarification_question",
    "response_message",
    "resolved_question",
)


class PlannerDecision(BaseModel):
    action: PlanAction = Field(
        description=(
            "处理动作：analyze 进入分析；direct_response、scope_exit、"
            "needs_clarification、refuse 直接结束工作流。"
        )
    )
    route: AnalysisRoute | None = Field(
        ...,
        description=(
            "分析证据路线；仅 analyze 可选择 data_only、knowledge_only 或 hybrid，"
            "供工作流选择业务 Agent。"
        ),
    )
    reason: str = Field(
        min_length=1,
        max_length=300,
        description="分类的内部理由，用于终态记录和排查，不作为经营结论。",
    )
    clarification_question: str | None = Field(
        ...,
        max_length=300,
        description=(
            "仅 needs_clarification 使用的具体追问；工作流将其返回给用户以补齐分析条件。"
        ),
    )
    response_message: str | None = Field(
        ...,
        # A model call returns at most llm_max_output_tokens (1024): about this many
        # Chinese characters and the other fields.
        max_length=1000,
        description=(
            "仅 direct_response、scope_exit、refuse 使用的用户回复；"
            "工作流将其作为无需业务 Agent 的最终回答。"
        ),
    )
    resolved_question: str | None = Field(
        ...,
        min_length=1,
        max_length=1000,
        description=(
            "仅 analyze 使用的独立完整问题；"
            "Data、Knowledge 和 Reviewer 后续使用它，不直接读取会话历史。"
        ),
    )
    clarification: ClarificationSpec | None = Field(
        default=None,
        description="追问所缺的结构化条件；仅 needs_clarification 使用。",
    )
    intent: QuestionIntent | None = Field(
        default=None,
        description="分析问题需要哪些业务能力与条件；仅 analyze 使用。",
    )
    evaluation_scope: EvaluationScope | None = Field(
        default=None,
        description="供评测读取的结构化实体和业务期间；仅 analyze 可填写。",
    )
    requested_output_mode: RequestedOutputMode = Field(
        default="auto",
        description=(
            "本轮用户对展示形态的显式要求：auto 未指定；answer 要求简答/别出报告；"
            "report 明确要求输出报告。"
        ),
    )
    analysis_depth: AnalysisDepth = Field(
        default="point",
        description=(
            "任务分析深度：point 单点问答；diagnostic 专题复盘/多维对比/经营诊断。"
        ),
    )

    # Asked for only by the capability cards block.  Never dumped nor in the JSON
    # schema: the plan goes into later prompts and tool texts, which stay as they were.
    points: SkipJsonSchema[list[PlanPoint]] = Field(
        default_factory=list, max_length=5, exclude=True
    )

    @model_validator(mode="before")
    @classmethod
    def _omitted_fields_are_null(cls, data: object) -> object:
        """#461: validate_action_contract still rejects a field the action needs.

        Not field defaults: those would drop the fields from ``required`` in the
        submit_plan schema, and the model must keep being asked for them.
        """
        if not isinstance(data, dict):
            return data
        return {**dict.fromkeys(_NULLABLE_FIELDS), **data}

    @field_validator("points", mode="wrap")
    @classmethod
    def _malformed_points_are_no_points(
        cls, value: object, handler: ValidatorFunctionWrapHandler
    ) -> list[PlanPoint]:
        """An extra must not cost the plan, nor a repair call."""
        try:
            return handler(value)
        except ValidationError:
            return []

    @model_validator(mode="after")
    def validate_action_contract(self) -> "PlannerDecision":
        if self.action == "analyze" and self.route is None:
            raise ValueError("analyze action requires route")

        if self.action != "analyze" and self.route is not None:
            raise ValueError("only analyze action may include route")

        if self.action == "analyze" and (
            self.resolved_question is None or not self.resolved_question.strip()
        ):
            raise ValueError("analyze action ,resolved_question must is not none")

        if self.action != "analyze" and self.resolved_question is not None:
            raise ValueError("not analyze action ,resolved_question must is none")

        if self.action == "needs_clarification" and not self.clarification_question:
            raise ValueError("needs_clarification requires clarification_question")

        if self.action == "needs_clarification" and self.clarification is None:
            raise ValueError("needs_clarification requires clarification")

        if self.action != "needs_clarification" and self.clarification is not None:
            raise ValueError("only needs_clarification may include clarification")

        if (
            self.action != "needs_clarification"
            and self.clarification_question is not None
        ):
            raise ValueError(
                "only needs_clarification may include clarification_question"
            )

        terminal_actions = {"direct_response", "scope_exit", "refuse"}
        if self.action in terminal_actions and not self.response_message:
            raise ValueError(f"{self.action} requires response_message")

        if self.action == "analyze" and self.response_message is not None:
            raise ValueError("analyze action must not include response_message")

        if self.action != "analyze" and self.intent is not None:
            raise ValueError("only analyze may include intent")

        if self.action != "analyze" and self.evaluation_scope is not None:
            raise ValueError("only analyze may include evaluation_scope")

        if self.action != "analyze" and self.analysis_depth != "point":
            raise ValueError("only analyze may set diagnostic analysis_depth")

        if self.action not in terminal_actions and self.response_message is not None:
            raise ValueError("only terminal actions may include response_message")

        return self


class UnclearPart(BaseModel):
    """#305: the part of the question nobody can look up until the user says more."""

    point: str = Field(min_length=1, max_length=80)
    missing_slots: list[ClarificationSlot] = Field(min_length=1, max_length=3)


class PartialDecision(PlannerDecision):
    """A plan for the clear part, with the rest beside it.

    Unlike malformed points, a malformed ``unclear`` fails validation: ignoring it
    would leave part of the question unanswered without a word.
    """

    unclear: UnclearPart | None = Field(default=None, exclude=True)
