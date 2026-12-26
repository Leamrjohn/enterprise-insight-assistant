"""W3-8: the report says how far the business data reached, and a continued task
says whether that data changed since an earlier attempt read it."""

import json
from datetime import date
from types import SimpleNamespace

import app.modules.workflow.tasks as analysis_tasks
import pytest
from app.modules.analysis.agent_protocol import AgentOutput
from app.modules.analysis.catalog.semantic_catalog import TIME_COLUMNS
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_validator import validate_sql
from app.modules.analysis.metrics.metric_catalog import METRIC_DEFINITIONS
from app.modules.analysis.tool_protocol import Tool, ToolOutput, Toolset
from app.modules.reporting.schemas import WATERMARK_CODES, has_gaps
from app.modules.runtime.tool_runtime import ToolRuntime
from app.modules.runtime.tools.registry import default_registry
from app.modules.workflow.orchestration import nodes
from app.modules.workflow.orchestration.watermark import (
    dated_tables,
    task_watermark,
    watermark_limitations,
)
from app.tool_service import lookups
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.exc import OperationalError

ORDERS = {"latest": "2025-12-26", "rows": 10}
SOLD = {"evidence": [{"sql": "SELECT SUM(o.total_amount) FROM sales_orders AS o"}]}


def _codes(notes):
    return [note["code"] for note in notes]


# --- the declared time columns and the tool ----------------------------------------


def test_time_columns_agree_with_the_metrics():
    dated = {f"{table}.{column}" for table, (column, _) in TIME_COLUMNS.items()}

    assert {metric.time_column for metric in METRIC_DEFINITIONS.values()} <= dated


def test_the_model_is_never_offered_the_tool():
    assert default_registry().get("data_watermark").model_text is None


# refunds have no open date column, tickets are not in this company's snapshot
CATALOG = SnapshotCatalog(
    tables={
        "sales_orders": frozenset({"id", "order_date"}),
        "payments": frozenset({"id", "payment_date"}),
        "monthly_budgets": frozenset({"id", "month"}),
        "returns": frozenset({"id"}),
        "customers": frozenset({"id"}),
    },
    joins=frozenset(),
    hidden_columns={"returns": frozenset({"return_date"})},
)


@pytest.fixture
def read(monkeypatch):
    """Run the tool; ``answers`` maps a table to its row or the error it raises."""

    def run(answers):
        ran = []

        def execute(sql, allowed_tables, **kwargs):
            validate_sql(sql, allowed_tables, catalog=kwargs["catalog"])
            table = sql.rsplit(" ", 1)[1]
            ran.append((table, kwargs["timeout_ms"]))
            answer = answers[table]
            if isinstance(answer, Exception):
                raise answer
            return ["latest", "row_count"], [answer]

        monkeypatch.setattr(
            "app.modules.analysis.data.sql_tool.execute_readonly_sql", execute
        )
        return lookups.data_watermark(object(), CATALOG)({}), ran

    return run


def test_the_tool_reads_every_dated_table_the_company_opened(read):
    result, ran = read(
        {
            "sales_orders": (date(2025, 12, 26), 10),
            "payments": (None, 0),
            "monthly_budgets": (date(2027, 12, 1), 48),
        }
    )

    assert result == {
        "tables": {
            "sales_orders": ORDERS,
            "payments": {"latest": None, "rows": 0},
            "monthly_budgets": {"latest": "2027-12-01", "rows": 48},
        }
    }
    assert {timeout for _, timeout in ran} == {lookups.WATERMARK_TABLE_MS}
    # Compared after a trip through the checkpoint's JSON: it must stay equal.
    assert json.loads(json.dumps(result)) == result


def test_one_slow_table_costs_only_its_own_date(read):
    from psycopg.errors import QueryCanceled

    result, _ = read(
        {
            "sales_orders": QueryCanceled(),
            "payments": (date(2025, 12, 20), 3),
            "monthly_budgets": (date(2025, 12, 1), 1),
        }
    )

    assert list(result["tables"]) == ["payments", "monthly_budgets"]


def test_a_database_that_is_down_is_asked_once(read):
    result, ran = read({"sales_orders": OSError("down")})

    assert (result.success, len(ran)) == (False, 1)


def test_the_tool_stops_when_its_time_is_up(read, monkeypatch):
    clock = iter([0, 0, lookups.WATERMARK_SECONDS])
    monkeypatch.setattr(lookups, "monotonic", lambda: next(clock))

    result, _ = read({"sales_orders": (date(2025, 12, 26), 10)})

    assert result == {"tables": {"sales_orders": ORDERS}}


# --- when the nodes read it ----------------------------------------------------------


