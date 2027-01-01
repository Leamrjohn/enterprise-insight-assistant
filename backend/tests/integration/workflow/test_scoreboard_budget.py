"""A1c: the scoreboard's spend cap reads the real call ledger."""

from decimal import Decimal
from uuid import uuid4

from app.modules.organizations.models import Company
from app.modules.workflow.audit.model_call import ModelCallRecord
from scripts.evaluation.run_scoreboard import budget_stop
from sqlalchemy import select
from tests.integration.organizations.test_w43_model_spend_api import _spent


def test_spend_counts_reservations_and_an_unpriced_call_stops(
    db_session, test_user
) -> None:
    company, other = (Company(name=f"cap-{uuid4().hex}") for _ in range(2))
    db_session.add_all((company, other))
    db_session.flush()
    _spent(db_session, company.id, test_user.id, "0.3", "0.2")
    _spent(db_session, other.id, test_user.id, "9")  # another run's tenant

    def check():
        return budget_stop(
            db_session, company.id, Decimal(1), Decimal("0.1"), Decimal(0)
        )

    assert check() == (None, Decimal("0.5"))

    call = db_session.scalars(
        select(ModelCallRecord).where(ModelCallRecord.cost == Decimal("0.3"))
    ).one()
    call.billing_status, call.cost, call.reserved_cost = "unknown", None, Decimal("0.8")
    db_session.flush()
    assert check() == ("budget_cap_reached", Decimal("1.0"))

    call.reserved_cost = None
    db_session.flush()
    assert check()[0] == "spend_unreadable"
