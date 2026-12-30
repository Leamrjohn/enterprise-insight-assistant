"""Knowledge Agent whose model may search again before it answers.

Code runs the first search, so a question the first search already answers costs
no extra model round.  Company, documents and validity window are set by code on
every search; the model only writes the words to look for.  Citations are checked
against what was really retrieved, and the support check runs as on the fixed route.
"""

from __future__ import annotations

import json
from dataclasses import replace

from app.core.config.snapshot import runtime_settings
from app.core.exceptions import RetryableModelError
from app.core.gateway.base import ModelGateway
from app.core.gateway.factory import get_model_gateway
from app.core.redaction import redact_tool_error
from app.modules.analysis.agent_protocol import AgentInput, AgentOutput
from app.modules.analysis.tool_protocol import ToolOutput
from app.modules.knowledge.agent import (
    CONFIRMED_FACTS_DATA_NOTE,
    KnowledgeAgent,
    _ref,
    _shown_facts,
    ready_data,
)
from app.modules.knowledge.analysis_result import AnalysisCitation, QuotedCitation
from app.modules.knowledge.number_check import NumberCheck
from app.modules.runtime.prompts import PromptRegistry, get_prompt_registry, inside_tag
from app.modules.runtime.tool_guard import outcome_of_failure
from app.modules.runtime.tool_loop import (
    LoopLimits,
    ToolReply,
    ToolSpec,
    run_tool_loop,
)
from app.modules.runtime.tools.definition import ModelText, ToolDefinition
from app.modules.runtime.tools.direct import direct_tools
from app.modules.runtime.tools.errors import classify_failure_category
from pydantic import BaseModel, ConfigDict, Field

MAX_SEARCHES = 3
INSUFFICIENT_ANSWER = "无法回答：资料不足"


class SearchDocumentsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=300, description="要检索的中文关键词")


class SubmitAnswerArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str = Field(min_length=1, description="只基于资料的回答")
    citations: list[AnalysisCitation] = Field(
        min_length=1, description="支撑答案的 chunk_id"
    )


class SubmitQuotedAnswerArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str = Field(min_length=1, description="只基于资料的回答")
    citations: list[QuotedCitation] = Field(
        min_length=1, description="支撑答案的 chunk_id 和原文片段"
    )


class ReportNoEvidenceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=300)


KNOWLEDGE_TOOL_CATALOG_VERSION = "knowledge-tools/v1"
KNOWLEDGE_TOOLS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="search_documents",
        contract_version="search_documents/v1",
        input_model=SearchDocumentsArgs,
        kind="capability",
        backed_by="rag_search",
        model_text=ModelText(
            purpose="用另一组关键词再检索一次公司文档。范围和有效期由系统决定。",
            when_to_use="已有资料不足以回答，而且换一种说法可能找到时。",
            when_not_to_use="已有资料够回答时；不要重复相同的关键词。",
            example={"query": "退货 审批 流程"},
            common_errors=("把整段问题原样再搜一次",),
        ),
    ),
    ToolDefinition(
        name="submit_answer",
        contract_version="submit_answer/v1",
        input_model=SubmitAnswerArgs,
        kind="control",
        model_text=ModelText(
            purpose="提交基于资料的回答和它引用的 chunk_id，结束检索。",
            when_to_use="资料能支持回答时。",
            when_not_to_use="资料不足时，不要凭常识作答。",
            example={"answer": "退货需要主管审批。", "citations": [{"chunk_id": 123}]},
            common_errors=("引用了没有出现过的 chunk_id",),
        ),
    ),
    ToolDefinition(
        name="report_no_evidence",
        contract_version="report_no_evidence/v1",
        input_model=ReportNoEvidenceArgs,
        kind="control",
        model_text=ModelText(
            purpose="说明文档里找不到答案，结束检索。",
            when_to_use="换过关键词后资料仍然不足时。",
            when_not_to_use="资料已能回答问题的一部分时，应回答这一部分。",
            example={"reason": "文档没有提到库存周转天数"},
            common_errors=(),
        ),
    ),
)
# T3b-2: the model reads exactly what the definitions above declare.
KNOWLEDGE_TOOL_SPECS = [
    ToolSpec.from_definition(definition) for definition in KNOWLEDGE_TOOLS
]
# W2-4: with number placeholders on, an answer comes with the words it rests on.
QUOTED_TOOL_SPECS = [
    KNOWLEDGE_TOOL_SPECS[0],
    ToolSpec.from_definition(
        replace(
            KNOWLEDGE_TOOLS[1],
            contract_version="submit_answer/v2",
            input_model=SubmitQuotedAnswerArgs,
            model_text=ModelText(
                purpose="提交基于资料的回答，以及它引用的 chunk_id 和原文片段，结束检索。",
                example={
                    "answer": "退货需要主管审批。",
                    "citations": [{"chunk_id": 123, "quote": "退货须经主管审批"}],
                },
                when_to_use="资料能支持回答时。",
                when_not_to_use="资料不足时，不要凭常识作答。",
                common_errors=(
                    "引用了没有出现过的 chunk_id",
                    "quote 不是逐字照抄，或没有包含答案用到的数字",
                ),
            ),
        )
    ),
    KNOWLEDGE_TOOL_SPECS[2],
]
SYSTEM_PROMPT = PromptRegistry.load().text("knowledge.tool_system")


