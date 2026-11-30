"""AC2: the same event delivered 3 times writes exactly once.

Positive: three deliveries of the same (contract_id, snapshot_id) leave exactly
one membership / one change and return the same membership id each time.
Negative control: a different snapshot_id for the same contract MUST be able to
write again -- proving the key is two-part, not contract_id alone.
"""
from __future__ import annotations

from sqlalchemy import func, select

from app.consumers.contract_confirmed import process_event
from app.db.models import Membership, MembershipChange
from tests.conftest import load_fixture, seed_contract
from tests.fakes.crm_stub import CRMStub


def _count(db, model):
    return db.execute(select(func.count()).select_from(model)).scalar_one()


def test_three_deliveries_write_once(db):
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    client = CRMStub()
    r1 = process_event(db, fx["event"], client)
    r2 = process_event(db, fx["event"], client)
    r3 = process_event(db, fx["event"], client)
    assert r1.status == "created"
    assert r2.status == "skipped"
    assert r3.status == "skipped"
    # row counts do not grow with delivery count
    assert _count(db, Membership) == 1
    assert _count(db, MembershipChange) == 0
    # the membership id echoed back is identical all three times
    assert r1.membership_id == r2.membership_id == r3.membership_id
    # exactly two skip markers (the 2nd and 3rd delivery)
    skips = [r for r in (r1, r2, r3) if r.detail == "duplicate_event"]
    assert len(skips) == 2


def test_supplement_duplicate_writes_one_change(db):
    fx = load_fixture("contract_supplement.json")
    seed_contract(db, fx)
    client = CRMStub()
    process_event(db, fx["event"], client)
    process_event(db, fx["event"], client)
    process_event(db, fx["event"], client)
    assert _count(db, Membership) == 1
    assert _count(db, MembershipChange) == 1


def test_different_snapshot_same_contract_writes_again(db):
    # negative control: the key is (contract_id, snapshot_id), so a fresh
    # snapshot version of the same contract is a NEW legitimate write.
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    client = CRMStub()
    r1 = process_event(db, fx["event"], client)
    assert r1.status == "created"
    assert _count(db, Membership) == 1
    event2 = dict(fx["event"])
    event2["snapshot_id"] = "snap-new-0002"
    contract.snapshot_id = "snap-new-0002"
    db.flush(); db.commit()
    r2 = process_event(db, event2, client)
    assert r2.status == "created"
    assert _count(db, Membership) == 2

def test_db_unique_constraint_blocks_concurrent_duplicate(engine):
    # Proof that idempotency is enforced by the DATABASE, not only by code:
    # two independent sessions racing to claim the same key -> the second
    # one loses with an IntegrityError, so concurrent deliveries cannot
    # both write even if they interleave before either commits.
    import uuid

    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session

    from app.db.models import Base, IdempotencyKey

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    cid = str(uuid.uuid4())
    s1 = Session(engine)
    s2 = Session(engine)
    try:
        s1.add(IdempotencyKey(contract_id=uuid.UUID(cid), snapshot_id="snap-race"))
        s1.commit()
        s2.add(IdempotencyKey(contract_id=uuid.UUID(cid), snapshot_id="snap-race"))
        raised = False
        try:
            s2.commit()
        except IntegrityError:
            raised = True
            s2.rollback()
        assert raised, "second concurrent claim of the same key must fail"
        n = s1.execute(text("select count(*) from membership_write_key")).scalar_one()
        assert n == 1
    finally:
        s1.close(); s2.close()
        Base.metadata.drop_all(engine)
