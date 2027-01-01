"""A2 PR 3+: execute every v16 reference SQL on a disposable seeded demo database."""

from __future__ import annotations

import importlib.util
import json
import os
import random
import secrets
from pathlib import Path
from types import ModuleType

import psycopg
from app.modules.analysis.catalog.semantic_catalog import BUSINESS_TABLES
from app.modules.analysis.data.sql_validator import validate_sql
from app.modules.evaluation.sql_results import PASSING_VERDICTS, score_result
from psycopg import sql as psql

BACKEND_DIR = Path(__file__).resolve().parents[3]
FIXTURES_DIR = BACKEND_DIR / "tests" / "fixtures" / "evaluation_scoreboard"
SEED_SCRIPT = BACKEND_DIR / "scripts" / "data" / "generate_business_data.py"


def _load_seed_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "v16_generate_business_data", SEED_SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_business_gold_v16_reference_sqls_execute_on_disposable_demo_db() -> None:
    v16 = json.loads(
        (FIXTURES_DIR / "business_gold_v16.json").read_text(encoding="utf-8")
    )
    ref_doc = json.loads(
        (FIXTURES_DIR / "business_gold_v16_reference_sql.json").read_text(
            encoding="utf-8"
        )
    )
    cases_by_id = {c["case_id"]: c for c in v16["cases"]}
    ref_cases: dict[str, dict[str, str]] = ref_doc["cases"]
    assert ref_cases, "expected at least one v16 reference SQL"

    host = os.environ.get("DATABASE_HOST", "127.0.0.1")
    port = int(os.environ.get("DATABASE_PORT", "5432"))
    admin_user = os.environ.get("MIGRATION_DATABASE_USER", "agent_migrator")
    password = os.environ["DATABASE_PASSWORD"]
    maintenance_db = os.environ.get("DATABASE_NAME", "agent_platform_test")
    temp_db = f"v16_demo_{secrets.token_hex(6)}"

    seed_mod = _load_seed_module()
    allowed_tables = set(BUSINESS_TABLES)

    with psycopg.connect(
        host=host,
        port=port,
        user=admin_user,
        password=password,
        dbname=maintenance_db,
        autocommit=True,
    ) as admin_conn:
        with admin_conn.cursor() as cur:
            cur.execute(psql.SQL("CREATE DATABASE {}").format(psql.Identifier(temp_db)))
        try:
            with psycopg.connect(
                host=host,
                port=port,
                user=admin_user,
                password=password,
                dbname=temp_db,
            ) as demo_conn:
                seed_mod.RNG = random.Random(seed_mod.SEED)
                with demo_conn.cursor() as cur:
                    seed_mod.recreate_schema(cur)
                    employees, products, customers, suppliers = (
                        seed_mod.seed_dimensions(cur)
                    )
                    seed_mod.seed_transactions(
                        cur, employees, products, customers, suppliers
                    )
                    seed_mod.create_indexes(cur)
                demo_conn.commit()

                with demo_conn.cursor() as cur:
                    for cid, entry in ref_cases.items():
                        query = entry["reference_sql"]
                        validate_sql(query, allowed_tables)
                        cur.execute(query)
                        actual_rows = [list(row) for row in cur.fetchall()]
                        case = cases_by_id[cid]
                        expected_rows = case.get("expected_reference_rows")
                        verdict = score_result(
                            expect=case["expected_result_shape"],
                            agent_success=True,
                            actual_rows=actual_rows,
                            reference_rows=expected_rows,
                            ordered=case.get("reference_rows_ordered", False),
                            compare_text=case.get("reference_compare_text", False),
                        )
                        assert verdict in PASSING_VERDICTS, (
                            f"{cid}: verdict={verdict}, actual={actual_rows!r}, "
                            f"expected={expected_rows!r}"
                        )
                        if expected_rows is not None:
                            assert len(actual_rows) == len(expected_rows), cid
                            for actual_row, expected_row in zip(
                                actual_rows, expected_rows, strict=True
                            ):
                                assert len(actual_row) == len(expected_row), cid
        finally:
            with admin_conn.cursor() as cur:
                cur.execute(
                    psql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        psql.Identifier(temp_db)
                    )
                )
