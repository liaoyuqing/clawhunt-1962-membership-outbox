"""AC3: 5 consecutive CRM failures dead-letter the event; contract shows failed.

Positive: 5 failures -> dead_letter row + contract status failed, and the retry
backoff table is exactly 1 / 5 / 30 minutes (60, 300, 1800 seconds) -- asserted
without ever sleeping for real via an injected sleep recorder.
Reverse controls:
  * 4 failures then success -> NOT dead-lettered, contract success
  * a permanent (non-retryable) error -> straight to dead letter, no backoff
  * manual replay after dead letter -> writes once, contract flips to success
"""
from __future__ import annotations

from sqlalchemy import func, select

from app.consumers.contract_confirmed import process_event
from app.db.models import DeadLetter, Membership
from app.services.retry import RetryPolicy
from tests.conftest import load_fixture, seed_contract
from tests.fakes.crm_stub import CRMStub


def _count(db, model):
    return db.execute(select(func.count()).select_from(model)).scalar_one()


class SleepRecorder:
    def __init__(self):
        self.calls = []
    def __call__(self, seconds):
        self.calls.append(seconds)


def test_backoff_table_is_one_five_thirty_minutes():
    policy = RetryPolicy()
    assert policy.retry_delays == [60, 300, 1800]
    assert policy.max_attempts == 5


def test_five_failures_dead_letter_and_failed(db):
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    client = CRMStub(default="server_error")
    rec = SleepRecorder()
    res = process_event(db, fx["event"], client, policy=RetryPolicy(), sleep=rec)
    assert res.status == "failed"
    assert res.attempts == 5
    # first three backoff waits are exactly the 1 / 5 / 30 minute table
    assert rec.calls[:3] == [60, 300, 1800]
    assert res.delays_used[:3] == [60, 300, 1800]
    assert _count(db, DeadLetter) == 1
    dl = db.execute(select(DeadLetter)).scalars().one()
    assert dl.attempts == 5
    assert "server error" in dl.last_error
    db.refresh(contract)
    assert contract.membership_write_status == "failed"
    assert _count(db, Membership) == 0


def test_four_failures_then_success_not_dead_letter(db):
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    client = CRMStub(outcomes=["server_error"] * 4)
    rec = SleepRecorder()
    res = process_event(db, fx["event"], client, policy=RetryPolicy(), sleep=rec)
    assert res.status == "created"
    assert res.attempts == 5
    assert _count(db, DeadLetter) == 0
    assert _count(db, Membership) == 1
    db.refresh(contract)
    assert contract.membership_write_status == "success"


def test_timeout_counts_as_retryable(db):
    fx = load_fixture("contract_new.json")
    seed_contract(db, fx)
    client = CRMStub(outcomes=["timeout", "timeout"])
    res = process_event(db, fx["event"], client, policy=RetryPolicy(), sleep=lambda s: None)
    assert res.status == "created"
    assert res.attempts == 3


def test_permanent_error_dead_letters_immediately(db):
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    client = CRMStub(outcomes=["client_error"])
    rec = SleepRecorder()
    res = process_event(db, fx["event"], client, policy=RetryPolicy(), sleep=rec)
    assert res.status == "failed"
    assert res.attempts == 1
    assert rec.calls == []
    assert _count(db, DeadLetter) == 1
    db.refresh(contract)
    assert contract.membership_write_status == "failed"


def test_manual_replay_after_dead_letter_writes_once(db):
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    bad = CRMStub(default="server_error")
    process_event(db, fx["event"], bad, policy=RetryPolicy(), sleep=lambda s: None)
    assert _count(db, DeadLetter) == 1
    assert _count(db, Membership) == 0
    # operator replays the event once the CRM is healthy
    good = CRMStub()
    res = process_event(db, fx["event"], good, policy=RetryPolicy(), sleep=lambda s: None)
    assert res.status == "created"
    assert _count(db, Membership) == 1
    db.refresh(contract)
    assert contract.membership_write_status == "success"
    # dead letter is kept (marked, never cleared automatically)
    assert _count(db, DeadLetter) == 1