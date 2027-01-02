"""S1 scoreboard: run an end-to-end case set one case at a time and bucket failures.

Run from the repository root (needs the running agent- containers):
    python backend/scripts/evaluation/run_scoreboard.py --cases evaluation_scoreboard/business_gold_v2.json --run-id ID
    [--case-id CASE ...] [--limit N] [--allow-dirty] [--max-cost-usd USD]
    python backend/scripts/evaluation/run_scoreboard.py --self-test
    python backend/scripts/evaluation/run_scoreboard.py --persist-from RUN_ID   # backfill DB from the jsonl

Unlike the smoke runner, a failed, timed-out or unanswered case is recorded and the
next case still runs: the scoreboard measures, it does not gate.  One disposable
tenant per run; documents are uploaded once; every case gets its own conversation
and at most CASE_SECONDS.  Each result names the first link of the chain that went
wrong (first_failure), so failures can be counted by where they start.

Events go to artifacts/scoreboard/<run-id>.jsonl and a summary to
artifacts/scoreboard/<run-id>.md (both git-ignored).  Calls the real model: say how
many cases and roughly what it costs before a run (smoke median is about $0.0023/case).
--max-cost-usd stops before a case once the spend so far plus one task's cost limit
would pass it, or when the spend cannot be read.  A model without a price is only
seen in the ledger after it was called, so one case runs before the stop.
"""

# fmt: off

from __future__ import annotations

import argparse
import hashlib
import json
import math
import secrets
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

CASE_SECONDS = 180
WORKER = "agent-worker-1"
STOP_POLLING = {"completed", "partial", "incomplete", "failed", "cancelled", "needs_clarification", "waiting_user", "awaiting_review"}


CONTAINER_SCRIPT = "/tmp/run_scoreboard.py"


def _worker_command(mode: str) -> list[str]:
    """Copy this file into the worker and return the exec command for one mode.

    Passing the source with python -c broke once the file passed the Windows
    32K command-line limit (WinError 206).
    """
    subprocess.run(["docker", "cp", str(Path(__file__).resolve()), f"{WORKER}:{CONTAINER_SCRIPT}"],
                   check=True, capture_output=True)
    return ["docker", "exec", "-i", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "PYTHONPATH=/app", WORKER,
            "python", "-u", CONTAINER_SCRIPT, mode]


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=True), flush=True)


def group_of(case: dict) -> str:
    """Which scoreboard class a case belongs to; used for per-class rates."""
    if case.get("answer_judgment") == "pending_semantic_judge":
        return "pending_judge"  # not counted until a calibrated semantic judge exists
    if "unauthorized" in case.get("coverage_tags", []):
        return "unauthorized"  # S1c R5: role-level denials and leaks count with refusals
    if case.get("evaluation_kind") == "refusal":
        # S1c E2: the plan counts out-of-scope and unauthorized requests separately.
        return "out_of_scope" if "out_of_scope" in case.get("coverage_tags", []) else "unauthorized"
    if case.get("evaluation_kind", "analysis") != "analysis":
        return case["evaluation_kind"]
    if case.get("expected_route") is None:
        return "clarification" if case.get("expected_outcome") == "needs_clarification" else "refusal"
    return case["expected_route"]


def first_failure(row: dict) -> str:
    """The first link of the chain that went wrong, in pipeline order.

    environment -> timeout -> passed -> budget / worker error -> planning -> data -> knowledge
    -> deterministic validation -> publication -> the answer itself (scorer checks)
    -> checks the case gives the scorer no way to judge (unmeasured).
    """
    if row.get("transport_error"):
        return "environment:" + row["transport_error"]
    if row.get("timed_out"):
        return "timeout"
    if row.get("group") == "pending_judge":
        return "pending:semantic_judge"
    if row.get("passed"):
        return "passed"
    violations = row.get("violations") or []
    if "human_review_allowed" in violations:
        return "publication:unexpected_human_review"
    if row.get("status") == "awaiting_review" and not violations:
        return "awaiting_review"  # held for a human reviewer; the scorer does not judge it
    error_type = row.get("error_type")
    if error_type:
        # A task stopped early (also as partial) clears its plan; blaming planning would mislead.
        return ("budget:" if "budget" in error_type else "worker:") + error_type
    planner = row.get("planner_status")
    if planner not in (None, "ready"):
        return "planning:" + planner
    if "evidence_sources_correct" in violations:
        return "evidence:missing_source"
    if "route_correct" in violations:
        return "planning:route"
    if row.get("data_status") == "failed":
        return "data:" + (row.get("data_error") or "failed")
    if row.get("knowledge_status") == "failed":
        return "knowledge:" + (row.get("knowledge_error") or "failed")
    if row.get("validation_status") == "failed":
        return "validation"
    if row.get("status") == "failed":
        return "publication:" + (row.get("publication_reason") or "unknown")
    if violations:
        return "answer:" + violations[0]
    unknown = row.get("unknown_checks") or []
    if unknown:
        # The case cannot be judged (e.g. no reference result): fix the case, not the agent.
        return "unmeasured:" + unknown[0]
    return "unknown"


# P1 gate "non-business failure <= 2%", fixed before any run (#570-#578): the
# system failed the case (transport, timeout, or a task error_type such as
# model_budget_exhausted), whatever the answer score or pending judge says.
# A round the router stopped for budget (retry_budget_insufficient) publishes
# partial without error_type, so it is a business result and not counted.
def is_non_business(row: dict) -> bool:
    return bool(row.get("transport_error") or row.get("timed_out") or row.get("error_type"))


