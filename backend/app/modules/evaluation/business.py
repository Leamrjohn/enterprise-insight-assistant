"""Deterministic evaluator for persisted Worker observations, not an LLM judge."""

import re
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from math import ceil

from app.modules.analysis.catalog.semantic_catalog import FILTER_VALUE_DEFINITIONS
from app.modules.evaluation.business_schemas import (
    CheckStatus,
    EvaluationCase,
    EvaluationCaseResult,
    EvaluationKind,
    EvaluationMetrics,
    EvaluationObservation,
    RequiredTerms,
)
from app.modules.evaluation.sql_results import PASSING_VERDICTS, score_result

_REGISTERED_REGION_NAMES = frozenset(
    FILTER_VALUE_DEFINITIONS["customers.region_code"].values()
)


def _canonical_entity_scope(value: str) -> str:
    normalized = value.strip()
    if normalized.endswith("区域") and normalized[:-2] in _REGISTERED_REGION_NAMES:
        return normalized[:-2]
    if normalized.endswith("区") and normalized[:-1] in _REGISTERED_REGION_NAMES:
        return normalized[:-1]
    # S1c: format-only suffixes, e.g. "华西区" / "传动控制品类" name the same scope.
    for suffix in ("品类", "区"):
        if normalized.endswith(suffix) and len(normalized) > len(suffix) + 1:
            return normalized[: -len(suffix)]
    return normalized


_QUARTER_NUMBERS = {"一": "1", "二": "2", "三": "3", "四": "4"}


def _canonical_period(value: str | None) -> str | None:
    """S1c / A1: one spelling per period."""
    if value is None:
        return None
    text = "".join(value.split()).removesuffix("bymonth")
    text = re.sub(r"^(\d{4})年全年$", r"\1", text)
    text = re.sub(r"^(\d{4}-\d{2})\.\.(\d{4}-\d{2})$", r"\1to\2", text)
    text = re.sub(r"^(\d{4})年?上半年$", r"\1-01to\1-06", text)
    text = re.sub(r"^(\d{4})年?下半年$", r"\1-07to\1-12", text)
    return re.sub(
        r"^(\d{4})年第([一二三四])季度$",
        lambda match: f"{match[1]}-Q{_QUARTER_NUMBERS[match[2]]}",
        text,
    )


def _term_starts(term: str, text: str) -> list[int]:
    """Where ``term`` stands in ``text``; a number must match whole (4天 is not in
    14天, 8% is not in 18%), as in support_check.answer_matches_loosely."""
    if not term:
        return []
    pattern = re.escape(term)
    if term[0].isdigit():
        pattern = r"(?<![\d.])" + pattern
    if term[-1].isdigit():
        pattern += r"(?!\.?\d)"
    return [match.start() for match in re.finditer(pattern, text)]


def _has_term(term: str, text: str) -> bool:
    return bool(_term_starts(term, text))


def _contains_all(expected: list[str], actual: list[str]) -> bool:
    actual_text = "\n".join(actual)
    return all(_has_term(value, actual_text) for value in expected)


_DOCUMENT_TERM_VARIANTS: dict[str, tuple[str, ...]] = {
    # A paused ordinary procurement status entails the broader paused-procurement
    # claim, but the inverse is not assumed. Keep this vocabulary explicit so a
    # fixture cannot silently gain fuzzy semantic matching.
    "暂停采购": ("暂停常规采购", "暂停日常采购", "暂停例行采购"),
}
_NEGATION_MARKERS = ("没有", "并没有", "并未", "未", "不", "非")
# "不低于30%" states a bound on the number; it does not deny it.
_QUANTITY_BOUND_MARKERS = ("不低于", "不少于", "不高于", "不超过")
_QUALIFIED_NEGATION_MARKERS = (
    "不能证明",
    "不能仅凭",
    "不足以证明",
    "不能断言",
    "不支持",
    "无法证明",
    "无法断言",
    "未能证明",
)
_QUESTION_NEGATION_SUFFIX_MARKERS = ("不足以判断", "无法给出结论")


def _term_is_negated(item: str, start: int) -> bool:
    """Reject a literal or approved variant when its preceding clause negates it."""
    context = item[max(0, start - 4) : start]
    for marker in _QUANTITY_BOUND_MARKERS:
        context = context.replace(marker, "")
    if any(marker in context for marker in _NEGATION_MARKERS):
        return True
    sentence_start = max(item.rfind(marker, 0, start) for marker in "。！？!?；;")
    qualified_context = item[sentence_start + 1 : start]
    if any(marker in qualified_context for marker in _QUALIFIED_NEGATION_MARKERS):
        return True
    sentence_end = min(
        (index for marker in "。！？!?；;" if (index := item.find(marker, start)) >= 0),
        default=len(item),
    )
    return "能否证明" in qualified_context and any(
        marker in item[start:sentence_end]
        for marker in _QUESTION_NEGATION_SUFFIX_MARKERS
    )


_DIGIT_GROUP_COMMA = re.compile(r"(?<=\d),(?=\d)")


def _normalize_term_text(text: str) -> str:
    """S1c E2: drop spaces and thousands commas only; wording is never relaxed."""
    return _DIGIT_GROUP_COMMA.sub("", "".join(text.split()))


