"""Adapter from a persisted tenant schema snapshot to SQL validation rules."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# W0-16 (user approved #2031): account secrets are never business data.
CREDENTIAL_COLUMN = re.compile(
    r"(?:^|_)(?:password|passwd|pwd|secret|api_?key|private_?key|credentials?)"
    r"(?:_|$)|(?:^|_)(?:token|salt)$|密码|口令",
    re.IGNORECASE,
)


# N-13: personal data starts closed when a column is first discovered; an admin
# may open it.  Credentials can never be opened.
PERSONAL_COLUMN = re.compile(
    r"(?:^|_)(?:id_?card|id_?number|phone|mobile|tel|email|e_?mail|address|addr"
    r"|salary|wage|bank_?(?:account|card)|iban)(?:_|$)"
    r"|身份证|手机|电话|邮箱|住址|地址|工资|薪资|薪酬|银行卡|银行账号",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SnapshotCatalog:
    """Only exposes metadata discovered from one business data source."""

    tables: dict[str, frozenset[str]]
    joins: frozenset[tuple[str, str, str, str]]
    # P0-d2: (table, column) pairs that hold one value per row.  Snapshots taken
    # before this field existed have none, so every join is judged as one-to-many.
    unique_columns: frozenset[tuple[str, str]] = frozenset()
    # ("table.column", value) pairs read at discovery; snapshots without them
    # simply ground no entities.
    entity_values: tuple[tuple[str, str], ...] = ()
    # N-13: columns an admin left closed.  Only the SQL validator reads these, to
    # resolve an unqualified name to the table PostgreSQL would read it from;
    # they never reach the planner, joins or entity values.
    hidden_columns: dict[str, frozenset[str]] = field(default_factory=dict)
    # W2-1: (table, column) pairs the source declares NOT NULL; an aggregate of one
    # is NULL only when it had no rows.  As of the snapshot, not of the query.
    not_null_columns: frozenset[tuple[str, str]] = frozenset()

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any]) -> SnapshotCatalog:
        # Malformed persisted JSON is an invalid snapshot value, not an API type error.
        raw_tables = snapshot.get("tables")
        if not isinstance(raw_tables, dict):
            raise ValueError("Schema snapshot is missing tables metadata")  # noqa: TRY004

        tables: dict[str, frozenset[str]] = {}
        hidden: dict[str, frozenset[str]] = {}
        known: dict[str, frozenset[str]] = {}
        not_null: set[tuple[str, str]] = set()
        for table_name, raw_columns in raw_tables.items():
            if not isinstance(table_name, str) or not isinstance(raw_columns, list):
                raise ValueError("Schema snapshot contains invalid table metadata")  # noqa: TRY004
            named = [
                column
                for column in raw_columns
                if isinstance(column, dict) and isinstance(column.get("name"), str)
            ]
            if not named:
                raise ValueError(f"Schema snapshot table {table_name!r} has no columns")
            # No "exposed" key = open: snapshots from before N-13 stay as they were.
            open_columns = {
                c["name"] for c in named if c.get("exposed", True) is not False
            }
            closed = {c["name"] for c in named} - open_columns
            known[table_name] = frozenset(open_columns | closed)
            not_null |= {
                (table_name, c["name"])
                for c in named
                if c.get("nullable") is False and c["name"] in open_columns
            }
            if open_columns:
                tables[table_name] = frozenset(open_columns)
            if closed:
                hidden[table_name] = frozenset(closed)

        def is_open(table: str, column: str) -> bool:
            if column not in known.get(table, ()):
                raise ValueError(
                    "Schema snapshot metadata references an unknown table or column"
                )
            return column in tables.get(table, ())

        joins: set[tuple[str, str, str, str]] = set()
        raw_joins = snapshot.get("joins", [])
        if not isinstance(raw_joins, list):
            raise ValueError("Schema snapshot contains invalid join metadata")  # noqa: TRY004
        for join in raw_joins:
            if not isinstance(join, dict):
                raise ValueError("Schema snapshot contains invalid join metadata")  # noqa: TRY004
            left_table = join.get("left_table")
            left_column = join.get("left_column")
            right_table = join.get("right_table")
            right_column = join.get("right_column")
            if not (
                isinstance(left_table, str)
                and isinstance(left_column, str)
                and isinstance(right_table, str)
                and isinstance(right_column, str)
            ):
                raise ValueError("Schema snapshot contains invalid join metadata")  # noqa: TRY004
            # Both ends checked first: a closed left end must not hide a bad right one.
            left_open = is_open(left_table, left_column)
            right_open = is_open(right_table, right_column)
            if left_open and right_open:
                joins.add((left_table, left_column, right_table, right_column))

        unique_columns: set[tuple[str, str]] = set()
        raw_unique = snapshot.get("unique_columns", [])
        if not isinstance(raw_unique, list):
            raise ValueError("Schema snapshot contains invalid unique metadata")  # noqa: TRY004
        for item in raw_unique:
            table = item.get("table") if isinstance(item, dict) else None
            column = item.get("column") if isinstance(item, dict) else None
            if not (
                isinstance(table, str)
                and isinstance(column, str)
                and column in known.get(table, ())
            ):
                raise ValueError(
                    "Schema snapshot unique metadata references an unknown column"
                )
            if is_open(table, column):
                unique_columns.add((table, column))

        entity_values: list[tuple[str, str]] = []
        raw_values = snapshot.get("entity_values", {})
        if not isinstance(raw_values, dict):
            raise ValueError("Schema snapshot contains invalid entity values")  # noqa: TRY004
        for qualified, values in raw_values.items():
            table, _, column = str(qualified).partition(".")
            if column not in known.get(table, ()) or not isinstance(values, list):
                raise ValueError(
                    "Schema snapshot entity values reference an unknown column"
                )
            if not is_open(table, column):
                continue
            entity_values.extend(
                (qualified, value) for value in values if isinstance(value, str)
            )

        return cls(
            tables=tables,
            joins=frozenset(joins),
            unique_columns=frozenset(unique_columns),
            entity_values=tuple(entity_values),
            hidden_columns=hidden,
            not_null_columns=frozenset(not_null),
        )

    def has_table(self, table_name: str) -> bool:
        return table_name in self.tables

    def columns_for(self, table_name: str) -> frozenset[str]:
        return self.tables.get(table_name, frozenset())

    def allows_join(
        self,
        left_table: str,
        left_column: str,
        right_table: str,
        right_column: str,
    ) -> bool:
        return (left_table, left_column, right_table, right_column) in self.joins or (
            right_table,
            right_column,
            left_table,
            left_column,
        ) in self.joins
