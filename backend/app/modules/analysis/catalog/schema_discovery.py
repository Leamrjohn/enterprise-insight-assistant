"""Read PostgreSQL metadata into a tenant-scoped query catalog."""

from __future__ import annotations

import copy
import hashlib
import json
import logging

import psycopg
from app.modules.analysis.catalog.semantic_catalog import ENTITY_VALUE_COLUMNS
from app.modules.analysis.catalog.snapshot_catalog import (
    CREDENTIAL_COLUMN,
    PERSONAL_COLUMN,
)
from app.modules.organizations.connections import resolve_connection
from app.modules.organizations.models import BusinessDataSource
from psycopg import sql

logger = logging.getLogger(__name__)
ENTITY_VALUE_LIMIT = 5000  # per column; matching only needs the names, not every row


def discover_postgres_schema(source: BusinessDataSource) -> tuple[dict, str]:
    if source.dialect != "postgresql":
        raise ValueError("Only PostgreSQL discovery is supported")
    config = resolve_connection(source)
    schema = config["schema"]
    with (
        psycopg.connect(
            host=config["host"],
            port=config["port"],
            dbname=config["dbname"],
            user=config["user"],
            password=config["password"],
            connect_timeout=5,
            options="-c default_transaction_read_only=on",
        ) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute(
            """
                SELECT table_name, column_name, data_type, is_nullable
                FROM information_schema.columns
                WHERE table_schema = %s
                ORDER BY table_name, ordinal_position
                """,
            (schema,),
        )
        rows = cursor.fetchall()
        cursor.execute(
            """
                SELECT
                    child_table.relname AS left_table,
                    child_column.attname AS left_column,
                    parent_table.relname AS right_table,
                    parent_column.attname AS right_column
                FROM pg_catalog.pg_constraint AS foreign_key
                JOIN pg_catalog.pg_class AS child_table
                  ON child_table.oid = foreign_key.conrelid
                JOIN pg_catalog.pg_namespace AS child_namespace
                  ON child_namespace.oid = child_table.relnamespace
                JOIN pg_catalog.pg_class AS parent_table
                  ON parent_table.oid = foreign_key.confrelid
                JOIN pg_catalog.pg_attribute AS child_column
                  ON child_column.attrelid = child_table.oid
                 AND child_column.attnum = foreign_key.conkey[1]
                JOIN pg_catalog.pg_attribute AS parent_column
                  ON parent_column.attrelid = parent_table.oid
                 AND parent_column.attnum = foreign_key.confkey[1]
                WHERE foreign_key.contype = 'f'
                  AND child_namespace.nspname = %s
                  AND array_length(foreign_key.conkey, 1) = 1
                  AND array_length(foreign_key.confkey, 1) = 1
                ORDER BY child_table.relname, child_column.attname
                """,
            (schema,),
        )
        join_rows = cursor.fetchall()
        # P0-d2: single-column primary keys and unique constraints; a foreign key on
        # a unique column is one-to-one, so joining from its parent repeats no row.
        cursor.execute(
            """
                SELECT key_table.relname, key_column.attname
                FROM pg_catalog.pg_constraint AS key_constraint
                JOIN pg_catalog.pg_class AS key_table
                  ON key_table.oid = key_constraint.conrelid
                JOIN pg_catalog.pg_namespace AS key_namespace
                  ON key_namespace.oid = key_table.relnamespace
                JOIN pg_catalog.pg_attribute AS key_column
                  ON key_column.attrelid = key_table.oid
                 AND key_column.attnum = key_constraint.conkey[1]
                WHERE key_constraint.contype IN ('p', 'u')
                  AND key_namespace.nspname = %s
                  AND array_length(key_constraint.conkey, 1) = 1
                ORDER BY key_table.relname, key_column.attname
                """,
            (schema,),
        )
        unique_rows = cursor.fetchall()
        tables: dict[str, list[dict]] = {}
        for table_name, column_name, data_type, is_nullable in rows:
            tables.setdefault(table_name, []).append(
                {
                    "name": column_name,
                    "type": data_type,
                    "nullable": is_nullable == "YES",
                }
            )
        entity_values = _read_entity_values(connection, cursor, schema, tables)
    catalog = {
        "dialect": "postgresql",
        "schema": schema,
        "tables": tables,
        "joins": [
            {
                "left_table": left_table,
                "left_column": left_column,
                "right_table": right_table,
                "right_column": right_column,
            }
            for left_table, left_column, right_table, right_column in join_rows
        ],
        "unique_columns": [
            {"table": table, "column": column} for table, column in unique_rows
        ],
    }
    encoded = json.dumps(catalog, ensure_ascii=False, sort_keys=True).encode()
    fingerprint = hashlib.sha256(encoded).hexdigest()
    # Values are data, not structure: added after the fingerprint so a new customer
    # does not read as a schema change.
    if entity_values:
        catalog["entity_values"] = entity_values
    return catalog, fingerprint


def mark_exposure(catalog: dict, previous: dict | None) -> None:
    """N-13: set each column's "exposed" flag in a newly discovered catalog.

    A column the active snapshot already has keeps the admin's choice (no flag
    there = open); a new column starts open unless it looks personal or secret.
    Called after the fingerprint, which describes structure only.
    """
    before = {
        (table, column["name"]): column.get("exposed", True) is not False
        for table, columns in ((previous or {}).get("tables") or {}).items()
        for column in columns
        if isinstance(column, dict)
    }
    for table, columns in catalog["tables"].items():
        for column in columns:
            name = column["name"]
            default = not (
                CREDENTIAL_COLUMN.search(name) or PERSONAL_COLUMN.search(name)
            )
            column["exposed"] = before.get(
                (table, name), default
            ) and not CREDENTIAL_COLUMN.search(name)
    _drop_closed_values(catalog)


def _drop_closed_values(catalog: dict) -> None:
    """Values of a closed column must not be stored for the planner either."""
    values = catalog.get("entity_values") or {}
    for qualified in list(values):
        table, _, name = qualified.partition(".")
        if not any(
            c["name"] == name and c["exposed"] for c in catalog["tables"].get(table, ())
        ):
            del values[qualified]


def _opened(catalog: dict) -> set[str]:
    return {
        f"{table}.{column['name']}"
        for table, columns in (catalog.get("tables") or {}).items()
        for column in columns
        if isinstance(column, dict) and column.get("exposed", True) is not False
    }


def apply_exposure(
    catalog: dict, open_columns: dict[str, list[str]]
) -> tuple[dict, set[str], set[str]]:
    """N-13: a copy of catalog where exactly open_columns are open.

    Tables left out are closed.  Unknown tables/columns and credentials raise
    ValueError.  Returns (new catalog, open before, open after) as
    "table.column" sets for the audit line.
    """
    tables = catalog.get("tables") or {}
    for table, columns in open_columns.items():
        known = {c["name"] for c in tables.get(table, ()) if isinstance(c, dict)}
        if not known:
            raise ValueError(f"表 {table} 不在该结构快照中")
        for name in columns:
            if name not in known:
                raise ValueError(f"列 {table}.{name} 不在该结构快照中")
            if CREDENTIAL_COLUMN.search(name):
                raise ValueError(f"列 {table}.{name} 是账号凭据，不能开放给分析")
    updated = copy.deepcopy(catalog)  # a new object, so SQLAlchemy saves the JSONB
    for table, columns in updated["tables"].items():
        wanted = set(open_columns.get(table, ()))
        for column in columns:
            if isinstance(column, dict):
                column["exposed"] = column.get("name") in wanted
    _drop_closed_values(updated)  # codex #2137: closing later drops them too
    return updated, _opened(catalog), _opened(updated)


def _read_entity_values(
    connection, cursor, schema: str, tables: dict[str, list[dict]]
) -> dict[str, list[str]]:
    """Distinct values of the declared entity columns this source actually has.

    Runs on the discovery connection, so it stays read-only and tenant-scoped.
    shortcut: values refresh only when an admin re-runs discovery; add a scheduled
    refresh if entities change between discoveries.
    """
    columns = [
        qualified
        for qualified in ENTITY_VALUE_COLUMNS
        if qualified.split(".", 1)[1]
        in {column["name"] for column in tables.get(qualified.split(".", 1)[0], [])}
    ]
    if not columns:
        return {}
    cursor.execute("SET statement_timeout = 3000")
    values: dict[str, list[str]] = {}
    for qualified in columns:
        table, column = qualified.split(".", 1)
        query = sql.SQL(
            "SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL "
            "ORDER BY 1 LIMIT {limit}"
        ).format(
            column=sql.Identifier(column),
            table=sql.Identifier(schema, table),
            limit=sql.Literal(ENTITY_VALUE_LIMIT),
        )
        try:
            with connection.transaction():
                cursor.execute(query)
                found = [str(row[0]) for row in cursor.fetchall()]
        except psycopg.Error:
            logger.warning("entity value discovery skipped column %s", qualified)
            continue
        if found:
            values[qualified] = found
    return values
