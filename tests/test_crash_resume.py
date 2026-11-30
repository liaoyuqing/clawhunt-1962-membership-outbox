"""Consistency of the two-phase (claim -> finalize) write path.

The lead precheck finding: the old flow committed membership + the idempotency
key BEFORE writing doc_contract.membership_id back, so a crash in between left
a key saying "processed" and a contract that would never get a membership.
These tests pin the repaired contract down from three sides:
  * a crash before the finalize is RESUMED by the next delivery,
  * a key that is already "claimed" (left by a dead worker) is resumed instead
    of being answered with an empty skip,
  * the invariant "state=done implies doc_contract.membership_id is set" holds
    for the whole table, checked with one SQL statement.
"""
from __future__ import annotations

import uuid

from sqlalchemy import func, select, text

from app.consumers.contract_confirmed import process_event
from app.db.models import IdempotencyKey, Membership, MembershipChange
from tests.conftest import load_fixture, seed_contract
from tests.fakes.crm_stub import CRMStub

DONE_ROW_WITHOUT_BACKLINK = text(
    "select count(*) from membership_write_key k "
    "join doc_contract c on c.id = k.contract_id "
    "where k.state = 'done' and (c.membership_id is null "
    "or c.membership_id is distinct from k.result_membership_id)"
)


def _count(db, model):
    return db.execute(select(func.count()).select_from(model)).scalar_one()


def _key(db, contract_id, snapshot_id):
    return db.execute(
        select(IdempotencyKey).where(
            IdempotencyKey.contract_id == contract_id,
            IdempotencyKey.snapshot_id == snapshot_id,
        )
    ).scalars().first()


class Crash(BaseException):
    """Stands in for the worker process dying."""


def test_second_worker_must_not_assume_a_claim_is_its_own(db):
    """Freshness bookkeeping that marks a brand-new claim as "already existed".

    If a claim is never recognised as fresh, the very first delivery has to run
    the resume branch and the lost-write defect comes back through the front
    door. The claim call must report claimed_now=True on an empty ledger.
    """
    from app.consumers.contract_confirmed import claim_key

    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    key, claimed_now = claim_key(db, contract.id, fx["event"]["snapshot_id"])
    assert claimed_now is True
    assert key.state == "claimed"
    assert key.result_membership_id is None
    # and the second call on the same key must report the opposite
    key2, claimed_now2 = claim_key(db, contract.id, fx["event"]["snapshot_id"])
    assert claimed_now2 is False
    assert key2.state == "claimed"


def test_crash_before_writeback_resumes(db):
    """Crash between T1 (claim) and T2 (finalize) must not lose the write."""
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    client = CRMStub()

    def die(db_session):
        raise Crash("worker killed before finalize")

    try:
        process_event(db, fx["event"], client, before_finalize=die)
    except Crash:
        pass
    else:  # pragma: no cover - the hook must fire
        raise AssertionError("fault hook did not fire")
    db.rollback()

    # after the crash: no membership, contract has no id, key still only CLAIMED
    key = _key(db, contract.id, fx["event"]["snapshot_id"])
    assert key is not None
    assert key.state == "claimed"
    assert _count(db, Membership) == 0
    db.refresh(contract)
    assert contract.membership_id is None
    assert contract.membership_write_status == "pending"
    assert db.execute(DONE_ROW_WITHOUT_BACKLINK).scalar_one() == 0

    # the same event is delivered again -> the claimed key is resumed, not skipped
    res = process_event(db, fx["event"], client, sleep=lambda s: None)
    assert res.status == "resumed"
    assert _count(db, Membership) == 1
    db.refresh(contract)
    assert contract.membership_id is not None
    assert contract.membership_id == res.membership_id
    assert contract.membership_write_status == "success"
    key = _key(db, contract.id, fx["event"]["snapshot_id"])
    assert key.state == "done"
    assert key.result_membership_id == contract.membership_id
    assert key.completed_at is not None
    assert db.execute(DONE_ROW_WITHOUT_BACKLINK).scalar_one() == 0


def test_crash_after_writes_before_commit_rolls_back_then_resumes(db):
    """Crash inside T2 before COMMIT: nothing may leak, and resume must fix it."""
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    client = CRMStub()

    def die(db_session):
        raise Crash("worker killed after T2 writes, before COMMIT")

    try:
        process_event(db, fx["event"], client, before_commit=die)
    except Crash:
        pass
    db.rollback()

    assert _count(db, Membership) == 0
    key = _key(db, contract.id, fx["event"]["snapshot_id"])
    assert key.state == "claimed"
    db.refresh(contract)
    assert contract.membership_id is None

    res = process_event(db, fx["event"], client, sleep=lambda s: None)
    assert res.status == "resumed"
    assert _count(db, Membership) == 1
    db.refresh(contract)
    assert contract.membership_id == res.membership_id
    assert _key(db, contract.id, fx["event"]["snapshot_id"]).state == "done"


def test_claimed_key_resumes_instead_of_skipping(db):
    """A hand-planted CLAIMED key means an abandoned attempt, not a finished one."""
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    db.add(IdempotencyKey(
        contract_id=contract.id,
        snapshot_id=fx["event"]["snapshot_id"],
        state="claimed",
        attempts=1,
    ))
    db.commit()

    res = process_event(db, fx["event"], CRMStub(), sleep=lambda s: None)
    # NOT "skipped" with an empty membership id -- it really completes the write
    assert res.status == "resumed"
    assert res.membership_id is not None
    assert _count(db, Membership) == 1
    db.refresh(contract)
    assert contract.membership_id == res.membership_id
    assert contract.membership_write_status == "success"
    key = _key(db, contract.id, fx["event"]["snapshot_id"])
    assert key.state == "done"
    assert key.attempts == 2  # the abandoned attempt is counted