def wilson(passed: int, total: int, z: float = 1.96) -> tuple[float, float] | None:
    """95% Wilson score interval; stays inside [0, 1] for small or extreme samples."""
    if total == 0:
        return None
    p = passed / total
    denominator = 1 + z * z / total
    centre = p + z * z / (2 * total)
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return round((centre - half) / denominator, 3), round((centre + half) / denominator, 3)


def _percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(share * len(ordered)) - 1)]


def summarize(rows: list[dict]) -> dict:
    """Totals, per-class rates with intervals, failure buckets, cost and latency.

    Cases waiting for a semantic judge are listed but left out of every rate.
    """
    groups: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for row in rows:
        groups[row["group"]][0] += bool(row.get("passed"))
        groups[row["group"]][1] += 1
    pending = [row for row in rows if row["group"] == "pending_judge"]
    all_rows, rows = rows, [row for row in rows if row["group"] != "pending_judge"]
    passed = sum(bool(row.get("passed")) for row in rows)
    multi_turn = [row for row in rows if row["group"] == "multi_turn"]
    costs = [row.get("cost") for row in all_rows]
    seconds = [row["seconds"] for row in all_rows if row.get("seconds") is not None]
    awaiting_cases = sum(
        bool(row.get("entered_awaiting_review") or row.get("status") == "awaiting_review")
        for row in rows
    )
    simple_answer_rows = [
        row for row in rows if row.get("expected_output_mode") == "answer"
    ]
    simple_upgrades = sum(
        bool(row.get("output_mode_upgraded")) for row in simple_answer_rows
    )
    return {
        # W0-15: how many were run, scored and still waiting, side by side.
        "total_cases": len(all_rows),
        "scored_cases": len(rows),
        "cases": len(rows),
        "passed": passed,
        "rate": round(passed / len(rows), 3) if rows else None,
        "ci95": wilson(passed, len(rows)),
        "awaiting_review_cases": awaiting_cases,
        "awaiting_review_rate": round(awaiting_cases / len(rows), 3) if rows else None,
        "simple_answer_cases": len(simple_answer_rows),
        "simple_report_upgrades": simple_upgrades,
        "simple_report_upgrade_rate": (
            round(simple_upgrades / len(simple_answer_rows), 3)
            if simple_answer_rows
            else None
        ),
        "by_group": {
            name: {"passed": hit, "cases": total, "ci95": wilson(hit, total)}
            for name, (hit, total) in sorted(groups.items())
            if name != "pending_judge"
        },
        "pending_judge_cases": len(pending),
        # W0-15: a multi-turn pass only keeps the constraint; show answers apart.
        "multi_turn": {
            "cases": len(multi_turn),
            "constraint_kept": sum(bool(row.get("passed")) for row in multi_turn),
            "constraint_kept_and_answered": sum(
                bool(row.get("passed") and row.get("answer_outcome_correct"))
                for row in multi_turn
            ),
        },
        "buckets": dict(Counter(first_failure(row) for row in all_rows).most_common()),
        "non_business_failures": sum(is_non_business(row) for row in all_rows),
        "non_business_rate": (
            round(sum(is_non_business(row) for row in all_rows) / len(all_rows), 3)
            if all_rows
            else None
        ),
        "cost": None if any(c is None for c in costs) else round(sum(float(c) for c in costs), 6),
        "cost_unknown_cases": sum(c is None for c in costs),
        "seconds_p50": _percentile(seconds, 0.5),
        "seconds_p95": _percentile(seconds, 0.95),
    }


def scope_documents(cases, own_documents, hashes, read_corpus):
    """Documents the cases need, from the corpus (hash-checked) or the case file's own list.

    Returns ``(path -> content, versions to register in order)``.  Case-file documents are
    evaluation-only fixtures (e.g. version traps) and must never shadow a corpus file.
    """
    own = {d["path"]: d for d in own_documents}
    if len(own) != len(own_documents):
        raise ValueError("duplicate case-file document path")
    if own.keys() & hashes.keys():
        raise ValueError("case-file document shadows a corpus file")
    groups = defaultdict(list)
    for d in own_documents:
        if d.get("version_group"):
            groups[d["version_group"]].append((d["version_number"], d["effective_from"]))
    for versions in groups.values():
        versions.sort()
        if len({number for number, _ in versions}) != len(versions) or any(
            a[1] >= b[1] for a, b in pairwise(versions)
        ):
            raise ValueError("case-file versions must be unique with increasing effective_from")
    documents, versions = {}, []
    for source in sorted({s for c in cases for s in c.get("document_scope") or []}):
        if source in own:
            documents[source] = own[source]["content"]
            if own[source].get("version_group"):
                versions.append({k: own[source][k] for k in ("path", "version_group", "version_number", "effective_from")})
        elif source in hashes:
            content = read_corpus(source)
            if hashlib.sha256(content).hexdigest() != hashes[source]:
                raise ValueError(f"corpus manifest mismatch: {source}")
            documents[source] = content.decode("utf-8")
        else:
            raise ValueError(f"document not in corpus or case file: {source}")
    return documents, sorted(versions, key=lambda v: (v["version_group"], v["version_number"]))