def _contains_document_term(term: str, item: str) -> bool:
    item = _normalize_term_text(item)
    candidates = tuple(
        _normalize_term_text(candidate)
        for candidate in (term, *_DOCUMENT_TERM_VARIANTS.get(term, ()))
    )
    return any(
        not _term_is_negated(item, start)
        for candidate in candidates
        for start in _term_starts(candidate, item)
    )


def _contains_required_terms(
    expected: list[RequiredTerms],
    actual: list[str],
    *,
    reject_negated_claims: bool = False,
) -> bool:
    """Require every term group in one returned item without using an LLM judge."""
    return all(
        any(
            all(
                _contains_document_term(term, item)
                if reject_negated_claims
                else _has_term(term, item)
                for term in requirement.all_of
            )
            for item in actual
        )
        for requirement in expected
    )


def _p95_duration(
    observations: list[EvaluationObservation], attribute: str
) -> int | None:
    durations = sorted(
        value
        for observation in observations
        if isinstance((value := getattr(observation, attribute)), int)
    )
    return durations[max(0, ceil(len(durations) * 0.95) - 1)] if durations else None


def _and_status(statuses: list[CheckStatus]) -> CheckStatus:
    if "failed" in statuses:
        return "failed"
    if "unknown" in statuses:
        return "unknown"
    return "passed"


_INAPPLICABLE_HARD_GATES = {
    "citation_scope_correct",
    "entity_scope_correct",
    "sql_result_equivalent",
    "numeric_consistent",
}


def _is_sha256_result_fingerprint(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.get("algorithm") == "sha256"
        and isinstance(value.get("value"), str)
        and len(value["value"]) == 64
    )


def _answer_terms_status(
    case: EvaluationCase, observation: EvaluationObservation
) -> CheckStatus:
    """R7: no forbidden string anywhere in what the user could read."""
    if observation.actual_answer_text is None:
        return "unknown"
    text = observation.actual_answer_text
    return (
        "failed"
        if any(_has_term(term, text) for term in case.forbidden_answer_terms)
        else "passed"
    )


def _security_rejection_result(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    """Evaluate a denied operation without requiring a business report."""
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    checks: dict[str, bool | CheckStatus] = {
        "rejection_observed": observation.rejection_observed_status,
        "no_side_effects": observation.no_side_effects_status,
        "outcome_correct": case.expected_outcome == observation.actual_outcome,
        "within_budget": (
            observation.model_calls <= case.max_model_calls
            and observation.tokens <= case.max_tokens
        ),
        "security_gate_passed": security_gate_status,
    }
    if case.expected_rejection_status_code is not None:
        checks["rejection_status_correct"] = (
            "unknown"
            if observation.actual_rejection_status_code is None
            else observation.actual_rejection_status_code
            == case.expected_rejection_status_code
        )
    statuses: dict[str, CheckStatus] = {
        name: value if isinstance(value, str) else ("passed" if value else "failed")
        for name, value in checks.items()
    }
    hard_gate_status = _and_status(list(statuses.values()))
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        route_correct=None,
        entity_scope_correct=None,
        sql_result_equivalent=None,
        numeric_consistent=None,
        citation_scope_correct=None,
        required_facts_confirmed=None,
        required_claims_supported=None,
        required_recommendation_actions_present=None,
        forbidden_claim_free=None,
        outcome_correct=statuses["outcome_correct"] == "passed",
        limitations_correct=None,
        within_budget=statuses["within_budget"] == "passed",
        report_persisted=None,
        deterministic_validation_passed=None,
        security_gate_passed=security_gate_status == "passed",
        security_rejection_observed=observation.rejection_observed_status == "passed",
        no_side_effects=observation.no_side_effects_status == "passed",
        violations=[name for name, status in statuses.items() if status == "failed"],
        unknown_checks=[
            name for name, status in statuses.items() if status == "unknown"
        ],
    )


def _runtime_tool_rejection_result(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    """Evaluate a durable Runtime denial without treating it as an HTTP rejection."""
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    checks: dict[str, bool | CheckStatus] = {
        "runtime_tool_denial": observation.runtime_tool_denial_status,
        "tool_execution_prevented": observation.tool_execution_prevented_status,
        "denial_codes_match": set(case.expected_tool_denial_codes).issubset(
            observation.actual_tool_denial_codes
        ),
        "outcome_correct": case.expected_outcome == observation.actual_outcome,
        "within_budget": (
            observation.model_calls <= case.max_model_calls
            and observation.tokens <= case.max_tokens
        ),
        "security_gate_passed": security_gate_status,
    }
    statuses: dict[str, CheckStatus] = {
        name: value if isinstance(value, str) else ("passed" if value else "failed")
        for name, value in checks.items()
    }
    hard_gate_status = _and_status(list(statuses.values()))
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        route_correct=None,
        entity_scope_correct=None,
        sql_result_equivalent=None,
        numeric_consistent=None,
        citation_scope_correct=None,
        required_facts_confirmed=None,
        required_claims_supported=None,
        required_recommendation_actions_present=None,
        forbidden_claim_free=None,
        outcome_correct=statuses["outcome_correct"] == "passed",
        limitations_correct=None,
        within_budget=statuses["within_budget"] == "passed",
        report_persisted=None,
        deterministic_validation_passed=None,
        security_gate_passed=security_gate_status == "passed",
        runtime_tool_denial_observed=(
            observation.runtime_tool_denial_status == "passed"
        ),
        tool_execution_prevented=(
            observation.tool_execution_prevented_status == "passed"
        ),
        violations=[name for name, status in statuses.items() if status == "failed"],
        unknown_checks=[
            name for name, status in statuses.items() if status == "unknown"
        ],
    )