def test_precheck_defect_adopt_path_would_lose_the_write(db):
    """Reverse control for the exact precheck defect.

    The old ledger line read "commit membership + key, THEN write the contract".
    Modelled here in raw SQL: if the key reaches state=done while the contract
    has not been written back, a re-delivery answers "skipped" with an id the
    contract never received -- the write is silently lost. That is the bug the
    two-phase claim removes, and the invariant query catches it.
    """
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    planted = uuid.uuid4()
    db.execute(
        text(
            "insert into membership_write_key (id, contract_id, snapshot_id, result_membership_id, state, claimed_at, attempts, created_at, updated_at) "
            "values (:id, :cid, :sid, :rid, 'done', now(), 1, now(), now())"
        ),
        {"id": uuid.uuid4(), "cid": contract.id, "sid": fx["event"]["snapshot_id"], "rid": planted},
    )
    db.commit()

    # the broken ledger: done, but the contract still has no membership id
    assert db.execute(DONE_ROW_WITHOUT_BACKLINK).scalar_one() == 1
    res = process_event(db, fx["event"], CRMStub(), sleep=lambda s: None)
    assert res.status == "skipped"
    assert res.membership_id == planted
    db.refresh(contract)
    assert contract.membership_id is None  # the write was lost, exactly as reported
    assert db.execute(DONE_ROW_WITHOUT_BACKLINK).scalar_one() == 1

def test_crash_after_crm_write_adopts_instead_of_duplicating(db):
    """Crash AFTER the CRM accepted the write, BEFORE any local row exists.

    The resume must adopt the CRM id instead of creating a second membership,
    otherwise every crash would double the enterprise's benefits.
    """
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    client = CRMStub()
    try:
        process_event(db, fx["event"], client, before_finalize=lambda s: (_ for _ in ()).throw(Crash("die")))
    except Crash:
        pass
    db.rollback()
    crm_id = list(client.persisted)[0]  # the CRM really holds a membership
    db.execute(
        text(
            "update membership_write_key set result_membership_id = :rid where contract_id = :cid"
        ),
        {"rid": uuid.UUID(crm_id), "cid": contract.id},
    )
    db.commit()

    res = process_event(db, fx["event"], client, sleep=lambda s: None)
    assert res.status == "resumed"
    assert str(res.membership_id) == crm_id
    assert _count(db, Membership) == 1
    db.refresh(contract)
    assert contract.membership_id == res.membership_id
    assert db.execute(DONE_ROW_WITHOUT_BACKLINK).scalar_one() == 0


def test_t2_commit_is_atomic(db):
    """One COMMIT carries membership + change + key=done + contract back-link.

    Proven by reading all four from a SEPARATE connection right after the call:
    they are either all visible or (had the commit not happened) all absent.
    """
    fx = load_fixture("contract_supplement.json")
    contract = seed_contract(db, fx)
    res = process_event(db, fx["event"], CRMStub(), sleep=lambda s: None)
    observer = db.get_bind().connect()
    try:
        mid = observer.execute(text("select membership_id from doc_contract where id = :cid"), {"cid": contract.id}).scalar_one()
        state, rid = observer.execute(text("select state, result_membership_id from membership_write_key where contract_id = :cid"), {"cid": contract.id}).one()
        changes = observer.execute(text("select count(*) from membership_change where source_contract_id = :cid"), {"cid": contract.id}).scalar_one()
    finally:
        observer.close()
    assert mid is not None
    assert state == "done"
    assert rid == mid == res.membership_id
    assert changes == 1

def test_supplement_resume_writes_one_change(db):
    """Resume works for the supplement path too: exactly one change row."""
    fx = load_fixture("contract_supplement.json")
    contract = seed_contract(db, fx)
    client = CRMStub()
    try:
        process_event(db, fx["event"], client, before_finalize=lambda s: (_ for _ in ()).throw(Crash("die")))
    except Crash:
        pass
    db.rollback()
    assert _count(db, MembershipChange) == 0
    res = process_event(db, fx["event"], client, sleep=lambda s: None)
    assert res.status == "resumed"
    assert _count(db, Membership) == 1
    assert _count(db, MembershipChange) == 1
    db.refresh(contract)
    assert contract.membership_id is not None


def test_no_done_key_without_contract_backlink(db):
    """Table-wide invariant, checked with one SQL statement over every path."""
    cases = [
        ("contract_new.json",),
        ("contract_renewal.json",),
        ("contract_supplement.json",),
    ]
    for (name,) in cases:
        fx = load_fixture(name)
        seed_contract(db, fx)
        process_event(db, fx["event"], CRMStub(), sleep=lambda s: None)
    assert db.execute(DONE_ROW_WITHOUT_BACKLINK).scalar_one() == 0
    # positive control: the very same SQL does see a broken row when one exists
    db.execute(
        text(
            "update doc_contract set membership_id = null where id = "
            "(select contract_id from membership_write_key where state = 'done' order by created_at limit 1)"
        )
    )
    db.commit()
    assert db.execute(DONE_ROW_WITHOUT_BACKLINK).scalar_one() == 1
    db.execute(
        text(
            "update doc_contract c set membership_id = k.result_membership_id "
            "from membership_write_key k where k.contract_id = c.id and k.state = 'done'"
        )
    )
    db.commit()
    assert db.execute(DONE_ROW_WITHOUT_BACKLINK).scalar_one() == 0