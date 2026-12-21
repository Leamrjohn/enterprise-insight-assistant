"""W0-7: a transient model error in the action loop is retried, not swallowed;
evidence already collected is still kept."""

import pytest
from app.core.exceptions import PermanentModelError, RetryableModelError
from app.modules.analysis.action_loop import ActionLoopAgent
from app.modules.analysis.tool_protocol import ToolOutput, Toolset
from tests.unit.workflow.test_p2a_action_loop import (
    CATALOG,
    ToolCall,
    ToolChatResponse,
    _FakeTool,
    _ScriptedGateway,
    _sql_args,
)


def _run(responses, *tools):
    agent = ActionLoopAgent(
        tools=Toolset.of(*tools),
        snapshot_catalog=CATALOG,
        gateway=_ScriptedGateway(responses),
        sleep=lambda _s: None,
    )
    return agent.run(
        question="查询销售额",
        user_id=7,
        company_id=3,
        document_ids=[],
        document_titles=[],
        semantic_review_enabled=False,
    )


def test_a_transient_error_with_nothing_collected_goes_to_the_worker_retry():
    with pytest.raises(RetryableModelError):
        _run([RetryableModelError("provider timeout")])


def test_a_permanent_error_still_ends_the_loop():
    outcome = _run([PermanentModelError("bad request")])
    assert outcome.kind == "terminal"


def test_a_transient_error_after_evidence_keeps_the_evidence():
    sql = _FakeTool(
        "sql_query",
        lambda _p: ToolOutput(
            success=True, data={"columns": ["销售额"], "rows": [[1]]}
        ),
    )
    outcome = _run(
        [
            ToolChatResponse(None, (ToolCall("c1", "run_sql", _sql_args()),)),
            RetryableModelError("provider timeout"),
        ],
        sql,
    )
    assert outcome.kind == "analysis" and outcome.data_evidences