class _Watermark(Tool):
    name = "data_watermark"
    description = ""

    def __init__(self, reply=None, log=None):
        self.reply = reply or ToolOutput(
            success=True, data={"tables": {"sales_orders": ORDERS}}
        )
        self.log = [] if log is None else log

    def execute(self, input):
        self.log.append("watermark")
        return self.reply


def _state(attempt_id=2, calls_left=12, **extra):
    runtime = SimpleNamespace(
        attempt_id=attempt_id,
        calls_left=lambda: calls_left,
        circuit_open=lambda _name: None,
    )
    return {
        "question": "销售额",
        "user_id": 1,
        "company_id": 1,
        "tool_runtime": runtime,
        "business_data_source": object(),
        **extra,
    }


def test_it_is_read_once_per_attempt():
    tool = _Watermark()
    own = {"attempt_id": 2, "tables": {"sales_orders": ORDERS}}

    first = task_watermark(_state(), Toolset.of(tool))
    again = task_watermark(_state(data_watermark=first), Toolset.of(tool))
    assert (first, again, len(tool.log)) == (own, own, 1)

    # A later attempt that queries again reads its own.
    later = task_watermark(_state(3, data_watermark=first), Toolset.of(tool))
    assert (later["attempt_id"], len(tool.log)) == (3, 2)


def test_a_failed_or_skipped_read_still_says_which_attempt_it_was():
    empty = {"attempt_id": 2, "tables": {}}
    refused = _Watermark(ToolOutput(success=False, error_code="tool_not_allowlisted"))
    assert task_watermark(_state(), Toolset.of(refused)) == empty


@pytest.mark.parametrize(("calls_left", "read"), [(6, 0), (7, 1)])
def test_it_leaves_two_whole_rounds_of_calls(calls_left, read):
    tool = _Watermark()
    kept = task_watermark(_state(calls_left=calls_left), Toolset.of(tool))
    assert (kept["attempt_id"], len(tool.log)) == (2, read)


def test_without_a_source_or_the_service_there_is_no_watermark():
    tools = Toolset.of(_Watermark())
    assert task_watermark(_state(business_data_source=None), tools) is None
    assert task_watermark(_state(tool_runtime=None), tools) is None
    assert task_watermark(_state(), Toolset()) is None


def test_the_data_node_reads_it_before_the_data(monkeypatch):
    log = []

    def run_layer(*_args, **_kwargs):
        log.append("data")
        return AgentOutput(success=False, error_code="no_matching_records"), "fixed"

    monkeypatch.setattr(
        nodes.data, "build_toolset", lambda *_a: Toolset.of(_Watermark(log=log))
    )
    monkeypatch.setattr(nodes.data, "_run_layer", run_layer)

    update = nodes.data.data_node(_state(plan={"route": "data_only"}))

    assert log == ["watermark", "data"]
    assert update["data_watermark"]["attempt_id"] == 2
    assert update["data_result"]["error_code"] == "no_matching_records"


def test_the_action_loop_reads_it_before_the_loop(monkeypatch):
    log = []

    class Loop:
        def __init__(self, **_kwargs):
            pass

        def run(self, **_kwargs):
            log.append("loop")
            return SimpleNamespace(
                kind="fallback_to_static", telemetry={}, loop_stop_reason="x"
            )

    monkeypatch.setattr(
        nodes.action_loop, "build_toolset", lambda *_a: Toolset.of(_Watermark(log=log))
    )
    monkeypatch.setattr(nodes.action_loop, "ActionLoopAgent", Loop)
    monkeypatch.setattr(nodes.action_loop, "_frozen_document_titles", lambda _s: [])

    update = nodes.action_loop.action_loop_node(_state())

    assert log == ["watermark", "loop"]
    assert update["data_watermark"]["tables"] == {"sales_orders": ORDERS}


def test_calls_left_counts_what_the_task_used():
    runtime = object.__new__(ToolRuntime)
    task = SimpleNamespace(tool_budget_snapshot={"max_calls": 12}, tool_budget_usage={})
    runtime._task = lambda: task

    assert runtime.calls_left() == 12
    task.tool_budget_usage = {"calls": 9}
    assert runtime.calls_left() == 3


# --- what the report says --------------------------------------------------------------


