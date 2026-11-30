"""AC1: new / renewal / supplement fixtures produce the right records.

Positive: three fixtures each take their path and produce the associated
rows. Negative: an unknown snapshot writes nothing and is sent back to review.
"""
from __future__ import annotations

from sqlalchemy import func, select

from app.consumers.contract_confirmed import process_event
from app.db.models import Membership, MembershipChange
from tests.conftest import load_fixture, seed_contract
from tests.fakes.crm_stub import CRMStub


def _count(db, model):
    return db.execute(select(func.count()).select_from(model)).scalar_one()


def test_new_creates_one_membership(db):
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    res = process_event(db, fx["event"], CRMStub())
    assert res.status == "created"
    assert res.contract_type == "new"
    assert _count(db, Membership) == 1
    m = db.execute(select(Membership)).scalars().one()
    assert m.source_contract_id == contract.id
    assert m.start_date.date().isoformat() == "2026-01-01"
    assert m.end_date.date().isoformat() == "2026-12-31"
    assert m.benefits["seats"] == 20
    db.refresh(contract)
    assert contract.membership_id == m.id
    assert contract.membership_write_status == "success"


def test_renewal_creates_membership_and_sets_renewed_by(db):
    fx = load_fixture("contract_renewal.json")
    contract = seed_contract(db, fx)
    prev = db.execute(select(Membership)).scalars().one()
    res = process_event(db, fx["event"], CRMStub())
    assert res.status == "created"
    assert res.contract_type == "renewal"
    assert _count(db, Membership) == 2
    db.refresh(prev)
    new_m = db.execute(select(Membership).where(Membership.id != prev.id)).scalars().one()
    assert prev.renewed_by == new_m.id
    assert new_m.source_contract_id == contract.id


def test_supplement_creates_change_not_membership(db):
    fx = load_fixture("contract_supplement.json")
    contract = seed_contract(db, fx)
    res = process_event(db, fx["event"], CRMStub())
    assert res.status == "created"
    assert res.contract_type == "supplement"
    assert _count(db, Membership) == 1
    assert _count(db, MembershipChange) == 1
    ch = db.execute(select(MembershipChange)).scalars().one()
    assert ch.before_value["benefits"]["seats"] == 20
    assert ch.after_value["benefits"]["seats"] == 35
    db.refresh(contract)
    assert contract.membership_id is not None


def test_unknown_writes_nothing_and_returns_to_review(db):
    fx = load_fixture("contract_unknown.json")
    contract = seed_contract(db, fx)
    res = process_event(db, fx["event"], CRMStub())
    assert res.status == "pending_review"
    assert res.contract_type == "unknown"
    assert _count(db, Membership) == 0
    assert _count(db, MembershipChange) == 0
    db.refresh(contract)
    assert contract.review_status == "pending_review"
    assert contract.membership_id is None


def test_supplement_with_renewal_keyword_stays_supplement(db):
    # edge case from the classifier contract: a supplement whose title ALSO
    # carries a renewal keyword must still be a supplement (otherwise a
    # second parallel membership would be created and benefits doubled).
    fx = load_fixture("contract_supplement.json")
    fx["contract"]["title"] = "会员权益补充协议（续约调整）"
    fx["contract"]["header_text"] = "就原合同编号 HT-2026-0200 续约事宜签订本补充协议。"
    fx["contract"]["contract_type"] = "unknown"  # force the classifier to run
    seed_contract(db, fx)
    res = process_event(db, fx["event"], CRMStub())
    assert res.contract_type == "supplement"
    assert _count(db, Membership) == 1
    assert _count(db, MembershipChange) == 1


def test_classify_priority_order():
    from app.services.contract_type import classify
    assert classify("会员权益补充协议（续约）", "", None) == "supplement"
    assert classify("续约合同", "", None) == "renewal"
    assert classify("普通合同", "", "HT-2026-0001") == "renewal"
    assert classify("普通合同", "", None) == "new"
    assert classify("", "", None) == "unknown"
