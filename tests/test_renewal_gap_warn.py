"""AC4: a renewal with a term discontinuity raises a warn row.

Positive: prev end 2026-12-31, new start 2027-01-02 -> 2 day gap -> 1 warn,
reason="gap", gap_days=2, carrying both term segments.

Reverse controls:
  * exactly 1 day gap (2027-01-01)  -> 0 warn (back-to-back renewal)
  * overlap (start before prev end) -> 1 warn, reason="overlap", gap_days < 0
  * prior membership has no end_date -> 1 warn, reason="missing_prev_end"
"""
from __future__ import annotations

import copy

from sqlalchemy import func, select

from app.consumers.contract_confirmed import process_event
from app.db.models import Membership, MembershipWarn
from tests.conftest import load_fixture, seed_contract
from tests.fakes.crm_stub import CRMStub


def _count(db, model):
    return db.execute(select(func.count()).select_from(model)).scalar_one()


def _renewal_fixture(new_start, prev_end):
    fx = copy.deepcopy(load_fixture("contract_renewal.json"))
    fx["event"]["start_date"] = new_start
    fx["seed_membership"]["end_date"] = prev_end
    return fx


def test_two_day_gap_raises_gap_warn(db):
    fx = _renewal_fixture("2027-01-02", "2026-12-31")
    seed_contract(db, fx)
    res = process_event(db, fx["event"], CRMStub())
    assert res.status == "created"
    assert _count(db, MembershipWarn) == 1
    w = db.execute(select(MembershipWarn)).scalars().one()
    assert w.reason == "gap"
    assert w.gap_days == 2
    assert w.prev_end_date.date().isoformat() == "2026-12-31"
    assert w.new_start_date.date().isoformat() == "2027-01-02"
    assert "2026-12-31" in w.message and "2027-01-02" in w.message
    assert _count(db, Membership) == 2


def test_exactly_one_day_no_warn(db):
    fx = _renewal_fixture("2027-01-01", "2026-12-31")
    seed_contract(db, fx)
    res = process_event(db, fx["event"], CRMStub())
    assert res.status == "created"
    assert _count(db, MembershipWarn) == 0
    assert _count(db, Membership) == 2


def test_overlap_raises_overlap_warn(db):
    fx = _renewal_fixture("2026-12-20", "2026-12-31")
    seed_contract(db, fx)
    res = process_event(db, fx["event"], CRMStub())
    assert res.status == "created"
    assert _count(db, MembershipWarn) == 1
    w = db.execute(select(MembershipWarn)).scalars().one()
    assert w.reason == "overlap"
    assert w.gap_days < 0


def test_missing_prev_end_raises_warn(db):
    fx = _renewal_fixture("2027-01-02", "2026-12-31")
    contract = seed_contract(db, fx)
    prev = db.execute(select(Membership)).scalars().one()
    prev.end_date = None
    db.flush(); db.commit()
    res = process_event(db, fx["event"], CRMStub())
    assert res.status == "created"
    assert _count(db, MembershipWarn) == 1
    w = db.execute(select(MembershipWarn)).scalars().one()
    assert w.reason == "missing_prev_end"
    assert w.gap_days == -1


def test_supplement_never_raises_warn(db):
    fx = load_fixture("contract_supplement.json")
    seed_contract(db, fx)
    res = process_event(db, fx["event"], CRMStub())
    assert res.status == "created"
    assert _count(db, MembershipWarn) == 0
