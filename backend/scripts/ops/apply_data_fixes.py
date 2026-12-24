"""Apply a company's approved data fixes to its business database (T14).

Run by a person who holds the business database's write credential, never by
the agent: the agent can only stage a fix, and an admin must approve it first.
Dry run by default; --apply writes.  Each fix is a compare-and-set on one
cell: it changes the value only if it is still the value the proposal saw,
otherwise the fix is marked stale and nothing changes.  A fix that would touch
more than one row is rolled back and marked failed.

The write credential comes from DATA_FIX_BUSINESS_URL (never printed).

Run:
    python -m scripts.ops.apply_data_fixes --company-id 1            # dry run
    python -m scripts.ops.apply_data_fixes --company-id 1 --apply
"""

from __future__ import annotations

import argparse
import os
import re
from datetime import UTC, datetime

from app.db.engine import create_value_free_engine
from app.db.session import SessionLocal, set_tenant_scope
from app.main import app  # noqa: F401 - registers every model for the mapper
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.organizations.models import SchemaSnapshot
from app.modules.runtime.writes.platform_models import DataFixProposal, DataSuspicion
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class FixRejected(Exception):
    """The fix may not run: its names left the snapshot or it hit many rows."""


def _latest_catalog(platform: Session, data_source_id: int) -> SnapshotCatalog:
    snapshot = (
        platform.query(SchemaSnapshot)
        .filter_by(data_source_id=data_source_id)
        .order_by(SchemaSnapshot.id.desc())
        .first()
    )
    if snapshot is None:
        raise FixRejected("no schema snapshot for the data source")
    return SnapshotCatalog.from_snapshot(snapshot.catalog)


def update_statement(platform: Session, proposal: DataFixProposal):
    """The compare-and-set UPDATE, with names checked again before quoting."""
    names = (proposal.table_name, proposal.key_column, proposal.column_name)
    columns = _latest_catalog(platform, proposal.data_source_id).columns_for(
        proposal.table_name
    )
    if (
        not all(_IDENTIFIER.match(name) for name in names)
        or not {
            proposal.key_column,
            proposal.column_name,
        }
        <= columns
    ):
        raise FixRejected("table or column is not in the current schema snapshot")
    table, key, column = (f'"{name}"' for name in names)
    # ::text compares any column type with the proposal's text values.
    return text(
        f"UPDATE {table} SET {column} = :new_value "
        f"WHERE {key}::text = :key_value "
        f"AND {column}::text IS NOT DISTINCT FROM :expected_value"
    ).bindparams(
        new_value=proposal.new_value,
        key_value=proposal.key_value,
        expected_value=proposal.expected_value,
    )


def clear_labels(platform: Session, proposal: DataFixProposal, now: datetime) -> None:
    """The fix settled the question: every open label on this cell closes."""
    platform.query(DataSuspicion).filter(
        DataSuspicion.company_id == proposal.company_id,
        DataSuspicion.data_source_id == proposal.data_source_id,
        DataSuspicion.table_name == proposal.table_name,
        DataSuspicion.key_value == proposal.key_value,
        DataSuspicion.column_name == proposal.column_name,
        DataSuspicion.cleared_at.is_(None),
    ).update({"cleared_at": now})


def apply_one(
    business: Connection,
    platform: Session,
    proposal: DataFixProposal,
    *,
    now: datetime,
) -> str:
    """Compare-and-set one approved fix and record the outcome; returns the status.

    1. statement = update_statement(platform, proposal)  (raises FixRejected);
    2. run it on business; result.rowcount says how many rows changed:
       - 1: proposal.status = "applied", proposal.applied_at = now, and
         clear_labels(platform, proposal, now);
       - 0: proposal.status = "stale"  (the value is no longer the expected one);
       - more than 1: raise FixRejected("matched N rows") so the caller's
         business transaction rolls back;
    3. return proposal.status.
    """
    statement = update_statement(platform, proposal)
    changed = business.execute(statement).rowcount
    if changed > 1:
        raise FixRejected(f"matched {changed} rows")
    if changed == 1:
        proposal.status = "applied"
        proposal.applied_at = now
        clear_labels(platform, proposal, now)
    else:
        proposal.status = "stale"
    return proposal.status


def run(company_id: int, *, apply: bool) -> None:
    with SessionLocal() as platform:
        set_tenant_scope(platform, company_id)
        proposals = (
            platform.query(DataFixProposal)
            .filter_by(company_id=company_id, status="approved")
            .order_by(DataFixProposal.id)
            .all()
        )
        for proposal in proposals:
            print(
                f"#{proposal.id} {proposal.table_name} {proposal.key_column}="
                f"{proposal.key_value} {proposal.column_name}: "
                f"{proposal.expected_value!r} -> {proposal.new_value!r}"
            )
        if not apply or not proposals:
            print(f"{len(proposals)} approved fix(es); dry run, nothing written.")
            return
        business_engine = create_value_free_engine(os.environ["DATA_FIX_BUSINESS_URL"])
        now = datetime.now(UTC)
        for proposal in proposals:
            try:
                with business_engine.begin() as business:
                    status = apply_one(business, platform, proposal, now=now)
            except FixRejected as rejected:
                proposal.status, proposal.result_note = "failed", str(rejected)
                status = "failed"
            print(f"#{proposal.id}: {status}")
            platform.commit()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--company-id", type=int, required=True)
    parser.add_argument(
        "--apply", action="store_true", help="write; default is a dry run"
    )
    args = parser.parse_args()
    run(args.company_id, apply=args.apply)


if __name__ == "__main__":
    main()