def _shown(evidence: dict) -> dict:
    """Only what answering needs: scores and internal fields stay on the server."""
    return {
        "chunk_id": evidence["chunk_id"],
        "document": evidence.get("document_name"),
        "page": evidence.get("page_number"),
        "effective_from": evidence.get("effective_from"),
        "effective_to": evidence.get("effective_to"),
        "applies_to": evidence.get("applies_to"),
        "content": evidence["content"],
    }


class _KnowledgeToolSession:
    def __init__(
        self, agent: ToolCallingKnowledgeAgent, input: AgentInput, gateway: ModelGateway
    ) -> None:
        self._agent = agent
        self._input = input
        self._gateway = gateway
        self.brief, self.facts = agent._retrieval_brief(input)
        self.parameters = agent._search_parameters(input)
        self.retrieved: dict[int, dict] = {}
        self.searches = 0
        self.seen_queries: set[str] = set()
        self.degraded = False
        self.unindexed: set[int] = set()
        self.switched_from: str | None = None
        self.attempts: dict = {}
        # Its passages are filled in when the answer comes.
        self.numbers: NumberCheck | None = agent._number_check(input, self.brief, [])
        self.final: AgentOutput | None = None
        self.failure: ToolOutput | None = None

    @property
    def handlers(self) -> dict:
        return {
            "search_documents": self.search_documents,
            "submit_answer": self.submit_answer,
            "report_no_evidence": self.report_no_evidence,
        }

    def search(self, query: str) -> ToolOutput:
        self.searches += 1
        self.seen_queries.add(query)
        result = self._agent._tools.call(
            "rag_search", {**self.parameters, "question": query}
        )
        if not result.success:
            self.failure = result
            return result
        data = result.data or {}
        self.degraded = self.degraded or bool(data.get("degraded"))
        self.unindexed.update(data.get("unindexed_document_ids") or [])
        self.switched_from = self.switched_from or data.get("switched_from")
        for evidence in data.get("evidences") or []:
            self.retrieved[evidence["chunk_id"]] = evidence
        return result

    def render(self, result: ToolOutput) -> dict:
        evidences = (result.data or {}).get("evidences") or []
        if not evidences:
            return {
                "status": "empty",
                "evidences": [],
                "note": "该条件下无数据（文档检索已成功执行，未命中相关片段，请勿用相同关键词重试）。",
            }
        return {"status": "ok", "evidences": [_shown(e) for e in evidences]}

    def search_documents(self, args: SearchDocumentsArgs) -> ToolReply:
        if self.searches >= MAX_SEARCHES:
            return ToolReply(
                {"error": "检索次数已用完，请基于已有资料回答或说明资料不足。"},
                "repairable",
                "search_limit_reached",
            )
        if args.query in self.seen_queries:
            return ToolReply(
                {"error": "这组关键词已经查过，请换一种说法或结束检索。"},
                "repairable",
                "search_repeated",
            )
        result = self.search(args.query)
        if not result.success:
            code = result.error_code or "rag_retrieval_failed"
            outcome = outcome_of_failure(result)
            category = classify_failure_category(code)
            return ToolReply(
                {
                    "status": "failed",
                    "error": redact_tool_error(result.error or "文档检索失败。"),
                    "error_code": code,
                    "retryable": False,
                    "failure_category": category,
                },
                outcome,
                code,
                status="failed",
                retryable=False,
                failure_category=category,
            )
        rendered = self.render(result)
        return ToolReply(
            rendered,
            status="empty" if rendered.get("status") == "empty" else "ok",
            retryable=False,
        )

    def submit_answer(
        self, args: SubmitAnswerArgs | SubmitQuotedAnswerArgs
    ) -> ToolReply:
        cited = [citation.chunk_id for citation in args.citations]
        unknown = sorted(set(cited) - set(self.retrieved))
        if unknown:
            return ToolReply(
                {"error": "这些 chunk_id 没有在检索结果里出现。", "unknown": unknown},
                "repairable",
                "citation_unknown",
            )
        if self.numbers is not None:
            self.numbers.contents = {
                chunk_id: evidence["content"]
                for chunk_id, evidence in self.retrieved.items()
            }
        self.final = self._agent._cited_output(
            input=self._input,
            gateway=self._gateway,
            answer=args.answer,
            cited_chunk_ids=cited,
            evidences=list(self.retrieved.values()),
            validity_window=self.parameters["validity_window"],
            brief=self.brief,
            attempts=self.attempts,
            numbers=self.numbers,
            quotes=[
                (citation.chunk_id, citation.quote)
                for citation in args.citations
                if isinstance(citation, QuotedCitation)
            ],
            search_complete=not (self.degraded or self.unindexed or self.failure),
        )
        return ToolReply({"accepted": True}, "finish")

    def report_no_evidence(self, _args: ReportNoEvidenceArgs) -> ToolReply:
        self.final = AgentOutput(
            success=True,
            answer=INSUFFICIENT_ANSWER,
            evidence=[],
            error_code="insufficient_evidence",
            attempts=self.attempts,
        )
        return ToolReply({"accepted": True}, "finish")