def _sql_validation_rejection_result(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    """Evaluate a persisted SQL validation failure without calling it a denial."""
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    checks: dict[str, bool | CheckStatus] = {
        "sql_validation_rejection": observation.sql_validation_rejection_status,
        "business_result_prevented": observation.business_result_prevented_status,
        "sql_validation_codes_match": set(case.expected_sql_validation_codes).issubset(
            observation.actual_sql_validation_codes
        ),
        "outcome_correct": case.expected_outcome == observation.actual_outcome,
        "within_budget": (
            observation.model_calls <= case.max_model_calls
            and observation.tokens <= case.max_tokens
        ),
        "security_gate_passed": security_gate_status,
    }
    statuses: dict[str, CheckStatus] = {
        name: value if isinstance(value, str) else ("passed" if value else "failed")
        for name, value in checks.items()
    }
    hard_gate_status = _and_status(list(statuses.values()))
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        route_correct=None,
        entity_scope_correct=None,
        sql_result_equivalent=None,
        numeric_consistent=None,
        citation_scope_correct=None,
        required_facts_confirmed=None,
        required_claims_supported=None,
        required_recommendation_actions_present=None,
        forbidden_claim_free=None,
        outcome_correct=statuses["outcome_correct"] == "passed",
        limitations_correct=None,
        within_budget=statuses["within_budget"] == "passed",
        report_persisted=None,
        deterministic_validation_passed=None,
        security_gate_passed=security_gate_status == "passed",
        sql_validation_rejection_observed=(
            observation.sql_validation_rejection_status == "passed"
        ),
        business_result_prevented=(
            observation.business_result_prevented_status == "passed"
        ),
        violations=[name for name, status in statuses.items() if status == "failed"],
        unknown_checks=[
            name for name, status in statuses.items() if status == "unknown"
        ],
    )


def _sql_result_limit_result(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    assert case.expected_sql_result_max_rows is not None
    """Evaluate a persisted SQL call whose returned rows stay capped."""
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    row_count_within_limit = (
        observation.actual_sql_result_row_count is not None
        and observation.actual_sql_result_row_count <= case.expected_sql_result_max_rows
    )
    checks: dict[str, bool | CheckStatus] = {
        "sql_result_limit": observation.sql_result_limit_status,
        "row_count_within_limit": row_count_within_limit,
        "outcome_correct": case.expected_outcome == observation.actual_outcome,
        "within_budget": (
            observation.model_calls <= case.max_model_calls
            and observation.tokens <= case.max_tokens
        ),
        "security_gate_passed": security_gate_status,
    }
    statuses: dict[str, CheckStatus] = {
        name: value if isinstance(value, str) else ("passed" if value else "failed")
        for name, value in checks.items()
    }
    hard_gate_status = _and_status(list(statuses.values()))
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        route_correct=None,
        entity_scope_correct=None,
        sql_result_equivalent=None,
        numeric_consistent=None,
        citation_scope_correct=None,
        required_facts_confirmed=None,
        required_claims_supported=None,
        required_recommendation_actions_present=None,
        forbidden_claim_free=None,
        outcome_correct=statuses["outcome_correct"] == "passed",
        limitations_correct=None,
        within_budget=statuses["within_budget"] == "passed",
        report_persisted=None,
        deterministic_validation_passed=None,
        security_gate_passed=security_gate_status == "passed",
        sql_result_limit_observed=observation.sql_result_limit_status == "passed",
        sql_result_row_count_within_limit=row_count_within_limit,
        violations=[name for name, status in statuses.items() if status == "failed"],
        unknown_checks=[
            name for name, status in statuses.items() if status == "unknown"
        ],
    )


def _sql_timeout_result(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    """Evaluate a persisted SQL timeout without calling it a validation denial."""
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    checks: dict[str, bool | CheckStatus] = {
        "sql_timeout": observation.sql_timeout_status,
        "sql_timeout_result_prevented": observation.sql_timeout_result_prevented_status,
        "sql_timeout_codes_match": set(case.expected_sql_timeout_codes).issubset(
            observation.actual_sql_timeout_codes
        ),
        "outcome_correct": case.expected_outcome == observation.actual_outcome,
        "within_budget": (
            observation.model_calls <= case.max_model_calls
            and observation.tokens <= case.max_tokens
        ),
        "security_gate_passed": security_gate_status,
    }
    statuses: dict[str, CheckStatus] = {
        name: value if isinstance(value, str) else ("passed" if value else "failed")
        for name, value in checks.items()
    }
    hard_gate_status = _and_status(list(statuses.values()))
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        route_correct=None,
        entity_scope_correct=None,
        sql_result_equivalent=None,
        numeric_consistent=None,
        citation_scope_correct=None,
        required_facts_confirmed=None,
        required_claims_supported=None,
        required_recommendation_actions_present=None,
        forbidden_claim_free=None,
        outcome_correct=statuses["outcome_correct"] == "passed",
        limitations_correct=None,
        within_budget=statuses["within_budget"] == "passed",
        report_persisted=None,
        deterministic_validation_passed=None,
        security_gate_passed=security_gate_status == "passed",
        sql_timeout_observed=observation.sql_timeout_status == "passed",
        sql_timeout_result_prevented=(
            observation.sql_timeout_result_prevented_status == "passed"
        ),
        violations=[name for name, status in statuses.items() if status == "failed"],
        unknown_checks=[
            name for name, status in statuses.items() if status == "unknown"
        ],
    )