def test_only_the_tables_behind_the_answer_are_dated():
    join = "SELECT 1 FROM payments p JOIN invoices i ON i.id = p.invoice_id, customers"
    assert dated_tables({"evidence": [{"sql": join}]}) == ["invoices", "payments"]
    # "No such records" needs the date most: the data may just not reach that far.
    empty = {"error_code": "no_matching_records", "candidate": SOLD["evidence"][0]}
    assert dated_tables(empty) == ["sales_orders"]
    # #360: several queries confirmed it, so every table they read is dated.
    others = [{"sql": "SELECT 1 FROM returns"}]
    both = dated_tables({**empty, "other_candidates": others})
    assert both == ["sales_orders", "returns"]
    # A failed query is not behind anything.
    assert dated_tables({**empty, "error_code": "sql_semantic_error"}) == []
    assert dated_tables({"error_code": "no_matching_records"}) == []
    assert dated_tables(None) == []
    # #376: read as PostgreSQL; what cannot be read may be behind any table.
    regex = "SELECT COUNT(*) FROM payments AS p WHERE p.status ~ 'a'"
    assert dated_tables({"evidence": [{"sql": regex}]}) == ["payments"]
    assert dated_tables({"evidence": [{"sql": "SELECT ("}]}) == list(TIME_COLUMNS)


def test_the_dates_are_shown_as_the_tables_record_them():
    then = {
        "sales_orders": {"latest": "2025-12-26 08:00:00+08:00", "rows": 1},
        "payments": {"latest": None, "rows": 0},
        "monthly_budgets": {"latest": "2027-12-01", "rows": 1},
    }

    (note,) = watermark_limitations([*then, "invoices"], then, None)

    assert note["message"] == (
        "经营数据截至（各表最晚的业务日期）："
        "销售订单 2025-12-26、回款 暂无记录、月度预算 2027-12。"
    )


@pytest.mark.parametrize(
    ("now", "codes"),
    [
        (None, ["data_as_of"]),  # this attempt read the data itself
        ({"sales_orders": dict(ORDERS)}, ["data_as_of"]),
        ({"sales_orders": {**ORDERS, "rows": 11}}, ["data_as_of", "data_changed"]),
        (
            {"sales_orders": {**ORDERS, "latest": "2025-12-27"}},
            ["data_as_of", "data_changed"],
        ),
        ({}, ["data_as_of", "data_not_rechecked"]),
    ],
)
def test_a_continued_task_compares(now, codes):
    then = {"sales_orders": ORDERS}
    assert _codes(watermark_limitations(["sales_orders"], then, now)) == codes


def test_data_that_was_never_dated_cannot_be_called_unchanged():
    notes = watermark_limitations(["sales_orders"], {}, {"sales_orders": ORDERS})
    assert _codes(notes) == ["data_not_rechecked"]


def test_the_notes_are_no_gap_in_the_answer():
    assert not has_gaps([{"code": code} for code in WATERMARK_CODES])


# --- the one place that saves a result -------------------------------------------------


def _notes(monkeypatch, *, attempt_id=1, measured=None, rollbacks=None, **result):
    measured = measured or (lambda _tools: {"sales_orders": {**ORDERS, "rows": 11}})
    monkeypatch.setattr(analysis_tasks, "measure", measured)
    monkeypatch.setattr(analysis_tasks, "redis_breaker_store", lambda: None)
    record = SimpleNamespace(id=7, company_id=1)
    execution = SimpleNamespace(attempt=SimpleNamespace(id=2, task_id=7))
    rollbacks = [] if rollbacks is None else rollbacks
    db = SimpleNamespace(rollback=lambda: rollbacks.append(1))
    watermark = {"attempt_id": attempt_id, "tables": {"sales_orders": ORDERS}}
    return _codes(
        analysis_tasks._watermark_notes(
            db,
            record,
            execution,
            {"data_result": SOLD, "data_watermark": watermark, **result},
        )
    )


def _raises(error):
    def measured(_tools):
        raise error

    return measured


def test_data_of_an_earlier_attempt_is_checked_again(monkeypatch):
    assert _notes(monkeypatch) == ["data_as_of", "data_changed"]


def test_data_of_this_attempt_is_not(monkeypatch):
    never = _raises(AssertionError("read again"))
    assert _notes(monkeypatch, attempt_id=2, measured=never) == ["data_as_of"]
    assert _notes(monkeypatch, data_result=None, measured=never) == []
    assert _notes(monkeypatch, data_watermark=None, measured=never) == []
    # Nor is there time to look when the task ran out of it.
    late = {"terminal_result": {"reason": "task_deadline_exceeded"}}
    assert _notes(monkeypatch, measured=never, **late) == [
        "data_as_of",
        "data_not_rechecked",
    ]


def test_a_failed_check_never_costs_the_report(monkeypatch):
    broken = _raises(RuntimeError("audit row"))
    rollbacks = []
    notes = _notes(monkeypatch, measured=broken, rollbacks=rollbacks)
    assert notes == ["data_as_of", "data_not_rechecked"]
    assert len(rollbacks) == 1  # the session must be usable for the publication


