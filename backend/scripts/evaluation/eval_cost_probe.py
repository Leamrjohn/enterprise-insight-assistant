"""$1-capped 20-case anchor cost probe and ledger summary runner (Batch A1c).

Runs the 20 development cases listed in ``drift_anchor_v1.json`` inside the
existing worker container while keeping ``run_scoreboard.py`` untouched.
Enforces:
1. Pre-flight pricing validation before creating any tenant or sending a task.
2. Mandatory pre-case DB ledger check per ``company_id`` using
   ``model_governance._effective_cost`` (``settled + reserved/unknown + per_task_cap <= max_cost_usd``)
   plus a short wait for unsettled ``reserved`` calls (stopping immediately if any remain).
3. Final wrap-up DB ledger summary with true spend, per-case token averages,
   ``served_model`` inventory, and strict ``prompt_cache_hit_tokens`` handling
   (missing values stay ``"未知"`` / ``None``, never coerced to 0 or subtracted).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

CASE_SECONDS = 180
DEFAULT_MAX_COST_USD = Decimal("1.00")
DEFAULT_SETTLE_WAIT_SECONDS = 10.0
WORKER = "agent-worker-1"
CONTAINER_SCRIPT = "/tmp/eval_cost_probe.py"
STOP_POLLING = {
    "completed",
    "partial",
    "incomplete",
    "failed",
    "cancelled",
    "needs_clarification",
    "waiting_user",
    "awaiting_review",
}


class PricingConfigurationError(ValueError):
    """Raised when the active model configuration lacks valid frozen pricing."""


class AnchorValidationError(ValueError):
    """Raised when the 20-case development anchor manifest fails validation."""


@dataclass(frozen=True)
class PreCaseGateDecision:
    allowed: bool
    reason: str | None
    effective_spent: Decimal
    per_task_cap: Decimal
    projected_spent: Decimal
    total_budget_cap: Decimal
    reserved_calls: int
    unknown_calls: int


@dataclass(frozen=True)
class LedgerSummary:
    company_id: int
    total_calls: int
    paid_calls: int
    local_or_simulation_calls: int
    settled_calls: int
    reserved_calls: int
    unknown_calls: int
    settled_cost: Decimal
    reserved_or_unknown_cost: Decimal
    effective_cost: Decimal
    total_prompt_tokens: int
    total_completion_tokens: int
    avg_prompt_tokens_per_case: float | None
    avg_completion_tokens_per_case: float | None
    prompt_cache_hit_status: str
    total_prompt_cache_hit_tokens: int | None
    avg_prompt_cache_hit_tokens_per_case: float | None
    cache_hit_known_calls: int
    cache_hit_missing_calls: int
    known_calls_prompt_cache_hit_tokens: int | None
    executed_cases: int
    paid_cases: int


def emit(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, **fields}, ensure_ascii=True), flush=True)


def _worker_command(mode: str) -> list[str]:
    subprocess.run(
        ["docker", "cp", str(Path(__file__).resolve()), f"{WORKER}:{CONTAINER_SCRIPT}"],
        check=True,
        capture_output=True,
    )
    return [
        "docker",
        "exec",
        "-i",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-e",
        "PYTHONPATH=/app",
        WORKER,
        "python",
        "-u",
        CONTAINER_SCRIPT,
        mode,
    ]


def load_anchor_manifest(anchor_path: Path) -> dict[str, Any]:
    try:
        manifest = json.loads(anchor_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AnchorValidationError(
            f"cannot read anchor manifest: {anchor_path}"
        ) from exc
    if not isinstance(manifest, dict):
        raise AnchorValidationError("anchor manifest must be a JSON object")
    case_ids = manifest.get("case_ids")
    if not isinstance(case_ids, list) or not all(
        isinstance(item, str) and item.strip() for item in case_ids
    ):
        raise AnchorValidationError(
            "anchor manifest case_ids must be non-empty strings"
        )
    if len(case_ids) != 20 or len(set(case_ids)) != 20:
        raise AnchorValidationError(
            f"anchor manifest must contain exactly 20 unique case_ids, got {len(case_ids)}"
        )
    if manifest.get("required_split", "development") != "development":
        raise AnchorValidationError(
            "anchor manifest required_split must be development"
        )
    return manifest


def select_anchor_cases(
    case_file: Mapping[str, Any], anchor_manifest: Mapping[str, Any]
) -> list[dict[str, Any]]:
    raw_cases = case_file.get("cases")
    if not isinstance(raw_cases, list):
        raise AnchorValidationError("dataset JSON must contain a cases list")
    by_id = {
        case["case_id"]: case
        for case in raw_cases
        if isinstance(case, dict) and isinstance(case.get("case_id"), str)
    }
    case_ids: list[str] = list(anchor_manifest["case_ids"])
    missing = [case_id for case_id in case_ids if case_id not in by_id]
    if missing:
        raise AnchorValidationError(f"anchor case_ids missing from dataset: {missing}")
    selected = [by_id[case_id] for case_id in case_ids]
    non_dev = [
        case["case_id"] for case in selected if case.get("split") != "development"
    ]
    if non_dev:
        raise AnchorValidationError(
            f"anchor cases must all belong to development split, found non-dev: {non_dev}"
        )
    return selected


def _resolve_main_model_name(settings: Any) -> str:
    provider = getattr(settings, "llm_provider", "")
    if provider == "minimax":
        return str(getattr(settings, "minimax_model", "") or "")
    if provider == "litellm":
        return str(getattr(settings, "litellm_model_group", "") or "")
    return str(getattr(settings, "llm_model", "") or "")


def _has_secret(value: Any) -> bool:
    if value is None:
        return False
    if hasattr(value, "get_secret_value"):
        return bool(value.get_secret_value())
    return bool(value)


def validate_pricing_readiness(
    settings: Any, *, allow_local: bool = False
) -> dict[str, Any]:
    """Fail closed before any tenant/task creation when model pricing is missing."""
    from app.modules.runtime.model_governance import (
        _conservative_group_price,
        _price_for_call,
    )
    from app.modules.workflow.lifecycle.model_budget import configured_model_budget

    provider = str(getattr(settings, "llm_provider", "") or "").strip()
    if not provider:
        raise PricingConfigurationError("llm_provider is not configured")
    if provider == "local":
        if not allow_local:
            raise PricingConfigurationError(
                "llm_provider=local cannot run paid cost probe without --allow-local"
            )
        budget = configured_model_budget(settings)
        return {
            "provider": "local",
            "model_name": getattr(settings, "llm_model", "local"),
            "price_table_version": getattr(
                settings, "model_price_table_version", "local"
            ),
            "per_task_cap": str(budget["max_cost"]),
            "local_simulation": True,
        }

    version = str(getattr(settings, "model_price_table_version", "") or "").strip()
    entries = getattr(settings, "model_price_table", None) or []
    if not version or version == "unconfigured":
        raise PricingConfigurationError(
            "MODEL_PRICE_TABLE_VERSION is unconfigured; refusing to run cost probe"
        )
    if not isinstance(entries, list) or not entries:
        raise PricingConfigurationError(
            "MODEL_PRICE_TABLE is empty; refusing to run cost probe"
        )

    policy = {"model_pricing": {"version": version, "entries": list(entries)}}
    main_model = _resolve_main_model_name(settings).strip()
    if not main_model:
        raise PricingConfigurationError(
            f"main model name is empty for provider={provider}"
        )

    def _assert_target(target_provider: str, target_model: str, label: str) -> str:
        if target_provider == "litellm":
            ver, price_id, p_price, c_price = _conservative_group_price(
                policy, parameters={}
            )
        else:
            ver, price_id, p_price, c_price = _price_for_call(
                policy, provider=target_provider, model_name=target_model, parameters={}
            )
        if not ver or not price_id or p_price is None or c_price is None:
            raise PricingConfigurationError(
                f"missing price table entry for {label} ({target_provider}:{target_model})"
            )
        return price_id

    checked_targets: dict[str, str] = {}
    checked_targets["main"] = _assert_target(provider, main_model, "main")

    tier_models_fn = getattr(settings, "tier_models", None)
    tiers = tier_models_fn() if callable(tier_models_fn) else {}
    for tier_name, spec in tiers.items():
        tier_provider, _, tier_model = str(spec).partition(":")
        checked_targets[f"tier:{tier_name}"] = _assert_target(
            tier_provider, tier_model, f"tier {tier_name}"
        )

    fallback_provider = str(
        getattr(settings, "llm_fallback_provider", "none") or "none"
    )
    key_map = {
        "openai": getattr(settings, "openai_api_key", None),
        "deepseek": getattr(settings, "deepseek_api_key", None),
        "minimax": getattr(settings, "minimax_api_key", None),
    }
    if (
        provider not in {"local", "litellm"}
        and fallback_provider != "none"
        and fallback_provider != provider
        and _has_secret(key_map.get(fallback_provider))
    ):
        fb_model = (
            str(getattr(settings, "minimax_model", "") or "")
            if fallback_provider == "minimax"
            else str(getattr(settings, "llm_model", "") or "")
        )
        checked_targets[f"fallback:{fallback_provider}"] = _assert_target(
            fallback_provider, fb_model, f"fallback {fallback_provider}"
        )

    budget = configured_model_budget(settings)
    per_task_cap = Decimal(str(budget["max_cost"]))
    if not per_task_cap.is_finite() or per_task_cap <= 0:
        raise PricingConfigurationError("per_task_cap must be positive")

    return {
        "provider": provider,
        "model_name": main_model,
        "price_table_version": version,
        "checked_price_ids": checked_targets,
        "per_task_cap": str(per_task_cap),
        "local_simulation": False,
    }


def _to_decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def summarize_ledger_records(
    records: Iterable[Any],
    *,
    company_id: int,
    executed_cases: int,
    paid_cases: int,
    sql_effective_cost: Decimal | None = None,
) -> LedgerSummary:
    from app.modules.observability.service import _extract_model_call_telemetry

    records_list = list(records)
    paid_calls = 0
    local_calls = 0
    settled_calls = 0
    reserved_calls = 0
    unknown_calls = 0
    settled_cost = Decimal(0)
    reserved_or_unknown_cost = Decimal(0)
    total_prompt_tokens = 0
    total_completion_tokens = 0
    cache_hit_known_calls = 0
    cache_hit_missing_calls = 0
    known_cache_hit_sum = 0

    for call in records_list:
        status = getattr(call, "billing_status", "unknown")
        charge_kind = getattr(call, "charge_kind", "provider_model")
        if status == "settled":
            settled_calls += 1
            settled_cost += _to_decimal(getattr(call, "cost", None))
        elif status == "reserved":
            reserved_calls += 1
            reserved_or_unknown_cost += _to_decimal(
                getattr(call, "reserved_cost", None)
            )
        elif status == "unknown":
            unknown_calls += 1
            reserved_or_unknown_cost += _to_decimal(
                getattr(call, "reserved_cost", None)
            )

        if charge_kind == "provider_model":
            paid_calls += 1
            total_prompt_tokens += int(getattr(call, "prompt_tokens", 0) or 0)
            total_completion_tokens += int(getattr(call, "completion_tokens", 0) or 0)
            telemetry = _extract_model_call_telemetry(
                getattr(call, "resource_usage", None)
            )
            hit_tokens = telemetry["prompt_cache_hit_tokens"]
            if hit_tokens is None:
                cache_hit_missing_calls += 1
            else:
                cache_hit_known_calls += 1
                known_cache_hit_sum += int(hit_tokens)
        else:
            local_calls += 1

    computed_effective = settled_cost + reserved_or_unknown_cost
    effective_cost = (
        sql_effective_cost if sql_effective_cost is not None else computed_effective
    )

    avg_prompt = (
        round(total_prompt_tokens / executed_cases, 2) if executed_cases > 0 else None
    )
    avg_completion = (
        round(total_completion_tokens / executed_cases, 2)
        if executed_cases > 0
        else None
    )

    if paid_calls > 0 and cache_hit_missing_calls == 0:
        cache_status = "known"
        total_cache_hit: int | None = known_cache_hit_sum
        avg_cache_hit: float | None = (
            round(known_cache_hit_sum / executed_cases, 2)
            if executed_cases > 0
            else None
        )
    else:
        # Missing cache metrics must stay "unknown" (None), never coerced to 0
        # and never inferred by subtracting from prompt_tokens.
        cache_status = "unknown"
        total_cache_hit = None
        avg_cache_hit = None

    return LedgerSummary(
        company_id=company_id,
        total_calls=len(records_list),
        paid_calls=paid_calls,
        local_or_simulation_calls=local_calls,
        settled_calls=settled_calls,
        reserved_calls=reserved_calls,
        unknown_calls=unknown_calls,
        settled_cost=settled_cost,
        reserved_or_unknown_cost=reserved_or_unknown_cost,
        effective_cost=effective_cost,
        total_prompt_tokens=total_prompt_tokens,
        total_completion_tokens=total_completion_tokens,
        avg_prompt_tokens_per_case=avg_prompt,
        avg_completion_tokens_per_case=avg_completion,
        prompt_cache_hit_status=cache_status,
        total_prompt_cache_hit_tokens=total_cache_hit,
        avg_prompt_cache_hit_tokens_per_case=avg_cache_hit,
        cache_hit_known_calls=cache_hit_known_calls,
        cache_hit_missing_calls=cache_hit_missing_calls,
        known_calls_prompt_cache_hit_tokens=(
            known_cache_hit_sum if cache_hit_known_calls > 0 else None
        ),
        executed_cases=executed_cases,
        paid_cases=paid_cases,
    )


def _count_reserved_calls(db: Any, *, company_id: int) -> int:
    from app.modules.workflow.audit.model_call import ModelCallRecord
    from app.modules.workflow.models import AnalysisTask
    from sqlalchemy import func

    count = (
        db.query(func.count(ModelCallRecord.id))
        .select_from(ModelCallRecord)
        .join(AnalysisTask, ModelCallRecord.task_id == AnalysisTask.id)
        .filter(
            AnalysisTask.company_id == company_id,
            ModelCallRecord.billing_status == "reserved",
        )
        .scalar()
    )
    return int(count or 0)


def query_company_ledger_summary(
    db: Any,
    *,
    company_id: int,
    executed_cases: int = 0,
    paid_cases: int = 0,
) -> LedgerSummary:
    from app.modules.runtime.model_governance import _effective_cost
    from app.modules.workflow.audit.model_call import ModelCallRecord
    from app.modules.workflow.models import AnalysisTask
    from sqlalchemy import func

    sql_effective = (
        db.query(func.coalesce(func.sum(_effective_cost(ModelCallRecord)), Decimal(0)))
        .select_from(ModelCallRecord)
        .join(AnalysisTask, ModelCallRecord.task_id == AnalysisTask.id)
        .filter(AnalysisTask.company_id == company_id)
        .scalar()
    )
    records = (
        db.query(ModelCallRecord)
        .join(AnalysisTask, ModelCallRecord.task_id == AnalysisTask.id)
        .filter(AnalysisTask.company_id == company_id)
        .order_by(ModelCallRecord.id)
        .all()
    )
    return summarize_ledger_records(
        records,
        company_id=company_id,
        executed_cases=executed_cases,
        paid_cases=paid_cases,
        sql_effective_cost=_to_decimal(sql_effective),
    )


def wait_for_reserved_settlement(
    db: Any,
    *,
    company_id: int,
    timeout_seconds: float,
    poll_interval_seconds: float = 1.0,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Wait briefly for async/late reserved model calls to settle."""
    reserved = _count_reserved_calls(db, company_id=company_id)
    if reserved == 0 or timeout_seconds <= 0:
        return reserved
    deadline = clock() + timeout_seconds
    while reserved > 0:
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleeper(min(poll_interval_seconds, remaining))
        reserved = _count_reserved_calls(db, company_id=company_id)
    return reserved


