"""T3b: which tools each node may use, and the only place tool objects are built.

Adding a read-only tool to a node takes four edits and none in nodes/ or the
agents: declare it in runtime/tools/catalog.py, implement it, give it an
output model and to_evidence, and list its name in NODE_TOOLSETS below with a
factory in TOOL_FACTORIES.  T11a: declared with model_text, the node's model
calls it by name (runtime/tools/direct.py); without, only the agent calls it.

T3b-2: the capability and control tools a model calls are declared next to the
agents that handle them; tool_catalog() puts them and the runtime tools into
one registry, so every declaration passes the same startup rules.
"""

from collections.abc import Callable, Mapping
from functools import lru_cache

from app.core.config.snapshot import runtime_settings
from app.modules.analysis.action_loop import ACTION_LOOP_TOOLS
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_tool import SQLTool
from app.modules.analysis.data.tool_agent import DATA_TOOLS
from app.modules.analysis.planner.tool_agent import PLANNER_TOOLS
from app.modules.analysis.tool_protocol import Tool, ToolInput, ToolOutput, Toolset
from app.modules.knowledge.tool import RAGTool
from app.modules.knowledge.tool_agent import KNOWLEDGE_TOOLS
from app.modules.runtime.tools import catalog
from app.modules.runtime.tools.registry import ToolRegistry
from app.modules.workflow.orchestration.state import WorkflowState

NODE_TOOLSETS: Mapping[str, tuple[str, ...]] = {
    "data": (
        "sql_query",
        "template_query",
        "metric_lookup",
        "dimension_list",
        "data_freshness",
        "data_watermark",
        "data_flag_suspect",
        "propose_data_fix",
    ),
    "knowledge": (
        "rag_search",
        "doc_list",
        "doc_read",
        "doc_version_diff",
        "memory_search",
        "report_search",
        "report_export",
    ),
    # T11b: listed now; the planner's model can call them once it has a tool loop.
    "planner": (
        "memory_search",
        "report_search",
        "report_export",
        "report_save",
        "feedback_submit",
        "doc_ingest",
        "doc_update",
        "doc_retire",
        "doc_reindex",
        "memory_write",
        "memory_forget",
        "core_memory_edit",
    ),
    # P2a: cross-source action-observation loop (every call still passes ToolRuntime).
    "action_loop": (
        "sql_query",
        "template_query",
        "metric_lookup",
        "dimension_list",
        "data_freshness",
        "data_watermark",
        "data_flag_suspect",
        "rag_search",
        "doc_list",
        "doc_read",
        "doc_version_diff",
        "memory_search",
        "report_search",
    ),
}

# None: the tool cannot run for this task, so the node's model is not offered it.
ToolFactory = Callable[[WorkflowState], Tool | None]


def model_tools_enabled(company_id: int | None) -> bool:
    """Off by default; the allowlist lets one company try it before anyone else."""
    settings = runtime_settings()
    if settings.model_tool_mode == "all":
        return True
    return (
        settings.model_tool_mode == "allowlist"
        and company_id in settings.model_tool_company_ids
    )


def action_loop_enabled(company_id: int | None) -> bool:
    """P2a rollout switch; allowlist checks ONLY the server-authenticated company_id."""
    settings = runtime_settings()
    if settings.action_loop_mode == "all":
        return True
    return (
        settings.action_loop_mode == "allowlist"
        and isinstance(company_id, int)
        and company_id in settings.action_loop_company_ids
    )


def _sql_query(state: WorkflowState) -> Tool:
    data_source = state.get("business_data_source")
    snapshot_data = state.get("schema_catalog")
    if data_source is None or snapshot_data is None:
        return SQLTool()
    # T6: the runtime's breakers guard every route, so the tool is returned bare.
    return SQLTool(
        data_source=data_source,
        snapshot_catalog=SnapshotCatalog.from_snapshot(snapshot_data),
    )


def _rag_search(state: WorkflowState) -> Tool:
    # M2b: with the tool service on, the runtime sends rag_search there and this
    # object only names the tool; with it off, the worker runs it in process.
    if state.get("tool_runtime") is None or not model_tools_enabled(
        state.get("company_id")
    ):
        return RAGTool()
    return RAGTool(degrade_on_rerank_failure=True)


class _ServiceOnly(Tool):
    """T11a: names a tool that runs only on the tool service; never runs here."""

    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"agent-tools: {self._name}"

    def execute(self, input: ToolInput) -> ToolOutput:
        return ToolOutput(
            success=False,
            error="工具服务不可用。",
            error_code="mcp_transport_unavailable",
        )


def _service_only(name: str) -> ToolFactory:
    def build(state: WorkflowState) -> Tool | None:
        # Without the runtime the call would never reach the service.
        if state.get("tool_runtime") is None or not (
            runtime_settings().tool_service_enabled
        ):
            return None
        return _ServiceOnly(name)

    return build


class _WriteOnly(Tool):
    """T11c: a write tool; ToolRuntime stores a proposal and never calls execute."""

    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"write tool {self._name}"

    def execute(self, input: ToolInput) -> ToolOutput:
        raise RuntimeError("write tools run only through ToolRuntime")


def _write_only(name: str) -> ToolFactory:
    def build(state: WorkflowState) -> Tool | None:
        # Without the runtime nothing would record the proposal.
        return _WriteOnly(name) if state.get("tool_runtime") is not None else None

    return build


TOOL_FACTORIES: Mapping[str, ToolFactory] = {
    "sql_query": _sql_query,
    "template_query": _service_only("template_query"),
    "rag_search": _rag_search,
    "metric_lookup": _service_only("metric_lookup"),
    "dimension_list": _service_only("dimension_list"),
    "data_freshness": _service_only("data_freshness"),
    "data_watermark": _service_only("data_watermark"),
    "doc_list": _service_only("doc_list"),
    "doc_read": _service_only("doc_read"),
    "doc_version_diff": _service_only("doc_version_diff"),
    "memory_search": _service_only("memory_search"),
    "report_search": _service_only("report_search"),
    "report_export": _service_only("report_export"),
    "report_save": _write_only("report_save"),
    "feedback_submit": _write_only("feedback_submit"),
    "doc_ingest": _write_only("doc_ingest"),
    "doc_update": _write_only("doc_update"),
    "doc_retire": _write_only("doc_retire"),
    "doc_reindex": _write_only("doc_reindex"),
    "memory_write": _write_only("memory_write"),
    "memory_forget": _write_only("memory_forget"),
    "core_memory_edit": _write_only("core_memory_edit"),
    "data_flag_suspect": _write_only("data_flag_suspect"),
    "propose_data_fix": _write_only("propose_data_fix"),
}


@lru_cache(maxsize=1)
def tool_catalog() -> ToolRegistry:
    """Every declared tool, runtime and model-facing alike; a bad one fails here."""
    return ToolRegistry(
        (
            *catalog.TOOLS,
            *DATA_TOOLS,
            *KNOWLEDGE_TOOLS,
            *PLANNER_TOOLS,
            *ACTION_LOOP_TOOLS,
        )
    )


def build_toolset(node: str, state: WorkflowState) -> Toolset:
    """Build the node's tools; with a runtime, every call goes through its gateway."""
    tool_catalog()  # the first task refuses to run on a broken declaration
    runtime = state.get("tool_runtime")
    built = (TOOL_FACTORIES[name](state) for name in NODE_TOOLSETS[node])
    tools = [tool for tool in built if tool is not None]
    if runtime is not None:
        tools = [runtime.wrap(tool) for tool in tools]
    return Toolset.of(*tools)
