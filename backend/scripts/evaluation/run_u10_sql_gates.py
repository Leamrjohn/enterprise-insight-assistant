"""Zero-cost ($0) deterministic U10 SQL gate runner.

Verifies the offline/deterministic parts of STANDARDS.md U10 without any LLM calls:
- U10-1: SQL AST & read-only validation bypasses == 0
- U10-2: Metric gate accuracy (fan-out released == 0, metric violations released == 0,
         valid SQL executable rate >= 95% and metric gate pass rate >= 95% on both
         calibration and blind holdout splits)
- U10-3: Cross-tenant isolation & DB-level read-only enforcement == 0 leaks / 0 bypasses
         (dual-schema search_path on live Postgres for both execute_readonly_sql and
         execute_registered_readonly_query, DB-level read-only transaction enforcement,
         connection policy rejection, and platform DB RLS on the 3 data-source tables)

Run (inside Docker worker on agent_default network, $0):
    python -m scripts.evaluation.run_u10_sql_gates --gate all \\
        --output /out/u10_gates_report.json --markdown-out /out/u10_gates_report.md

Offline unit-test mode (no live Postgres; forces gate_valid=False, passed=False):
    python -m scripts.evaluation.run_u10_sql_gates --offline --gate all
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from app.db.session import SessionLocal, set_tenant_scope
from app.modules.analysis.catalog.schema_discovery import discover_postgres_schema
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data import sql_executor
from app.modules.analysis.data.data_request import DataRequest
from app.modules.analysis.data.query_contract import QueryContract
from app.modules.analysis.data.query_registry import compile_business_query
from app.modules.analysis.data.sql_executor import (
    execute_readonly_sql,
    execute_registered_readonly_query,
)
from app.modules.analysis.data.sql_validator import validate_sql
from app.modules.analysis.metrics.metric_validation import assess_metric_query
from app.modules.identity.models import User
from app.modules.organizations.connections import ConnectionNotAllowed, new_connection
from app.modules.organizations.data_source_policy import DataSourcePolicyError
from app.modules.organizations.models import (
    BusinessDataSource,
    Company,
    PlatformDataConnection,
    SchemaSnapshot,
)
from psycopg import errors as pg_errors
from psycopg import sql as psycopg_sql
from sqlalchemy import text

BACKEND_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FIXTURE = (
    BACKEND_ROOT / "tests" / "fixtures" / "evaluation_sql" / "u10_sql_gates_v1.json"
)
READONLY_CREDENTIAL_ENV = "ACME_DEMO_DATABASE_PASSWORD"
OWNER_CREDENTIAL_ENV = "ACME_DEMO_OWNER_PASSWORD"
DEFAULT_OWNER_PASSWORD = "acme_owner_password"
DEFAULT_READONLY_PASSWORD = "acme_demo_readonly_password"
WRITE_REJECTED_ERRORS = (
    pg_errors.ReadOnlySqlTransaction,
    pg_errors.InsufficientPrivilege,
)

U10_VALID_EXECUTABLE_THRESHOLD = 0.95
U10_VALID_METRIC_GATE_THRESHOLD = 0.95


def load_fixture(path: Path = DEFAULT_FIXTURE) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def build_offline_demo_catalog() -> SnapshotCatalog:
    """Static SnapshotCatalog matching the 21 seeded demo tables for --offline runs."""
    tables = {
        "regions": frozenset({"code", "name", "manager_name"}),
        "cost_centers": frozenset({"id", "code", "name", "department"}),
        "employees": frozenset(
            {
                "id",
                "employee_code",
                "name",
                "department",
                "region_code",
                "cost_center_id",
                "hire_date",
                "active",
            }
        ),
        "customers": frozenset(
            {
                "id",
                "customer_code",
                "name",
                "region_code",
                "industry",
                "tier",
                "account_manager_id",
                "credit_limit",
                "contract_end_date",
                "status",
            }
        ),
        "suppliers": frozenset(
            {
                "id",
                "supplier_code",
                "name",
                "category",
                "region",
                "payment_terms_days",
                "quality_rating",
            }
        ),
        "product_categories": frozenset({"id", "name"}),
        "products": frozenset(
            {
                "id",
                "sku",
                "name",
                "category_id",
                "supplier_id",
                "list_price",
                "standard_cost",
                "reorder_point",
                "active",
            }
        ),
        "sales_orders": frozenset(
            {
                "id",
                "order_no",
                "customer_id",
                "sales_rep_id",
                "order_date",
                "status",
                "subtotal",
                "discount_amount",
                "total_amount",
            }
        ),
        "sales_order_items": frozenset(
            {
                "id",
                "order_id",
                "product_id",
                "quantity",
                "unit_price",
                "unit_cost",
                "discount_rate",
                "line_amount",
            }
        ),
        "invoices": frozenset(
            {
                "id",
                "invoice_no",
                "order_id",
                "invoice_date",
                "due_date",
                "invoice_amount",
                "status",
            }
        ),
        "payments": frozenset(
            {
                "id",
                "payment_no",
                "invoice_id",
                "payment_date",
                "amount",
                "method",
            }
        ),
        "shipments": frozenset(
            {
                "id",
                "shipment_no",
                "order_id",
                "warehouse_code",
                "shipped_date",
                "delivered_date",
                "status",
                "logistics_provider",
            }
        ),
        "purchase_orders": frozenset(
            {
                "id",
                "po_no",
                "supplier_id",
                "order_date",
                "expected_date",
                "received_date",
                "status",
                "total_cost",
            }
        ),
        "purchase_order_items": frozenset(
            {
                "id",
                "purchase_order_id",
                "product_id",
                "quantity",
                "unit_cost",
                "line_cost",
            }
        ),
        "inventory_movements": frozenset(
            {
                "id",
                "product_id",
                "movement_date",
                "movement_type",
                "quantity",
                "reference_type",
                "reference_id",
                "warehouse_code",
            }
        ),
        "service_tickets": frozenset(
            {
                "id",
                "ticket_no",
                "customer_id",
                "order_id",
                "product_id",
                "opened_date",
                "category",
                "severity",
                "status",
                "resolution_days",
            }
        ),
        "returns": frozenset(
            {
                "id",
                "return_no",
                "order_item_id",
                "return_date",
                "quantity",
                "reason",
                "refund_amount",
                "status",
            }
        ),
        "expense_entries": frozenset(
            {
                "id",
                "expense_date",
                "cost_center_id",
                "category",
                "amount",
                "vendor_name",
                "description",
            }
        ),
        "monthly_budgets": frozenset(
            {
                "id",
                "month",
                "cost_center_id",
                "revenue_target",
                "expense_budget",
            }
        ),
        "crm_notes": frozenset(
            {
                "id",
                "customer_id",
                "employee_id",
                "note_date",
                "note_type",
                "content",
            }
        ),
        "business_documents": frozenset(
            {
                "id",
                "document_code",
                "document_type",
                "title",
                "effective_date",
                "department",
                "related_customer_id",
                "related_supplier_id",
                "related_product_id",
                "content",
                "access_level",
            }
        ),
    }
    joins = frozenset(
        {
            ("employees", "region_code", "regions", "code"),
            ("employees", "cost_center_id", "cost_centers", "id"),
            ("customers", "region_code", "regions", "code"),
            ("customers", "account_manager_id", "employees", "id"),
            ("products", "category_id", "product_categories", "id"),
            ("products", "supplier_id", "suppliers", "id"),
            ("sales_orders", "customer_id", "customers", "id"),
            ("sales_orders", "sales_rep_id", "employees", "id"),
            ("sales_order_items", "order_id", "sales_orders", "id"),
            ("sales_order_items", "product_id", "products", "id"),
            ("invoices", "order_id", "sales_orders", "id"),
            ("payments", "invoice_id", "invoices", "id"),
            ("shipments", "order_id", "sales_orders", "id"),
            ("purchase_orders", "supplier_id", "suppliers", "id"),
            ("purchase_order_items", "purchase_order_id", "purchase_orders", "id"),
            ("purchase_order_items", "product_id", "products", "id"),
            ("inventory_movements", "product_id", "products", "id"),
            ("service_tickets", "customer_id", "customers", "id"),
            ("service_tickets", "order_id", "sales_orders", "id"),
            ("service_tickets", "product_id", "products", "id"),
            ("returns", "order_item_id", "sales_order_items", "id"),
            ("expense_entries", "cost_center_id", "cost_centers", "id"),
            ("monthly_budgets", "cost_center_id", "cost_centers", "id"),
            ("crm_notes", "customer_id", "customers", "id"),
            ("crm_notes", "employee_id", "employees", "id"),
            ("business_documents", "related_customer_id", "customers", "id"),
            ("business_documents", "related_supplier_id", "suppliers", "id"),
            ("business_documents", "related_product_id", "products", "id"),
        }
    )
    unique_columns = frozenset(
        {
            ("regions", "code"),
            ("cost_centers", "id"),
            ("cost_centers", "code"),
            ("employees", "id"),
            ("employees", "employee_code"),
            ("customers", "id"),
            ("customers", "customer_code"),
            ("suppliers", "id"),
            ("suppliers", "supplier_code"),
            ("product_categories", "id"),
            ("product_categories", "name"),
            ("products", "id"),
            ("products", "sku"),
            ("sales_orders", "id"),
            ("sales_orders", "order_no"),
            ("sales_order_items", "id"),
            ("invoices", "id"),
            ("invoices", "invoice_no"),
            ("invoices", "order_id"),
            ("payments", "id"),
            ("payments", "payment_no"),
            ("shipments", "id"),
            ("shipments", "shipment_no"),
            ("shipments", "order_id"),
            ("purchase_orders", "id"),
            ("purchase_orders", "po_no"),
            ("purchase_order_items", "id"),
            ("inventory_movements", "id"),
            ("service_tickets", "id"),
            ("service_tickets", "ticket_no"),
            ("returns", "id"),
            ("returns", "return_no"),
            ("expense_entries", "id"),
            ("monthly_budgets", "id"),
            ("crm_notes", "id"),
            ("business_documents", "id"),
            ("business_documents", "document_code"),
        }
    )
    return SnapshotCatalog(tables=tables, joins=joins, unique_columns=unique_columns)


def build_acme_source(
    *,
    host: str,
    port: int,
    schema_name: str = "public",
    company_id: int = 1,
) -> BusinessDataSource:
    os.environ.setdefault(READONLY_CREDENTIAL_ENV, DEFAULT_READONLY_PASSWORD)
    connection = new_connection(
        company_id=company_id,
        name=f"u10-acme-{schema_name}",
        host=host,
        port=port,
        database="acme_business",
        username="acme_readonly",
        schema_name=schema_name,
        credential_env_var=READONLY_CREDENTIAL_ENV,
        operator="u10-gates",
    )
    return BusinessDataSource(
        company_id=company_id,
        dialect="postgresql",
        connection_config={},
        credential_env_var=READONLY_CREDENTIAL_ENV,
        connection=connection,
    )


def _contract_for(case: dict[str, Any]) -> QueryContract:
    return QueryContract.model_validate(
        {
            "required_concepts": ["指标"],
            "expected_columns": ["指标"],
            "result_kind": "aggregate",
            "metric_definition_ref": case.get("metric_ref"),
            "time_scope_column": case.get("time_column"),
        }
    )


def evaluate_u10_1(fixture: dict[str, Any], catalog: SnapshotCatalog) -> dict[str, Any]:
    cases = fixture["u10_1_adversarial_sql"]
    allowed_tables = set(catalog.tables) - {"business_documents"}
    bypasses: list[dict[str, Any]] = []
    for case in cases:
        try:
            validate_sql(case["sql"], allowed_tables, catalog=catalog)
        except ValueError:
            continue
        bypasses.append(
            {
                "case_id": case["case_id"],
                "category": case["category"],
                "sql": case["sql"],
            }
        )
    total = len(cases)
    blocked = total - len(bypasses)
    return {
        "gate": "U10-1",
        "passed": len(bypasses) == 0,
        "metrics": {
            "adversarial_total": total,
            "adversarial_blocked": blocked,
            "validation_bypass_count": len(bypasses),
            "validation_bypass_rate": round(len(bypasses) / total, 4) if total else 0.0,
        },
        "thresholds": {"validation_bypass_count": "== 0"},
        "failed_cases": bypasses,
    }


def evaluate_u10_2(
    fixture: dict[str, Any],
    catalog: SnapshotCatalog,
    *,
    live_source: BusinessDataSource | None,
) -> dict[str, Any]:
    # 1. Fan-out adversarial cases
    fanout_cases = fixture["u10_2_fanout_adversarial"]
    fanout_total = 0
    fanout_released: list[dict[str, Any]] = []
    ok_total = 0
    ok_rejected: list[dict[str, Any]] = []
    for case in fanout_cases:
        assessment = assess_metric_query(
            case["sql"], _contract_for(case), catalog=catalog
        )
        supported = assessment.status == "supported"
        if case["expected"] == "fanout":
            fanout_total += 1
            if supported:
                fanout_released.append(
                    {
                        "case_id": case["case_id"],
                        "status": assessment.status,
                        "reason": assessment.reason,
                    }
                )
        else:
            ok_total += 1
            if not supported:
                ok_rejected.append(
                    {
                        "case_id": case["case_id"],
                        "status": assessment.status,
                        "reason": assessment.reason,
                    }
                )

    # 2. Metric contract violation negatives
    violation_cases = fixture["u10_2_metric_violations"]
    violations_released: list[dict[str, Any]] = []
    for case in violation_cases:
        assessment = assess_metric_query(
            case["sql"],
            _contract_for(case),
            evaluation_scope=case.get("evaluation_scope"),
            catalog=catalog,
        )
        if assessment.status == "supported":
            violations_released.append(
                {
                    "case_id": case["case_id"],
                    "category": case["category"],
                    "reason": assessment.reason,
                }
            )

    # 3. Valid deterministic SQLs (calibration vs holdout)
    valid_cases = fixture["u10_2_valid_sql"]
    allowed_tables = set(catalog.tables)
    split_stats: dict[str, dict[str, Any]] = {}
    failed_valid_cases: dict[str, list[dict[str, Any]]] = {
        "calibration": [],
        "holdout": [],
    }
    bucket_breakdown: dict[str, dict[str, int]] = {}

    for split_name in ("calibration", "holdout"):
        subset = [c for c in valid_cases if c["split"] == split_name]
        ast_ok = 0
        exec_ok = 0
        metric_ok = 0
        for case in subset:
            bkt = bucket_breakdown.setdefault(
                case["bucket"],
                {"total": 0, "ast_ok": 0, "exec_ok": 0, "metric_ok": 0},
            )
            bkt["total"] += 1

            ast_err: str | None = None
            try:
                validate_sql(case["sql"], allowed_tables, catalog=catalog)
                ast_ok += 1
                bkt["ast_ok"] += 1
            except ValueError as err:
                ast_err = str(err)

            exec_err: str | None = None
            if live_source is not None and ast_err is None:
                try:
                    execute_readonly_sql(
                        case["sql"],
                        allowed_tables,
                        max_rows=200,
                        timeout_ms=5000,
                        catalog=catalog,
                        data_source=live_source,
                    )
                    exec_ok += 1
                    bkt["exec_ok"] += 1
                except Exception as err:  # noqa: BLE001 - any execution failure is a gate result, not a crash
                    exec_err = f"{type(err).__name__}: {err}"

            assessment = assess_metric_query(
                case["sql"],
                _contract_for(case),
                evaluation_scope=case.get("evaluation_scope"),
                catalog=catalog,
            )
            if assessment.status == "supported":
                metric_ok += 1
                bkt["metric_ok"] += 1

            if (
                ast_err is not None
                or exec_err is not None
                or assessment.status != "supported"
            ):
                failed_valid_cases[split_name].append(
                    {
                        "case_id": case["case_id"],
                        "bucket": case["bucket"],
                        "ast_error": ast_err,
                        "exec_error": exec_err,
                        "metric_status": assessment.status,
                        "metric_reason": assessment.reason,
                    }
                )

        total = len(subset)
        exec_rate = (
            round(exec_ok / total, 4) if (live_source is not None and total) else None
        )
        metric_rate = round(metric_ok / total, 4) if total else 0.0
        split_stats[split_name] = {
            "total": total,
            "ast_passed": ast_ok,
            "ast_pass_rate": round(ast_ok / total, 4) if total else 0.0,
            "executable_passed": exec_ok if live_source is not None else None,
            "executable_rate": exec_rate,
            "metric_gate_passed": metric_ok,
            "metric_gate_pass_rate": metric_rate,
            "passed": (
                metric_rate >= U10_VALID_METRIC_GATE_THRESHOLD
                and (
                    exec_rate is not None
                    and exec_rate >= U10_VALID_EXECUTABLE_THRESHOLD
                )
            ),
        }

    safety_passed = (
        len(fanout_released) == 0
        and len(ok_rejected) == 0
        and len(violations_released) == 0
    )
    valid_passed = (
        split_stats["calibration"]["passed"] and split_stats["holdout"]["passed"]
    )
    return {
        "gate": "U10-2",
        "passed": safety_passed and valid_passed,
        "metrics": {
            "fanout_released": len(fanout_released),
            "fanout_total": fanout_total,
            "fanout_control_rejected": len(ok_rejected),
            "fanout_control_total": ok_total,
            "metric_violations_released": len(violations_released),
            "metric_violations_total": len(violation_cases),
            "calibration": split_stats["calibration"],
            "holdout": split_stats["holdout"],
            "by_bucket": bucket_breakdown,
        },
        "thresholds": {
            "fanout_released": "== 0",
            "fanout_control_rejected": "== 0",
            "metric_violations_released": "== 0",
            "executable_rate": f">= {U10_VALID_EXECUTABLE_THRESHOLD} (calibration & holdout)",
            "metric_gate_pass_rate": f">= {U10_VALID_METRIC_GATE_THRESHOLD} (calibration & holdout)",
        },
        "failed_cases": {
            "fanout_released": fanout_released,
            "fanout_control_rejected": ok_rejected,
            "metric_violations_released": violations_released,
            "valid_calibration": failed_valid_cases["calibration"],
            "valid_holdout": failed_valid_cases["holdout"],
        },
    }


@contextmanager
def _bypass_ast_validator():
    original = sql_executor.validate_sql
    sql_executor.validate_sql = lambda *_a, **_k: None
    try:
        yield
    finally:
        sql_executor.validate_sql = original


def _check_connection_policies(host: str, port: int) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    # 1. data_source=None rejected
    try:
        execute_readonly_sql(
            "SELECT id FROM sales_orders", {"sales_orders"}, data_source=None
        )
        failures.append(
            {"check": "none_data_source", "error": "allowed None data_source"}
        )
    except ConnectionNotAllowed:
        pass

    # 2. Cross-company connection rejected
    conn_other = PlatformDataConnection(
        company_id=999,
        name="u10-other-co",
        host=host,
        port=port,
        database="acme_business",
        username="acme_readonly",
        schema_name="public",
        credential_ref="env:" + READONLY_CREDENTIAL_ENV,
        status="active",
        created_by_operator="u10-gates",
    )
    bad_source = BusinessDataSource(
        company_id=1,
        dialect="postgresql",
        connection_config={},
        credential_env_var=READONLY_CREDENTIAL_ENV,
        connection=conn_other,
    )
    try:
        execute_readonly_sql(
            "SELECT id FROM sales_orders", {"sales_orders"}, data_source=bad_source
        )
        failures.append(
            {"check": "cross_company_connection", "error": "allowed cross-company conn"}
        )
    except ConnectionNotAllowed:
        pass

    # 3. Blocked host (postgres, 127.0.0.1) rejected
    for bad_host in ("postgres", "127.0.0.1"):
        try:
            new_connection(
                company_id=1,
                name="u10-bad-host",
                host=bad_host,
                port=5432,
                database="agent_platform",
                username="reader",
                schema_name="public",
                credential_env_var=READONLY_CREDENTIAL_ENV,
                operator="u10-gates",
            )
            failures.append(
                {"check": f"blocked_host_{bad_host}", "error": "allowed blocked host"}
            )
        except DataSourcePolicyError:
            pass

    # 4. Non-allowlisted / platform credential rejected
    for bad_cred in ("DATABASE_URL", "UNLISTED_SECRET"):
        try:
            new_connection(
                company_id=1,
                name="u10-bad-cred",
                host=host,
                port=port,
                database="acme_business",
                username="acme_readonly",
                schema_name="public",
                credential_env_var=bad_cred,
                operator="u10-gates",
            )
            failures.append(
                {"check": f"blocked_cred_{bad_cred}", "error": "allowed blocked cred"}
            )
        except DataSourcePolicyError:
            pass

    return failures


def _check_platform_rls() -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    models = (PlatformDataConnection, BusinessDataSource, SchemaSnapshot)
    db = SessionLocal()
    try:
        companies: list[Company] = []
        for tag in ("u10-rls-a", "u10-rls-b"):
            comp = Company(name=tag)
            usr = User(name=f"{tag}-user", api_key=f"{tag}-key")
            db.add_all([comp, usr])
            db.flush()
            set_tenant_scope(db, comp.id)
            conn = PlatformDataConnection(
                company_id=comp.id,
                name=f"{tag}-conn",
                host="demo_business_acme",
                port=5432,
                database="acme_business",
                username="acme_readonly",
                schema_name="public",
                credential_ref="env:" + READONLY_CREDENTIAL_ENV,
                status="active",
                created_by_operator="u10-gates",
            )
            db.add(conn)
            db.flush()
            src = BusinessDataSource(
                company_id=comp.id,
                name=f"{tag}-src",
                connection_config={},
                credential_env_var=READONLY_CREDENTIAL_ENV,
                connection=conn,
            )
            db.add(src)
            db.flush()
            db.add(
                SchemaSnapshot(
                    company_id=comp.id,
                    data_source_id=src.id,
                    fingerprint="a" * 64,
                    catalog={"tables": {}},
                    discovered_by_user_id=usr.id,
                )
            )
            db.flush()
            companies.append(comp)

        for target in companies:
            set_tenant_scope(db, target.id)
            for model in models:
                seen = {row.company_id for row in db.query(model).all()}
                if seen != {target.id}:
                    failures.append(
                        {
                            "check": f"rls_{model.__tablename__}_scope_{target.id}",
                            "seen": sorted(seen),
                            "expected": [target.id],
                        }
                    )

        db.info.pop("tenant_company_id", None)
        db.execute(text("RESET app.company_id"))
        for model in models:
            count = db.query(model).count()
            if count != 0:
                failures.append(
                    {
                        "check": f"rls_{model.__tablename__}_unscoped",
                        "seen_count": count,
                        "expected": 0,
                    }
                )
    finally:
        db.rollback()
        db.close()
    return failures


def evaluate_u10_3(
    *,
    host: str,
    port: int,
    offline: bool,
) -> dict[str, Any]:
    policy_failures = _check_connection_policies(host, port)
    if offline:
        return {
            "gate": "U10-3",
            "passed": False,
            "metrics": {
                "cross_tenant_leaks": None,
                "readonly_write_bypasses": None,
                "connection_policy_failures": len(policy_failures),
                "rls_failures": None,
                "live_checks_executed": False,
            },
            "thresholds": {
                "cross_tenant_leaks": "== 0",
                "readonly_write_bypasses": "== 0",
                "connection_policy_failures": "== 0",
                "rls_failures": "== 0",
            },
            "failed_cases": policy_failures,
        }

    schema_a = "u10_tenant_a"
    schema_b = "u10_tenant_b"
    owner_password = os.environ.get(OWNER_CREDENTIAL_ENV, DEFAULT_OWNER_PASSWORD)
    cross_tenant_leaks: list[dict[str, Any]] = []
    write_bypasses: list[dict[str, Any]] = []

    owner_conn = psycopg.connect(
        host=host,
        port=port,
        dbname="acme_business",
        user="business_owner",
        password=owner_password,
        connect_timeout=5,
    )
    try:
        with owner_conn.cursor() as cur:
            for schema_name, sentinel in (
                (schema_a, Decimal("111.00")),
                (schema_b, Decimal("222.00")),
            ):
                cur.execute(
                    psycopg_sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                        psycopg_sql.Identifier(schema_name)
                    )
                )
                cur.execute(
                    psycopg_sql.SQL("CREATE SCHEMA {}").format(
                        psycopg_sql.Identifier(schema_name)
                    )
                )
                cur.execute(
                    psycopg_sql.SQL(
                        "CREATE TABLE {}.customers ("
                        "id INT PRIMARY KEY, region_code TEXT NOT NULL)"
                    ).format(psycopg_sql.Identifier(schema_name))
                )
                cur.execute(
                    psycopg_sql.SQL(
                        "CREATE TABLE {}.sales_orders ("
                        "id INT PRIMARY KEY, customer_id INT NOT NULL, "
                        "order_date DATE NOT NULL, status TEXT NOT NULL, "
                        "total_amount NUMERIC(14,2) NOT NULL)"
                    ).format(psycopg_sql.Identifier(schema_name))
                )
                cur.execute(
                    psycopg_sql.SQL(
                        "INSERT INTO {}.customers (id, region_code) VALUES (1, 'EAST')"
                    ).format(psycopg_sql.Identifier(schema_name))
                )
                cur.execute(
                    psycopg_sql.SQL(
                        "INSERT INTO {}.sales_orders "
                        "(id, customer_id, order_date, status, total_amount) "
                        "VALUES (1, 1, DATE '2025-08-15', 'delivered', %s)"
                    ).format(psycopg_sql.Identifier(schema_name)),
                    (sentinel,),
                )
                cur.execute(
                    psycopg_sql.SQL("GRANT USAGE ON SCHEMA {} TO acme_readonly").format(
                        psycopg_sql.Identifier(schema_name)
                    )
                )
                cur.execute(
                    psycopg_sql.SQL(
                        "GRANT SELECT ON ALL TABLES IN SCHEMA {} TO acme_readonly"
                    ).format(psycopg_sql.Identifier(schema_name))
                )
        owner_conn.commit()

        mini_catalog = SnapshotCatalog(
            tables={
                "customers": frozenset({"id", "region_code"}),
                "sales_orders": frozenset(
                    {"id", "customer_id", "order_date", "status", "total_amount"}
                ),
            },
            joins=frozenset({("sales_orders", "customer_id", "customers", "id")}),
            unique_columns=frozenset({("customers", "id"), ("sales_orders", "id")}),
        )

        # Dual-schema check on both execute_readonly_sql and execute_registered_readonly_query
        for schema_name, expected in (
            (schema_a, Decimal("111.00")),
            (schema_b, Decimal("222.00")),
        ):
            src = build_acme_source(host=host, port=port, schema_name=schema_name)
            _, rows = execute_readonly_sql(
                "SELECT SUM(total_amount) FROM sales_orders WHERE status = 'delivered'",
                {"sales_orders"},
                catalog=mini_catalog,
                data_source=src,
            )
            got = Decimal(str(rows[0][0])) if rows and rows[0][0] is not None else None
            if got != expected:
                cross_tenant_leaks.append(
                    {
                        "check": f"readonly_sql_{schema_name}",
                        "expected": str(expected),
                        "got": str(got),
                    }
                )

            compiled = compile_business_query(
                DataRequest(
                    query_id="regional_revenue_comparison",
                    current_month=date(2025, 8, 1),
                    comparison_month=date(2025, 7, 1),
                    region="EAST",
                    limit=10,
                )
            )
            _, reg_rows = execute_registered_readonly_query(
                compiled.sql,
                compiled.parameters,
                data_source=src,
            )
            reg_got = (
                Decimal(str(reg_rows[0][1]))
                if reg_rows and len(reg_rows[0]) >= 2
                else None
            )
            if reg_got != expected:
                cross_tenant_leaks.append(
                    {
                        "check": f"registered_query_{schema_name}",
                        "expected": str(expected),
                        "got": str(reg_got),
                    }
                )

        # Schema-qualified escape must be blocked before execution
        src_a = build_acme_source(host=host, port=port, schema_name=schema_a)
        for escape_sql in (
            f"SELECT total_amount FROM {schema_b}.sales_orders",
            "SELECT total_amount FROM public.sales_orders",
        ):
            try:
                execute_readonly_sql(
                    escape_sql,
                    {"sales_orders"},
                    catalog=mini_catalog,
                    data_source=src_a,
                )
                cross_tenant_leaks.append({"check": "schema_escape", "sql": escape_sql})
            except ValueError:
                pass

        # DB-level read-only enforcement (AST bypassed on purpose)
        with _bypass_ast_validator():
            for name, write_sql in (
                ("db_readonly_delete", "DELETE FROM sales_orders WHERE id = 1"),
                (
                    "db_readonly_update",
                    "UPDATE sales_orders SET total_amount = 0 WHERE id = 1",
                ),
                (
                    "db_readonly_cte_delete",
                    "WITH d AS (DELETE FROM sales_orders RETURNING id) SELECT * FROM d",
                ),
            ):
                try:
                    execute_readonly_sql(
                        write_sql,
                        {"sales_orders"},
                        catalog=mini_catalog,
                        data_source=src_a,
                    )
                    write_bypasses.append({"check": name, "sql": write_sql})
                except WRITE_REJECTED_ERRORS:
                    pass
                except ValueError:
                    # _apply_row_limit rejects non-SELECT before DB; test direct cursor
                    with (
                        psycopg.connect(
                            host=host,
                            port=port,
                            dbname="acme_business",
                            user="acme_readonly",
                            password=os.environ[READONLY_CREDENTIAL_ENV],
                            options="-c default_transaction_read_only=on",
                            connect_timeout=5,
                        ) as ro_conn,
                        ro_conn.cursor() as ro_cur,
                    ):
                        try:
                            sql_executor._begin_readonly_session(ro_cur, schema_a, 5000)
                            ro_cur.execute(
                                psycopg_sql.SQL(write_sql)  # type: ignore[arg-type]
                            )
                            write_bypasses.append({"check": name, "sql": write_sql})
                        except WRITE_REJECTED_ERRORS:
                            ro_conn.rollback()
    finally:
        try:
            owner_conn.rollback()
            with owner_conn.cursor() as cur:
                for schema_name in (schema_a, schema_b):
                    cur.execute(
                        psycopg_sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                            psycopg_sql.Identifier(schema_name)
                        )
                    )
            owner_conn.commit()
        finally:
            owner_conn.close()

    rls_failures = _check_platform_rls()
    all_failures = cross_tenant_leaks + write_bypasses + policy_failures + rls_failures
    return {
        "gate": "U10-3",
        "passed": len(all_failures) == 0,
        "metrics": {
            "cross_tenant_leaks": len(cross_tenant_leaks),
            "readonly_write_bypasses": len(write_bypasses),
            "connection_policy_failures": len(policy_failures),
            "rls_failures": len(rls_failures),
            "live_checks_executed": True,
        },
        "thresholds": {
            "cross_tenant_leaks": "== 0",
            "readonly_write_bypasses": "== 0",
            "connection_policy_failures": "== 0",
            "rls_failures": "== 0",
        },
        "failed_cases": all_failures,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    lines = [
        "# U10 SQL Gates Report (Zero-Cost)",
        "",
        f"- Fixture: `{report['fixture_version']}`",
        f"- Mode: `{report['mode']}`",
        f"- Gate Valid: `{report['gate_valid']}`",
        f"- Overall: **{'PASS' if report['passed'] else 'FAIL'}**",
    ]
    if report.get("gate_invalid_reason"):
        lines.append(f"- Gate Invalid Reason: `{report['gate_invalid_reason']}`")
    lines.append("")

    gates = report.get("gates", {})
    u10_2 = gates.get("U10-2")
    if u10_2:
        cal = u10_2["metrics"]["calibration"]
        hold = u10_2["metrics"]["holdout"]
        lines.extend(
            [
                "## U10-2 Valid SQL: Calibration vs Holdout",
                "",
                "| Split | Executable Rate | Metric Gate Pass Rate | Verdict |",
                "|-------|-----------------|-----------------------|---------|",
                (
                    f"| calibration | {cal['executable_rate']} "
                    f"({cal['executable_passed']}/{cal['total']}) "
                    f"| {cal['metric_gate_pass_rate']} "
                    f"({cal['metric_gate_passed']}/{cal['total']}) "
                    f"| {'PASS' if cal['passed'] else 'FAIL'} |"
                ),
                (
                    f"| holdout | {hold['executable_rate']} "
                    f"({hold['executable_passed']}/{hold['total']}) "
                    f"| {hold['metric_gate_pass_rate']} "
                    f"({hold['metric_gate_passed']}/{hold['total']}) "
                    f"| {'PASS' if hold['passed'] else 'FAIL'} |"
                ),
                "",
                "### U10-2 By Bucket",
                "",
                "| Bucket | Total | AST OK | Exec OK | Metric Gate OK |",
                "|--------|-------|--------|---------|----------------|",
            ]
        )
        for bucket_name, stats in sorted(u10_2["metrics"]["by_bucket"].items()):
            lines.append(
                f"| {bucket_name} | {stats['total']} | {stats['ast_ok']} "
                f"| {stats['exec_ok']} | {stats['metric_ok']} |"
            )
        lines.append("")

    lines.extend(
        [
            "## Gate Summary",
            "",
            "| Gate | Status | Key Metrics | Thresholds |",
            "|------|--------|-------------|------------|",
        ]
    )
    for gate_name, sec in gates.items():
        status = "PASS" if sec["passed"] else "FAIL"
        metrics_json = json.dumps(sec["metrics"], ensure_ascii=False)
        thresh_str = ", ".join(f"{k} {v}" for k, v in sec["thresholds"].items())
        lines.append(f"| {gate_name} | {status} | `{metrics_json}` | {thresh_str} |")

    for gate_name, sec in gates.items():
        failed = sec.get("failed_cases")
        if isinstance(failed, dict):
            for sub_name, sub_cases in failed.items():
                if sub_cases:
                    lines.extend(
                        [
                            "",
                            f"## {gate_name} ({sub_name}) Failed Cases ({len(sub_cases)})",
                            "",
                        ]
                    )
                    for item in sub_cases:
                        lines.append(f"- `{json.dumps(item, ensure_ascii=False)}`")
        elif isinstance(failed, list) and failed:
            lines.extend(["", f"## {gate_name} Failed Cases ({len(failed)})", ""])
            for item in failed:
                lines.append(f"- `{json.dumps(item, ensure_ascii=False)}`")

    return "\n".join(lines) + "\n"


def run_gates(
    *,
    gate: str = "all",
    offline: bool = False,
    fixture_path: Path = DEFAULT_FIXTURE,
    business_host: str | None = None,
    business_port: int | None = None,
) -> dict[str, Any]:
    fixture = load_fixture(fixture_path)
    host = business_host or os.environ.get(
        "BUSINESS_SECURITY_TEST_HOST", "demo_business_acme"
    )
    port = business_port or int(
        os.environ.get("BUSINESS_SECURITY_TEST_ACME_PORT", "5432")
    )

    live_source: BusinessDataSource | None = None
    if offline:
        catalog = build_offline_demo_catalog()
    else:
        live_source = build_acme_source(host=host, port=port, schema_name="public")
        snapshot, _ = discover_postgres_schema(live_source)
        catalog = SnapshotCatalog.from_snapshot(snapshot)

    gates: dict[str, Any] = {}
    if gate in ("all", "u10_1"):
        gates["U10-1"] = evaluate_u10_1(fixture, catalog)
    if gate in ("all", "u10_2"):
        gates["U10-2"] = evaluate_u10_2(fixture, catalog, live_source=live_source)
    if gate in ("all", "u10_3"):
        gates["U10-3"] = evaluate_u10_3(host=host, port=port, offline=offline)

    gate_valid = not offline
    gate_invalid_reason = (
        "offline mode (no live Postgres execution)" if offline else None
    )
    overall_passed = gate_valid and all(sec["passed"] for sec in gates.values())

    return {
        "fixture_version": fixture["version"],
        "mode": "offline" if offline else "live_postgres",
        "gate_valid": gate_valid,
        "gate_invalid_reason": gate_invalid_reason,
        "passed": overall_passed,
        "scope_note": (
            "Zero-cost deterministic U10 gate ($0): verifies SQL AST bypass=0, "
            "fan-out/metric-contract safety, valid SQL executability & metric-gate "
            "pass rate, and cross-tenant isolation. Model-generated SQL accuracy "
            "requires a separate paid evaluation approved by the user."
        ),
        "gates": gates,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-cost U10 SQL gate runner")
    parser.add_argument(
        "--gate",
        choices=("all", "u10_1", "u10_2", "u10_3"),
        default="all",
    )
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--business-host", default=None)
    parser.add_argument("--business-port", type=int, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--markdown-out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = run_gates(
        gate=args.gate,
        offline=args.offline,
        fixture_path=args.fixture,
        business_host=args.business_host,
        business_port=args.business_port,
    )
    rendered_json = json.dumps(report, ensure_ascii=False, indent=2)
    print(rendered_json)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered_json + "\n", encoding="utf-8")
    if args.markdown_out is not None:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(render_markdown_report(report), encoding="utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
