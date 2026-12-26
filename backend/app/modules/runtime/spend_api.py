"""W4-3: this month's model spend, and the caps a company's owner sets on it."""

import logging
from decimal import Decimal
from typing import Annotated

from app.core.settings import get_settings
from app.db.session import get_db
from app.modules.identity.models import User
from app.modules.organizations.access import (
    CurrentCompanyContext,
    get_current_company_context,
    require_owner,
)
from app.modules.organizations.models import Company, CompanyMember
from app.modules.runtime.model_governance import company_month_spend
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

router = APIRouter()
logger = logging.getLogger(__name__)

# USD a month; None removes the cap.
Cap = Annotated[Decimal, Field(ge=0, max_digits=8, decimal_places=2)] | None


class CompanyCapsUpdate(BaseModel):
    """A field left out keeps its cap, so a stale page cannot undo another's."""

    company: Cap = None
    member: Cap = None


class MemberCapUpdate(BaseModel):
    cap: Cap


class MemberSpendOut(BaseModel):
    member_id: int
    user_name: str
    spent: Decimal
    cap: Decimal | None


class CompanySpendOut(BaseModel):
    spent: Decimal
    # What applies now, the most the owner may set, and what the owner did set.
    cap: Decimal
    highest_cap: Decimal
    own_cap: Decimal | None
    member_cap: Decimal | None
    members: list[MemberSpendOut]


class ModelSpendOut(BaseModel):
    """``spent`` and ``cap`` are the caller's own; only an owner gets ``company``."""

    enabled: bool
    spent: Decimal = Decimal(0)
    cap: Decimal | None = None
    company: CompanySpendOut | None = None


def _company_cap(own_cap: Decimal | None) -> Decimal:
    highest = get_settings().company_monthly_model_max_cost
    return highest if own_cap is None else min(highest, own_cap)


def _check(cap: Decimal | None, highest: Decimal) -> None:
    if cap is not None and cap > highest:
        raise HTTPException(
            status_code=422, detail="model cap exceeds the one above it"
        )


def _require_enabled() -> None:
    if not get_settings().model_spend_layers_enabled:
        raise HTTPException(status_code=409, detail="model spend caps are switched off")


def _spend_out(db: Session, context: CurrentCompanyContext) -> ModelSpendOut:
    company = context.company
    total, by_user = company_month_spend(db, company_id=company.id)
    own = context.membership.monthly_model_max_cost
    result = ModelSpendOut(
        enabled=True,
        spent=by_user.get(context.user.id, Decimal(0)),
        cap=company.member_monthly_model_max_cost if own is None else own,
    )
    if context.role == "owner":
        members = (
            db.query(CompanyMember, User.name)
            .join(User, User.id == CompanyMember.user_id)
            .filter(CompanyMember.company_id == company.id)
            .order_by(CompanyMember.id)
        )
        result.company = CompanySpendOut(
            spent=total,
            cap=_company_cap(company.monthly_model_max_cost),
            highest_cap=get_settings().company_monthly_model_max_cost,
            own_cap=company.monthly_model_max_cost,
            member_cap=company.member_monthly_model_max_cost,
            members=[
                MemberSpendOut(
                    member_id=member.id,
                    user_name=name,
                    spent=by_user.get(member.user_id, Decimal(0)),
                    cap=member.monthly_model_max_cost,
                )
                for member, name in members
            ],
        )
    return result


@router.get("/company/model-spend", response_model=ModelSpendOut)
def get_model_spend(
    context: CurrentCompanyContext = Depends(get_current_company_context),
    db: Session = Depends(get_db),
) -> ModelSpendOut:
    if not get_settings().model_spend_layers_enabled:
        return ModelSpendOut(enabled=False)
    return _spend_out(db, context)


@router.patch("/company/model-caps", response_model=ModelSpendOut)
def set_company_caps(
    request: CompanyCapsUpdate,
    context: CurrentCompanyContext = Depends(require_owner),
    db: Session = Depends(get_db),
) -> ModelSpendOut:
    _require_enabled()
    company: Company = context.company
    old = (company.monthly_model_max_cost, company.member_monthly_model_max_cost)
    sent = request.model_dump(exclude_unset=True)
    new = (sent.get("company", old[0]), sent.get("member", old[1]))
    if "company" in sent:
        _check(new[0], _company_cap(None))
    _check(new[1], _company_cap(new[0]))
    company.monthly_model_max_cost, company.member_monthly_model_max_cost = new
    db.commit()
    # shortcut: no audit-event table yet; a log line is the record.
    logger.info(
        "company %s model caps (company, member) set by user %s: %s -> %s",
        company.id,
        context.user.id,
        [str(cap) for cap in old],
        [str(cap) for cap in new],
    )
    return _spend_out(db, context)


@router.put("/company/members/{member_id}/model-cap", response_model=ModelSpendOut)
def set_member_cap(
    member_id: int,
    request: MemberCapUpdate,
    context: CurrentCompanyContext = Depends(require_owner),
    db: Session = Depends(get_db),
) -> ModelSpendOut:
    _require_enabled()
    _check(request.cap, _company_cap(context.company.monthly_model_max_cost))
    member = (
        db.query(CompanyMember)
        .filter_by(id=member_id, company_id=context.company.id)
        .one_or_none()
    )
    if member is None:
        raise HTTPException(status_code=404, detail="member not found")
    old = member.monthly_model_max_cost
    member.monthly_model_max_cost = request.cap
    db.commit()
    logger.info(
        "company %s member %s model cap set by user %s: %s -> %s",
        context.company.id,
        member_id,
        context.user.id,
        old,
        request.cap,
    )
    return _spend_out(db, context)