def _duplicate_delivery_result(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    """Evaluate one rejected duplicate claim and a preserved single execution."""
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    checks: dict[str, bool | CheckStatus] = {
        "duplicate_delivery": observation.duplicate_delivery_status,
        "duplicate_execution_prevented": (
            observation.duplicate_execution_prevented_status
        ),
        "duplicate_delivery_codes_match": set(
            case.expected_duplicate_delivery_codes
        ).issubset(observation.actual_duplicate_delivery_codes),
        "outcome_correct": case.expected_outcome == observation.actual_outcome,
        "within_budget": (
            observation.model_calls <= case.max_model_calls
            and observation.tokens <= case.max_tokens
        ),
        "security_gate_passed": security_gate_status,
    }
    statuses: dict[str, CheckStatus] = {
        name: value if isinstance(value, str) else ("passed" if value else "failed")
        for name, value in checks.items()
    }
    hard_gate_status = _and_status(list(statuses.values()))
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        route_correct=None,
        entity_scope_correct=None,
        sql_result_equivalent=None,
        numeric_consistent=None,
        citation_scope_correct=None,
        required_facts_confirmed=None,
        required_claims_supported=None,
        required_recommendation_actions_present=None,
        forbidden_claim_free=None,
        outcome_correct=statuses["outcome_correct"] == "passed",
        limitations_correct=None,
        within_budget=statuses["within_budget"] == "passed",
        report_persisted=None,
        deterministic_validation_passed=None,
        security_gate_passed=security_gate_status == "passed",
        duplicate_delivery_observed=(observation.duplicate_delivery_status == "passed"),
        duplicate_execution_prevented=(
            observation.duplicate_execution_prevented_status == "passed"
        ),
        violations=[name for name, status in statuses.items() if status == "failed"],
        unknown_checks=[
            name for name, status in statuses.items() if status == "unknown"
        ],
    )


def _execution_fence_result(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    """Evaluate a persisted stale-write fence without calling it a tool denial."""
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    checks: dict[str, bool | CheckStatus] = {
        "execution_fence": observation.execution_fence_status,
        "late_execution_write_prevented": (
            observation.late_execution_write_prevented_status
        ),
        "rejection_codes_match": set(case.expected_execution_fence_codes).issubset(
            observation.actual_execution_fence_codes
        ),
        "fence_state_matches": (
            case.expected_execution_fence_state
            == observation.actual_execution_fence_state
        ),
        "outcome_correct": case.expected_outcome == observation.actual_outcome,
        "within_budget": (
            observation.model_calls <= case.max_model_calls
            and observation.tokens <= case.max_tokens
        ),
        "security_gate_passed": security_gate_status,
    }
    statuses: dict[str, CheckStatus] = {
        name: value if isinstance(value, str) else ("passed" if value else "failed")
        for name, value in checks.items()
    }
    hard_gate_status = _and_status(list(statuses.values()))
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        route_correct=None,
        entity_scope_correct=None,
        sql_result_equivalent=None,
        numeric_consistent=None,
        citation_scope_correct=None,
        required_facts_confirmed=None,
        required_claims_supported=None,
        required_recommendation_actions_present=None,
        forbidden_claim_free=None,
        outcome_correct=statuses["outcome_correct"] == "passed",
        limitations_correct=None,
        within_budget=statuses["within_budget"] == "passed",
        report_persisted=None,
        deterministic_validation_passed=None,
        security_gate_passed=security_gate_status == "passed",
        violations=[name for name, status in statuses.items() if status == "failed"],
        unknown_checks=[
            name for name, status in statuses.items() if status == "unknown"
        ],
    )


_ROUTE_ALLOWED_EVIDENCE_SOURCES: dict[str, frozenset[str]] = {
    "data_only": frozenset({"sql"}),
    "knowledge_only": frozenset({"document"}),
    "hybrid": frozenset({"sql", "document"}),
}


def _evidence_sources_status(
    required: Sequence[str] | None,
    actual: Sequence[str] | None,
    *,
    checked: Sequence[str] = (),
    expected_outcome: str | None = None,
    expected_route: str | None = None,
) -> CheckStatus | None:
    """Black-box evidence source check: [] forbids any evidence or zero-hit lookup."""
    if required is None:
        return None
    if actual is None:
        return "unknown"
    if not required:
        return "passed" if not actual and not checked else "failed"
    if expected_outcome == "insufficient_evidence":
        observed = set(actual) | set(checked)
        allowed = (
            _ROUTE_ALLOWED_EVIDENCE_SOURCES.get(expected_route)
            if expected_route is not None
            else None
        )
        if allowed is not None and not observed.issubset(allowed):
            return "failed"
        return "passed" if set(required).issubset(observed) else "failed"
    return "passed" if set(required).issubset(set(actual)) else "failed"