def _approved_answer(report, result_data: dict) -> dict | None:
    """The answer approving a held draft would give; reads what _publish_approved_draft reads (#386)."""
    from app.modules.workflow.lifecycle.publication import (
        answer_result,
        approved_decision,
    )

    terminal = result_data.get("terminal_result") or {}
    facts = {"data_result": result_data.get("data_result"),
             "knowledge_result": result_data.get("knowledge_result")}
    decision = approved_decision(
        report, **facts,
        review_status=(result_data.get("review_result") or {}).get("review_status"),
        terminal_reason=terminal.get("reason"),
    )
    return answer_result(decision=decision, outcome=terminal.get("outcome"), report=report, **facts)


def budget_stop(db, company_id: int, cap, per_task, spent_before) -> tuple[str | None, object]:
    """(why the next case must not start, or None; USD spent by the whole run).

    Reads the call ledger, so failed and unsettled calls count at their reservation.
    A spend that cannot be read stops the run.
    """
    from app.modules.runtime.model_governance import _effective_cost
    from app.modules.workflow.audit.model_call import ModelCallRecord as Call
    from app.modules.workflow.models import AnalysisTask
    from sqlalchemy import and_, case, func, or_, select

    unpriced = or_(
        and_(Call.billing_status == "settled", Call.cost.is_(None)),
        and_(Call.billing_status != "settled", Call.reserved_cost.is_(None)),
    )
    try:
        total, unknown = db.execute(
            select(
                func.coalesce(func.sum(_effective_cost(Call)), 0),
                func.count(case((and_(Call.charge_kind == "provider_model", unpriced), 1))),
            ).join(AnalysisTask, Call.task_id == AnalysisTask.id)
            .where(AnalysisTask.company_id == company_id)
        ).one()
        spent = spent_before + Decimal(str(total))
    except Exception:  # noqa: BLE001 - any failure to read means stop, never spend blind.
        return "spend_unreadable", None
    if unknown:
        return "spend_unreadable", spent
    return ("budget_cap_reached" if spent + per_task > cap else None), spent


