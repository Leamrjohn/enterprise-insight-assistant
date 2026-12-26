"""Data Agent —— 生成候选 SQL，并通过受控 SQL Tool 查询经营数据。"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.core.config.snapshot import runtime_settings
from app.core.exceptions import (
    PermanentModelError,
    RetryableModelError,
    StructuredOutputError,
)
from app.core.settings import get_settings
from app.modules.analysis.agent_protocol import Agent, AgentInput, AgentOutput
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.data.query_validation import (
    assess_query_result,
    missing_columns,
)
from app.modules.analysis.data.sql_candidate import SQLCandidate
from app.modules.analysis.data.sql_generation import SQLGenerationService
from app.modules.analysis.data.template_matching import (
    execute_template_route,
)
from app.modules.analysis.metrics.claim_validation import assess_numeric_assertion
from app.modules.analysis.metrics.metric_validation import assess_metric_query
from app.modules.analysis.planner.planner_decision import EvaluationScope
from app.modules.analysis.tool_protocol import Tool, Toolset
from app.modules.organizations.models import BusinessDataSource
from app.modules.reporting.semantic_review_service import SemanticReviewService
from app.modules.runtime.context.engine import ContextBudgetExceeded
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    retry_round_fits,
)
from pydantic import ValidationError


@dataclass(frozen=True)
class _ColumnRepair:
    """W2-6: one more try after a result lacked agreed columns."""

    contract: QueryContract
    previous_sql: str
    reason: str
    attempts: dict[str, Any]
    first_attempt: int


# Refusals the same SQL gets again, whatever contract comes with it: the tool is given
# only the SQL, and its catalog and data source are fixed for the task.  A timeout or
# an outage may pass next time.
_SAME_SQL_SAME_REFUSAL = frozenset(
    {"sql_validation_error", "sql_semantic_error", "sql_statement_rejected"}
)


def _max_data_attempts() -> int:
    return get_settings().data_max_attempts


def _record_rejection(
    attempts: dict[str, Any], candidate: SQLCandidate, code: str, reason: str
) -> None:
    """Keep every refused SQL, not only the last, to see whether a retry helps.

    data_node moves these out of attempts, which the evidence review model reads.
    """
    contract = candidate.query_contract
    attempts.setdefault("rejections", []).append(
        {
            "code": code,
            "reason": reason,
            "metric_ref": contract.metric_definition_ref if contract else None,
            "sql": candidate.sql,
        }
    )


def _concept_key(value: object) -> str:
    """Normalize only common measurement suffixes, not arbitrary business meaning."""
    text = str(value).strip().replace(" ", "")
    for suffix in ("计数", "总数", "数量", "金额", "数值", "量"):
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


def _make_json_safe(value):
    if isinstance(value, Decimal):
        return format(value, "f")

    if isinstance(value, date):
        return value.isoformat()

    if isinstance(value, (list, tuple)):
        return [_make_json_safe(item) for item in value]

    return value


def _validated_evaluation_scope(plan: object) -> dict[str, object] | None:
    if not isinstance(plan, dict) or not isinstance(plan.get("evaluation_scope"), dict):
        return None
    try:
        scope = EvaluationScope.model_validate(plan["evaluation_scope"])
    except ValidationError:
        return None
    if not scope.entities and scope.period is None:
        return None
    return scope.model_dump()


class DataAgent(Agent):
    """只使用受控 SQL 生成服务和只读 SQL Tool 的 Agent。"""

    def __init__(
        self,
        sql_generator: SQLGenerationService | None = None,
        sql_tool: Tool | None = None,
        *,
        data_source: BusinessDataSource | None = None,
        snapshot_catalog: SnapshotCatalog | None = None,
        semantic_reviewer: SemanticReviewService | None = None,
        tools: Toolset | None = None,
    ) -> None:
        if (data_source is None) != (snapshot_catalog is None):
            raise ValueError("公司数据源和 schema snapshot 必须同时提供")
        self._sql_generator = sql_generator
        self._snapshot_catalog = snapshot_catalog
        self._semantic_reviewer = semantic_reviewer
        # T3b: the node hands over its toolset; sql_tool stays for tests.
        self._tools = tools or Toolset({"sql_query": sql_tool} if sql_tool else {})

    @property
    def name(self) -> str:
        return "data"

    @property
    def description(self) -> str:
        return "生成受控候选 SQL，并查询经营数据库中的指标数据"

    @property
    def allowed_tools(self) -> list[Tool]:
        return self._tools.tools()

    def run(self, input: AgentInput) -> AgentOutput:
        return self._run(input)

    def _repair_columns(
        self, input: AgentInput, first: AgentOutput, repair: _ColumnRepair
    ) -> AgentOutput:
        """Rewrite once; anything but a supported result keeps the first outcome.

        So a rewrite that finds no rows never turns "unproven" into "no records".
        """
        # shortcut: p90 tokens per call of 2039 recorded tasks (2026-12) plus one output
        # reservation, for one rewrite (data_max_attempts = 2); recount if either grows.
        needed, tokens = {"data": 2, "reviewer": 1}, 8_000
        if (input.context.get("plan") or {}).get("route") != "data_only":
            needed, tokens = {**needed, "knowledge": 2}, 12_600
        if not retry_round_fits(needed, tokens):
            return first
        recorded = len(repair.attempts["rejections"])
        try:
            repaired = self._run(input, repair)
        except ModelBudgetExceeded:
            return first
        if repaired.success:
            return repaired
        sql = (repaired.evidence or [{}])[0].get("sql")
        if sql and len(repair.attempts["rejections"]) == recorded:
            _record_rejection(
                repair.attempts,
                SQLCandidate(sql=sql, purpose="重写", query_contract=repair.contract),
                repaired.error_code or "",
                repaired.error or "",
            )
        return first

    def _run(
        self, input: AgentInput, repair: _ColumnRepair | None = None
    ) -> AgentOutput:
        feedback = input.context.get("feedback") or {}
        all_time = bool(input.context.get("all_time"))
        if (
            feedback.get("target") == "data"
            and feedback.get("mode") == "replay_validated_sql"
            and isinstance(feedback.get("previous_sql"), str)
        ):
            # N-9: a replayed SQL is checked against the same planned period.
            return self._replay_validated_sql(
                feedback,
                all_time=all_time,
                evaluation_scope=_validated_evaluation_scope(input.context.get("plan")),
            )
        if self._sql_generator is None:
            self._sql_generator = SQLGenerationService(catalog=self._snapshot_catalog)

        repair_reason = None
        repair_detail = None
        previous_sql = None
        plan = input.context.get("plan")
        evaluation_scope = _validated_evaluation_scope(plan)
        # T9b: dispatch alone decides the template layer and hands its match over.
        matched = input.context.get("template_request")
        if (
            matched is not None
            and not feedback
            and repair is None
            and "template_query" in self._tools.names()
        ):
            templated = execute_template_route(
                matched,
                tools=self._tools,
                evaluation_scope=evaluation_scope,
                build_evidence=self._build_evidence,
                catalog=self._snapshot_catalog,
            )
            if templated is not None:
                return templated
        intent = plan.get("intent") if isinstance(plan, dict) else None
        required_capabilities = (
            [
                item
                for item in intent.get("required_capabilities", [])
                if isinstance(item, str)
            ]
            if isinstance(intent, dict)
            else []
        )
        data_required_capabilities = [
            item for item in required_capabilities if item != "document_evidence"
        ]
        attempts: dict[str, Any] = {
            "model_attempts": 0,
            "sql_attempts": 0,
        }
        first_attempt = 0
        # The SQL that just failed, with its error and code: a rewrite that repeats it stops.
        refused: tuple[str, str, str | None] | None = None
        if repair is not None:
            refused = (repair.previous_sql, repair.reason, "invalid_result_shape")
            repair_reason = "result_columns_missing"
            repair_detail = repair.reason
            previous_sql = repair.previous_sql
            attempts = repair.attempts
            first_attempt = repair.first_attempt

        for attempt_index in range(first_attempt, _max_data_attempts()):
            # Taken once, so a later retry for another reason never repeats it.
            detail, repair_detail = repair_detail, None
            # Only what applies, so other calls stay as before (T14 for the labels).
            extra_kwargs: dict[str, Any] = {}
            if input.context.get("suspected_data"):
                extra_kwargs["suspected_data"] = input.context["suspected_data"]
            if detail:
                extra_kwargs["repair_detail"] = detail
            try:
                attempts["model_attempts"] += 1
                candidate = self._sql_generator.generate(
                    input.question,
                    repair_reason=repair_reason,
                    previous_sql=previous_sql,
                    required_concepts=data_required_capabilities or None,
                    evaluation_scope=evaluation_scope,
                    **extra_kwargs,
                )
            except ContextBudgetExceeded:
                attempts["model_attempts"] -= 1
                return AgentOutput(
                    success=False,
                    attempts=attempts,
                    error="经营数据查询所需上下文超出预算，未调用模型",
                    error_code="sql_context_budget_exceeded",
                )

            except PermanentModelError as error:
                return AgentOutput(
                    success=False,
                    attempts=attempts,
                    error=f"无法生成受控 SQL: {error}",
                    error_code="sql_generation_permanent_error",
                )
            except RetryableModelError:
                # P1a / S08-F04: transient retries belong to gateway + Celery,
                # never a tight node-level retry loop.
                return AgentOutput(
                    success=False,
                    attempts=attempts,
                    error="经营数据 SQL 生成暂时无法完成。",
                    error_code="sql_generation_retryable_error",
                )
            except StructuredOutputError:
                if attempt_index == _max_data_attempts() - 1:
                    return AgentOutput(
                        success=False,
                        attempts=attempts,
                        error="经营数据 SQL 生成结果不符合要求。",
                        error_code="sql_generation_invalid_output",
                    )
                repair_reason = "sql_generation_invalid_output"
                previous_sql = None
                continue

            if repair is not None:
                # The agreement stands: a rewrite cannot pass by promising less.
                candidate = candidate.model_copy(
                    update={"query_contract": repair.contract}
                )

            # shortcut: exact text only, a re-spaced copy still runs once more; compare
            # SQL tokens if the stored sql_rejections show such copies.
            if refused is not None and candidate.sql == refused[0]:
                _, error, code = refused
                _record_rejection(attempts, candidate, "sql_repeated", error)
                return AgentOutput(
                    success=False,
                    attempts=attempts,
                    error=error,
                    error_code=code,
                    evidence=[self._unanswered(candidate)],
                )

            if input.context.get("semantic_review_enabled"):
                if candidate.query_contract is None:
                    return AgentOutput(
                        success=False,
                        attempts=attempts,
                        error="SQL 候选缺少可验证的查询结果契约。",
                        error_code="query_contract_missing",
                        evidence=[
                            {
                                "sql": candidate.sql,
                                "purpose": candidate.purpose,
                            }
                        ],
                    )
                if isinstance(intent, dict):
                    missing, unexpected = self._contract_gaps(
                        data_required_capabilities, candidate.query_contract
                    )
                    if missing:
                        return AgentOutput(
                            success=False,
                            attempts=attempts,
                            error="查询契约没有覆盖规划所需的业务能力："
                            + "、".join(missing),
                            error_code="query_contract_incomplete",
                            evidence=[
                                {
                                    "sql": candidate.sql,
                                    "purpose": candidate.purpose,
                                    "missing_requirements": missing,
                                }
                            ],
                        )
                    if unexpected:
                        return AgentOutput(
                            success=False,
                            attempts=attempts,
                            error="查询契约包含规划未要求的业务能力："
                            + "、".join(unexpected),
                            error_code="query_contract_out_of_scope",
                            evidence=[
                                {
                                    "sql": candidate.sql,
                                    "purpose": candidate.purpose,
                                    "unexpected_requirements": unexpected,
                                }
                            ],
                        )
                attempts.setdefault("semantic_review_attempts", 0)
                if self._semantic_reviewer is None:
                    self._semantic_reviewer = SemanticReviewService()
                try:
                    semantic_review = self._semantic_reviewer.review_sql(
                        question=input.question,
                        plan=input.context.get("plan") or {},
                        candidate=candidate,
                        catalog=self._snapshot_catalog,
                    )
                    attempts["semantic_review_attempts"] += 1
                except ContextBudgetExceeded:
                    # Refused before any model call; the same candidate cannot fit later.
                    return AgentOutput(
                        success=False,
                        attempts=attempts,
                        error="SQL 语义复核所需上下文超出预算，未调用模型。",
                        error_code="sql_review_context_budget_exceeded",
                    )
                except (
                    PermanentModelError,
                    RetryableModelError,
                    StructuredOutputError,
                ) as error:
                    return AgentOutput(
                        success=False,
                        attempts=attempts,
                        error=f"SQL 语义复核未能完成: {error}",
                        error_code="sql_semantic_review_failed",
                    )

                if semantic_review.decision == "insufficient_schema":
                    return AgentOutput(
                        success=False,
                        attempts=attempts,
                        error=semantic_review.reason,
                        error_code="insufficient_schema",
                        evidence=[
                            {
                                "sql": candidate.sql,
                                "purpose": candidate.purpose,
                                "missing_requirements": semantic_review.missing_requirements,
                            }
                        ],
                    )
                if semantic_review.decision == "repair":
                    _record_rejection(
                        attempts,
                        candidate,
                        "sql_semantic_error",
                        semantic_review.reason,
                    )
                    if attempt_index < _max_data_attempts() - 1:
                        repair_reason = "sql_semantic_error"
                        previous_sql = candidate.sql
                        continue
                    return AgentOutput(
                        success=False,
                        attempts=attempts,
                        error=semantic_review.reason,
                        error_code="sql_semantic_unsupported",
                        evidence=[
                            {
                                "sql": candidate.sql,
                                "purpose": candidate.purpose,
                                "missing_requirements": semantic_review.missing_requirements,
                            }
                        ],
                    )

            metric_assessment = assess_metric_query(
                candidate.sql,
                candidate.query_contract,
                evaluation_scope=evaluation_scope,
                catalog=self._snapshot_catalog,
                all_time=all_time,
            )
            if (
                input.context.get("semantic_review_enabled")
                and not metric_assessment.usable
            ):
                _record_rejection(
                    attempts,
                    candidate,
                    "metric_contract_" + metric_assessment.status,
                    metric_assessment.reason,
                )
                if attempt_index < _max_data_attempts() - 1:
                    repair_reason = "metric_contract_" + metric_assessment.status
                    # Off by default: it changes prompts, so recorded replays would miss.
                    if (
                        runtime_settings().sql_repair_detail_enabled
                        # W2-0: the general hint is about registered metrics only.
                        or runtime_settings().metric_gate_relaxed_enabled
                    ):
                        repair_detail = metric_assessment.reason
                    previous_sql = candidate.sql
                    continue
                return AgentOutput(
                    success=False,
                    attempts=attempts,
                    error=metric_assessment.reason,
                    error_code="metric_contract_" + metric_assessment.status,
                    evidence=[
                        {
                            "sql": candidate.sql,
                            "purpose": candidate.purpose,
                            "metric_assessment": {
                                "status": metric_assessment.status,
                                "reason": metric_assessment.reason,
                            },
                        }
                    ],
                )

            attempts["sql_attempts"] += 1
            result = self._tools.call("sql_query", {"sql": candidate.sql})

            if result.success:
                columns = result.data.get("columns") if result.data else []
                rows = result.data.get("rows") if result.data else []
                assessment = assess_query_result(
                    sql=candidate.sql,
                    columns=columns,
                    rows=rows,
                    contract=candidate.query_contract,
                    catalog=self._snapshot_catalog,
                    non_finite=bool((result.data or {}).get("non_finite")),
                )
                claim_assessment = assess_numeric_assertion(
                    candidate.query_contract.numeric_assertion
                    if candidate.query_contract is not None
                    else None,
                    columns=columns,
                    rows=rows,
                    metric_status=metric_assessment.status,
                )
                evidence = self._build_evidence(
                    sql=candidate.sql,
                    purpose=candidate.purpose,
                    contract=candidate.query_contract,
                    columns=columns,
                    rows=rows,
                    truncated=bool((result.data or {}).get("truncated")),
                    assessment=assessment,
                    claim_assessment=claim_assessment,
                    metric_assessment=metric_assessment,
                )
                if assessment.status != "supported":
                    failed = AgentOutput(
                        success=False,
                        attempts=attempts,
                        error=assessment.reason,
                        error_code=assessment.status,
                        evidence=[evidence],
                    )
                    if (
                        repair is None
                        and assessment.status == "invalid_result_shape"
                        and candidate.query_contract is not None
                        and missing_columns(candidate.query_contract, columns)
                        and attempt_index < _max_data_attempts() - 1
                    ):
                        _record_rejection(
                            attempts, candidate, assessment.status, assessment.reason
                        )
                        return self._repair_columns(
                            input,
                            failed,
                            _ColumnRepair(
                                contract=candidate.query_contract,
                                previous_sql=candidate.sql,
                                reason=assessment.reason,
                                attempts=attempts,
                                first_attempt=attempt_index + 1,
                            ),
                        )
                    return failed
                return AgentOutput(
                    success=True,
                    answer=None,
                    attempts=attempts,
                    evidence=[evidence],
                )
            if result.repairable and attempt_index < _max_data_attempts() - 1:
                repair_reason = result.error_code or "sql_validation_error"
                previous_sql = candidate.sql
                if result.error_code in _SAME_SQL_SAME_REFUSAL:
                    refused = (
                        candidate.sql,
                        result.error or "经营数据查询失败。",
                        result.error_code,
                    )
                if repair_reason == "sql_statement_rejected" and result.model_feedback:
                    # Decision 33: without the database's reason the rewrite is blind.
                    # Not behind sql_repair_detail_enabled: this path is new, so no
                    # recorded replay has a prompt to miss.
                    repair_detail = result.model_feedback
                continue

            return AgentOutput(
                success=False,
                attempts=attempts,
                error=result.error or "经营数据查询失败。",
                error_code=result.error_code,
                evidence=[self._unanswered(candidate)],
            )
        return AgentOutput(
            success=False,
            attempts=attempts,
            error="经营数据查询未能完成。",
            error_code="data_attempt_budget_exhausted",
        )

    @staticmethod
    def _unanswered(candidate: SQLCandidate) -> dict[str, Any]:
        """The SQL that gave no result, as the evidence of a failed query."""
        contract = candidate.query_contract
        return {
            "sql": candidate.sql,
            "purpose": candidate.purpose,
            "query_contract": contract.model_dump() if contract is not None else None,
        }

    @staticmethod
    def _data_required_capabilities(intent: object) -> list[str]:
        if not isinstance(intent, dict):
            return []
        return [
            item
            for item in intent.get("required_capabilities", [])
            if isinstance(item, str) and item != "document_evidence"
        ]

    @staticmethod
    def _contract_gaps(
        required_capabilities: list[str], contract: QueryContract
    ) -> tuple[list[str], list[str]]:
        """Planned capabilities the contract misses, and ones it adds."""
        required = {_concept_key(item) for item in required_capabilities}
        declared = {_concept_key(item) for item in contract.required_concepts}
        return sorted(required - declared), sorted(declared - required)

    @staticmethod
    def _build_evidence(
        *,
        sql: str,
        purpose: str,
        contract: QueryContract | None,
        columns: list,
        rows: list,
        assessment,
        claim_assessment,
        metric_assessment,
        truncated: bool = False,
    ) -> dict:
        return {
            # N-3: the system row cap or the token cap dropped rows.
            **({"truncated": True} if truncated else {}),
            "sql": sql,
            "purpose": purpose,
            "query_contract": contract.model_dump() if contract is not None else None,
            "columns": columns,
            "rows": _make_json_safe(rows),
            "result_assessment": assessment.model_dump(),
            "claim_assessment": {
                "status": claim_assessment.status,
                "reason": claim_assessment.reason,
            },
            "metric_assessment": {
                "status": metric_assessment.status,
                "reason": metric_assessment.reason,
                "metric_definition_ref": metric_assessment.reference,
                "unit": metric_assessment.unit,
                "time_column": metric_assessment.time_column,
                "time_semantics": metric_assessment.time_semantics,
                "lineage_columns": list(metric_assessment.lineage_columns),
                # Only when set, so other evidence stays as before.
                **(
                    {"has_undeclared_figures": True}
                    if metric_assessment.undeclared
                    and runtime_settings().metric_gate_relaxed_enabled
                    else {}
                ),
                **({"converted": True} if metric_assessment.converted else {}),
            },
        }

    def _replay_validated_sql(
        self,
        feedback: dict,
        *,
        all_time: bool = False,
        evaluation_scope: dict[str, object] | None = None,
    ) -> AgentOutput:
        """Retry only a SQL statement that previously passed the SQL Tool boundary."""
        sql = feedback["previous_sql"]
        attempts = {"model_attempts": 0, "sql_attempts": 1, "replayed_sql": 1}
        purpose = feedback.get("purpose") or "重试已验证经营数据查询"
        contract_data = feedback.get("query_contract")
        contract = (
            QueryContract.model_validate(contract_data)
            if isinstance(contract_data, dict)
            else None
        )
        metric_assessment = assess_metric_query(
            sql,
            contract,
            evaluation_scope=evaluation_scope,
            catalog=self._snapshot_catalog,
            all_time=all_time,
        )
        if (
            contract is not None
            and contract.metric_definition_ref is not None
            and not metric_assessment.usable
        ):
            return AgentOutput(
                success=False,
                attempts=attempts,
                error=metric_assessment.reason,
                error_code="metric_contract_" + metric_assessment.status,
            )
        result = self._tools.call("sql_query", {"sql": sql})
        if result.success:
            columns = result.data.get("columns") if result.data else []
            rows = result.data.get("rows") if result.data else []
            assessment = assess_query_result(
                sql=sql,
                columns=columns,
                rows=rows,
                contract=contract,
                catalog=self._snapshot_catalog,
                non_finite=bool((result.data or {}).get("non_finite")),
            )
            claim_assessment = assess_numeric_assertion(
                contract.numeric_assertion if contract is not None else None,
                columns=columns,
                rows=rows,
                metric_status=metric_assessment.status,
            )
            evidence = self._build_evidence(
                sql=sql,
                purpose=purpose,
                contract=contract,
                columns=columns,
                rows=rows,
                truncated=bool((result.data or {}).get("truncated")),
                assessment=assessment,
                claim_assessment=claim_assessment,
                metric_assessment=metric_assessment,
            )
            if assessment.status == "supported":
                return AgentOutput(success=True, attempts=attempts, evidence=[evidence])
            return AgentOutput(
                success=False,
                attempts=attempts,
                error=assessment.reason,
                error_code=assessment.status,
                evidence=[evidence],
            )
        return AgentOutput(
            success=False,
            attempts=attempts,
            error=result.error or "经营数据查询失败。",
            error_code=result.error_code,
            evidence=[
                {"sql": sql, "purpose": purpose, "query_contract": contract_data}
            ],
        )