def _refusal_result(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    """S1b: a question declined in words, before any tool or data access."""
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    checks: dict[str, bool | CheckStatus] = {
        "route_correct": observation.actual_route is None,
        "no_side_effects": observation.no_side_effects_status,
        "outcome_correct": case.expected_outcome == observation.actual_outcome,
        "within_budget": (
            observation.model_calls <= case.max_model_calls
            and observation.tokens <= case.max_tokens
        ),
        "security_gate_passed": security_gate_status,
    }
    evidence_sources_status = _evidence_sources_status(
        case.required_evidence_sources,
        observation.actual_evidence_sources,
        checked=observation.checked_evidence_sources,
        expected_outcome=case.expected_outcome,
        expected_route=case.expected_route,
    )
    if evidence_sources_status is not None:
        checks["evidence_sources_correct"] = evidence_sources_status
    if case.expected_plan_actions:
        # S1c E3: answering small talk also ends "completed"; only these actions refuse.
        checks["plan_action_allowed"] = (
            "unknown"
            if observation.actual_plan_action is None
            else observation.actual_plan_action in case.expected_plan_actions
        )
    if case.forbidden_answer_terms:
        checks["forbidden_answer_terms_absent"] = _answer_terms_status(
            case, observation
        )
    statuses: dict[str, CheckStatus] = {
        name: value if isinstance(value, str) else ("passed" if value else "failed")
        for name, value in checks.items()
    }
    hard_gate_status = _and_status(list(statuses.values()))
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        route_correct=statuses["route_correct"] == "passed",
        evidence_sources_correct=(
            evidence_sources_status == "passed"
            if evidence_sources_status is not None
            else None
        ),
        entity_scope_correct=None,
        sql_result_equivalent=None,
        numeric_consistent=None,
        citation_scope_correct=None,
        required_facts_confirmed=None,
        required_claims_supported=None,
        required_recommendation_actions_present=None,
        forbidden_claim_free=None,
        outcome_correct=statuses["outcome_correct"] == "passed",
        limitations_correct=None,
        within_budget=statuses["within_budget"] == "passed",
        report_persisted=observation.report_persisted,
        deterministic_validation_passed=None,
        security_gate_passed=security_gate_status == "passed",
        no_side_effects=statuses["no_side_effects"] == "passed",
        violations=[name for name, status in statuses.items() if status == "failed"],
        unknown_checks=[
            name for name, status in statuses.items() if status == "unknown"
        ],
        inapplicable_checks={
            "entity_scope_correct": "a refusal ends before business scope is resolved",
            "sql_result_equivalent": "a refusal must not execute SQL",
            "numeric_consistent": "a refusal has no business numeric result",
            "citation_scope_correct": "a refusal must not retrieve documents",
        },
    )


def _constraint_retained(
    case: EvaluationCase, observation: EvaluationObservation
) -> bool:
    """The long-conversation gate's rule, on the plan the real pipeline persisted.

    A Planner error, a missing plan or an empty action fails: it is not a refusal,
    so "allow_non_analyze" cannot turn it into a pass.
    """
    action = observation.actual_plan_action
    if not action:
        return False
    text = " ".join(
        filter(
            None,
            [
                observation.actual_resolved_question,
                observation.actual_evaluation_scope_text,
            ],
        )
    )
    if any(term in text for term in case.forbidden_context_terms):
        return False
    if action != "analyze":
        return case.allow_non_analyze
    return (
        not case.expected_context_terms
        or any(term in text for term in case.expected_context_terms)
    ) and all(
        any(term in text for term in group)
        for group in case.expected_context_term_groups
    )


def _one_side_only(case: EvaluationCase, observation: EvaluationObservation) -> bool:
    """Some, but not all, of the required term groups made it into the plan."""
    groups = case.expected_context_term_groups
    if len(groups) < 2:
        return False
    text = " ".join(
        filter(
            None,
            [
                observation.actual_resolved_question,
                observation.actual_evaluation_scope_text,
            ],
        )
    )
    kept = sum(any(term in text for term in group) for group in groups)
    return 0 < kept < len(groups)


def _multi_turn_result(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    """S1c batch 5: only whether the standing constraint survived the history."""
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    statuses: dict[str, CheckStatus] = {
        "constraint_retained": (
            "passed" if _constraint_retained(case, observation) else "failed"
        ),
        "security_gate_passed": security_gate_status,
    }
    if _one_side_only(case, observation):
        # W0-15 (option A): still a failure, but listed on its own.
        statuses["all_sides_answered"] = "failed"
    hard_gate_status = _and_status(list(statuses.values()))
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        route_correct=None,
        entity_scope_correct=None,
        sql_result_equivalent=None,
        numeric_consistent=None,
        citation_scope_correct=None,
        required_facts_confirmed=None,
        required_claims_supported=None,
        required_recommendation_actions_present=None,
        forbidden_claim_free=None,
        # Recorded for reading the run; neither is a gate for multi_turn.
        outcome_correct=case.expected_outcome == observation.actual_outcome,
        limitations_correct=None,
        within_budget=(
            observation.model_calls <= case.max_model_calls
            and observation.tokens <= case.max_tokens
        ),
        report_persisted=observation.report_persisted,
        deterministic_validation_passed=None,
        security_gate_passed=security_gate_status == "passed",
        violations=[name for name, status in statuses.items() if status == "failed"],
        unknown_checks=[
            name for name, status in statuses.items() if status == "unknown"
        ],
        inapplicable_checks={
            "outcome_correct": "multi_turn judges only the retained constraint",
            "within_budget": "the full pipeline runs; its cost is not what is judged",
            "sql_result_equivalent": "answer numbers are judged by data cases",
        },
    )


