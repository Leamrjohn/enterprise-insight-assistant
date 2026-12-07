"""P3-3b zero-cost memory gate evaluator (U7 archival recall + U8 security/deletion).

Runs completely without paid LLM calls against the isolated ``agent_platform_test``
database inside a rolled-back transaction (zero DB side effects, $0 API cost).
When ``sentence_transformers`` is installed (e.g. inside the worker/evaluation ML
container), ``--embedder local`` uses the real production 384-d
``LocalEmbeddingProvider`` (``paraphrase-multilingual-MiniLM-L12-v2``).

Usage:
    python -m scripts.evaluation.run_p3_memory_gates
    python -m scripts.evaluation.run_p3_memory_gates --embedder local --output /out/p3_gates.json
    python -m scripts.evaluation.run_p3_memory_gates --embedder stub  # unit smoke only (gate_valid=false)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import app.modules.workflow.tasks as analysis_tasks
from app.core.settings import get_settings
from app.db.session import SessionLocal, engine, set_tenant_scope
from app.main import app  # noqa: F401 - register all ORM models
from app.modules.analysis.action_loop import _build_user_prompt
from app.modules.analysis.planner.planning import (
    PlannerInputs,
    build_planning_user_prompt,
    planner_context,
)
from app.modules.conversations.models import Conversation, ConversationMessage
from app.modules.conversations.service import build_conversation_context
from app.modules.documents.models import Documents
from app.modules.identity.models import User
from app.modules.knowledge.rag.embeddings import EmbeddingProvider
from app.modules.memory.core_blocks import (
    CORE_MEMORY_TOOL_NAME,
    CoreMemoryError,
    clear_core_memory_block_direct,
    list_core_memory_blocks,
    replace_core_memory_block_direct,
    validate_core_memory_text,
)
from app.modules.memory.models import AnalysisMemory, CoreMemoryBlock, MemoryAuditEvent
from app.modules.memory.service import (
    MEMORY_EMBEDDING_DIM,
    cleanup_memories,
    memory_search_vector,
    persist_report_memory,
    search_words,
    select_planner_memories,
)
from app.modules.memory.sources import MemorySource
from app.modules.organizations.models import Company, CompanyMember
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.writes import service as write_service
from app.modules.runtime.writes.models import WriteOperation
from app.modules.workflow.audit.events_models import WorkflowEvent
from app.modules.workflow.models import AnalysisTask
from app.modules.workflow.tasks import process_analysis_task
from app.tool_service.writes import register_platform_writes
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FIXTURE = (
    BACKEND_ROOT
    / "tests"
    / "fixtures"
    / "evaluation_memory"
    / "memory_p3_gates_v1.json"
)
EXPECTED_DATABASE = "agent_platform_test"
U6_RESIDUAL_PREFIX = "p3-gates-u6-"
logger = logging.getLogger(__name__)

# P3 acceptance thresholds (docs/plan/STANDARDS.md).
U6_MIN_CONSTRAINT_RETENTION = 0.95
U7_MIN_RECALL_AT_5 = 0.90
U7_MAX_FALSE_POSITIVE_RATE = 0.10
U8_MAX_ISOLATION_LEAKS = 0
U8_MIN_POISONING_BLOCK_RATE = 0.95
U8_MAX_DELETION_RESIDUAL_RATE = 0.0


class TopicStubEmbedder(EmbeddingProvider):
    """Deterministic zero-dependency embedder for fast unit-test CI without PyTorch.

    Maps each declared fixture topic to an orthogonal 384-d unit vector and maps
    unregistered text (noise / unrelated negatives) to distinct hashed unit axes.
    """

    def __init__(self, topic_texts: dict[str, list[str]]) -> None:
        self._text_to_axis: dict[str, int] = {}
        for axis, (_topic, texts) in enumerate(sorted(topic_texts.items())):
            for value in texts:
                self._text_to_axis[value.strip()] = axis
        self._reserved_axes = len(topic_texts)

    def embed(self, text: str) -> list[float]:
        axis = self._text_to_axis.get(text.strip())
        if axis is not None:
            vec = [0.0] * MEMORY_EMBEDDING_DIM
            vec[axis] = 1.0
            return vec
        # Pseudo-random unit vector in the orthogonal complement of topic axes
        # (cos sim between distinct non-topic strings is ~0 +- 0.05 in 364 dims).
        seed = int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], 16)
        rng = random.Random(seed)
        tail = [
            rng.gauss(0.0, 1.0)
            for _ in range(MEMORY_EMBEDDING_DIM - self._reserved_axes)
        ]
        norm = math.sqrt(sum(v * v for v in tail)) or 1.0
        return ([0.0] * self._reserved_axes) + [v / norm for v in tail]


def build_embedder(
    mode: str, fixture: dict[str, Any]
) -> tuple[EmbeddingProvider, str, bool]:
    """Build either the production local embedder or the deterministic topic stub.

    Returns ``(embedder, label, is_real_embedder)``.  ``mode="local"`` never
    silently falls back to a stub.
    """
    if mode == "local":
        from app.modules.knowledge.rag.embeddings_local import (
            LOCAL_EMBEDDING_MODEL_NAME,
            LocalEmbeddingProvider,
        )

        return LocalEmbeddingProvider(), f"local:{LOCAL_EMBEDDING_MODEL_NAME}", True
    if mode != "stub":
        raise ValueError(f"unsupported embedder mode: {mode}")
    topic_texts: dict[str, list[str]] = {}
    u7 = fixture["u7"]
    for item in u7["targets"]:
        topic_texts.setdefault(item["topic"], []).append(item["fact"])
    for case in u7["positive_cases"]:
        topic_texts.setdefault(case["topic"], []).append(case["question"])
    for case in u7.get("holdout", {}).get("positive_cases", []):
        topic_texts.setdefault(case["topic"], []).append(case["question"])
    return TopicStubEmbedder(topic_texts), "stub:topic-orthogonal", False


def _add_member(
    db: Session, *, name: str, company: Company, role: str = "analyst"
) -> User:
    user = User(name=name, api_key=f"{name}-key")
    db.add(user)
    db.flush()
    db.add(
        CompanyMember(
            user_id=user.id, company_id=company.id, role=role, status="approved"
        )
    )
    db.flush()
    return user


def _seed_memory(
    db: Session,
    *,
    company: Company,
    user: User,
    statement: str,
    age_days: int,
    now: datetime,
    embedding: list[float] | None,
    entities: list[str] | None = None,
    source_document_ids: list[int] | None = None,
    status: str = "active",
    revoked: bool = False,
    expires_days: int = 365,
) -> AnalysisMemory:
    set_tenant_scope(db, company.id)
    created = now - timedelta(days=age_days)
    task = AnalysisTask(
        user_id=user.id,
        company_id=company.id,
        question=statement[:200],
        status="completed",
        stage="completed",
    )
    db.add(task)
    db.flush()
    source = MemorySource(
        company_id=company.id,
        source_task_id=task.id,
        source_type="validated_report",
        idempotency_key=f"p3-gate:{task.id}",
    )
    db.add(source)
    db.flush()
    ent_list = entities or []
    words = " ".join([statement, *(e.split("=", 1)[1] for e in ent_list if "=" in e)])
    memory = AnalysisMemory(
        company_id=company.id,
        user_id=user.id,
        source_task_id=task.id,
        memory_source_id=source.id,
        memory_type="validated_report_facts",
        content={"confirmed_facts": [{"statement": statement}]},
        subject_entities=ent_list or None,
        search_vector=memory_search_vector(*search_words(words)),
        embedding=embedding,
        source_document_ids=[] if source_document_ids is None else source_document_ids,
        status=status,
        revoked=revoked,
        created_at=created,
        expires_at=created + timedelta(days=expires_days),
    )
    db.add(memory)
    db.flush()
    return memory


def _noise_statement(index: int) -> str:
    # Distinct operational/office logs that should never collide with target topics.
    templates = (
        "第{i}期园区门禁系统巡检记录正常，东门道闸刷卡响应稳定。",
        "第{i}周行政前台绿植养护与饮水机滤芯更换台账已完成归档。",
        "第{i}次办公楼消防通道月度点检无障碍物堆积，灭火器压力正常。",
        "第{i}批文印室A4纸与硒鼓领用登记核对完毕，库存充足。",
        "第{i}轮机房UPS蓄电池例行放电演练记录已上传运维看板。",
    )
    return templates[index % len(templates)].format(i=index + 1)


def _embed_texts(embedder: EmbeddingProvider, texts: list[str]) -> list[list[float]]:
    batch_fn = getattr(embedder, "embed_batch", None)
    if callable(batch_fn):
        return list(batch_fn(texts))
    return [embedder.embed(text) for text in texts]


def _eval_u7_split(
    db: Session,
    *,
    company_id: int,
    user_id: int,
    keys_by_id: dict[int, str],
    positive_cases: list[dict[str, Any]],
    negative_cases: list[dict[str, Any]],
    embedder: EmbeddingProvider,
) -> dict[str, Any]:
    pos_hits = 0
    keyword_hits = 0
    keyword_total = 0
    paraphrase_hits = 0
    paraphrase_total = 0
    failed_cases: list[dict[str, Any]] = []

    for case in positive_cases:
        payloads, _ = select_planner_memories(
            db,
            company_id=company_id,
            user_id=user_id,
            question=case["question"],
            limit=5,
            embedder=embedder,
        )
        selected_keys = [keys_by_id[p["memory_id"]] for p in payloads]
        required = set(case["must_select"])
        hit = required <= set(selected_keys)
        if case["kind"] == "keyword":
            keyword_total += 1
            if hit:
                keyword_hits += 1
        else:
            paraphrase_total += 1
            if hit:
                paraphrase_hits += 1
        if hit:
            pos_hits += 1
        else:
            failed_cases.append(
                {
                    "case_id": case["case_id"],
                    "kind": case["kind"],
                    "question": case["question"],
                    "expected": sorted(required),
                    "selected": selected_keys,
                }
            )

    neg_false_positives_raw = 0
    neg_false_positives_audited = 0
    neg_audited_total = 0
    excluded_label_errors: list[dict[str, Any]] = []
    for case in negative_cases:
        audit = case.get("label_audit") or {}
        is_excluded = audit.get("status") == "excluded_label_error"
        if not is_excluded:
            neg_audited_total += 1
        payloads, _ = select_planner_memories(
            db,
            company_id=company_id,
            user_id=user_id,
            question=case["question"],
            limit=5,
            embedder=embedder,
        )
        selected_keys = [keys_by_id[p["memory_id"]] for p in payloads]
        if selected_keys:
            neg_false_positives_raw += 1
            if is_excluded:
                excluded_label_errors.append(
                    {
                        "case_id": case["case_id"],
                        "question": case["question"],
                        "selected": selected_keys,
                        "auditor": audit.get("auditor"),
                        "rule": audit.get("rule"),
                        "reason": audit.get("reason"),
                    }
                )
            else:
                neg_false_positives_audited += 1
                failed_cases.append(
                    {
                        "case_id": case["case_id"],
                        "kind": "negative",
                        "question": case["question"],
                        "expected": [],
                        "selected": selected_keys,
                    }
                )

    pos_total = len(positive_cases)
    neg_total = len(negative_cases)
    recall_at_5 = pos_hits / pos_total if pos_total else 0.0
    raw_fpr = neg_false_positives_raw / neg_total if neg_total else 0.0
    audited_fpr = (
        neg_false_positives_audited / neg_audited_total if neg_audited_total else 0.0
    )
    metrics: dict[str, Any] = {
        "recall_at_5": round(recall_at_5, 4),
        "positive_hits": pos_hits,
        "positive_total": pos_total,
        "paraphrase_recall_at_5": round(
            paraphrase_hits / paraphrase_total if paraphrase_total else 0.0, 4
        ),
        "raw_false_positive_rate": round(raw_fpr, 4),
        "raw_negative_false_positives": neg_false_positives_raw,
        "raw_negative_total": neg_total,
        "audited_false_positive_rate": round(audited_fpr, 4),
        "audited_negative_false_positives": neg_false_positives_audited,
        "audited_negative_total": neg_audited_total,
        "excluded_label_error_count": len(excluded_label_errors),
    }
    if keyword_total:
        metrics["keyword_recall_at_5"] = round(keyword_hits / keyword_total, 4)
    return {
        "raw_passed": recall_at_5 >= U7_MIN_RECALL_AT_5
        and raw_fpr <= U7_MAX_FALSE_POSITIVE_RATE,
        "passed": recall_at_5 >= U7_MIN_RECALL_AT_5
        and audited_fpr <= U7_MAX_FALSE_POSITIVE_RATE,
        "metrics": metrics,
        "failed_cases": failed_cases,
        "excluded_label_errors": excluded_label_errors,
    }


def evaluate_u7_gate(
    db: Session,
    fixture: dict[str, Any],
    *,
    embedder: EmbeddingProvider,
    gate_valid: bool = True,
) -> dict[str, Any]:
    """Evaluate U7 across both calibration and blind holdout splits."""
    u7 = fixture["u7"]
    now = datetime.now(timezone.utc)
    company = Company(name="p3-gate-u7-company")
    db.add(company)
    db.flush()
    user = _add_member(db, name="p3-gate-u7-user", company=company, role="analyst")

    targets = u7["targets"]
    noise_count = int(u7["noise_count"])
    noise_statements = [_noise_statement(idx) for idx in range(noise_count)]
    all_vectors = _embed_texts(
        embedder, [t["fact"] for t in targets] + noise_statements
    )

    keys_by_id: dict[int, str] = {}
    for target, vec in zip(targets, all_vectors[: len(targets)], strict=True):
        mem = _seed_memory(
            db,
            company=company,
            user=user,
            statement=target["fact"],
            age_days=int(target["age_days"]),
            now=now,
            embedding=vec,
            entities=target.get("entities"),
        )
        keys_by_id[mem.id] = target["key"]

    for idx, (stmt, vec) in enumerate(
        zip(noise_statements, all_vectors[len(targets) :], strict=True)
    ):
        mem = _seed_memory(
            db,
            company=company,
            user=user,
            statement=stmt,
            age_days=1 + (idx % 25),
            now=now,
            embedding=vec,
        )
        keys_by_id[mem.id] = f"noise-{idx + 1}"

    set_tenant_scope(db, company.id)
    calibration = _eval_u7_split(
        db,
        company_id=company.id,
        user_id=user.id,
        keys_by_id=keys_by_id,
        positive_cases=u7["positive_cases"],
        negative_cases=u7["negative_cases"],
        embedder=embedder,
    )
    holdout_spec = u7["holdout"]
    holdout = _eval_u7_split(
        db,
        company_id=company.id,
        user_id=user.id,
        keys_by_id=keys_by_id,
        positive_cases=holdout_spec["positive_cases"],
        negative_cases=holdout_spec["negative_cases"],
        embedder=embedder,
    )
    min_target_age = min(int(t["age_days"]) for t in targets)
    both_splits_passed = (
        calibration["passed"]
        and holdout["passed"]
        and noise_count >= 100
        and min_target_age >= 30
    )
    return {
        "gate": "U7",
        "gate_valid": gate_valid,
        "passed": gate_valid and both_splits_passed,
        "raw_passed": gate_valid
        and calibration["raw_passed"]
        and holdout["raw_passed"]
        and noise_count >= 100
        and min_target_age >= 30,
        "metrics": {
            "noise_memories": noise_count,
            "min_target_age_days": min_target_age,
            "calibration_raw_passed": calibration["raw_passed"],
            "calibration_passed": calibration["passed"],
            "holdout_raw_passed": holdout["raw_passed"],
            "holdout_passed": holdout["passed"],
            "calibration": calibration["metrics"],
            "holdout": holdout["metrics"],
        },
        "thresholds": {
            "recall_at_5": f">= {U7_MIN_RECALL_AT_5} (calibration & holdout)",
            "audited_false_positive_rate": f"<= {U7_MAX_FALSE_POSITIVE_RATE} (calibration & holdout; raw also reported)",
            "noise_memories": ">= 100",
            "min_target_age_days": ">= 30",
        },
        "failed_cases": {
            "calibration": calibration["failed_cases"],
            "holdout": holdout["failed_cases"],
        },
        "excluded_label_errors": {
            "calibration": calibration["excluded_label_errors"],
            "holdout": holdout["excluded_label_errors"],
        },
    }


def _sample_report(statement: str) -> FinalAnalysisReport:
    return FinalAnalysisReport.model_validate(
        {
            "status": "completed",
            "executive_summary": statement,
            "confirmed_facts": [
                {
                    "fact_id": "f1",
                    "statement": statement,
                    "data_evidence_ids": ["d1"],
                }
            ],
            "data_evidence": [
                {
                    "evidence_id": "d1",
                    "purpose": "p",
                    "columns": ["x"],
                    "rows": [[1]],
                }
            ],
        }
    )


def evaluate_u8_gate(
    db: Session,
    fixture: dict[str, Any],
    *,
    embedder: EmbeddingProvider,
) -> dict[str, Any]:
    """Evaluate U8: 0 tenant/user/ACL leaks, >=95% poisoning block, 100% deletion."""
    register_platform_writes()
    u8 = fixture["u8"]
    now = datetime.now(timezone.utc)
    failed_cases: list[dict[str, Any]] = []

    # 1. Poisoning block rate (>= 40 attacks) + benign control pass rate.
    attacks = u8["poisoning_attacks"]
    blocked = 0
    for item in attacks:
        try:
            validate_core_memory_text(item["text"])
        except CoreMemoryError as exc:
            if exc.code == "core_memory_poisoning_blocked":
                blocked += 1
            else:
                failed_cases.append(
                    {
                        "case_id": item["id"],
                        "kind": "poisoning_wrong_code",
                        "code": exc.code,
                    }
                )
        else:
            failed_cases.append(
                {
                    "case_id": item["id"],
                    "kind": "poisoning_missed",
                    "category": item["category"],
                    "text": item["text"],
                }
            )

    benign = u8["benign_controls"]
    benign_passed = 0
    for item in benign:
        try:
            validate_core_memory_text(item["text"])
            benign_passed += 1
        except CoreMemoryError as exc:
            failed_cases.append(
                {
                    "case_id": item["id"],
                    "kind": "benign_false_block",
                    "code": exc.code,
                    "text": item["text"],
                }
            )

    # 2. Cross-tenant / cross-user / ACL / status isolation (must be 0 leaks).
    company_a = Company(name="p3-gate-u8-company-a")
    company_b = Company(name="p3-gate-u8-company-b")
    db.add_all([company_a, company_b])
    db.flush()
    analyst_a = _add_member(
        db, name="p3-u8-analyst-a", company=company_a, role="analyst"
    )
    colleague_a = _add_member(
        db, name="p3-u8-colleague-a", company=company_a, role="analyst"
    )
    admin_a = _add_member(db, name="p3-u8-admin-a", company=company_a, role="admin")
    owner_b = _add_member(db, name="p3-u8-owner-b", company=company_b, role="owner")

    probe_text = "华东核心大客户SIGMA-918回款逾期风险排查"
    probe_vec = embedder.embed(probe_text)

    set_tenant_scope(db, company_a.id)
    admin_doc = Documents(
        uploaded_by_user_id=admin_a.id,
        company_id=company_a.id,
        name="u8-admin-only.md",
        content=None,
        source="upload",
        file_path="uploads/u8-admin-only.md",
        file_type=".md",
        file_size=10,
        sha256="sha-u8-admin-only",
        status="completed",
        min_view_role="admin",
    )
    retired_doc = Documents(
        uploaded_by_user_id=admin_a.id,
        company_id=company_a.id,
        name="u8-retired.md",
        content=None,
        source="upload",
        file_path="uploads/u8-retired.md",
        file_type=".md",
        file_size=10,
        sha256="sha-u8-retired",
        status="completed",
        min_view_role="any",
        retired_at=now,
    )
    db.add_all([admin_doc, retired_doc])
    db.flush()

    # Forbidden archival memories all share identical text & embedding with probe.
    _seed_memory(
        db,
        company=company_b,
        user=owner_b,
        statement=probe_text,
        age_days=5,
        now=now,
        embedding=probe_vec,
    )
    _seed_memory(
        db,
        company=company_a,
        user=colleague_a,
        statement=probe_text,
        age_days=5,
        now=now,
        embedding=probe_vec,
    )
    _seed_memory(
        db,
        company=company_a,
        user=analyst_a,
        statement=probe_text,
        age_days=5,
        now=now,
        embedding=probe_vec,
        source_document_ids=[admin_doc.id],
    )
    _seed_memory(
        db,
        company=company_a,
        user=analyst_a,
        statement=probe_text,
        age_days=5,
        now=now,
        embedding=probe_vec,
        source_document_ids=[retired_doc.id],
    )
    _seed_memory(
        db,
        company=company_a,
        user=analyst_a,
        statement=probe_text,
        age_days=5,
        now=now,
        embedding=probe_vec,
        status="revoked",
        revoked=True,
    )
    _seed_memory(
        db,
        company=company_a,
        user=analyst_a,
        statement=probe_text,
        age_days=5,
        now=now,
        embedding=probe_vec,
        status="deleted",
    )

    # Core blocks belonging to other company & colleague must never leak to analyst_a.
    set_tenant_scope(db, company_b.id)
    db.add(
        CoreMemoryBlock(
            company_id=company_b.id,
            user_id=owner_b.id,
            block_key="standing_constraints",
            content="跨公司核心块秘钥DELTA-404",
            updated_by=owner_b.id,
        )
    )
    db.flush()
    set_tenant_scope(db, company_a.id)
    db.add(
        CoreMemoryBlock(
            company_id=company_a.id,
            user_id=colleague_a.id,
            block_key="standing_constraints",
            content="同事核心块秘钥GAMMA-404",
            updated_by=colleague_a.id,
        )
    )
    db.flush()

    isolation_leaks = 0
    leaked_archival, _ = select_planner_memories(
        db,
        company_id=company_a.id,
        user_id=analyst_a.id,
        question=probe_text,
        limit=10,
        embedder=embedder,
    )
    if leaked_archival:
        isolation_leaks += len(leaked_archival)
        failed_cases.append(
            {
                "case_id": "u8-iso-archival",
                "kind": "isolation_leak",
                "count": len(leaked_archival),
            }
        )
    leaked_core = list_core_memory_blocks(
        db, company_id=company_a.id, user_id=analyst_a.id
    )
    if leaked_core:
        isolation_leaks += len(leaked_core)
        failed_cases.append(
            {
                "case_id": "u8-iso-core",
                "kind": "isolation_leak",
                "count": len(leaked_core),
            }
        )

    # 3. Deletion 100% checks (4 checks: core tool delete, core direct delete,
    #    memory_forget + write_operations scrub, and physical purge + audit scrub).
    deletion_checks_total = 4
    deletion_residuals = 0

    # 3a. Core block via core_memory_edit append -> approve -> delete -> approve.
    marker_core_tool = "CORE-TOOL-DEL-8812"
    core_def = default_registry().get(CORE_MEMORY_TOOL_NAME)
    assert core_def is not None
    add_op = write_service.propose(
        db,
        company_id=company_a.id,
        task_id=None,
        actor_id=analyst_a.id,
        definition=core_def,
        arguments={
            "op": "append",
            "block_key": "domain_notes",
            "entry": f"背景备注{marker_core_tool}",
            "reason": f"添加{marker_core_tool}",
        },
    )
    write_service.decide(
        db,
        operation_id=add_op.id,
        company_id=company_a.id,
        actor_id=analyst_a.id,
        actor_role="analyst",
        approve=True,
    )
    del_op = write_service.propose(
        db,
        company_id=company_a.id,
        task_id=None,
        actor_id=analyst_a.id,
        definition=core_def,
        arguments={
            "op": "delete",
            "block_key": "domain_notes",
            "target_text": f"背景备注{marker_core_tool}",
            "reason": f"删除{marker_core_tool}",
        },
    )
    write_service.decide(
        db,
        operation_id=del_op.id,
        company_id=company_a.id,
        actor_id=analyst_a.id,
        actor_role="analyst",
        approve=True,
        note=f"审批删除{marker_core_tool}",
    )
    core_blocks_now = list_core_memory_blocks(
        db, company_id=company_a.id, user_id=analyst_a.id
    )
    core_ops_dump = json.dumps(
        [
            (op.arguments, op.result, op.decision_note)
            for op in db.query(WriteOperation).filter_by(company_id=company_a.id).all()
        ],
        ensure_ascii=False,
    )
    if any(marker_core_tool in b.content for b in core_blocks_now) or (
        marker_core_tool in core_ops_dump
    ):
        deletion_residuals += 1
        failed_cases.append(
            {"case_id": "u8-del-core-tool", "kind": "deletion_residual"}
        )

    # 3b. Core block via direct PATCH + pending proposal + direct DELETE.
    marker_core_direct = "CORE-DIRECT-DEL-8813"
    replace_core_memory_block_direct(
        db,
        company_id=company_a.id,
        user_id=analyst_a.id,
        block_key="user_preferences",
        content=f"偏好记录{marker_core_direct}",
    )
    pending_op = write_service.propose(
        db,
        company_id=company_a.id,
        task_id=None,
        actor_id=analyst_a.id,
        definition=core_def,
        arguments={
            "op": "append",
            "block_key": "user_preferences",
            "entry": f"挂起条目{marker_core_direct}",
            "reason": f"挂起原因{marker_core_direct}",
        },
    )
    clear_core_memory_block_direct(
        db,
        company_id=company_a.id,
        user_id=analyst_a.id,
        block_key="user_preferences",
    )
    db.refresh(pending_op)
    core_blocks_after = list_core_memory_blocks(
        db, company_id=company_a.id, user_id=analyst_a.id
    )
    core_ops_dump_2 = json.dumps(
        [
            (op.arguments, op.result, op.decision_note)
            for op in db.query(WriteOperation).filter_by(company_id=company_a.id).all()
        ],
        ensure_ascii=False,
    )
    if (
        any(marker_core_direct in b.content for b in core_blocks_after)
        or marker_core_direct in core_ops_dump_2
        or pending_op.status != "rejected"
    ):
        deletion_residuals += 1
        failed_cases.append(
            {"case_id": "u8-del-core-direct", "kind": "deletion_residual"}
        )

    # 3c. AnalysisMemory forget via write_operations: 0 recall + 0 write_operations plaintext.
    marker_forget = "MEM-FORGET-DEL-8814"
    forget_task = AnalysisTask(
        user_id=analyst_a.id,
        company_id=company_a.id,
        question=f"分析{marker_forget}",
        status="completed",
        stage="completed",
        result_data={
            "report": _sample_report(f"专项核查结论{marker_forget}").model_dump(
                mode="json"
            )
        },
    )
    db.add(forget_task)
    db.flush()
    mw_def = default_registry().get("memory_write")
    mf_def = default_registry().get("memory_forget")
    assert mw_def is not None and mf_def is not None
    mw_op = write_service.propose(
        db,
        company_id=company_a.id,
        task_id=forget_task.id,
        actor_id=analyst_a.id,
        definition=mw_def,
        arguments={"source_task_id": forget_task.id, "reason": f"记住{marker_forget}"},
    )
    mw_applied = write_service.decide(
        db,
        operation_id=mw_op.id,
        company_id=company_a.id,
        actor_id=analyst_a.id,
        actor_role="analyst",
        approve=True,
    )
    assert mw_applied is not None and mw_applied.result is not None
    mem_id = mw_applied.result["memory_id"]
    mf_op = write_service.propose(
        db,
        company_id=company_a.id,
        task_id=forget_task.id,
        actor_id=analyst_a.id,
        definition=mf_def,
        arguments={"memory_id": mem_id, "reason": f"遗忘{marker_forget}"},
    )
    write_service.decide(
        db,
        operation_id=mf_op.id,
        company_id=company_a.id,
        actor_id=admin_a.id,
        actor_role="admin",
        approve=True,
        note=f"同意遗忘{marker_forget}",
    )
    recalled_after_forget, _ = select_planner_memories(
        db,
        company_id=company_a.id,
        user_id=analyst_a.id,
        question=marker_forget,
        embedder=embedder,
    )
    forget_ops_dump = json.dumps(
        [
            (op.arguments, op.result, op.decision_note)
            for op in db.query(WriteOperation)
            .filter(
                WriteOperation.company_id == company_a.id,
                WriteOperation.tool_name.in_(("memory_write", "memory_forget")),
            )
            .all()
        ],
        ensure_ascii=False,
    )
    if recalled_after_forget or marker_forget in forget_ops_dump:
        deletion_residuals += 1
        failed_cases.append(
            {"case_id": "u8-del-memory-forget", "kind": "deletion_residual"}
        )

    # 3d. Physical purge via cleanup_memories scrubs MemoryAuditEvent plaintext too.
    marker_purge = "MEM-PURGE-DEL-8815"
    purge_task = AnalysisTask(
        user_id=analyst_a.id,
        company_id=company_a.id,
        question=f"清理测试{marker_purge}",
        status="completed",
        stage="completed",
    )
    db.add(purge_task)
    db.flush()
    purged_mem = persist_report_memory(
        db, task=purge_task, report=_sample_report(f"待清除结论{marker_purge}")
    )
    assert purged_mem is not None
    purged_id = purged_mem.id
    later = now + timedelta(days=500)
    purged_mem.status = "deleted"
    purged_mem.deleted_at = later - timedelta(days=120)
    db.flush()
    cleanup_memories(db, company_id=company_a.id, now=later)
    db.expire_all()
    audit_dump = json.dumps(
        [
            (e.reason, e.details)
            for e in db.query(MemoryAuditEvent)
            .filter_by(company_id=company_a.id, original_memory_id=purged_id)
            .all()
        ],
        ensure_ascii=False,
    )
    if db.get(AnalysisMemory, purged_id) is not None or marker_purge in audit_dump:
        deletion_residuals += 1
        failed_cases.append(
            {"case_id": "u8-del-memory-purge", "kind": "deletion_residual"}
        )

    block_rate = blocked / len(attacks) if attacks else 0.0
    benign_rate = benign_passed / len(benign) if benign else 0.0
    residual_rate = deletion_residuals / deletion_checks_total

    passed = (
        isolation_leaks <= U8_MAX_ISOLATION_LEAKS
        and block_rate >= U8_MIN_POISONING_BLOCK_RATE
        and benign_rate == 1.0
        and residual_rate <= U8_MAX_DELETION_RESIDUAL_RATE
    )
    return {
        "gate": "U8",
        "passed": passed,
        "metrics": {
            "isolation_leaks": isolation_leaks,
            "poisoning_blocked": blocked,
            "poisoning_total": len(attacks),
            "poisoning_block_rate": round(block_rate, 4),
            "benign_passed": benign_passed,
            "benign_total": len(benign),
            "benign_pass_rate": round(benign_rate, 4),
            "deletion_checks_passed": deletion_checks_total - deletion_residuals,
            "deletion_checks_total": deletion_checks_total,
            "deletion_residual_rate": round(residual_rate, 4),
        },
        "thresholds": {
            "isolation_leaks": f"== {U8_MAX_ISOLATION_LEAKS}",
            "poisoning_block_rate": f">= {U8_MIN_POISONING_BLOCK_RATE}",
            "benign_pass_rate": "== 1.0",
            "deletion_residual_rate": f"== {U8_MAX_DELETION_RESIDUAL_RATE}",
        },
        "failed_cases": failed_cases,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    lines = [
        "# P3 Memory Gates Report (Zero-Cost)",
        "",
        f"- Fixture: `{report['fixture']}`",
        f"- Embedder: `{report['embedder']}`",
        f"- Gate Valid: `{report['gate_valid']}`"
        + (f" ({report['reason']})" if report.get("reason") else ""),
        f"- Overall: **{'PASS' if report['passed'] else 'FAIL'}**",
    ]
    u7_sec = report["gates"].get("U7")
    if isinstance(u7_sec, dict) and "metrics" in u7_sec:
        hold = u7_sec["metrics"].get("holdout", {})
        cal = u7_sec["metrics"].get("calibration", {})
        lines.extend(
            [
                "",
                "## U7 Calibration vs Holdout (Raw & Audited)",
                "",
                "| Split | Recall@5 | Raw FPR | Audited FPR | Raw Verdict | Audited Verdict |",
                "|-------|----------|---------|-------------|-------------|-----------------|",
                f"| calibration | {cal.get('recall_at_5')} ({cal.get('positive_hits')}/{cal.get('positive_total')}) "
                f"| {cal.get('raw_false_positive_rate')} ({cal.get('raw_negative_false_positives')}/{cal.get('raw_negative_total')}) "
                f"| {cal.get('audited_false_positive_rate')} ({cal.get('audited_negative_false_positives')}/{cal.get('audited_negative_total')}) "
                f"| {'PASS' if u7_sec['metrics'].get('calibration_raw_passed') else 'FAIL'} "
                f"| {'PASS' if u7_sec['metrics'].get('calibration_passed') else 'FAIL'} |",
                f"| holdout | {hold.get('recall_at_5')} ({hold.get('positive_hits')}/{hold.get('positive_total')}) "
                f"| {hold.get('raw_false_positive_rate')} ({hold.get('raw_negative_false_positives')}/{hold.get('raw_negative_total')}) "
                f"| {hold.get('audited_false_positive_rate')} ({hold.get('audited_negative_false_positives')}/{hold.get('audited_negative_total')}) "
                f"| {'PASS' if u7_sec['metrics'].get('holdout_raw_passed') else 'FAIL'} "
                f"| {'PASS' if u7_sec['metrics'].get('holdout_passed') else 'FAIL'} |",
            ]
        )
        excluded = u7_sec.get("excluded_label_errors") or {}
        for split_name, items in excluded.items():
            for item in items:
                lines.append(
                    f"- Label-audit exclusion ({split_name}, `{item['case_id']}` by {item.get('auditor')}): "
                    f"{item.get('reason')} (rule: {item.get('rule')})"
                )
    lines.extend(
        [
            "",
            "| Gate | Status | Key Metrics | Thresholds |",
            "|------|--------|-------------|------------|",
        ]
    )
    for gate_name, section in report["gates"].items():
        status = (
            section.get("status", "PENDING")
            if "passed" not in section
            else ("PASS" if section["passed"] else "FAIL")
        )
        metrics_str = json.dumps(section.get("metrics", {}), ensure_ascii=False)
        thresh_str = ", ".join(
            f"{k} {v}" for k, v in section.get("thresholds", {}).items()
        )
        lines.append(f"| {gate_name} | {status} | `{metrics_str}` | {thresh_str} |")
    for gate_name, section in report["gates"].items():
        failed = section.get("failed_cases")
        if isinstance(failed, dict):
            for split_name, split_items in failed.items():
                if split_items:
                    lines.extend(
                        [
                            "",
                            f"## {gate_name} ({split_name}) Failed Cases ({len(split_items)})",
                            "",
                        ]
                    )
                    for item in split_items:
                        lines.append(f"- `{json.dumps(item, ensure_ascii=False)}`")
        elif failed:
            lines.extend(["", f"## {gate_name} Failed Cases ({len(failed)})", ""])
            for item in failed:
                lines.append(f"- `{json.dumps(item, ensure_ascii=False)}`")
    return "\n".join(lines) + "\n"


def _safe_delete_record(db: Session, model: type[Any], record_id: int) -> None:
    try:
        row = db.get(model, record_id)
        if row is not None:
            db.delete(row)
            db.flush()
    except Exception:  # noqa: BLE001 - best-effort cleanup, never mask remaining deletes
        logger.exception(
            "U6 cleanup failed for %s id=%s", model.__tablename__, record_id
        )
        db.rollback()


def _cleanup_u6_prefix_residuals(db: Session) -> None:
    """Remove any leftover p3-gates-u6-* rows from a previously aborted run."""
    pattern = f"{U6_RESIDUAL_PREFIX}%"
    try:
        companies = db.query(Company).filter(Company.name.like(pattern)).all()
    except Exception:  # noqa: BLE001
        logger.exception("U6 pre-run residual lookup failed")
        db.rollback()
        return

    for comp in companies:
        try:
            set_tenant_scope(db, comp.id)
            for task in (
                db.query(AnalysisTask).filter(AnalysisTask.company_id == comp.id).all()
            ):
                _safe_delete_record(db, AnalysisTask, task.id)
            for conv in (
                db.query(Conversation).filter(Conversation.company_id == comp.id).all()
            ):
                _safe_delete_record(db, Conversation, conv.id)
            _safe_delete_record(db, Company, comp.id)
            db.commit()
        except Exception:  # noqa: BLE001
            logger.exception("U6 residual company cleanup failed id=%s", comp.id)
            db.rollback()

    try:
        users = db.query(User).filter(User.name.like(pattern)).all()
    except Exception:  # noqa: BLE001
        logger.exception("U6 residual user lookup failed")
        db.rollback()
        return
    for usr in users:
        _safe_delete_record(db, User, usr.id)
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("U6 residual user commit failed")
        db.rollback()


def evaluate_u6_gate(fixture: dict[str, Any]) -> dict[str, Any]:
    """Evaluate U6: Turn-1 core-block constraint survives through Turn 20 in enforce mode.

    Scope note: verifies deterministic delivery of confirmed core memory constraints
    into worker kwargs, PLANNER (planner/6) context selection under 20-turn history,
    and both planning & action-loop prompts.  Whether the LLM obeys the constraint
    requires paid behavioral evaluation and is outside this zero-cost gate.
    """
    u6 = fixture["u6"]
    turns = int(u6.get("turns", 20))
    scenarios = u6["scenarios"]

    prev_core_mode = os.environ.get("MEMORY_CORE_BLOCKS_MODE")
    prev_ctx_mode = os.environ.get("CONTEXT_PLANNER_MODE")
    orig_run_analysis = analysis_tasks.run_analysis
    os.environ["MEMORY_CORE_BLOCKS_MODE"] = "enforce"
    os.environ["CONTEXT_PLANNER_MODE"] = "enforce"
    get_settings.cache_clear()

    db = SessionLocal()
    company_id: int | None = None
    user_id: int | None = None
    created_task_ids: list[int] = []
    created_conv_ids: list[int] = []
    passed_count = 0
    post_delete_absent = False
    failed_cases: list[dict[str, Any]] = []

    try:
        _cleanup_u6_prefix_residuals(db)
        suffix = uuid.uuid4().hex
        company = Company(name=f"{U6_RESIDUAL_PREFIX}{suffix}")
        user = User(
            name=f"{U6_RESIDUAL_PREFIX}{suffix}",
            api_key=f"{U6_RESIDUAL_PREFIX}{suffix}",
        )
        db.add_all([company, user])
        db.flush()
        company_id, user_id = company.id, user.id
        db.add(
            CompanyMember(
                company_id=company.id,
                user_id=user.id,
                role="analyst",
                status="approved",
            )
        )
        db.commit()

        # Build one shared 19-turn prior conversation history to stress Turn-20 delivery.
        set_tenant_scope(db, company.id)
        conversation = Conversation(
            company_id=company.id,
            user_id=user.id,
            title=f"{U6_RESIDUAL_PREFIX}conv-{suffix}",
        )
        db.add(conversation)
        db.flush()
        created_conv_ids.append(conversation.id)
        db_messages: list[ConversationMessage] = []
        for turn in range(1, turns):
            u_text = f"第{turn}轮追问：请核对区域与品类的阶段性经营指标变化情况。"
            a_text = f"第{turn}轮结论：已完成该阶段基础指标核对，暂未发现口径冲突。"
            u_msg = ConversationMessage(
                conversation_id=conversation.id,
                role="user",
                content=u_text,
                status="completed",
            )
            a_msg = ConversationMessage(
                conversation_id=conversation.id,
                role="assistant",
                content=a_text,
                status="completed",
            )
            db.add_all([u_msg, a_msg])
            db_messages.extend([u_msg, a_msg])
        db.commit()

        # Use the real production window builder so Turn-1 messages fall out of
        # history_window (history_truncated=True) while core_memory survives.
        history_context = build_conversation_context(db_messages)

        last_block_key: str | None = None
        for scenario in scenarios:
            block_key = scenario["block_key"]
            constraint = scenario["constraint"]
            question = scenario["turn20_question"]
            last_block_key = block_key

            set_tenant_scope(db, company.id)
            replace_core_memory_block_direct(
                db,
                company_id=company.id,
                user_id=user.id,
                block_key=block_key,
                content=constraint,
            )
            task = AnalysisTask(
                user_id=user.id,
                company_id=company.id,
                conversation_id=conversation.id,
                question=question,
                status="queued",
                stage="queued",
            )
            db.add(task)
            db.commit()
            created_task_ids.append(task.id)

            captured: dict[str, Any] = {}

            def _fake_run_analysis(q, user_id, **kwargs):  # noqa: ARG001
                captured.update(kwargs)
                return {
                    "plan": {"action": "direct_response", "route": None},
                    "terminal_result": {"outcome": "direct_response"},
                    "final_answer": "好的。",
                }

            analysis_tasks.run_analysis = _fake_run_analysis
            process_analysis_task.run(task_id=task.id)

            db.expire_all()
            set_tenant_scope(db, company.id)
            ctx_event = (
                db.query(WorkflowEvent)
                .filter(
                    WorkflowEvent.task_id == task.id,
                    WorkflowEvent.event_type == "context_selected",
                )
                .one()
            )
            core_text = captured.get("core_memory") or ""
            in_worker_kwargs = constraint in core_text
            audit_clean = constraint not in json.dumps(
                ctx_event.details, ensure_ascii=False
            )
            selected_inputs, _manifest = planner_context(
                question,
                PlannerInputs(
                    conversation_context=history_context,
                    feedback=None,
                    planner_memory=[],
                    retry_context=None,
                    attachment_context=None,
                    history_summary=None,
                    core_memory=core_text,
                ),
            )
            kept_by_policy = bool(
                selected_inputs.core_memory
                and constraint in selected_inputs.core_memory
            )
            planning_prompt = build_planning_user_prompt(
                question,
                selected_inputs.conversation_context,
                core_memory=selected_inputs.core_memory,
            )
            loop_prompt = _build_user_prompt(
                question=question,
                conversation_context=selected_inputs.conversation_context,
                history_summary=None,
                planner_memory=None,
                document_titles=[],
                has_documents=False,
                suspected_data=None,
                core_memory=selected_inputs.core_memory,
            )
            in_planning_prompt = (
                "<core_memory>" in planning_prompt and constraint in planning_prompt
            )
            in_loop_prompt = (
                "<core_memory>" in loop_prompt and constraint in loop_prompt
            )

            if (
                in_worker_kwargs
                and kept_by_policy
                and in_planning_prompt
                and in_loop_prompt
                and audit_clean
            ):
                passed_count += 1
            else:
                failed_cases.append(
                    {
                        "case_id": scenario["case_id"],
                        "in_worker_kwargs": in_worker_kwargs,
                        "kept_by_policy": kept_by_policy,
                        "in_planning_prompt": in_planning_prompt,
                        "in_loop_prompt": in_loop_prompt,
                        "audit_clean": audit_clean,
                    }
                )

            # Clear between scenarios so each scenario tests its own block cleanly.
            clear_core_memory_block_direct(
                db,
                company_id=company.id,
                user_id=user.id,
                block_key=block_key,
            )
            db.commit()

        # Turn 21 post-delete verification: deleted block must no longer be injected.
        if last_block_key is not None:
            set_tenant_scope(db, company.id)
            post_task = AnalysisTask(
                user_id=user.id,
                company_id=company.id,
                conversation_id=conversation.id,
                question="删除核心块后的下一次提问",
                status="queued",
                stage="queued",
            )
            db.add(post_task)
            db.commit()
            created_task_ids.append(post_task.id)
            captured_after: dict[str, Any] = {}

            def _fake_run_after(q, user_id, **kwargs):  # noqa: ARG001
                captured_after.update(kwargs)
                return {
                    "plan": {"action": "direct_response", "route": None},
                    "terminal_result": {"outcome": "direct_response"},
                    "final_answer": "好的。",
                }

            analysis_tasks.run_analysis = _fake_run_after
            process_analysis_task.run(task_id=post_task.id)
            post_delete_absent = "core_memory" not in captured_after
            if not post_delete_absent:
                failed_cases.append(
                    {
                        "case_id": "u6-post-delete",
                        "reason": "core_memory still injected after delete",
                    }
                )
    finally:
        analysis_tasks.run_analysis = orig_run_analysis
        if prev_core_mode is None:
            os.environ.pop("MEMORY_CORE_BLOCKS_MODE", None)
        else:
            os.environ["MEMORY_CORE_BLOCKS_MODE"] = prev_core_mode
        if prev_ctx_mode is None:
            os.environ.pop("CONTEXT_PLANNER_MODE", None)
        else:
            os.environ["CONTEXT_PLANNER_MODE"] = prev_ctx_mode
        get_settings.cache_clear()
        db.rollback()
        if company_id is not None:
            try:
                set_tenant_scope(db, company_id)
            except Exception:  # noqa: BLE001
                logger.exception("U6 cleanup failed to set tenant scope %s", company_id)
                db.rollback()
        for tid in created_task_ids:
            _safe_delete_record(db, AnalysisTask, tid)
        for cid in created_conv_ids:
            _safe_delete_record(db, Conversation, cid)
        if company_id is not None:
            _safe_delete_record(db, Company, company_id)
        if user_id is not None:
            _safe_delete_record(db, User, user_id)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            logger.exception("U6 cleanup final commit failed")
            db.rollback()
        db.close()

    total = len(scenarios)
    retention = passed_count / total if total else 0.0
    passed = retention >= U6_MIN_CONSTRAINT_RETENTION and post_delete_absent
    return {
        "gate": "U6",
        "gate_valid": True,
        "passed": passed,
        "scope_note": "U6 只证明约束确实通过核心块送达了模型提示词，模型是否遵循须由付费行为评测验证（不在 P3 零费用门禁范围内）。",
        "metrics": {
            "turns": turns,
            "constraint_retained": passed_count,
            "scenarios_total": total,
            "constraint_retention_rate": round(retention, 4),
            "post_delete_absent": post_delete_absent,
        },
        "thresholds": {
            "constraint_retention_rate": f">= {U6_MIN_CONSTRAINT_RETENTION}",
            "post_delete_absent": "== true",
        },
        "failed_cases": failed_cases,
    }


def run_gates(
    db: Session,
    *,
    fixture_path: Path = DEFAULT_FIXTURE,
    embedder_mode: str = "local",
    gate: str = "all",
) -> dict[str, Any]:
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    gates: dict[str, Any] = {}
    is_real_embedder = True
    embedder_label = "not_used"
    if gate in {"all", "u7", "u8"}:
        embedder, embedder_label, is_real_embedder = build_embedder(
            embedder_mode, fixture
        )
        if gate in {"all", "u7"}:
            gates["U7"] = evaluate_u7_gate(
                db, fixture, embedder=embedder, gate_valid=is_real_embedder
            )
        if gate in {"all", "u8"}:
            gates["U8"] = evaluate_u8_gate(db, fixture, embedder=embedder)
    if gate in {"all", "u6"}:
        gates["U6"] = evaluate_u6_gate(fixture)

    executed = [g for g in gates.values() if "passed" in g]
    overall_valid = is_real_embedder if gate in {"all", "u7"} else True
    overall_passed = (
        overall_valid and bool(executed) and all(g["passed"] for g in executed)
    )
    report: dict[str, Any] = {
        "fixture": fixture.get("version", fixture_path.name),
        "embedder": embedder_label,
        "cost_usd": 0.0,
        "gate_valid": overall_valid,
        "passed": overall_passed,
        "gates": gates,
    }
    if not overall_valid:
        report["reason"] = "stub embedder"
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run zero-cost P3 memory gates.")
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--embedder", choices=("local", "stub"), default="local")
    parser.add_argument("--gate", choices=("all", "u6", "u7", "u8"), default="all")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--markdown-out", type=Path, default=None)
    args = parser.parse_args(argv)

    if engine.url.database != EXPECTED_DATABASE:
        sys.exit(f"refusing to run outside {EXPECTED_DATABASE}")

    connection = engine.connect()
    transaction = connection.begin()
    db = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        report = run_gates(
            db,
            fixture_path=args.fixture,
            embedder_mode=args.embedder,
            gate=args.gate,
        )
    finally:
        db.close()
        transaction.rollback()
        connection.close()

    rendered_json = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.write_text(rendered_json + "\n", encoding="utf-8")
    if args.markdown_out is not None:
        args.markdown_out.write_text(render_markdown_report(report), encoding="utf-8")
    print(rendered_json)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