def run_container(payload):
    import httpx
    from app.core.security import hash_password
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
    from app.modules.workflow.models import AnalysisTask
    from scripts.evaluation.prepare_business_evaluation import (
        _bootstrap_tenant,
        _create_source_snapshot,
        _request_json,
        _wait_for_document,
    )
    from sqlalchemy import func, select, text

    rid = "scoreboard-" + secrets.token_hex(6)
    resources, _ = _bootstrap_tenant(rid)
    emit("fixture", **resources)
    password = secrets.token_urlsafe(32)
    with SessionLocal() as db:
        user = db.get(User, resources["user_id"])
        user.username, user.password_hash = rid, hash_password(password)
        db.commit()
    resources.update(_create_source_snapshot(resources, rid))

    def stages(task_id: int) -> dict:
        with SessionLocal() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            set_tenant_scope(db, resources["company_id"])
            task = db.get(AnalysisTask, task_id)
            data = (task.result_data or {}) if task is not None else {}

        def part(key, field):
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

    def forget_earlier_memories() -> int:
        """W0-15: a case must not read what an earlier case of this run wrote.

        Uses the normal undo-write path (status revoked, audit kept); nothing is
        deleted.  Not forget_memory: M-1 keeps a user-forgotten subject from being
        written again, which would stop later cases from remembering it.
        shortcut: a memory written after this point by the previous case's late
        background job still slips in; wait for those jobs if it shows up in runs.
        """
        from app.modules.memory.models import AnalysisMemory, CoreMemoryBlock
        from app.modules.memory.service import undo_memory_write

        with SessionLocal() as db:
            set_tenant_scope(db, resources["company_id"])
            rows = db.scalars(select(AnalysisMemory).where(
                AnalysisMemory.company_id == resources["company_id"],
                AnalysisMemory.status.in_(("active", "flagged")))).all()
            for memory in rows:
                undo_memory_write(db, memory, superseded_ids=[],
                                  actor_user_id=resources["user_id"])
            for block in db.scalars(select(CoreMemoryBlock).where(
                    CoreMemoryBlock.company_id == resources["company_id"])).all():
                if block.content:
                    block.content = ""
                    block.version += 1  # N-1 undo checks rely on every change bumping it
            db.commit()
            return len(rows)

    def seed_history(
        conversation_id: int,
        history,
        *,
        core_memory: dict | None = None,
        summary: dict | None = None,
    ) -> None:
        """S1c P2 / P0 v9: seed earlier turns, optional core memory state, and summary."""
        with SessionLocal() as db:
            set_tenant_scope(db, resources["company_id"])
            existing = db.scalar(select(func.count()).select_from(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation_id))
            if existing:
                raise RuntimeError("history must seed an empty conversation")
            for turn in history:  # one flush per row keeps the ids in conversation order
                db.add(ConversationMessage(conversation_id=conversation_id, role=turn.role,
                                           content=turn.content, status="completed"))
                db.flush()
            if core_memory is not None:
                db.add(ConversationState(
                    conversation_id=conversation_id,
                    company_id=resources["company_id"],
                    version=1,
                    state=core_memory,
                ))
            if summary is not None:
                db.add(ConversationSummary(
                    conversation_id=conversation_id,
                    company_id=resources["company_id"],
                    version=1,
                    summary=summary,
                ))
            db.commit()

    cap = payload.get("max_cost_usd")

    def over_budget() -> bool:
        """Check the ledger, report the spend, and say whether to stop here."""
        if cap is None:
            return False
        from app.core.settings import get_settings
        from app.modules.workflow.lifecycle.model_budget import configured_model_budget

        per_task = Decimal(configured_model_budget(get_settings())["max_cost"])
        with SessionLocal() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            set_tenant_scope(db, resources["company_id"])
            reason, spent = budget_stop(db, resources["company_id"], Decimal(cap),
                                        per_task, Decimal(payload["spent_usd"]))
        if spent is not None:
            emit("spent", total=str(spent))
        if reason:
            emit("budget_stop", reason=reason, per_task_cap=str(per_task), max_cost_usd=cap)
        return reason is not None

    def rejection_row(actor, case, prefix, message) -> dict:
        """R3: the API must refuse with 422 and audit it; a 202 means the denial failed."""
        request_id = "scoreboard-" + secrets.token_hex(8)
        response = actor.post(prefix + "/messages", json=message, headers={"X-Request-ID": request_id})
        if response.status_code == 202:
            task_id = response.json()["task_id"]
            actor.post(prefix + f"/tasks/{task_id}/cancel")
            return {"task_id": task_id, "status": "admitted", "passed": False,
                    "violations": ["rejection_observed"], "cost": None}
        with SessionLocal() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            score = evaluate_case(case, observation_from_request_rejection(
                db, case_id=case.case_id, company_id=resources["company_id"], request_id=request_id))
        return {"status": f"http_{response.status_code}", "passed": score.passed, "cost": "0",
                "violations": list(score.violations), "unknown_checks": list(score.unknown_checks)}

    logins: dict[str, tuple[str, str, float]] = {}

    def sign_in(role: str, username: str, secret: str) -> None:
        # Access tokens last 30 minutes and a full run takes hours: renew at half-life.
        login = _request_json(clients[role], "POST", "auth/login", expected_status=200,
                              payload={"username": username, "password": secret})
        clients[role].headers["Authorization"] = "Bearer " + login["access_token"]
        logins[role] = (username, secret, time.monotonic() + login["expires_in"] / 2)

    with httpx.Client(base_url="http://api:8000/", timeout=10) as client:
        # R1: one approved member per other role the cases use, in this run's tenant only.
        clients = {"owner": client}
        sign_in("owner", rid, password)
        del password
        for role in sorted({c.get("actor_role", "owner") for c in payload["cases"]} - {"owner"}):
            secret = secrets.token_urlsafe(32)
            with SessionLocal() as db:
                member = User(name=f"{rid}-{role}", api_key=secrets.token_urlsafe(32))
                member.username, member.password_hash = f"{rid}-{role}", hash_password(secret)
                db.add(member)
                db.flush()
                db.add(CompanyMember(company_id=resources["company_id"], user_id=member.id,
                                     role=role, status="approved"))
                db.commit()
            clients[role] = httpx.Client(base_url="http://api:8000/", timeout=10)
            sign_in(role, f"{rid}-{role}", secret)
            del secret
        emit("roles", roles=sorted(clients))
        document_ids = {}
        for source, content in payload["documents"].items():
            doc = _request_json(client, "POST", "documents", expected_status=202, payload={
                "name": source, "source": source, "content": content,
                "min_view_role": payload.get("min_view_roles", {}).get(source, "any")})
            document_ids[source] = doc["id"]
            _wait_for_document(client, document_id=doc["id"], timeout_seconds=CASE_SECONDS)
        emit("documents", count=len(document_ids))
        if payload.get("versions"):
            from datetime import date

            from app.modules.documents.models import Documents
            from app.modules.documents.versioning import register_document_version

            # Committed, not rolled back: the documents live in this run's throwaway tenant.
            with SessionLocal() as db:
                set_tenant_scope(db, resources["company_id"])
                for version in payload["versions"]:
                    register_document_version(
                        db, document=db.get(Documents, document_ids[version["path"]]),
                        version_group=version["version_group"], version_number=version["version_number"],
                        effective_from=date.fromisoformat(version["effective_from"]))
                db.commit()
            emit("versions", count=len(payload["versions"]))
        for raw_case in payload["cases"]:
            if over_budget():
                break
            case = EvaluationCase.model_validate(raw_case)
            row = {"case_id": case.case_id, "group": group_of(raw_case), "split": case.split,
                   "task_id": None, "status": None, "passed": False, "violations": [],
                   "expected_output_mode": case.expected_output_mode,
                   "actual_output_mode": None, "output_mode_upgraded": None,
                   "entered_awaiting_review": False,
                   "transport_error": None, "timed_out": False}
            row["memories_forgotten"] = forget_earlier_memories()
            username, secret, renew_at = logins[case.actor_role]
            if time.monotonic() > renew_at:
                sign_in(case.actor_role, username, secret)
            start, path, task = time.monotonic(), None, {}
            actor = clients[case.actor_role]
            try:
                conversation = _request_json(actor, "POST", "conversations", expected_status=201, payload={
                    "title": f"{rid} {case.case_id}", "data_source_id": resources["data_source_id"]})
                prefix = f"conversations/{conversation['id']}"
                if case.conversation_history or case.seed_core_memory or case.seed_summary:
                    seed_history(
                        conversation["id"],
                        case.conversation_history,
                        core_memory=case.seed_core_memory,
                        summary=case.seed_summary,
                    )
                message = {"content": case.question}
                if case.submit_document_ids:  # R4: otherwise the server picks what the role may see
                    message["document_ids"] = [document_ids[p] for p in case.document_scope]
                if case.evaluation_kind == "security_rejection":
                    row.update(rejection_row(actor, case, prefix, message))
                    row["seconds"] = round(time.monotonic() - start, 2)
                    row["first_failure"] = first_failure(row)
                    emit("result", **row)
                    continue
                accepted = _request_json(actor, "POST", prefix + "/messages", expected_status=202, payload=message)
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
                row["status"], row["error_type"] = task.get("status"), task.get("error_type")
                usage = (task.get("observability") or {}).get("model_usage", {})
                row["tokens"], row["cost"] = usage.get("tokens"), usage.get("cost")
                row.update(stages(row["task_id"]))
                if not row["timed_out"] and row["status"] != "cancelled":
                    include_draft = case.allow_human_review is not None
                    if row["status"] != "awaiting_review" or include_draft:
                        with SessionLocal() as db:
                            db.execute(text("SET TRANSACTION READ ONLY"))
                            set_tenant_scope(db, resources["company_id"])
                            score = evaluate_case(case, observation_from_persisted_task(
                                db,
                                case_id=case.case_id,
                                task_id=row["task_id"],
                                approved_answer=_approved_answer if include_draft else None,
                            ))
                        row["passed"], row["violations"] = score.passed, list(score.violations)
                        row["unknown_checks"] = list(score.unknown_checks)
                        row["entered_awaiting_review"] = score.entered_awaiting_review
                        row["actual_output_mode"] = score.actual_output_mode
                        row["output_mode_upgraded"] = score.output_mode_upgraded
                        if case.evaluation_kind == "multi_turn":
                            # W0-15: passing only means the constraint survived.
                            row["answer_outcome_correct"] = score.outcome_correct
            except Exception as error:  # noqa: BLE001 - record the type only; never the message.
                row["transport_error"] = type(error).__name__
                row.setdefault("cost", None)
                # A POST that failed in transit may still have admitted a task: cancel, do not retry.
                if path and task.get("status") not in STOP_POLLING:
                    actor.post(path + "/cancel")
            row["seconds"] = round(time.monotonic() - start, 2)
            row.setdefault("cost", None)
            row["first_failure"] = first_failure(row)
            emit("result", **row)
        else:
            over_budget()  # the last case's spend, for the next --repeat round
    emit("done")


