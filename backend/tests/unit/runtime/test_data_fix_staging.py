"""T14: suspected-data labels and staged fixes; the business database stays read-only."""

import inspect
from datetime import UTC, datetime

import pytest
from app.db.session import set_tenant_scope
from app.modules.analysis.data.sql_generation import suspected_data_instruction
from app.modules.analysis.data.sql_validator import validate_sql
from app.modules.identity.models import User
from app.modules.organizations.models import (
    BusinessDataSource,
    Company,
    CompanyMember,
    SchemaSnapshot,
)
from app.modules.reporting.suspicions import suspected_limitations
from app.modules.runtime.tools.registry import default_registry
from app.modules.runtime.writes import service
from app.modules.runtime.writes.platform_models import DataFixProposal, DataSuspicion
from app.modules.runtime.writes.suspicions import open_suspicions
from app.modules.workflow.models import AnalysisTask
from app.tool_service import writes
from scripts.ops import apply_data_fixes
from sqlalchemy import text

TABLE = "t14_customers"
CATALOG = {"tables": {TABLE: [{"name": "customer_code"}, {"name": "region_code"}]}}
CELL = {
    "table": TABLE,
    "key_column": "customer_code",
    "key_value": "CUST-0280",
    "column": "region_code",
}


@pytest.fixture
def world(db_session):
    writes.register_platform_writes()
    analyst = User(name="t14-analyst", api_key="t14-analyst-key")
    admin = User(name="t14-admin", api_key="t14-admin-key")
    company = Company(name="t14-company")
    db_session.add_all([analyst, admin, company])
    db_session.flush()
    set_tenant_scope(db_session, company.id)
    db_session.add_all(
        [
            CompanyMember(company_id=company.id, user_id=analyst.id, role="analyst"),
            CompanyMember(company_id=company.id, user_id=admin.id, role="admin"),
        ]
    )
    source = BusinessDataSource(
        company_id=company.id,
        name="t14-business",
        connection_config={"host": "db", "database": "t14", "user": "readonly"},
        credential_env_var="BUSINESS_DATABASE_PASSWORD",
    )
    db_session.add(source)
    db_session.flush()
    snapshot = SchemaSnapshot(
        company_id=source.company_id,
        data_source_id=source.id,
        fingerprint="t" * 64,
        catalog=CATALOG,
        discovered_by_user_id=admin.id,
    )
    db_session.add(snapshot)
    db_session.flush()
    task = AnalysisTask(
        user_id=analyst.id,
        company_id=company.id,
        question="CUST-0280 的区域对吗",
        status="running",
        stage="querying_data",
        data_source_id=source.id,
        schema_snapshot_id=snapshot.id,
    )
    db_session.add(task)
    db_session.flush()
    return {
        "db": db_session,
        "analyst": analyst,
        "admin": admin,
        "company": company,
        "source": source,
        "task": task,
    }


def _write(world, tool, task=None, **arguments):
    return service.propose(
        world["db"],
        company_id=world["company"].id,
        task_id=(task or world["task"]).id,
        actor_id=world["analyst"].id,
        definition=default_registry().get(tool),
        arguments=arguments,
    )


def _decide(world, operation, who, approve=True):
    return service.decide(
        world["db"],
        operation_id=operation.id,
        company_id=world["company"].id,
        actor_id=world[who].id,
        actor_role="admin" if who == "admin" else "analyst",
        approve=approve,
    )


def _labels(world):
    return open_suspicions(
        world["db"], company_id=world["company"].id, data_source_id=world["source"].id
    )


def _fix(world, expected="EAST", new="SOUTH"):
    return _write(
        world,
        "propose_data_fix",
        **CELL,
        expected_value=expected,
        new_value=new,
        reason="合同写的是华南",
    )


def test_a_flag_is_a_label_at_once_and_undo_removes_it(world):
    flagged = _write(world, "data_flag_suspect", **CELL, note="合同写的是华南")

    assert flagged.status == "applied"
    assert [label["key_value"] for label in _labels(world)] == ["CUST-0280"]

    service.undo(
        world["db"],
        operation_id=flagged.id,
        company_id=world["company"].id,
        actor_id=world["analyst"].id,
        actor_role="analyst",
    )
    assert _labels(world) == []


def test_a_cell_outside_the_snapshot_is_refused(world):
    flagged = _write(
        world, "data_flag_suspect", **{**CELL, "column": "credit_limit"}, note="x"
    )
    proposed = _write(
        world,
        "propose_data_fix",
        **{**CELL, "table": "payroll"},
        new_value="1",
        reason="x",
    )

    assert flagged.error_code == "data_cell_not_allowed"
    assert proposed.status == "failed"  # refused at proposal, before any approval
    assert world["db"].query(DataSuspicion).count() == 0


def test_a_proposed_fix_labels_at_once_but_stages_only_after_an_admin(world):
    operation = _fix(world)

    assert operation.status == "pending_approval"
    assert len(_labels(world)) == 1  # the label does not wait for approval
    assert world["db"].query(DataFixProposal).count() == 0
    with pytest.raises(service.WriteForbidden):
        _decide(world, operation, "analyst")

    _decide(world, operation, "admin")
    staged = world["db"].query(DataFixProposal).one()
    assert (staged.status, staged.approved_by_id) == ("approved", world["admin"].id)


def test_a_rejected_fix_takes_its_label_with_it(world):
    operation = _fix(world)
    _decide(world, operation, "admin", approve=False)

    assert _labels(world) == []
    assert world["db"].query(DataFixProposal).count() == 0