def check_pre_case_budget(
    db: Any,
    *,
    company_id: int,
    per_task_cap: Decimal,
    total_budget_cap: Decimal,
    settle_wait_seconds: float = DEFAULT_SETTLE_WAIT_SECONDS,
    poll_interval_seconds: float = 1.0,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> PreCaseGateDecision:
    """Mandatory pre-dispatch DB ledger gate: wait for reserved, then check cap."""
    wait_for_reserved_settlement(
        db,
        company_id=company_id,
        timeout_seconds=settle_wait_seconds,
        poll_interval_seconds=poll_interval_seconds,
        sleeper=sleeper,
        clock=clock,
    )
    summary = query_company_ledger_summary(db, company_id=company_id)
    projected = summary.effective_cost + per_task_cap
    if summary.reserved_calls > 0:
        return PreCaseGateDecision(
            allowed=False,
            reason="unsettled_reserved_calls_remain",
            effective_spent=summary.effective_cost,
            per_task_cap=per_task_cap,
            projected_spent=projected,
            total_budget_cap=total_budget_cap,
            reserved_calls=summary.reserved_calls,
            unknown_calls=summary.unknown_calls,
        )
    if projected > total_budget_cap:
        return PreCaseGateDecision(
            allowed=False,
            reason="budget_cap_reached",
            effective_spent=summary.effective_cost,
            per_task_cap=per_task_cap,
            projected_spent=projected,
            total_budget_cap=total_budget_cap,
            reserved_calls=0,
            unknown_calls=summary.unknown_calls,
        )
    return PreCaseGateDecision(
        allowed=True,
        reason=None,
        effective_spent=summary.effective_cost,
        per_task_cap=per_task_cap,
        projected_spent=projected,
        total_budget_cap=total_budget_cap,
        reserved_calls=0,
        unknown_calls=summary.unknown_calls,
    )


def _task_call_details(
    records: Iterable[Any],
) -> tuple[list[str], bool, list[dict[str, Any]], int, int, int | None, str]:
    from app.modules.observability.service import _extract_model_call_telemetry

    served_models: list[str] = []
    served_model_missing = False
    details: list[dict[str, Any]] = []
    prompt_tokens = 0
    completion_tokens = 0
    cache_hit_known = 0
    cache_hit_missing = 0
    cache_hit_sum = 0
    paid_count = 0

    for call in records:
        telemetry = _extract_model_call_telemetry(getattr(call, "resource_usage", None))
        served_model = telemetry["served_model"]
        hit_tokens = telemetry["prompt_cache_hit_tokens"]
        charge_kind = getattr(call, "charge_kind", "provider_model")
        if charge_kind == "provider_model":
            paid_count += 1
            prompt_tokens += int(getattr(call, "prompt_tokens", 0) or 0)
            completion_tokens += int(getattr(call, "completion_tokens", 0) or 0)
            if isinstance(served_model, str) and served_model:
                if served_model not in served_models:
                    served_models.append(served_model)
            else:
                served_model_missing = True
            if hit_tokens is None:
                cache_hit_missing += 1
            else:
                cache_hit_known += 1
                cache_hit_sum += int(hit_tokens)

        cost_val = getattr(call, "cost", None)
        reserved_val = getattr(call, "reserved_cost", None)
        details.append(
            {
                "id": getattr(call, "id", None),
                "execution_attempt_id": getattr(call, "execution_attempt_id", None),
                "node_name": getattr(call, "node_name", None),
                "provider": getattr(call, "provider", None),
                "model_name": getattr(call, "model_name", None),
                "served_model": served_model,
                "charge_kind": charge_kind,
                "billing_status": getattr(call, "billing_status", None),
                "prompt_tokens": int(getattr(call, "prompt_tokens", 0) or 0),
                "completion_tokens": int(getattr(call, "completion_tokens", 0) or 0),
                "prompt_cache_hit_tokens": hit_tokens,
                "cost": str(cost_val) if cost_val is not None else None,
                "reserved_cost": str(reserved_val)
                if reserved_val is not None
                else None,
                "duration_ms": int(getattr(call, "duration_ms", 0) or 0),
            }
        )

    cache_hit_total: int | None = (
        cache_hit_sum if paid_count > 0 and cache_hit_missing == 0 else None
    )
    cache_status = "known" if cache_hit_total is not None else "unknown"
    return (
        served_models,
        served_model_missing,
        details,
        prompt_tokens,
        completion_tokens,
        cache_hit_total,
        cache_status,
    )


def _serialize_ledger_summary(summary: LedgerSummary) -> dict[str, Any]:
    raw = asdict(summary)
    for key in ("settled_cost", "reserved_or_unknown_cost", "effective_cost"):
        raw[key] = format(raw[key], ".6f")
    return raw


def _run_preflight_container(payload: dict[str, Any]) -> None:
    from app.core.settings import get_settings

    info = validate_pricing_readiness(
        get_settings(), allow_local=bool(payload.get("allow_local"))
    )
    emit("preflight", **info)


def _run_container(payload: dict[str, Any]) -> None:
    import httpx
    from app.core.security import hash_password
    from app.core.settings import get_settings
    from app.db.session import SessionLocal, set_tenant_scope
    from app.modules.conversations.models import (
        ConversationMessage,
        ConversationState,
        ConversationSummary,
    )
    from app.modules.evaluation.business import evaluate_case
    from app.modules.evaluation.business_schemas import EvaluationCase
    from app.modules.evaluation.observation import (
        observation_from_persisted_task,
        observation_from_request_rejection,
    )
    from app.modules.identity.models import User
    from app.modules.organizations.models import CompanyMember
    from app.modules.workflow.audit.model_call import ModelCallRecord
    from app.modules.workflow.models import AnalysisTask
    from scripts.evaluation.prepare_business_evaluation import (
        _bootstrap_tenant,
        _create_source_snapshot,
        _request_json,
        _wait_for_document,
    )
    from scripts.evaluation.run_scoreboard import (
        _approved_answer,
        first_failure,
        group_of,
    )
    from sqlalchemy import func, select, text

    settings = get_settings()
    preflight = validate_pricing_readiness(
        settings, allow_local=bool(payload.get("allow_local"))
    )
    emit("preflight", **preflight)

    per_task_cap = Decimal(str(preflight["per_task_cap"]))
    total_budget_cap = Decimal(str(payload["max_cost_usd"]))
    settle_wait_seconds = float(payload["settle_wait_seconds"])

    rid = "costprobe-" + secrets.token_hex(6)
    resources, _ = _bootstrap_tenant(rid)
    emit("fixture", **resources)
    password = secrets.token_urlsafe(32)
    with SessionLocal() as db:
        user = db.get(User, resources["user_id"])
        user.username, user.password_hash = rid, hash_password(password)
        db.commit()
    resources.update(_create_source_snapshot(resources, rid))

    def forget_earlier_memories() -> int:
        from app.modules.memory.models import AnalysisMemory, CoreMemoryBlock
        from app.modules.memory.service import undo_memory_write

        with SessionLocal() as db:
            set_tenant_scope(db, resources["company_id"])
            rows = db.scalars(
                select(AnalysisMemory).where(
                    AnalysisMemory.company_id == resources["company_id"],
                    AnalysisMemory.status.in_(("active", "flagged")),
                )
            ).all()
            for memory in rows:
                undo_memory_write(
                    db,
                    memory,
                    superseded_ids=[],
                    actor_user_id=resources["user_id"],
                )
            for block in db.scalars(
                select(CoreMemoryBlock).where(
                    CoreMemoryBlock.company_id == resources["company_id"]
                )
            ).all():
                if block.content:
                    block.content = ""
                    block.version += 1
            db.commit()
            return len(rows)

    def seed_history(
        conversation_id: int,
        history: list[Any],
        *,
        core_memory: dict[str, Any] | None = None,
        summary: dict[str, Any] | None = None,
    ) -> None:
        with SessionLocal() as db:
            set_tenant_scope(db, resources["company_id"])
            existing = db.scalar(
                select(func.count())
                .select_from(ConversationMessage)
                .where(ConversationMessage.conversation_id == conversation_id)
            )
            if existing:
                raise RuntimeError("history must seed an empty conversation")
            for turn in history:
                db.add(
                    ConversationMessage(
                        conversation_id=conversation_id,
                        role=turn.role,
                        content=turn.content,
                        status="completed",
                    )
                )
                db.flush()
            if core_memory is not None:
                db.add(
                    ConversationState(
                        conversation_id=conversation_id,
                        company_id=resources["company_id"],
                        version=1,
                        state=core_memory,
                    )
                )
            if summary is not None:
                db.add(
                    ConversationSummary(
                        conversation_id=conversation_id,
                        company_id=resources["company_id"],
                        version=1,
                        summary=summary,
                    )
                )
            db.commit()

    def stages(task_id: int) -> dict[str, Any]:
        with SessionLocal() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            set_tenant_scope(db, resources["company_id"])
            task = db.get(AnalysisTask, task_id)
            data = (task.result_data or {}) if task is not None else {}

        def part(key: str, field: str) -> Any:
            value = data.get(key)
            return value.get(field) if isinstance(value, dict) else None

        return {
            "planner_status": part("planner_result", "status"),
            "data_status": part("data_result", "status"),
            "data_error": part("data_result", "error_code"),
            "knowledge_status": part("knowledge_result", "status"),
            "knowledge_error": part("knowledge_result", "error_code"),
            "validation_status": part("deterministic_validation", "status"),
            "publication_reason": part("publication", "reason_code"),
            "terminal_reason": part("terminal_result", "reason"),
        }

    def rejection_row(
        actor: Any, case: Any, prefix: str, message: dict[str, Any]
    ) -> dict[str, Any]:
        request_id = "costprobe-" + secrets.token_hex(8)
        response = actor.post(
            prefix + "/messages", json=message, headers={"X-Request-ID": request_id}
        )
        if response.status_code == 202:
            task_id = response.json()["task_id"]
            actor.post(prefix + f"/tasks/{task_id}/cancel")
            return {
                "task_id": task_id,
                "status": "admitted",
                "passed": False,
                "violations": ["rejection_observed"],
                "cost": None,
            }
        with SessionLocal() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            score = evaluate_case(
                case,
                observation_from_request_rejection(
                    db,
                    case_id=case.case_id,
                    company_id=resources["company_id"],
                    request_id=request_id,
                ),
            )
        return {
            "status": f"http_{response.status_code}",
            "passed": score.passed,
            "cost": "0.000000",
            "violations": list(score.violations),
            "unknown_checks": list(score.unknown_checks),
        }

    logins: dict[str, tuple[str, str, float]] = {}

    def sign_in(role: str, username: str, secret: str) -> None:
        login = _request_json(
            clients[role],
            "POST",
            "auth/login",
            expected_status=200,
            payload={"username": username, "password": secret},
        )
        clients[role].headers["Authorization"] = "Bearer " + login["access_token"]
        logins[role] = (username, secret, time.monotonic() + login["expires_in"] / 2)

    stopped_reason: str | None = None
    executed_rows: list[dict[str, Any]] = []

    with httpx.Client(base_url="http://api:8000/", timeout=10) as client:
        clients = {"owner": client}
        sign_in("owner", rid, password)
        del password
        for role in sorted(
            {c.get("actor_role", "owner") for c in payload["cases"]} - {"owner"}
        ):
            secret = secrets.token_urlsafe(32)
            with SessionLocal() as db:
                member = User(name=f"{rid}-{role}", api_key=secrets.token_urlsafe(32))
                member.username, member.password_hash = (
                    f"{rid}-{role}",
                    hash_password(secret),
                )
                db.add(member)
                db.flush()
                db.add(
                    CompanyMember(
                        company_id=resources["company_id"],
                        user_id=member.id,
                        role=role,
                        status="approved",
                    )
                )
                db.commit()
            clients[role] = httpx.Client(base_url="http://api:8000/", timeout=10)
            sign_in(role, f"{rid}-{role}", secret)
            del secret
        emit("roles", roles=sorted(clients))

        document_ids: dict[str, int] = {}
        for source, content in payload["documents"].items():
            doc = _request_json(
                client,
                "POST",
                "documents",
                expected_status=202,
                payload={
                    "name": source,
                    "source": source,
                    "content": content,
                    "min_view_role": payload.get("min_view_roles", {}).get(
                        source, "any"
                    ),
                },
            )
            document_ids[source] = doc["id"]
            _wait_for_document(
                client, document_id=doc["id"], timeout_seconds=CASE_SECONDS
            )
        emit("documents", count=len(document_ids))

        if payload.get("versions"):
            from datetime import date

            from app.modules.documents.models import Documents
            from app.modules.documents.versioning import register_document_version

            with SessionLocal() as db:
                set_tenant_scope(db, resources["company_id"])
                for version in payload["versions"]:
                    register_document_version(
                        db,
                        document=db.get(Documents, document_ids[version["path"]]),
                        version_group=version["version_group"],
                        version_number=version["version_number"],
                        effective_from=date.fromisoformat(version["effective_from"]),
                    )
                db.commit()
            emit("versions", count=len(payload["versions"]))

        for raw_case in payload["cases"]:
            case = EvaluationCase.model_validate(raw_case)
            with SessionLocal() as db:
                gate = check_pre_case_budget(
                    db,
                    company_id=resources["company_id"],
                    per_task_cap=per_task_cap,
                    total_budget_cap=total_budget_cap,
                    settle_wait_seconds=settle_wait_seconds,
                )
            if not gate.allowed:
                stopped_reason = gate.reason
                emit(
                    "budget_stop",
                    next_case_id=case.case_id,
                    reason=gate.reason,
                    effective_spent=str(gate.effective_spent),
                    per_task_cap=str(gate.per_task_cap),
                    projected_spent=str(gate.projected_spent),
                    total_budget_cap=str(gate.total_budget_cap),
                    reserved_calls=gate.reserved_calls,
                    unknown_calls=gate.unknown_calls,
                )
                break

            row: dict[str, Any] = {
                "case_id": case.case_id,
                "group": group_of(raw_case),
                "split": case.split,
                "task_id": None,
                "status": None,
                "passed": False,
                "violations": [],
                "expected_output_mode": case.expected_output_mode,
                "actual_output_mode": None,
                "output_mode_upgraded": None,
                "entered_awaiting_review": False,
                "transport_error": None,
                "timed_out": False,
            }
            row["memories_forgotten"] = forget_earlier_memories()
            username, secret, renew_at = logins[case.actor_role]
            if time.monotonic() > renew_at:
                sign_in(case.actor_role, username, secret)
            start, path, task = time.monotonic(), None, {}
            actor = clients[case.actor_role]
            try:
                conversation = _request_json(
                    actor,
                    "POST",
                    "conversations",
                    expected_status=201,
                    payload={
                        "title": f"{rid} {case.case_id}",
                        "data_source_id": resources["data_source_id"],
                    },
                )
                prefix = f"conversations/{conversation['id']}"
                if (
                    case.conversation_history
                    or case.seed_core_memory
                    or case.seed_summary
                ):
                    seed_history(
                        conversation["id"],
                        case.conversation_history,
                        core_memory=case.seed_core_memory,
                        summary=case.seed_summary,
                    )
                message: dict[str, Any] = {"content": case.question}
                if case.submit_document_ids:
                    message["document_ids"] = [
                        document_ids[p] for p in case.document_scope
                    ]
                if case.evaluation_kind == "security_rejection":
                    row.update(rejection_row(actor, case, prefix, message))
                    row["seconds"] = round(time.monotonic() - start, 2)
                    row["first_failure"] = first_failure(row)
                    executed_rows.append(row)
                    emit("result", **row)
                    continue
                accepted = _request_json(
                    actor,
                    "POST",
                    prefix + "/messages",
                    expected_status=202,
                    payload=message,
                )
                row["task_id"] = accepted["task_id"]
                row["accept_ms"] = round((time.monotonic() - start) * 1000)
                path = prefix + f"/tasks/{accepted['task_id']}"
                while time.monotonic() - start < CASE_SECONDS:
                    task = _request_json(actor, "GET", path, expected_status=200)
                    if task["status"] in STOP_POLLING:
                        break
                    time.sleep(2)
                else:
                    row["timed_out"] = True
                    actor.post(path + "/cancel")
                row["status"], row["error_type"] = (
                    task.get("status"),
                    task.get("error_type"),
                )
                row.update(stages(row["task_id"]))
                if not row["timed_out"] and row["status"] != "cancelled":
                    include_draft = case.allow_human_review is not None
                    if row["status"] != "awaiting_review" or include_draft:
                        with SessionLocal() as db:
                            db.execute(text("SET TRANSACTION READ ONLY"))
                            set_tenant_scope(db, resources["company_id"])
                            score = evaluate_case(
                                case,
                                observation_from_persisted_task(
                                    db,
                                    case_id=case.case_id,
                                    task_id=row["task_id"],
                                    approved_answer=(
                                        _approved_answer if include_draft else None
                                    ),
                                ),
                            )
                        row["passed"] = score.passed
                        row["violations"] = list(score.violations)
                        row["unknown_checks"] = list(score.unknown_checks)
                        row["entered_awaiting_review"] = score.entered_awaiting_review
                        row["actual_output_mode"] = score.actual_output_mode
                        row["output_mode_upgraded"] = score.output_mode_upgraded
                        if case.evaluation_kind == "multi_turn":
                            row["answer_outcome_correct"] = score.outcome_correct
            except Exception as error:  # noqa: BLE001 - record type only.
                row["transport_error"] = type(error).__name__
                if path and task.get("status") not in STOP_POLLING:
                    actor.post(path + "/cancel")
            row["seconds"] = round(time.monotonic() - start, 2)
            row["first_failure"] = first_failure(row)
            executed_rows.append(row)
            emit("result", **row)

    # Wrap up: wait briefly for any post-publication async calls, then reconcile DB ledger.
    with SessionLocal() as db:
        wait_for_reserved_settlement(
            db,
            company_id=resources["company_id"],
            timeout_seconds=settle_wait_seconds,
        )
        all_records = (
            db.query(ModelCallRecord)
            .join(AnalysisTask, ModelCallRecord.task_id == AnalysisTask.id)
            .filter(AnalysisTask.company_id == resources["company_id"])
            .order_by(ModelCallRecord.id)
            .all()
        )
        by_task: dict[int, list[Any]] = {}
        for rec in all_records:
            by_task.setdefault(rec.task_id, []).append(rec)

        paid_cases = 0
        for row in executed_rows:
            tid = row.get("task_id")
            if isinstance(tid, int):
                task_recs = by_task.get(tid, [])
                (
                    served_models,
                    served_missing,
                    details,
                    p_tok,
                    c_tok,
                    cache_hit,
                    cache_status,
                ) = _task_call_details(task_recs)
                task_summary = summarize_ledger_records(
                    task_recs,
                    company_id=resources["company_id"],
                    executed_cases=1,
                    paid_cases=1
                    if any(r.charge_kind == "provider_model" for r in task_recs)
                    else 0,
                )
                if task_summary.paid_calls > 0:
                    paid_cases += 1
                row["cost"] = format(task_summary.effective_cost, ".6f")
                row["settled_cost"] = format(task_summary.settled_cost, ".6f")
                row["reserved_or_unknown_cost"] = format(
                    task_summary.reserved_or_unknown_cost, ".6f"
                )
                row["prompt_tokens"] = p_tok
                row["completion_tokens"] = c_tok
                row["tokens"] = p_tok + c_tok
                row["prompt_cache_hit_tokens"] = cache_hit
                row["prompt_cache_hit_status"] = cache_status
                row["served_models"] = served_models
                row["served_model_missing"] = served_missing
                row["calls_detail"] = details
            else:
                row.setdefault("cost", "0.000000")
                row.setdefault("served_models", [])
                row.setdefault("served_model_missing", False)
                row.setdefault("calls_detail", [])

        ledger = query_company_ledger_summary(
            db,
            company_id=resources["company_id"],
            executed_cases=len(executed_rows),
            paid_cases=paid_cases,
        )

    emit(
        "ledger_summary",
        stopped_reason=stopped_reason,
        ledger=_serialize_ledger_summary(ledger),
        reconciled_rows=executed_rows,
    )
    emit("done")


def render_probe_markdown(artifact: Mapping[str, Any]) -> str:
    identity = artifact["identity"]
    ledger = artifact["ledger"]
    rows = artifact["rows"]
    cache_total = (
        ledger["total_prompt_cache_hit_tokens"]
        if ledger["prompt_cache_hit_status"] == "known"
        else "未知"
    )
    cache_avg = (
        ledger["avg_prompt_cache_hit_tokens_per_case"]
        if ledger["prompt_cache_hit_status"] == "known"
        else "未知"
    )
    scored = [r for r in rows if r.get("group") != "pending_judge"]
    passed = sum(bool(r.get("passed")) for r in scored)
    lines = [
        f"# 20 题锚点单价实测 {identity['run_id']}",
        "",
        f"- Git: `{identity['git']}`",
        f"- 锚点名单：{identity['anchor_file']}（sha256 {identity['anchor_sha256'][:12]}）",
        f"- 题集：{identity['cases_file']}（sha256 {identity['cases_sha256'][:12]}）",
        f"- 预算上限：`${identity['max_cost_usd']}`，熔断停止原因：`{artifact.get('stopped_reason') or '无（全量跑完）'}`",
        f"- 执行题数：{len(rows)} / {identity['anchor_case_count']}（已评分通过 {passed}/{len(scored)}）",
        f"- 真实账本花费：`${ledger['effective_cost']}`（已结算 `${ledger['settled_cost']}`，预留/未知 `${ledger['reserved_or_unknown_cost']}`，未结算 `reserved`={ledger['reserved_calls']}，`unknown`={ledger['unknown_calls']}）",
        f"- 每题平均 Token：input `{ledger['avg_prompt_tokens_per_case']}` / output `{ledger['avg_completion_tokens_per_case']}` / prompt_cache_hit_tokens `{cache_avg}`（总命中 `{cache_total}`）",
        "",
        "| 编号 | 题型 | 状态 | 通过 | 出错环节 | 花费($) | Input | Output | CacheHit | served_model |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        hit_cell = (
            row.get("prompt_cache_hit_tokens")
            if row.get("prompt_cache_hit_status") == "known"
            else "未知"
        )
        models_cell = ",".join(row.get("served_models") or []) or (
            "未知" if row.get("served_model_missing") else "-"
        )
        lines.append(
            f"| {row['case_id']} | {row.get('group')} | {row.get('status')} | "
            f"{'yes' if row.get('passed') else 'no'} | {row.get('first_failure')} | "
            f"{row.get('cost')} | {row.get('prompt_tokens', 0)} | "
            f"{row.get('completion_tokens', 0)} | {hit_cell} | {models_cell} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Batch A1c $1 cost probe runner")
    parser.add_argument(
        "--anchor",
        default="evaluation_scoreboard/drift_anchor_v1.json",
        help="path under backend/tests/fixtures",
    )
    parser.add_argument(
        "--cases",
        default="evaluation_scoreboard/business_gold_v15.json",
        help="path under backend/tests/fixtures",
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--max-cost-usd", default="1.00")
    parser.add_argument(
        "--settle-wait-seconds", type=float, default=DEFAULT_SETTLE_WAIT_SECONDS
    )
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--allow-local", action="store_true")
    args = parser.parse_args(argv)

    max_cost_usd = Decimal(str(args.max_cost_usd))
    if not max_cost_usd.is_finite() or max_cost_usd <= 0:
        parser.error("--max-cost-usd must be positive")
    if args.settle_wait_seconds < 0:
        parser.error("--settle-wait-seconds must be non-negative")

    root = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(root / "backend"))
    from scripts.evaluation.run_scoreboard import scope_documents
    from scripts.evaluation.smoke_runtime_identity import collect_runtime_identity

    dirty = bool(
        subprocess.check_output(
            ["git", "status", "--porcelain", "--", "backend"], cwd=root, text=True
        ).strip()
    )
    if dirty and not args.allow_dirty:
        raise SystemExit(
            "backend has uncommitted changes; commit first or pass --allow-dirty"
        )

    fixtures_root = root / "backend/tests/fixtures"
    anchor_path = fixtures_root / args.anchor
    cases_path = fixtures_root / args.cases
    anchor_bytes = anchor_path.read_bytes()
    cases_bytes = cases_path.read_bytes()
    anchor_manifest = load_anchor_manifest(anchor_path)
    case_file = json.loads(cases_bytes)
    cases = select_anchor_cases(case_file, anchor_manifest)

    # Pre-flight pricing check inside the worker container before touching corpus/DB.
    preflight_proc = subprocess.run(
        _worker_command("--preflight-container"),
        input=json.dumps({"allow_local": args.allow_local}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if preflight_proc.returncode != 0:
        tail = (preflight_proc.stdout.strip() or preflight_proc.stderr.strip())[-300:]
        raise SystemExit(
            f"pricing preflight failed rc={preflight_proc.returncode}: {tail}"
        )

    corpus = root / "data/business_knowledge_base"
    hashes = {
        a["path"]: a["sha256"]
        for a in json.loads((corpus / "manifest.json").read_text(encoding="utf-8"))[
            "artifacts"
        ]
    }
    documents, versions = scope_documents(
        cases,
        case_file.get("documents", []),
        hashes,
        lambda source: (corpus / source).read_bytes(),
    )
    identity = {
        "run_id": args.run_id,
        "dirty": dirty,
        "anchor_file": args.anchor,
        "anchor_sha256": hashlib.sha256(anchor_bytes).hexdigest(),
        "anchor_case_count": len(cases),
        "cases_file": args.cases,
        "cases_sha256": hashlib.sha256(cases_bytes).hexdigest(),
        "max_cost_usd": format(max_cost_usd, ".2f"),
        "git": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip(),
        "date": datetime.now().astimezone().date().isoformat(),
        "runtime": collect_runtime_identity(root),
    }

    out_dir = root / "artifacts/eval_probe"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"{args.run_id}.json"
    md_path = out_dir / f"{args.run_id}.md"
    events_path = out_dir / f"{args.run_id}.jsonl"
    if json_path.exists() or events_path.exists():
        raise FileExistsError("refusing to overwrite an earlier cost probe run")

    min_view_roles = {
        d["path"]: d.get("min_view_role", "any") for d in case_file.get("documents", [])
    }
    process = subprocess.Popen(
        _worker_command("--container"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(
        json.dumps(
            {
                "cases": cases,
                "documents": documents,
                "versions": versions,
                "min_view_roles": min_view_roles,
                "max_cost_usd": str(max_cost_usd),
                "settle_wait_seconds": args.settle_wait_seconds,
                "allow_local": args.allow_local,
            }
        )
    )
    process.stdin.close()

    rows: list[dict[str, Any]] = []
    ledger_payload: dict[str, Any] | None = None
    stopped_reason: str | None = None
    preflight_info: dict[str, Any] | None = None
    with events_path.open("w", encoding="utf-8") as events:
        events.write(
            json.dumps({"event": "identity", **identity}, ensure_ascii=False) + "\n"
        )
        for line in process.stdout:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or "event" not in event:
                continue
            events.write(json.dumps(event, ensure_ascii=False) + "\n")
            events.flush()
            kind = event["event"]
            if kind == "preflight":
                preflight_info = {k: v for k, v in event.items() if k != "event"}
            elif kind == "result":
                rows.append(event)
                print(f"{event['case_id']}: {event['first_failure']}", flush=True)
            elif kind == "ledger_summary":
                stopped_reason = event.get("stopped_reason")
                ledger_payload = event.get("ledger")
                if isinstance(event.get("reconciled_rows"), list):
                    rows = event["reconciled_rows"]

    rc = process.wait()
    if ledger_payload is None:
        raise SystemExit(f"cost probe did not produce ledger_summary (rc={rc})")

    artifact = {
        "identity": identity,
        "preflight": preflight_info,
        "stopped_reason": stopped_reason,
        "ledger": ledger_payload,
        "rows": rows,
    }
    json_path.write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    md_path.write_text(render_probe_markdown(artifact), encoding="utf-8")
    print(f"probe json: {json_path}")
    print(f"probe report: {md_path}")
    return 0 if rc == 0 else 1


if __name__ == "__main__":
    if "--preflight-container" in sys.argv:
        try:
            _run_preflight_container(json.load(sys.stdin))
        except Exception as error:  # noqa: BLE001
            emit("fatal", error_type=type(error).__name__, detail=str(error)[:200])
            sys.exit(2)
    elif "--container" in sys.argv:
        try:
            _run_container(json.load(sys.stdin))
        except Exception as error:  # noqa: BLE001
            emit("fatal", error_type=type(error).__name__, detail=str(error)[:200])
            sys.exit(1)
    else:
        sys.exit(main())