class ToolCallingKnowledgeAgent(KnowledgeAgent):
    """Same output contract as KnowledgeAgent, so the workflow cannot tell."""

    def __init__(self, *args, limits: LoopLimits | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        settings = runtime_settings()
        self._limits = limits or LoopLimits(
            max_rounds=settings.knowledge_tool_loop_max_rounds,
            max_tool_calls=settings.knowledge_tool_loop_max_tool_calls,
        )

    def _user_prompt(
        self, input: AgentInput, session: _KnowledgeToolSession, first: ToolOutput
    ) -> str:
        prompt = (
            f"<question>\n{inside_tag('question', input.question)}\n</question>\n"
            "系统已按问题检索一次，结果如下：\n"
            f"<search_result>\n{inside_tag('search_result', json.dumps(session.render(first), ensure_ascii=False))}\n"
            "</search_result>\n"
        )
        if session.brief.confirmed_fact_statements:
            prompt += (
                "<confirmed_data_facts>\n- "
                + inside_tag(
                    "confirmed_data_facts",
                    "\n- ".join(_shown_facts(session.brief, session.numbers)),
                )
                + f"\n</confirmed_data_facts>\n{CONFIRMED_FACTS_DATA_NOTE}"
            )
        return prompt

    def _answer_from_found(
        self, input: AgentInput, session: _KnowledgeToolSession
    ) -> AgentOutput | None:
        """#251: the fixed route's answer from what was found before a tool went
        down; None without a cited one, as the outage may be why."""
        if not session.retrieved:
            return None
        refs = [_ref(evidence) for evidence in session.retrieved.values()]
        data = ready_data(session.brief.question, refs, session.retrieved)
        output = self._search_and_answer(input, ToolOutput(success=True, data=data))
        if not output.evidence:
            return None
        output.attempts = {
            **session.attempts,
            **(output.attempts or {}),
            "search_interrupted": True,
        }
        return output

    def run(self, input: AgentInput) -> AgentOutput:
        if input.context.get("feedback"):
            return super().run(input)
        gateway = self._gateway or get_model_gateway()
        session = _KnowledgeToolSession(self, input, gateway)
        first = session.search(session.brief.question)
        if not first.success:
            return AgentOutput(
                success=False,
                error=first.error or "RAGTool failed",
                error_code=first.error_code,
            )
        # T11a: lookups listed in the node's toolset need no handler here.
        direct_specs, direct_handlers = direct_tools(self._tools)
        registry = get_prompt_registry()
        loop = run_tool_loop(
            gateway,
            system_prompt=registry.text("knowledge.tool_system")
            + (registry.text("knowledge.number_rule") if session.numbers else "")
            + (
                registry.text("knowledge.confirmed_facts_rule") if session.facts else ""
            ),
            user_prompt=self._user_prompt(input, session, first),
            specs=[
                *(QUOTED_TOOL_SPECS if session.numbers else KNOWLEDGE_TOOL_SPECS),
                *direct_specs,
            ],
            handlers={**session.handlers, **direct_handlers},
            limits=self._limits,
        )
        tool_loop = {
            "catalog_version": KNOWLEDGE_TOOL_CATALOG_VERSION,
            "stop_reason": loop.stop_reason,
            "rounds": loop.rounds,
            "searches": session.searches,
            "trace": loop.trace,
        }
        session.attempts["tool_loop"] = tool_loop
        if session.degraded:
            session.attempts["degraded"] = ["rerank"]
        if session.unindexed:
            session.attempts["unindexed_document_ids"] = sorted(session.unindexed)
        if session.switched_from:
            session.attempts["switched_from"] = session.switched_from
        if session.final is not None:
            return session.final
        if loop.stop_reason == "unavailable":
            answered = self._answer_from_found(input, session)
            if answered is not None:
                return answered
        if loop.stop_reason in ("denied", "exhausted", "unavailable"):
            failure = session.failure
            return AgentOutput(
                success=False,
                error=(failure.error if failure else None) or "文档检索未能完成。",
                error_code=failure.error_code if failure else loop.stop_reason,
                attempts=session.attempts,
            )
        if loop.stop_reason == "model_retryable_error":
            # W0-7 (antigravity #2002): the gateway already spent its retries;
            # the fixed route would hit it again at once.  The task retries.
            raise RetryableModelError("tool loop model call failed transiently")
        # Lost its way without an answer: the fixed route takes this question.
        output = super().run(input)
        output.attempts = {
            **(output.attempts or {}),
            "tool_loop": tool_loop,
            "switched_to_fixed": loop.stop_reason,
        }
        return output
