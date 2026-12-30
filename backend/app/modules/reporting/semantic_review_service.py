"""Model-backed semantic checks; they never grant permissions or execute SQL."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from time import sleep
from typing import Any, get_args

from app.core.config.snapshot import runtime_settings
from app.core.exceptions import StructuredOutputError
from app.core.gateway.base import ModelGateway
from app.core.gateway.factory import get_model_gateway
from app.core.tokenizer import count_tokens
from app.modules.analysis.catalog.entity_values import (
    planner_entity_instruction,
    resolve_entity_values,
)
from app.modules.analysis.catalog.schema_selection import (
    narrow_catalog,
    select_tables,
)
from app.modules.analysis.catalog.semantic_catalog import FILTER_VALUE_DEFINITIONS
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.query_contract import ClarificationSlot
from app.modules.analysis.data.sql_candidate import SQLCandidate
from app.modules.analysis.data.sql_generation import metric_contract_lines
from app.modules.analysis.planner.planner_decision import PlannerDecision
from app.modules.knowledge.rag.support import split_sentences
from app.modules.reporting.inference import InferenceDraft
from app.modules.reporting.placeholders import Figures
from app.modules.reporting.qualification import with_numbered_sentences
from app.modules.reporting.schemas import FinalAnalysisReport
from app.modules.reporting.semantic_review import (
    EvidenceSemanticReview,
    SQLSemanticReview,
)
from app.modules.reporting.suspicions import tables_read
from app.modules.runtime.context.engine import (
    ContextBudgetExceeded,
    ContextPolicy,
    build_context,
    require_fit,
)
from app.modules.runtime.context.manifest import ContextManifest
from app.modules.runtime.context.policies.review import (
    REVIEW_PLAN,
    REVIEW_SQL,
    WRITE_INFERENCES,
)
from app.modules.runtime.context_budget import (
    EVIDENCE_REVIEW,
    EVIDENCE_REVIEW_V2,
    assemble,
    first_facts,
)
from app.modules.runtime.model_governance import model_context_scope
from app.modules.runtime.prompts import PromptRegistry, get_prompt_registry
from pydantic import ValidationError

logger = logging.getLogger(__name__)

_STATIC_PROMPTS = PromptRegistry.load()

# Not the 0280 in CUST-0280: that names something, it is not a value to compare.
_NUMBER = re.compile(r"(?<![A-Za-z0-9-])\d+(?:\.\d+)?")
_OTHER_TABLES_NOTE = _STATIC_PROMPTS.text("review.other_tables_note")
_PLAN_NULLABLE_FIELDS = (
    "route",
    "clarification_question",
    "response_message",
    "resolved_question",
)
_MAX_CLARIFICATION_EXAMPLES = 3
_REVIEW_HISTORY_TOKENS = 800
_REVIEW_STATEMENT_CHARS = 200
# W2-0: the check that marks such results runs in code, after this review.
_UNREGISTERED_METRIC_NOTE = _STATIC_PROMPTS.text("review.sql_unregistered_metric_note")
_REVIEW_HISTORY_NOTE = _STATIC_PROMPTS.text("review.plan_history_note")
_REVIEW_TODAY_NOTE = _STATIC_PROMPTS.render("review.plan_today_note", today="{today}")
_REVIEW_UNCLEAR_NOTE = _STATIC_PROMPTS.text("review.plan_unclear_note")
# Decides only who reads the note below; the model still picks the route.
_MENTIONS_DOCUMENTS = re.compile(
    r"资料|文档|文件|报告|简报|复盘|备忘录|纪要|制度|政策"
    r"|(?:会议|访谈|跟进|沟通|CRM)记录|分析[里中]",
    re.IGNORECASE,
)
_REVIEW_DOCUMENT_NOTE = _STATIC_PROMPTS.text("review.plan_document_note")


def _review_history(
    conversation_context: dict | None,
    *,
    summary: list[str] | None = None,
    assumptions: list[dict] | None = None,
) -> dict[str, Any]:
    """What the user said earlier, short enough for plan review; {} if nothing.

    The oldest statements go first when it does not fit: losing an old request
    only risks a needless question, losing the one that replaced it would make
    the review restore a scope the user had changed.
    """
    context = conversation_context or {}
    state = context.get("conversation_state") or {}
    subject = {k: v for k, v in (state.get("subject") or {}).items() if v}
    kept_state = {
        name: value
        for name, value in (
            ("constraints", state.get("constraints")),
            ("subject", subject),
        )
        if value
    }
    history: dict[str, Any] = {"conversation_state": kept_state} if kept_state else {}
    # N-15: what the summary kept and the period the system assumed are part of
    # what the plan was written from, so review must not treat them as unsaid.
    if summary:
        history["summary"] = list(summary)
    assumed = [a["message"] for a in assumptions or [] if a.get("message")]
    if assumed:
        history["time_assumption"] = assumed
    initial_question = context.get("initial_user_question")
    initial = (
        [initial_question["content"]]
        if isinstance(initial_question, dict)
        and isinstance(initial_question.get("content"), str)
        and initial_question["content"].strip()
        else []
    )
    initial_id = (
        initial_question.get("id")
        if initial and isinstance(initial_question, dict)
        else None
    )
    # Standing constraints are all older than the messages; both run oldest first.
    statements = (
        initial
        + [
            c["content"]
            for c in context.get("standing_constraints") or []
            if initial_id is None or c.get("id") != initial_id
        ]
        + [m["content"] for m in context.get("messages") or [] if m["role"] == "user"]
    )
    kept: list[str] = []
    for statement in reversed(statements):
        candidate = [statement[:_REVIEW_STATEMENT_CHARS], *kept]
        text = json.dumps({**history, "user_statements": candidate}, ensure_ascii=False)
        if count_tokens(text) > _REVIEW_HISTORY_TOKENS:
            break
        kept = candidate
    if kept:
        history["user_statements"] = kept
    return history


def _catalog_payload(
    catalog: SnapshotCatalog | None, shown: set[str] | None = None
) -> dict[str, Any]:
    if catalog is None:
        return {"tables": {}, "joins": []}
    visible = narrow_catalog(catalog, shown or set())
    payload: dict[str, Any] = {
        "tables": {
            table: sorted(columns)
            for table, columns in sorted((visible or catalog).tables.items())
        },
        "joins": [list(join) for join in sorted((visible or catalog).joins)],
    }
    if visible is not None:
        payload["other_tables"] = sorted(set(catalog.tables) - set(visible.tables))
    return payload


def _filter_values(
    catalog: SnapshotCatalog | None, shown: set[str] | None
) -> dict[str, Any]:
    if catalog is None:
        return {}
    visible = narrow_catalog(catalog, shown or set()) or catalog
    return {
        field: values
        for field, values in FILTER_VALUE_DEFINITIONS.items()
        if field.split(".", 1)[1]
        in visible.tables.get(field.split(".", 1)[0], frozenset())
    }


def _complete_plan_output(raw_output: str) -> str:
    """An omitted nullable field means null; PlannerDecision still checks the rest."""
    try:
        payload = json.loads(raw_output)
    except json.JSONDecodeError:
        return raw_output
    if not isinstance(payload, dict):
        return raw_output
    for field in _PLAN_NULLABLE_FIELDS:
        payload.setdefault(field, None)
    clarification = payload.get("clarification")
    if isinstance(clarification, dict) and isinstance(
        clarification.get("examples"), list
    ):
        clarification["examples"] = clarification["examples"][
            :_MAX_CLARIFICATION_EXAMPLES
        ]
    return json.dumps(payload, ensure_ascii=False)


def _numbers(text: str) -> set[str]:
    return set(_NUMBER.findall(text.replace(",", "")))


def _credible_memory_flags(
    review: EvidenceSemanticReview,
    memories_used: list[dict[str, Any]] | None,
    data_result: dict[str, Any],
    knowledge_result: dict[str, Any],
) -> list[Any]:
    """Code's last word on the model's suspicions, since a prompt cannot promise.

    Nothing found contradicts nothing, and a memory whose every number is in this
    result agrees with it.  A memory without numbers stays the model's call, and
    one the model was not shown is not suspected.
    """
    if not memories_used:
        return []
    items = data_result.get("evidence") or []
    rows = [row for item in items for row in item.get("rows") or []]
    chunks = [e.get("content", "") for e in knowledge_result.get("evidences") or []]
    if not rows and not chunks:
        return []
    found = _numbers(
        json.dumps(rows, ensure_ascii=False, default=str) + " ".join(chunks)
    )
    statements = {
        memory.get("memory_id"): " ".join(
            str(fact.get("statement", ""))
            for fact in (memory.get("content") or {}).get("confirmed_facts") or []
        )
        for memory in memories_used
    }
    credible = []
    for flag in review.contradicted_memories:
        numbers = _numbers(statements.get(flag.memory_id, ""))
        if numbers and numbers <= found:
            continue
        credible.append(flag)
    return credible


def _review_context(
    policy: ContextPolicy, system_prompt: str, payload: dict[str, Any]
) -> tuple[dict[str, Any], ContextManifest | None]:
    """The payload to send and the manifest the ledger records with it (C5).

    off: as given, no manifest.  shadow: as given, the manifest marked
    ":shadow".  enforce: what the engine kept, or ContextBudgetExceeded.
    """
    mode = runtime_settings().context_review_mode
    if mode == "off":
        return payload, None
    build = build_context(
        policy,
        {
            "system": system_prompt,
            **payload,
        },
    )
    if mode == "shadow":
        return payload, replace(build.manifest, policy=f"{policy.version}:shadow")
    kept = require_fit(build)
    return {name: kept[name] for name in payload if name in kept}, build.manifest


def _evidence_context(
    system_prompt: str, sections: dict[str, Any]
) -> tuple[dict[str, Any], ContextManifest | None]:
    """The evidence review's payload and the manifest recorded with it (C5d).

    off: evidence_review/1.1 as before.  shadow: /1.1 is still sent; the manifest
    is /2.1, which also counts the system prompt, marked ":shadow".  enforce: /2.1
    is sent, or ContextBudgetExceeded.
    """
    mode = runtime_settings().context_review_mode
    payload, decision = assemble(EVIDENCE_REVIEW, sections)
    if mode == "off":
        return payload, decision.manifest
    build = build_context(
        EVIDENCE_REVIEW_V2,
        {
            "system": system_prompt,
            **sections,
        },
    )
    if mode == "shadow":
        return payload, replace(
            build.manifest, policy=f"{EVIDENCE_REVIEW_V2.version}:shadow"
        )
    kept = require_fit(build)
    return {name: kept[name] for name in kept if name != "system"}, build.manifest


class SemanticReviewService:
    """Use a model as a semantic critic over already-scoped inputs."""

    def __init__(
        self,
        gateway: ModelGateway | None = None,
        *,
        sleeper=sleep,
    ) -> None:
        self._gateway = gateway or get_model_gateway()
        self._sleeper = sleeper
        self.model_attempts = 0

    def review_plan(
        self,
        *,
        question: str,
        proposed_plan: dict[str, Any],
        catalog: SnapshotCatalog | None,
        conversation_context: dict | None = None,
        history_summary: list[str] | None = None,
        assumptions: list[dict] | None = None,
    ) -> PlannerDecision:
        resolved_question = proposed_plan.get("resolved_question") or ""
        mentions_documents = _MENTIONS_DOCUMENTS.search(
            f"{question}\n{resolved_question}"
        )
        registry = get_prompt_registry()
        system_prompt = registry.render(
            "review.plan_system",
            clarification_slots="|".join(get_args(ClarificationSlot)),
            # Shown to every question, this note made unrelated ones ask back.
            document_note=(
                registry.text("review.plan_document_note") if mentions_documents else ""
            ),
            other_tables_note=registry.text("review.other_tables_note"),
        )
        # Only with history, so every other review stays exactly as it was.
        history = _review_history(
            conversation_context, summary=history_summary, assumptions=assumptions
        )
        texts = [question]
        if history:
            system_prompt = (
                f"{system_prompt}\n{registry.text('review.plan_history_note')}"
            )
            # "那 8 月呢？" names no table; the question the plan resolved does.
            texts.append(resolved_question)
        if today := (conversation_context or {}).get("business_today"):
            system_prompt += registry.render("review.plan_today_note", today=str(today))
        if proposed_plan.get("unclear_part"):
            system_prompt += registry.text("review.plan_unclear_note")
        if not (grounding := resolve_entity_values(catalog, question)).is_empty:
            system_prompt += planner_entity_instruction(grounding)
        shown = select_tables(catalog, texts) if catalog is not None else set()
        payload = {
            "question": question,
            **({"conversation_history": history} if history else {}),
            "proposed_plan": proposed_plan,
            "current_scope": "仅当前登录公司的已授权数据源和文档",
            "schema_snapshot": _catalog_payload(catalog, shown),
            # Plan review only routes; SQL review still gets the full contracts.
            "registered_metrics": metric_contract_lines(
                catalog,
                brief=True,
                question=f"{question}\n{resolved_question}",
            ),
            "filter_value_definitions": _filter_values(catalog, shown),
        }
        reviewed_plan = self._review_plan_once(system_prompt, payload, proposed_plan)
        if (
            reviewed_plan.action == "needs_clarification"
            and proposed_plan.get("action") == "analyze"
            and "other_tables" in payload["schema_snapshot"]
        ):
            # "Cannot be supported" must not come from a narrowed view.
            payload["schema_snapshot"] = _catalog_payload(catalog)
            payload["filter_value_definitions"] = _filter_values(catalog, None)
            reviewed_plan = self._review_plan_once(
                system_prompt, payload, proposed_plan
            )
        if (
            reviewed_plan.action == "analyze"
            and proposed_plan.get("action") == "analyze"
        ):
            original_plan = PlannerDecision.model_validate(proposed_plan)
            preserved: dict[str, Any] = {}
            # Not across a route change: its capabilities were for the old route.
            if (
                reviewed_plan.intent is None
                and original_plan.intent is not None
                and reviewed_plan.route == original_plan.route
            ):
                preserved["intent"] = original_plan.intent
            if (
                reviewed_plan.evaluation_scope is None
                and original_plan.evaluation_scope is not None
            ):
                preserved["evaluation_scope"] = original_plan.evaluation_scope
            if (
                reviewed_plan.requested_output_mode == "auto"
                and original_plan.requested_output_mode != "auto"
            ):
                preserved["requested_output_mode"] = original_plan.requested_output_mode
            if (
                reviewed_plan.analysis_depth == "point"
                and original_plan.analysis_depth != "point"
            ):
                preserved["analysis_depth"] = original_plan.analysis_depth
            if preserved:
                return reviewed_plan.model_copy(update=preserved)
        return reviewed_plan

    def _review_plan_once(
        self,
        system_prompt: str,
        payload: dict[str, Any],
        proposed_plan: dict[str, Any],
    ) -> PlannerDecision:
        payload, manifest = _review_context(REVIEW_PLAN, system_prompt, payload)
        with model_context_scope(manifest):
            raw_output = self._chat(system_prompt=system_prompt, payload=payload)
            preserved_plan = self._preserved_plan_from_review(raw_output, proposed_plan)
            if preserved_plan is not None:
                return preserved_plan
            return self._parse_with_repair(
                PlannerDecision,
                raw_output,
                "Planner 语义复核结果不符合 JSON 契约",
                system_prompt,
                payload,
                normalize=_complete_plan_output,
            )

    @staticmethod
    def _preserved_plan_from_review(
        raw_output: str,
        proposed_plan: dict[str, Any],
    ) -> PlannerDecision | None:
        """Accept common critic vocabulary as an explicit keep-plan decision."""
        try:
            payload = json.loads(raw_output)
        except json.JSONDecodeError:
            return None
        action = payload.get("action") if isinstance(payload, dict) else None
        if isinstance(action, str) and action.lower() in {"accept", "keep", "proceed"}:
            return PlannerDecision.model_validate(proposed_plan)
        return None

    def review_sql(
        self,
        *,
        question: str,
        plan: dict[str, Any],
        candidate: SQLCandidate,
        catalog: SnapshotCatalog | None,
    ) -> SQLSemanticReview:
        registry = get_prompt_registry()
        system_prompt = registry.render(
            "review.sql_system",
            other_tables_note=registry.text("review.other_tables_note"),
        )
        if runtime_settings().metric_gate_relaxed_enabled:
            system_prompt = f"{system_prompt}\n{registry.text('review.sql_unregistered_metric_note')}"
        used = tables_read([candidate.sql])
        shown = (
            select_tables(catalog, [question]) | used
            if catalog is not None and used is not None
            else set()
        )
        payload = {
            "question": question,
            "plan": plan,
            "candidate": candidate.model_dump(),
            "schema_snapshot": _catalog_payload(catalog, shown),
            "registered_metrics": metric_contract_lines(catalog, question=question),
            "filter_value_definitions": _filter_values(catalog, shown),
        }
        review = self._review_sql_once(system_prompt, payload)
        if (
            review.decision == "insufficient_schema"
            and "other_tables" in payload["schema_snapshot"]
        ):
            # "Not enough schema" must not come from a narrowed view.
            payload["schema_snapshot"] = _catalog_payload(catalog)
            payload["filter_value_definitions"] = _filter_values(catalog, None)
            review = self._review_sql_once(system_prompt, payload)
        return review

    def _review_sql_once(
        self, system_prompt: str, payload: dict[str, Any]
    ) -> SQLSemanticReview:
        payload, manifest = _review_context(REVIEW_SQL, system_prompt, payload)
        with model_context_scope(manifest):
            raw_output = self._chat(system_prompt=system_prompt, payload=payload)
            return self._parse_with_repair(
                SQLSemanticReview,
                raw_output,
                "SQL 语义复核结果不符合 JSON 契约",
                system_prompt,
                payload,
            )

    def write_inferences(
        self,
        *,
        question: str,
        report: FinalAnalysisReport,
        document_answer: str,
        figures: Figures | None = None,
    ) -> InferenceDraft:
        """Propose causes and open questions; nothing here is trusted yet.

        One try: the report stands without them, and the review needs the calls.
        """
        system_prompt = get_prompt_registry().text("review.inference_system")
        shown = figures.shown if figures is not None else {}
        if figures is not None:
            system_prompt += get_prompt_registry().text("review.inference_number_rule")
        payload, manifest = _review_context(
            WRITE_INFERENCES,
            system_prompt,
            {
                "question": question,
                "facts": [
                    {
                        "id": fact.fact_id,
                        "statement": shown.get(fact.fact_id, fact.statement),
                    }
                    for fact in report.confirmed_facts
                ],
                "passages": [
                    {"chunk_id": citation.chunk_id, "text": citation.excerpt}
                    for citation in report.document_citations
                ],
                "document_answer": document_answer,
            },
        )
        with model_context_scope(manifest):
            raw_output = self._chat(system_prompt=system_prompt, payload=payload)
        try:
            return InferenceDraft.model_validate_json(raw_output)
        except ValidationError as error:
            raise StructuredOutputError("推断不符合 JSON 契约") from error

    def review_evidence(
        self,
        *,
        question: str,
        plan: dict[str, Any],
        data_result: dict[str, Any],
        knowledge_result: dict[str, Any],
        report: dict[str, Any],
        memories_used: list[dict[str, Any]] | None = None,
        inferences: list[dict[str, Any]] | None = None,
    ) -> EvidenceSemanticReview:
        if knowledge_result.get("evidences"):
            # Provenance is for readers and code checks; the model's input and its
            # token budget stay as they were.
            knowledge_result = {
                **knowledge_result,
                "evidences": [
                    {key: value for key, value in item.items() if key != "source"}
                    for item in knowledge_result["evidences"]
                ],
            }
        if {"searched", "points"} & (knowledge_result.get("attempts") or {}).keys():
            # Issue #276: names and hashes for the asker and for audits only.
            # #299: which point a sentence answers, for the coverage rows.
            knowledge_result = {
                **knowledge_result,
                "attempts": {
                    key: value
                    for key, value in knowledge_result["attempts"].items()
                    if key not in ("searched", "points")
                },
            }
        # W2-3: the rows are in data_result; repeating all the stated ones here would
        # get the document text shortened first.
        report = {
            **report,
            "confirmed_facts": first_facts(report.get("confirmed_facts") or []),
        }
        registry = get_prompt_registry()
        sentence_refs = runtime_settings().review_qualification_mode == "sentence_ref"
        qualification_rule = (
            registry.text("review.evidence_qualification_ref_rule")
            if sentence_refs
            else registry.text("review.evidence_qualification_text_rule")
        )
        qualification_json = (
            '"document_qualification_refs":["S编号"]'
            if sentence_refs
            else '"document_qualifications":[{"statement":"...","citation_chunk_ids":[1]}]'
        )
        if sentence_refs:
            knowledge_result = {
                **knowledge_result,
                "evidences": with_numbered_sentences(
                    knowledge_result.get("evidences") or []
                ),
            }
        answer = knowledge_result.get("answer")
        if isinstance(answer, str) and answer.strip():
            # A1: number the answer sentences so the review can name the ones
            # the data contradicts (the same split the composer uses).
            knowledge_result = {
                **knowledge_result,
                "answer_sentences": [
                    {"ref": f"A{index}", "text": text}
                    for index, text in enumerate(split_sentences(answer), start=1)
                ],
            }
        system_prompt = get_prompt_registry().render(
            "review.evidence_system",
            qualification_rule=qualification_rule,
            qualification_json=qualification_json,
        )
        sections = {
            "question": question,
            "plan": plan,
            "data_result": data_result,
            "knowledge_result": knowledge_result,
            "deterministic_report": report,
        }
        evidence_prompt = system_prompt
        payload, manifest = _evidence_context(system_prompt, sections)
        # In the order the review reads them.
        extras = {
            "memories_used": (memories_used, "review.evidence_memory_rule"),
            "inferences": (inferences, "review.evidence_inference_rule"),
        }
        shown: set[str] = set()
        # Sent only when they take no room from the evidence: a review that sees
        # less of it, or none, would cost the answer itself.  Inferences go first:
        # they reach the answer, a doubted memory only reaches its audit log.
        for name in ("inferences", "memories_used"):
            if not extras[name][0]:
                continue
            tried = [key for key in extras if key in shown | {name}]
            prompt = evidence_prompt + "".join(
                get_prompt_registry().text(extras[key][1]) for key in tried
            )
            try:
                extended, extended_manifest = _evidence_context(
                    prompt, {**sections, **{key: extras[key][0] for key in tried}}
                )
            except ContextBudgetExceeded:
                extended, extended_manifest = {}, None
            # Inferences already let in count as well: memories may not touch them.
            if {k: v for k, v in extended.items() if k != name} == payload:
                shown.add(name)
                system_prompt, payload, manifest = prompt, extended, extended_manifest
            else:
                logger.info("Left out of the evidence review: %s", name)
        # C3: the first call and any repair record what the policy did.
        with model_context_scope(manifest):
            raw_output = self._chat(system_prompt=system_prompt, payload=payload)
            review = self._parse_with_repair(
                EvidenceSemanticReview,
                raw_output,
                "证据语义复核结果不符合 JSON 契约",
                system_prompt,
                payload,
            )
        return review.model_copy(
            update={
                "contradicted_memories": _credible_memory_flags(
                    review,
                    memories_used if "memories_used" in shown else None,
                    data_result,
                    knowledge_result,
                )
            }
        )

    def _parse_with_repair(
        self,
        model,
        raw_output: str,
        error_message: str,
        system_prompt: str,
        payload: dict[str, Any],
        normalize=lambda output: output,
    ):
        try:
            return model.model_validate_json(normalize(raw_output))
        except ValidationError:
            suffix = get_prompt_registry().text("review.json_repair_suffix")
            repaired_output = self._chat(
                system_prompt=f"{system_prompt}{suffix}",
                payload=payload,
            )
            try:
                return model.model_validate_json(normalize(repaired_output))
            except ValidationError as error:
                raise StructuredOutputError(error_message) from error

    def _chat(self, *, system_prompt: str, payload: dict[str, Any]) -> str:
        # P1a / S08-F04: transient provider retries belong to the gateway.
        self.model_attempts += 1
        return self._gateway.chat(
            prompt=json.dumps(payload, ensure_ascii=False),
            system_prompt=system_prompt,
            json_mode=True,
        )
