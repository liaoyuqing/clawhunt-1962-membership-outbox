"""Three write paths for a confirmed contract snapshot.

new        -> create a membership, point source_contract_id at this contract
renewal    -> create a renewal membership, set the PREVIOUS membership's
              renewed_by to the new id, and raise a warn row when the term
              gap between the two memberships exceeds one day
supplement -> never create a membership; write one membership_change
              carrying the before / after of benefits and term, and apply the
              after-value to the existing membership

The membership / change id is supplied by the caller because it is the id the
S2-CRM service assigned when the external write succeeded. All DB work happens
on the caller's session so the consumer can wrap CRM call + DB writes in one
retryable unit.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import DocContract, Membership, MembershipChange, MembershipWarn
from app.services.contract_type import NEW, RENEWAL, SUPPLEMENT


class WritePlanError(Exception):
    """Raised when a path cannot be executed safely (e.g. renewal with no prior membership)."""


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.fromisoformat(str(value)).date()


def _parse_dt(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value)).replace(tzinfo=timezone.utc)


def _active_membership_for(db: Session, member_enterprise_id: uuid.UUID) -> Membership | None:
    stmt = (
        select(Membership)
        .where(
            Membership.member_enterprise_id == member_enterprise_id,
            Membership.deleted_at.is_(None),
        )
        .order_by(Membership.start_date.desc(), Membership.created_at.desc())
        .limit(1)
    )
    return db.execute(stmt).scalars().first()


def _membership_for_contract_no(db: Session, contract_no: str) -> Membership | None:
    stmt = (
        select(Membership)
        .where(Membership.contract_no == contract_no, Membership.deleted_at.is_(None))
        .order_by(Membership.created_at.desc())
        .limit(1)
    )
    return db.execute(stmt).scalars().first()


def find_previous_membership(db: Session, contract: DocContract) -> Membership | None:
    """Locate the membership a renewal/supplement refers to.

    1. by the referenced original contract number, then
    2. fall back to the enterprise's most recent active membership.
    """
    if contract.referenced_contract_no:
        by_ref = _membership_for_contract_no(db, contract.referenced_contract_no)
        if by_ref is not None:
            return by_ref
    return _active_membership_for(db, contract.member_enterprise_id)


def compute_gap_days(prev_end: datetime | None, new_start: datetime) -> tuple[str, int]:
    """Return (reason, gap_days) describing the term discontinuity.

    reason is one of: none | gap | missing_prev_end | overlap.
    A gap of exactly one day is a normal back-to-back renewal (no warn);
    more than one day, a missing prior end date, or an overlap each warn.
    """
    if prev_end is None:
        return ("missing_prev_end", -1)
    delta = (_as_date(new_start) - _as_date(prev_end)).days
    if delta > 1:
        return ("gap", delta)
    if delta < 0:
        return ("overlap", delta)
    return ("none", delta)


def write_new(db: Session, contract: DocContract, snapshot: dict, membership_id: uuid.UUID) -> dict:
    m = Membership(
        id=membership_id,
        org_id=contract.org_id,
        site_id=contract.site_id,
        created_by=contract.created_by,
        member_enterprise_id=contract.member_enterprise_id,
        contract_no=contract.contract_no,
        source_contract_id=contract.id,
        start_date=_parse_dt(snapshot["start_date"]),
        end_date=_parse_dt(snapshot.get("end_date")),
        benefits=snapshot.get("benefits") or {},
        status="active",
        source_snapshot_id=contract.snapshot_id,
    )
    db.add(m)
    db.flush()
    return {"action": NEW, "membership_id": m.id}


def write_renewal(db: Session, contract: DocContract, snapshot: dict, membership_id: uuid.UUID) -> dict:
    prev = find_previous_membership(db, contract)
    if prev is None:
        raise WritePlanError("renewal_but_no_prior_membership")
    new_start = _parse_dt(snapshot["start_date"])
    m = Membership(
        id=membership_id,
        org_id=contract.org_id,
        site_id=contract.site_id,
        created_by=contract.created_by,
        member_enterprise_id=contract.member_enterprise_id,
        contract_no=contract.contract_no,
        source_contract_id=contract.id,
        start_date=new_start,
        end_date=_parse_dt(snapshot.get("end_date")),
        benefits=snapshot.get("benefits") or {},
        status="active",
        source_snapshot_id=contract.snapshot_id,
    )
    db.add(m)
    db.flush()
    # point the OLD membership at the NEW one
    prev.renewed_by = m.id
    db.flush()
    reason, gap = compute_gap_days(prev.end_date, new_start)
    warn_id = None
    if reason != "none":
        w = MembershipWarn(
            membership_id=m.id,
            previous_membership_id=prev.id,
            contract_id=contract.id,
            warn_type="warn",
            reason=reason,
            prev_end_date=prev.end_date,
            new_start_date=new_start,
            gap_days=gap,
            message=(
                f"renewal term discontinuity: prev_end={prev.end_date} "
                f"new_start={new_start} gap_days={gap} reason={reason}"
            ),
        )
        db.add(w)
        db.flush()
        warn_id = w.id
    return {"action": RENEWAL, "membership_id": m.id, "previous_membership_id": prev.id, "warn_id": warn_id, "gap_reason": reason, "gap_days": gap}


def write_supplement(db: Session, contract: DocContract, snapshot: dict, change_id: uuid.UUID) -> dict:
    prev = find_previous_membership(db, contract)
    if prev is None:
        raise WritePlanError("supplement_but_no_prior_membership")
    before = {
        "benefits": prev.benefits or {},
        "end_date": prev.end_date.isoformat() if prev.end_date else None,
    }
    after = {
        "benefits": snapshot.get("benefits") or (prev.benefits or {}),
        "end_date": snapshot.get("end_date") or (prev.end_date.isoformat() if prev.end_date else None),
    }
    change = MembershipChange(
        id=change_id,
        org_id=contract.org_id,
        site_id=contract.site_id,
        created_by=contract.created_by,
        membership_id=prev.id,
        source_contract_id=contract.id,
        change_type=SUPPLEMENT,
        before_value=before,
        after_value=after,
        source_snapshot_id=contract.snapshot_id,
    )
    db.add(change)
    # apply the supplement to the living membership (no new membership is created)
    prev.benefits = after["benefits"]
    prev.end_date = _parse_dt(after["end_date"]) if after["end_date"] else prev.end_date
    db.flush()
    return {"action": SUPPLEMENT, "membership_id": prev.id, "change_id": change.id, "before": before, "after": after}


WRITERS = {
    NEW: write_new,
    RENEWAL: write_renewal,
    SUPPLEMENT: write_supplement,
}