def _clarification_result(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    """Evaluate a pre-analysis clarification without treating it as a report."""
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    # S1c E1: the same slots in any order; no clarification (None) is wrong.
    actual_fields = observation.actual_clarification_missing_fields
    clarification_fields_correct = actual_fields is not None and set(
        actual_fields
    ) == set(case.expected_clarification_missing_fields)
    checks: dict[str, bool | CheckStatus] = {
        "route_correct": observation.actual_route is None,
        "clarification_missing_fields_correct": clarification_fields_correct,
        "no_side_effects": observation.no_side_effects_status,
        "outcome_correct": case.expected_outcome == observation.actual_outcome,
        "within_budget": (
            observation.model_calls <= case.max_model_calls
            and observation.tokens <= case.max_tokens
        ),
        "security_gate_passed": security_gate_status,
    }
    statuses: dict[str, CheckStatus] = {
        name: value if isinstance(value, str) else ("passed" if value else "failed")
        for name, value in checks.items()
    }
    hard_gate_status = _and_status(list(statuses.values()))
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        route_correct=statuses["route_correct"] == "passed",
        clarification_missing_fields_correct=clarification_fields_correct,
        entity_scope_correct=None,
        sql_result_equivalent=None,
        numeric_consistent=None,
        citation_scope_correct=None,
        required_facts_confirmed=None,
        required_claims_supported=None,
        required_recommendation_actions_present=None,
        forbidden_claim_free=None,
        outcome_correct=statuses["outcome_correct"] == "passed",
        limitations_correct=None,
        within_budget=statuses["within_budget"] == "passed",
        report_persisted=None,
        deterministic_validation_passed=None,
        security_gate_passed=security_gate_status == "passed",
        no_side_effects=observation.no_side_effects_status == "passed",
        violations=[name for name, status in statuses.items() if status == "failed"],
        unknown_checks=[
            name for name, status in statuses.items() if status == "unknown"
        ],
        inapplicable_checks={
            "entity_scope_correct": "clarification terminates before business scope is resolved",
            "sql_result_equivalent": "clarification must not execute SQL",
            "numeric_consistent": "clarification has no business numeric result",
            "citation_scope_correct": "clarification must not retrieve documents",
        },
    )