@pytest.mark.parametrize(
    "stop",
    [
        SoftTimeLimitExceeded(),
        OperationalError("", {}, Exception(), connection_invalidated=True),
    ],
)
def test_a_stop_during_the_check_reaches_the_worker(monkeypatch, stop):
    rollbacks = []
    with pytest.raises(type(stop)):
        _notes(monkeypatch, measured=_raises(stop), rollbacks=rollbacks)
    assert rollbacks == []


# --- a draft that waited for approval (#317) --------------------------------------------

AS_OF = {"code": "data_as_of", "message": "截至", "next_step": "重新提问"}
HELD = {"attempt_id": 1, "tables": {"sales_orders": ORDERS}}
CHANGED = {"sales_orders": {**ORDERS, "rows": 11}}


@pytest.fixture
def publish(monkeypatch):
    """Publish an approved draft; the report it would store, or None if it did not."""

    def run(now, *, limitations=(AS_OF,), cancelled=False, held_before=False, **data):
        stored = []

        def measured(_tools):
            if isinstance(now, Exception):
                raise now
            return now

        def finish(_db, **kwargs):
            stored.append(kwargs["result_data"])
            return False  # what follows needs a database

        monkeypatch.setattr(analysis_tasks, "measure", measured)
        monkeypatch.setattr(analysis_tasks, "redis_breaker_store", lambda: None)
        monkeypatch.setattr(
            analysis_tasks, "_frozen_allowed_chunk_ids", lambda *_a, **_k: set()
        )
        monkeypatch.setattr(analysis_tasks, "_stop_if_cancelled", lambda *_a: cancelled)
        monkeypatch.setattr(analysis_tasks, "finish_execution", finish)
        draft = {
            "executive_summary": "销售额为 100。",
            "confirmed_facts": [
                {
                    "fact_id": "f",
                    "statement": "销售额为 100。",
                    "data_evidence_ids": ["d"],
                }
            ],
            "data_evidence": [
                {"evidence_id": "d", "purpose": "销售额", "rows": [[100]]}
            ],
            "limitations": list(limitations),
        }
        record = SimpleNamespace(
            id=7,
            company_id=1,
            result_data={
                "report_draft": draft,
                "data_result": SOLD,
                **({} if held_before else {analysis_tasks.HELD_WATERMARK_KEY: HELD}),
                **data,
            },
        )
        execution = SimpleNamespace(attempt=SimpleNamespace(id=2, task_id=7))
        db = SimpleNamespace(rollback=lambda: None)
        analysis_tasks._publish_approved_draft(db, record, execution)
        if not stored:
            return None
        assert analysis_tasks.HELD_WATERMARK_KEY not in stored[0]
        assert stored[0]["answer_result"]["kind"] == "full_answer"
        return stored[0]["report"]

    return run


def test_data_that_changed_while_the_draft_waited_is_named(publish):
    unchanged = publish({"sales_orders": dict(ORDERS)})
    changed = publish(CHANGED)

    assert unchanged["limitations"] == [AS_OF]
    assert changed["limitations"][0] == AS_OF
    (note,) = changed["limitations"][1:]
    assert note["code"] == "data_changed"
    assert "销售订单" in note["message"]
    # Nothing the reviewer approved is touched.
    assert {**changed, "limitations": []} == {**unchanged, "limitations": []}


@pytest.mark.parametrize(
    "now",
    # A time limit too: raised further, it would end the approved task as failed.
    [{}, RuntimeError("audit row"), SoftTimeLimitExceeded()],
)
def test_a_draft_that_cannot_be_checked_is_published_and_says_so(publish, now):
    assert _codes(publish(now)["limitations"]) == ["data_as_of", "data_not_rechecked"]


def test_a_stop_while_the_draft_is_checked_publishes_nothing(publish):
    # The worker retries a lost database; the draft is still there.
    lost = OperationalError("", {}, Exception(), connection_invalidated=True)
    with pytest.raises(OperationalError):
        publish(lost)
    assert publish(CHANGED, cancelled=True) is None


def test_a_draft_without_a_watermark_is_published_as_it_was(publish):
    never = AssertionError("read again")
    key = analysis_tasks.HELD_WATERMARK_KEY
    assert publish(never, **{key: None})["limitations"] == [AS_OF]
    assert publish(never, data_result=None)["limitations"] == [AS_OF]


def test_a_draft_held_before_watermarks_were_kept_is_not_called_unchanged(publish):
    report = publish({"sales_orders": ORDERS}, held_before=True)
    assert _codes(report["limitations"]) == ["data_as_of", "data_not_rechecked"]


def test_a_note_the_draft_already_has_is_not_repeated(publish):
    (_, note) = publish(CHANGED)["limitations"]
    again = publish(CHANGED, limitations=(AS_OF, note))
    assert again["limitations"] == [AS_OF, note]