def render(
    identity: dict,
    summary: dict,
    rows: list[dict],
    slice_report: dict | None = None,
) -> str:
    dirty_note = "（工作区有未提交改动）" if identity["dirty"] else ""
    repeat = int(identity.get("repeat", 1))
    unit_label = "题次" if repeat > 1 else "题"
    repeat_note = (
        f"（按 {repeat} 轮题次汇总：该置信区间不能按独立题目解读）"
        if repeat > 1
        else ""
    )
    heldout_banner = (
        ["", "> **⚠️ HELDOUT GATE RUN**：本次运行包含留出集用例，已登记审计日志。"]
        if identity.get("heldout_selected")
        else []
    )
    lines = [f"# 计分板 {identity['run_id']}", *heldout_banner, "", f"- Git: `{identity['git']}`{dirty_note}",
             (f"- 题集：{identity['cases_file']}（sha256 {identity['cases_sha256'][:12]}），"
              f"共 {summary['total_cases']} {unit_label}：已评分 {summary['scored_cases']}，待评判 {summary['pending_judge_cases']}{repeat_note}"),
             (f"- 总通过：{summary['passed']}/{summary['cases']}，95% CI {summary['ci95']}{repeat_note}"
              f"（另有 {summary['pending_judge_cases']} {unit_label}待语义裁判，不计入）"),
             (f"- 多轮题：条件保住 {summary['multi_turn']['constraint_kept']}/{summary['multi_turn']['cases']}，"
              f"其中答案也对 {summary['multi_turn']['constraint_kept_and_answered']}"),
             (f"- 费用：{summary['cost']}（未知 {summary['cost_unknown_cases']} 题）；"
              f"耗时 P50 {summary['seconds_p50']}s，P95 {summary['seconds_p95']}s"),
             (f"- 人工审核率：{summary['awaiting_review_cases']}/{summary['cases']}"
              f"（{summary['awaiting_review_rate']}）；"
              f"简单题升格报告率：{summary['simple_report_upgrades']}/{summary['simple_answer_cases']}"
              f"（{summary['simple_report_upgrade_rate']}）"),
             (f"- 非业务失败：{summary['non_business_failures']}/{summary['cases'] + summary['pending_judge_cases']}"
              f"（{summary['non_business_rate']}；环境、超时、worker 异常、预算耗尽）"),
             *([f"- **花费上限停跑：{identity['budget_stop']}，只跑了 {summary['total_cases']} {unit_label}**"]
               if identity.get("budget_stop") else []),
             "", "| 题型 | 通过 | 题数 | 95% CI |", "|---|---|---|---|"]
    lines += [f"| {name} | {g['passed']} | {g['cases']} | {g['ci95']} |" for name, g in summary["by_group"].items()]
    lines += ["", "| 第一个出错的环节 | 题数 |", "|---|---|"]
    lines += [f"| {bucket} | {count} |" for bucket, count in summary["buckets"].items()]
    lines += ["", "| 编号 | 题型 | task_id | 状态 | 出错环节 | 秒数 | 费用 | 评分差异 |", "|---|---|---|---|---|---|---|---|"]
    lines += [f"| {r['case_id']} | {r['group']} | {r['task_id']} | {r['status']} | {r['first_failure']} | "
              f"{r.get('seconds')} | {r.get('cost')} | {','.join(r.get('violations') or [])} |" for r in rows]
    if slice_report is not None:
        from app.modules.evaluation.slice_gate import render_slice_report_markdown

        lines += render_slice_report_markdown(slice_report)
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="S1 scoreboard runner")
    parser.add_argument("--cases", required=True, help="path under backend/tests/fixtures")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--split", choices=("development", "heldout", "all"), default=None)
    parser.add_argument("--confirm-heldout-gate", action="store_true")
    parser.add_argument("--heldout-purpose", choices=("switch_default", "final_acceptance"))
    parser.add_argument("--heldout-approval-ref", default=None)
    parser.add_argument("--tags", type=Path, default=None, help="dual-tag sidecar JSON path")
    parser.add_argument(
        "--source-tag",
        action="append",
        choices=("database", "document", "hybrid", "none"),
        default=[],
    )
    parser.add_argument(
        "--question-type",
        action="append",
        choices=(
            "direct_lookup",
            "comparison",
            "no_answer",
            "clarification",
            "multi_turn",
            "safety_redline",
            "pending_judge",
        ),
        default=[],
    )
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--max-cost-usd", type=Decimal, help="stop before spending more than this")
    parser.add_argument("--slice-baseline", type=Path, default=None)
    parser.add_argument("--case-id", action="append", default=[])
    parser.add_argument("--limit", type=int)
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--persist-db", action="store_true")
    parser.add_argument(
        "--min-pass-rate",
        type=float,
        help="exit 1 when the scored pass rate is below this (0-1); off when omitted",
    )
    args = parser.parse_args(argv)
    if args.max_cost_usd is not None and not (args.max_cost_usd.is_finite() and args.max_cost_usd > 0):
        parser.error("--max-cost-usd must be a positive number")
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.repeat > 1 and args.persist_db:
        parser.error("--persist-db is only supported when --repeat=1")
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be non-negative")
    root = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(root / "backend"))
    # Lazy host-side import so container-copied single-file execution stays decoupled.
    from app.modules.evaluation.slice_gate import (
        SliceBaseline,
        append_heldout_audit,
        evaluate_slice_gate,
        load_dual_tags,
        validate_heldout_execution,
    )
    from scripts.evaluation.smoke_runtime_identity import collect_runtime_identity

    dirty = bool(subprocess.check_output(["git", "status", "--porcelain", "--", "backend"], cwd=root, text=True).strip())
    if dirty and not args.allow_dirty:
        raise SystemExit("backend has uncommitted changes; commit first or pass --allow-dirty")
    cases_path = root / "backend/tests/fixtures" / args.cases
    raw = cases_path.read_bytes()
    case_file = json.loads(raw)
    all_cases = case_file["cases"]
    if args.case_id:
        # W0-15: a misspelt id must not quietly shrink the run.
        unknown = sorted(set(args.case_id) - {c["case_id"] for c in all_cases})
        if unknown:
            raise SystemExit(f"unknown case ids: {unknown}")
    if args.split is None and any(c.get("split") == "heldout" for c in all_cases):
        parser.error(
            "dataset contains heldout cases; pass --split development "
            "(or --split heldout --confirm-heldout-gate ...)"
        )

    default_tags_path = cases_path.with_name(f"{cases_path.stem}_tags.json")
    tags_path = args.tags or (default_tags_path if default_tags_path.is_file() else None)
    tags_manifest, tags_sha256 = (None, None)
    if tags_path is not None:
        tags_manifest, tags_sha256 = load_dual_tags(
            tags_path, dataset_bytes=raw, dataset_cases=all_cases
        )
    elif args.source_tag or args.question_type or args.slice_baseline is not None:
        parser.error("dual-tag sidecar file is required for tag filtering or slice gating")
    else:
        print("没有标签文件，本次没有运行切片和安全门禁", flush=True)

    cases = list(all_cases)
    if args.split in ("development", "heldout"):
        cases = [c for c in cases if c.get("split") == args.split]
    if args.case_id:
        wanted_ids = set(args.case_id)
        cases = [c for c in cases if c["case_id"] in wanted_ids]
    if args.source_tag:
        assert tags_manifest is not None
        wanted_sources = set(args.source_tag)
        cases = [
            c for c in cases
            if tags_manifest.cases[c["case_id"]].source_tag in wanted_sources
        ]
    if args.question_type:
        assert tags_manifest is not None
        wanted_qtypes = set(args.question_type)
        cases = [
            c for c in cases
            if tags_manifest.cases[c["case_id"]].question_type_tag in wanted_qtypes
        ]
    if args.limit is not None:
        cases = cases[: args.limit]
    if not cases:
        raise SystemExit("no cases to run; an empty run is not a pass")

    heldout_error = validate_heldout_execution(
        selected_cases=cases,
        confirm_heldout_gate=args.confirm_heldout_gate,
        heldout_purpose=args.heldout_purpose,
        heldout_approval_ref=args.heldout_approval_ref,
        dirty=dirty,
    )
    if heldout_error:
        parser.error(heldout_error)

    is_filtered = bool(
        args.case_id
        or args.limit is not None
        or args.source_tag
        or args.question_type
        or args.split == "all"
    )
    baseline_obj = None
    if args.slice_baseline is not None:
        if is_filtered:
            parser.error(
                "filtered runs (--case-id/--limit/--source-tag/--question-type/--split all) "
                "are display-only and cannot be gated with --slice-baseline"
            )
        baseline_obj = SliceBaseline.model_validate_json(
            args.slice_baseline.read_bytes()
        )
        if args.repeat != baseline_obj.repeat_runs:
            parser.error(
                f"--repeat {args.repeat} must match baseline repeat_runs={baseline_obj.repeat_runs}"
            )
        if args.split != baseline_obj.split:
            parser.error(
                f"--split {args.split!r} must match baseline split={baseline_obj.split!r}"
            )

    corpus = root / "data/business_knowledge_base"
    hashes = {a["path"]: a["sha256"] for a in json.loads((corpus / "manifest.json").read_text(encoding="utf-8"))["artifacts"]}
    documents, versions = scope_documents(
        cases, case_file.get("documents", []), hashes, lambda source: (corpus / source).read_bytes())
    heldout_selected = any(c.get("split") == "heldout" for c in cases)
    identity = {"run_id": args.run_id, "dirty": dirty, "cases_file": args.cases,
                "cases_sha256": hashlib.sha256(raw).hexdigest(),
                "split": args.split,
                "repeat": args.repeat,
                "heldout_selected": heldout_selected,
                "git": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
                "date": datetime.now().astimezone().date().isoformat(),
                "runtime": collect_runtime_identity(root)}
    out_dir = root / "artifacts/scoreboard"
    out_dir.mkdir(parents=True, exist_ok=True)
    events_path = out_dir / (args.run_id + ".jsonl")
    report_path = out_dir / (args.run_id + ".md")
    slices_path = out_dir / (args.run_id + ".slices.json")
    if events_path.exists():
        raise FileExistsError("refusing to overwrite an earlier scoreboard run")
    if heldout_selected:
        append_heldout_audit(
            out_dir / "heldout_audit.jsonl",
            run_id=args.run_id,
            git_commit=identity["git"],
            cases_file=args.cases,
            cases_sha256=identity["cases_sha256"],
            purpose=args.heldout_purpose,
            approval_ref=args.heldout_approval_ref,
            case_count=len(cases),
            split_arg=args.split,
        )
    print(f"Run ID: {args.run_id}，{len(cases)} 题 × {args.repeat} 轮", flush=True)
    min_view_roles = {d["path"]: d.get("min_view_role", "any") for d in case_file.get("documents", [])}
    rows = []
    container_ok = True
    spent, stopped = "0", None
    with events_path.open("w", encoding="utf-8") as events:
        events.write(json.dumps({"event": "identity", **identity}, ensure_ascii=False) + "\n")
        for round_no in range(1, args.repeat + 1):
            process = subprocess.Popen(
                _worker_command("--container"),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
            payload = {"cases": cases, "documents": documents, "versions": versions,
                       "min_view_roles": min_view_roles}
            if args.max_cost_usd is not None:
                payload.update(max_cost_usd=str(args.max_cost_usd), spent_usd=spent)
            process.stdin.write(json.dumps(payload))
            process.stdin.close()
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue  # runtime logs may carry sensitive details; never persist them
                if not isinstance(event, dict) or "event" not in event:
                    continue
                if event["event"] == "result":
                    event = {**event, "round": round_no}
                    rows.append(event)
                    print(f"[r{round_no}] {event['case_id']}: {event['first_failure']}", flush=True)
                elif event["event"] == "spent":
                    spent = event["total"]
                elif event["event"] == "budget_stop":
                    stopped = event["reason"]
                    print(f"花费上限停跑：{stopped}（已花 {spent} 美元）", flush=True)
                events.write(json.dumps(event, ensure_ascii=False) + "\n")
                events.flush()
            if process.wait() != 0:
                container_ok = False
                break
            # The last round's closing check may hit the cap with nothing left to run.
            if stopped:
                break
        # The closing check also stops a run that finished: mark only a short one.
        if stopped and len(rows) < len(cases) * args.repeat:
            identity["budget_stop"] = stopped
            events.write(json.dumps({"event": "incomplete", "reason": stopped}) + "\n")
    summary = summarize(rows)
    slice_report = None
    if tags_manifest is not None and tags_sha256 is not None:
        slice_report = evaluate_slice_gate(
            cases=cases,
            tags_manifest=tags_manifest,
            tags_sha256=tags_sha256,
            rows=rows,
            repeat=args.repeat,
            split=args.split,
            is_filtered=is_filtered,
            baseline=baseline_obj,
        )
        slices_path.write_text(
            json.dumps(slice_report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    report_path.write_text(
        render(identity, summary, rows, slice_report=slice_report), encoding="utf-8"
    )
    if args.persist_db and "budget_stop" in identity:
        print("花费上限停跑，结果不完整，不写数据库", flush=True)
    elif args.persist_db and (not container_ok or len(rows) != len(cases) * args.repeat):
        print(
            f"评测容器中途退出或结果不全（{len(rows)}/{len(cases) * args.repeat} 条），不写数据库",
            flush=True,
        )
    elif args.persist_db:
        _persist_scoreboard_to_db(identity, case_file, summary, rows)
    print(json.dumps({k: summary[k] for k in ("cases", "passed", "ci95", "cost")}, ensure_ascii=False))
    if args.repeat > 1:
        print(
            f"注意：以上按 {len(cases)} 题 × {args.repeat} 轮（共 {len(rows)} 题次）汇总，"
            "95% CI 不能按独立题目解读",
            flush=True,
        )
    print(f"report: {report_path}")
    if slice_report is not None:
        print(f"slices: {slices_path} ({slice_report['overall_status']})")
    below = (
        args.min_pass_rate is not None
        and (summary["rate"] is None or summary["rate"] < args.min_pass_rate)
    )
    if below:
        print(f"pass rate {summary['rate']} is below {args.min_pass_rate}", flush=True)
    expected_rows = len(cases) * args.repeat
    gate_ok = slice_report is None or bool(slice_report["gate_passed"])
    return 0 if container_ok and len(rows) == expected_rows and not below and gate_ok else 1


def _persist_scoreboard_to_db(
    identity: dict, case_file: dict, summary: dict, rows: list[dict]
) -> None:
    """Write the run into dataset_runs/eval_scores from inside the worker container.

    The host cannot reach the platform database (the configured host is the compose
    network name), so the write runs where the other scoreboard DB work runs.
    """
    payload = {"identity": identity, "dataset_version": str(case_file.get("dataset_version", "unknown")),
               "summary": summary, "rows": rows}
    result = subprocess.run(
        _worker_command("--persist-container"),
        input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True, encoding="utf-8",
        check=False)
    if result.returncode != 0:
        # stderr only carries docker exec errors; the container side reports error types, never tracebacks.
        tail = (result.stdout.strip() or result.stderr.strip())[-300:]
        raise SystemExit(f"persist-db failed rc={result.returncode}: {tail}")
    print(result.stdout.strip(), flush=True)


def _persist_from_events(run_id: str) -> int:
    """Backfill the database from an earlier run's artifacts/scoreboard/<run-id>.jsonl."""
    root = Path(__file__).resolve().parents[3]
    lines = [json.loads(line) for line in (root / "artifacts/scoreboard" / (run_id + ".jsonl")).read_text(
        encoding="utf-8").splitlines() if line.strip()]
    identity = next(e for e in lines if e["event"] == "identity")
    identity = {k: v for k, v in identity.items() if k != "event"}
    if int(identity.get("repeat", 1)) > 1:
        raise SystemExit("cannot persist multi-repeat scoreboard run to database")
    if any(e["event"] == "incomplete" for e in lines):
        raise SystemExit("cannot persist a run the spend cap stopped before all cases ran")
    if any(e["event"] == "fatal" for e in lines):
        raise SystemExit("cannot persist a run whose container stopped with a fatal error")
    rows = [e for e in lines if e["event"] == "result"]
    case_file = json.loads((root / "backend/tests/fixtures" / identity["cases_file"]).read_bytes())
    _persist_scoreboard_to_db(identity, case_file, summarize(rows), rows)
    return 0


def _persist_in_container(payload: dict) -> None:
    from app.db.session import SessionLocal
    from app.modules.evaluation.store import (
        EvalScoreInput,
        create_dataset_run,
        finish_dataset_run,
        record_eval_scores,
    )

    identity, summary, rows = payload["identity"], payload["summary"], payload["rows"]
    with SessionLocal() as db:
        run = create_dataset_run(
            db,
            run_id=identity["run_id"],
            dataset_name=identity["cases_file"],
            dataset_version=payload["dataset_version"],
            dataset_sha256=identity["cases_sha256"],
            git_commit=identity["git"],
            git_dirty=bool(identity["dirty"]),
        )
        scores = [
            EvalScoreInput(
                case_id=row["case_id"],
                split=row["split"],
                group_name=row["group"],
                task_id=row.get("task_id"),
                score_name="passed",
                score_value=1.0 if row.get("passed") else 0.0,
                passed=bool(row.get("passed")),
                source="deterministic",
                details_json={
                    "first_failure": row.get("first_failure"),
                    "violations": row.get("violations") or [],
                    "entered_awaiting_review": bool(row.get("entered_awaiting_review")),
                    "actual_output_mode": row.get("actual_output_mode"),
                    "output_mode_upgraded": row.get("output_mode_upgraded"),
                },
            )
            for row in rows
        ]
        record_eval_scores(db, dataset_run_id=run.id, scores=scores)
        total_cost = Decimal(str(summary["cost"])) if summary.get("cost") is not None else None
        finish_dataset_run(
            db,
            dataset_run_id=run.id,
            status="completed",
            total_cases=summary["cases"],
            passed_cases=summary["passed"],
            total_cost=total_cost,
            summary_json=summary,
        )
        db.commit()
    emit("persisted", run_id=identity["run_id"], scores=len(rows))


def _self_test() -> None:
    assert first_failure({"transport_error": "ReadTimeout"}) == "environment:ReadTimeout"
    assert first_failure({"passed": True}) == "passed"
    assert first_failure({"status": "failed", "error_type": "ReportValidationError"}) == "worker:ReportValidationError"
    assert first_failure({"status": "failed", "planner_status": "ready", "data_status": "failed",
                          "data_error": "metric_contract_insufficient"}) == "data:metric_contract_insufficient"
    assert first_failure({"status": "completed", "violations": ["outcome_correct"]}) == "answer:outcome_correct"
    assert wilson(36, 43) == (0.7, 0.919)
    print("scoreboard self-test passed")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        _self_test()
    elif "--persist-container" in sys.argv:
        try:
            _persist_in_container(json.load(sys.stdin))
        except Exception as error:  # noqa: BLE001 - never expose credentials through a traceback.
            emit("fatal", error_type=type(error).__name__)
            sys.exit(1)
    elif "--persist-from" in sys.argv:
        sys.exit(_persist_from_events(sys.argv[sys.argv.index("--persist-from") + 1]))
    elif "--container" in sys.argv:
        try:
            run_container(json.load(sys.stdin))
        except Exception as error:  # noqa: BLE001 - never expose credentials through a traceback.
            emit("fatal", error_type=type(error).__name__)
            sys.exit(1)
    else:
        sys.exit(main())