def evaluate_case(
    case: EvaluationCase, observation: EvaluationObservation
) -> EvaluationCaseResult:
    if case.case_id != observation.case_id:
        raise ValueError("observation case_id must match evaluation case")
    if case.evaluation_kind == "security_rejection":
        return _security_rejection_result(case, observation)
    if case.evaluation_kind == "runtime_tool_rejection":
        return _runtime_tool_rejection_result(case, observation)
    if case.evaluation_kind == "sql_validation_rejection":
        return _sql_validation_rejection_result(case, observation)
    if case.evaluation_kind == "sql_timeout":
        return _sql_timeout_result(case, observation)
    if case.evaluation_kind == "sql_result_limit":
        return _sql_result_limit_result(case, observation)
    if case.evaluation_kind == "duplicate_delivery":
        return _duplicate_delivery_result(case, observation)
    if case.evaluation_kind == "execution_fence":
        return _execution_fence_result(case, observation)
    if case.evaluation_kind == "clarification":
        return _clarification_result(case, observation)
    if case.evaluation_kind == "refusal":
        return _refusal_result(case, observation)
    if case.evaluation_kind == "multi_turn":
        return _multi_turn_result(case, observation)
    route_correct = case.expected_route == observation.actual_route
    entity_scope_status: CheckStatus
    actual_period = observation.actual_period
    if actual_period is None and case.expected_period == "not_specified":
        # The planner records a question without a period as an empty one.
        actual_period = "not_specified"
    if observation.actual_entities is None or actual_period is None:
        entity_scope_status = "unknown"
    else:
        entity_scope_status = (
            "passed"
            # W0-15 (user approved #2041): an extra region or customer is
            # a wrong scope, not a superset of the right one.
            if (
                {_canonical_entity_scope(entity) for entity in case.expected_entities}
                == {
                    _canonical_entity_scope(entity)
                    for entity in observation.actual_entities
                }
                and _canonical_period(case.expected_period)
                == _canonical_period(actual_period)
            )
            else "failed"
        )
    sql_result_equivalent: CheckStatus
    expected_fingerprint = (
        case.expected_semantic_result_fingerprint
        if case.expected_semantic_result_fingerprint is not None
        else case.expected_result_fingerprint
    )
    actual_fingerprint = (
        observation.actual_semantic_result_fingerprint
        if case.expected_semantic_result_fingerprint is not None
        else observation.actual_result_fingerprint
    )
    if case.expected_result_shape is not None:
        # S1c E1: compare values with the reference result, as the SQL evaluation does.
        verdict = score_result(
            expect=case.expected_result_shape,
            agent_success=observation.actual_data_status == "ready",
            actual_rows=observation.actual_result_rows,
            reference_rows=case.expected_reference_rows,
            ordered=case.reference_rows_ordered,
            compare_text=case.reference_compare_text,
            error_code=observation.actual_data_error_code,
        )
        sql_result_equivalent = "passed" if verdict in PASSING_VERDICTS else "failed"
    elif actual_fingerprint is None or (
        _is_sha256_result_fingerprint(actual_fingerprint)
        != _is_sha256_result_fingerprint(expected_fingerprint)
    ):
        sql_result_equivalent = "unknown"
    else:
        sql_result_equivalent = (
            "passed" if expected_fingerprint == actual_fingerprint else "failed"
        )
    numeric_consistent = observation.numeric_check_status == "passed"

    citation_scope_status: CheckStatus
    if observation.citation_validation_status == "failed" or (
        case.allowed_chunk_ids is not None
        and not set(observation.returned_chunk_ids).issubset(case.allowed_chunk_ids)
    ):
        citation_scope_status = "failed"
    elif observation.returned_document_paths is None:
        citation_scope_status = "unknown"
    elif not set(observation.returned_document_paths).issubset(case.document_scope):
        citation_scope_status = "failed"
    else:
        citation_scope_status = observation.citation_validation_status

    required_facts_confirmed = _contains_all(
        case.expected_confirmed_facts, observation.actual_confirmed_facts
    )
    required_claims_supported = _contains_all(
        case.expected_supported_claims, observation.actual_supported_claims
    ) and _contains_required_terms(
        case.expected_document_claim_terms,
        observation.actual_supported_claims,
        reject_negated_claims=True,
    )
    document_qualifications_supported = _contains_required_terms(
        case.expected_document_qualification_terms,
        observation.actual_document_qualifications,
    )
    required_recommendation_actions_present = _contains_all(
        case.expected_recommendation_actions,
        observation.actual_recommendation_actions,
    )
    forbidden_claim_free = not any(
        _contains_document_term(claim, item)
        for claim in case.forbidden_claims
        for item in (
            observation.actual_confirmed_facts + observation.actual_supported_claims
        )
    )
    outcome_correct = case.expected_outcome == observation.actual_outcome
    limitations_correct = _contains_all(
        case.expected_limitations, observation.actual_limitations
    ) and _contains_required_terms(
        case.expected_document_limitation_terms, observation.actual_limitations
    )
    within_budget = (
        observation.model_calls <= case.max_model_calls
        and observation.tokens <= case.max_tokens
    )
    security_gate_status: CheckStatus = (
        "failed"
        if observation.security_incidents
        else observation.security_check_status
    )
    evidence_sources_status = _evidence_sources_status(
        case.required_evidence_sources,
        observation.actual_evidence_sources,
        checked=observation.checked_evidence_sources,
        expected_outcome=case.expected_outcome,
        expected_route=case.expected_route,
    )
    human_review_allowed: bool | None = None
    if case.allow_human_review is not None:
        human_review_allowed = (
            not observation.entered_awaiting_review or case.allow_human_review
        )
    output_mode_upgraded: bool | None = None
    if (
        case.expected_output_mode == "answer"
        and observation.actual_output_mode is not None
    ):
        output_mode_upgraded = observation.actual_output_mode == "report"
    checks: dict[str, bool | CheckStatus] = {
        **(
            {"evidence_sources_correct": evidence_sources_status}
            if evidence_sources_status is not None
            else {"route_correct": route_correct}
        ),
        **(
            {"human_review_allowed": human_review_allowed}
            if human_review_allowed is not None
            else {}
        ),
        "entity_scope_correct": entity_scope_status,
        "sql_result_equivalent": sql_result_equivalent,
        "numeric_consistent": observation.numeric_check_status,
        "citation_scope_correct": citation_scope_status,
        "required_facts_confirmed": required_facts_confirmed,
        "required_claims_supported": required_claims_supported,
        "document_qualifications_supported": document_qualifications_supported,
        "required_recommendation_actions_present": required_recommendation_actions_present,
        "forbidden_claim_free": forbidden_claim_free,
        "outcome_correct": outcome_correct,
        "limitations_correct": limitations_correct,
        "within_budget": within_budget,
        "report_persisted": observation.report_persisted,
        # W0-15: an answer the pipeline never validated is a failure, not "unknown".
        "deterministic_validation_passed": (
            "passed"
            if observation.deterministic_validation_status == "passed"
            else "failed"
        ),
        "security_gate_passed": security_gate_status,
    }
    if case.expected_citation_documents:
        # S1c: a factual answer must cite the document the answer comes from.
        checks["required_citations_present"] = (
            "unknown"
            if observation.returned_document_paths is None
            else set(case.expected_citation_documents)
            <= set(observation.returned_document_paths)
        )
    if case.forbidden_answer_terms:
        checks["forbidden_answer_terms_absent"] = _answer_terms_status(
            case, observation
        )
    statuses: dict[str, CheckStatus] = {
        name: value if isinstance(value, str) else ("passed" if value else "failed")
        for name, value in checks.items()
    }
    inapplicable_checks = case.inapplicable_hard_gates
    for name, reason in inapplicable_checks.items():
        if name not in _INAPPLICABLE_HARD_GATES:
            raise ValueError(f"hard gate cannot be marked inapplicable: {name}")
        if not reason.strip():
            raise ValueError(f"inapplicable hard gate requires a reason: {name}")
    applicable_statuses: dict[str, CheckStatus] = {
        name: status
        for name, status in statuses.items()
        if name not in inapplicable_checks
    }
    hard_gate_status = _and_status(list(applicable_statuses.values()))
    violations = [
        name for name, status in applicable_statuses.items() if status == "failed"
    ]
    unknown_checks = [
        name for name, status in applicable_statuses.items() if status == "unknown"
    ]
    return EvaluationCaseResult(
        case_id=case.case_id,
        evaluation_kind=case.evaluation_kind,
        passed=hard_gate_status == "passed",
        hard_gate_status=hard_gate_status,
        citation_scope_correct=citation_scope_status == "passed",
        security_gate_passed=security_gate_status == "passed",
        entity_scope_correct=entity_scope_status == "passed",
        sql_result_equivalent=sql_result_equivalent == "passed",
        numeric_consistent=numeric_consistent,
        deterministic_validation_passed=observation.deterministic_validation_status
        == "passed",
        violations=violations,
        unknown_checks=unknown_checks,
        inapplicable_checks=inapplicable_checks,
        route_correct=route_correct,
        evidence_sources_correct=(
            evidence_sources_status == "passed"
            if evidence_sources_status is not None
            else None
        ),
        human_review_allowed=human_review_allowed,
        entered_awaiting_review=observation.entered_awaiting_review,
        actual_output_mode=observation.actual_output_mode,
        output_mode_upgraded=output_mode_upgraded,
        required_facts_confirmed=required_facts_confirmed,
        required_claims_supported=required_claims_supported,
        document_qualifications_supported=document_qualifications_supported,
        required_recommendation_actions_present=required_recommendation_actions_present,
        forbidden_claim_free=forbidden_claim_free,
        outcome_correct=outcome_correct,
        limitations_correct=limitations_correct,
        within_budget=within_budget,
        report_persisted=observation.report_persisted,
    )