def test_undo_cancels_a_staged_fix_only_before_it_is_applied(world):
    operation = _decide(world, _fix(world), "admin")
    staged = world["db"].query(DataFixProposal).one()
    staged.status = "applied"  # the ops script got there first

    with pytest.raises(service.WriteConflict):
        service.undo(
            world["db"],
            operation_id=operation.id,
            company_id=world["company"].id,
            actor_id=world["analyst"].id,
            actor_role="analyst",
        )
    staged.status = "approved"
    service.undo(
        world["db"],
        operation_id=operation.id,
        company_id=world["company"].id,
        actor_id=world["analyst"].id,
        actor_role="analyst",
    )
    assert staged.status == "cancelled"


def test_another_companys_task_is_refused(world):
    other = Company(name="t14-other")
    world["db"].add(other)
    world["db"].flush()
    world["task"].company_id = other.id

    flagged = _write(world, "data_flag_suspect", **CELL, note="x")

    assert flagged.error_code == "data_source_missing"


def test_the_write_handlers_never_reach_the_business_database():
    source = inspect.getsource(writes)

    assert "create_engine" not in source and "sql_executor" not in source
    assert "business_data_source" not in source


def test_the_model_reads_labels_as_unconfirmed_and_only_when_there_are_some():
    mark = {**CELL, "note": "合同写的是华南"}

    assert suspected_data_instruction([]) == ""
    assert suspected_data_instruction(None) == ""
    instruction = suspected_data_instruction([mark])
    assert "疑似错误" in instruction and "CUST-0280" in instruction


def test_the_report_names_only_labels_on_tables_the_evidence_read():
    marks = [{**CELL, "note": "n"}, {**CELL, "table": "suppliers", "note": "n"}]

    limitations = suspected_limitations(marks, [f"SELECT region_code FROM {TABLE}"])

    assert [item["code"] for item in limitations] == ["suspected_data"]
    assert (
        "CUST-0280" in limitations[0]["message"] and TABLE in limitations[0]["message"]
    )


@pytest.mark.parametrize(
    "source",
    [
        "customers AS c WHERE c.name ~ 'a'",
        "customers AS c WHERE c.name ~ 'a' COLLATE \"C\"",
        "customers AS c WHERE ARRAY[c.name] @> ARRAY['a']",
        "customers AS c WHERE ARRAY[c.name] && ARRAY['a']",
        "customers AS c WHERE c.id # 1 > 0",
        "ONLY customers AS c",
    ],
)
def test_postgres_only_syntax_does_not_lose_the_label(source):
    """#376: the validator lets these run, so the report must read them too."""
    sql = f"SELECT COUNT(*) FROM {source}"
    validate_sql(sql, {"customers"})
    marks = [
        {**CELL, "table": "customers", "note": "n"},
        {**CELL, "table": "suppliers", "note": "n"},
    ]

    (limitation,) = suspected_limitations(marks, [sql])

    assert limitation["message"].startswith("customers 表")


def test_sql_nobody_can_read_may_have_used_every_labelled_table():
    marks = [{**CELL, "note": "n"}, {**CELL, "table": "suppliers", "note": "n"}]
    readable = f"SELECT region_code FROM {TABLE}"

    # One fails to parse, the other already to split into tokens.
    for broken in ("SELECT (", "SELECT 'a"):
        assert len(suspected_limitations(marks, [readable, broken])) == 2
    assert suspected_limitations(marks, []) == []


# --- the ops script ----------------------------------------------------------


@pytest.fixture
def business(world):
    connection = world["db"].connection()
    connection.execute(
        text(f"CREATE TEMP TABLE {TABLE} (customer_code text, region_code text)")
    )
    connection.execute(
        text(f"INSERT INTO {TABLE} VALUES ('CUST-0280', 'EAST'), ('CUST-0281', 'EAST')")
    )
    return connection


def _staged(world, **overrides):
    _decide(world, _fix(world, **overrides), "admin")
    return (
        world["db"].query(DataFixProposal).order_by(DataFixProposal.id.desc()).first()
    )


def _region(business, code):
    return business.execute(
        text(f"SELECT region_code FROM {TABLE} WHERE customer_code = :c"), {"c": code}
    ).scalar_one()


def test_ops_applies_a_matching_fix_and_clears_the_label(world, business):
    proposal = _staged(world)

    status = apply_data_fixes.apply_one(
        business, world["db"], proposal, now=datetime.now(UTC)
    )

    assert status == "applied" and proposal.applied_at is not None
    assert _region(business, "CUST-0280") == "SOUTH"
    assert _region(business, "CUST-0281") == "EAST"
    assert _labels(world) == []


def test_ops_marks_a_fix_stale_when_the_value_moved(world, business):
    proposal = _staged(world, expected="NORTH")

    status = apply_data_fixes.apply_one(
        business, world["db"], proposal, now=datetime.now(UTC)
    )

    assert status == "stale"
    assert _region(business, "CUST-0280") == "EAST"


def test_ops_refuses_a_fix_that_would_touch_many_rows(world, business):
    business.execute(text(f"UPDATE {TABLE} SET customer_code = 'CUST-0280'"))
    proposal = _staged(world)

    with pytest.raises(apply_data_fixes.FixRejected):
        apply_data_fixes.apply_one(
            business, world["db"], proposal, now=datetime.now(UTC)
        )


def test_ops_refuses_names_that_left_the_snapshot(world, business):
    proposal = _staged(world)
    proposal.column_name = "region_code; DROP TABLE x"

    with pytest.raises(apply_data_fixes.FixRejected):
        apply_data_fixes.update_statement(world["db"], proposal)