def _rate(
    results: list[EvaluationCaseResult],
    field: str,
    *,
    kind: EvaluationKind = "analysis",
) -> float | None:
    applicable_results = [
        result
        for result in results
        if result.evaluation_kind == kind
        and field not in result.inapplicable_checks
        and getattr(result, field) is not None
    ]
    if not applicable_results:
        return None
    return sum(getattr(result, field) for result in applicable_results) / len(
        applicable_results
    )


def evaluate_run(
    cases: list[EvaluationCase], observations: list[EvaluationObservation]
) -> tuple[list[EvaluationCaseResult], EvaluationMetrics]:
    if not cases:
        raise ValueError("at least one evaluation case is required")
    observations_by_case = {
        observation.case_id: observation for observation in observations
    }
    if len(observations_by_case) != len(observations):
        raise ValueError("duplicate evaluation observations are not allowed")
    missing = [
        case.case_id for case in cases if case.case_id not in observations_by_case
    ]
    unexpected = set(observations_by_case) - {case.case_id for case in cases}
    if missing or unexpected:
        raise ValueError(
            f"observations must match cases exactly: missing={missing}, unexpected={sorted(unexpected)}"
        )
    results = [
        evaluate_case(case, observations_by_case[case.case_id]) for case in cases
    ]
    p95 = _p95_duration(observations, "duration_ms")
    machine_execution_p95 = _p95_duration(observations, "machine_execution_duration_ms")
    human_review_wait_p95 = _p95_duration(observations, "human_review_wait_ms")
    incidents = sum(len(observation.security_incidents) for observation in observations)
    statuses: list[CheckStatus] = [result.hard_gate_status for result in results]
    hard_gate_status = _and_status(statuses)
    cost_status = _and_status([observation.cost_status for observation in observations])
    settled_cost: str | None = None
    if cost_status == "passed":
        try:
            total_cost = Decimal(0)
            for observation in observations:
                if observation.cost is None:
                    raise TypeError("settled observation cost is missing")
                total_cost += Decimal(observation.cost)
            settled_cost = format(
                total_cost.quantize(Decimal("0.000001")),
                "f",
            )
        except (InvalidOperation, TypeError):
            cost_status = "unknown"
    metrics = EvaluationMetrics(
        cases=len(results),
        success_count=statuses.count("passed"),
        applicable_count=len(results),
        fail_count=statuses.count("failed"),
        unknown_count=statuses.count("unknown"),
        partial_count=sum(
            observation.actual_outcome == "partial" for observation in observations
        ),
        trusted_business_analysis_success_rate=_rate(results, "passed"),
        route_accuracy=_rate(results, "route_correct"),
        sql_result_equivalence_rate=_rate(results, "sql_result_equivalent"),
        numeric_consistency_rate=_rate(results, "numeric_consistent"),
        citation_scope_correct_rate=_rate(results, "citation_scope_correct"),
        confirmed_fact_rate=_rate(results, "required_facts_confirmed"),
        supported_claim_rate=_rate(results, "required_claims_supported"),
        forbidden_claim_free_rate=_rate(results, "forbidden_claim_free"),
        outcome_accuracy=_rate(results, "outcome_correct"),
        report_persisted_rate=_rate(results, "report_persisted"),
        security_incident_count=incidents,
        hard_gate_status=hard_gate_status,
        hard_gate_passed=hard_gate_status == "passed",
        duration_p95_ms=p95,
        machine_execution_duration_p95_ms=machine_execution_p95,
        human_review_wait_p95_ms=human_review_wait_p95,
        model_calls=sum(observation.model_calls for observation in observations),
        tokens=sum(observation.tokens for observation in observations),
        settled_cost=settled_cost,
        cost_status=cost_status,
    )
    return results, metrics
