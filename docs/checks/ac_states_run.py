"""Regenerate docs/checks/ac-states.log from a real, freshly-migrated database.

Fixed fields: AC | item | expected | observed | evidence.  Every observed
value is read back from PostgreSQL after running the consumer, so the log is a
transcript of a real run rather than a hand-written claim.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine, func, select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.consumers.contract_confirmed import process_event  # noqa: E402
from app.db.models import Base, DeadLetter, Membership, MembershipChange, MembershipWarn  # noqa: E402
from app.services.retry import RetryPolicy  # noqa: E402
from tests.conftest import load_fixture, seed_contract  # noqa: E402
from tests.fakes.crm_stub import CRMStub  # noqa: E402

import os  # noqa: E402

URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://postgres@127.0.0.1:55432/clawhunt1962_test",
)
rows: list[tuple[str, str, str, str, str]] = []


def rec(ac: str, item: str, expected, observed, evidence: str) -> None:
    rows.append((ac, item, str(expected), str(observed), evidence))


def fresh(engine) -> Session:
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    return Session(engine, future=True)


def count(db, model) -> int:
    return db.execute(select(func.count()).select_from(model)).scalar_one()


def main() -> int:
    engine = create_engine(URL, future=True)
    no_sleep = lambda s: None  # noqa: E731

    for ac, name, evidence in [
        ("AC1", "contract_new.json", "docs/checks/pytest-ac1.log"),
        ("AC1b", "contract_renewal.json", "docs/checks/pytest-ac1.log"),
        ("AC1c", "contract_supplement.json", "docs/checks/pytest-ac1.log"),
    ]:
        db = fresh(engine)
        fx = load_fixture(name)
        contract = seed_contract(db, fx)
        res = process_event(db, fx["event"], CRMStub(), sleep=no_sleep)
        db.refresh(contract)
        rec(ac, "result status", "created", res.status, evidence)
        rec(ac, "resolved contract_type", fx["contract"]["contract_type"], res.contract_type, evidence)
        rec(ac, "membership rows", 2 if name == "contract_renewal.json" else 1, count(db, Membership), evidence)
        if name == "contract_supplement.json":
            rec(ac, "membership_change rows", 1, count(db, MembershipChange), evidence)
            rec(ac, "membership rows (unchanged by a supplement)", 1, count(db, Membership), evidence)
        if name == "contract_renewal.json":
            slated = db.execute(text("select count(*) from membership where renewed_by is not null")).scalar_one()
            rec(ac, "old membership renewed_by set", 1, slated, evidence)
            rec(ac, "membership_warn rows (term gap 5 days)", 1, count(db, MembershipWarn), evidence)
        rec(ac, "doc_contract.membership_id written back", True, contract.membership_id is not None, evidence)
        rec(ac, "membership_write_status", "success", contract.membership_write_status, evidence)
        state = db.execute(text("select state from membership_write_key")).scalar_one()
        rec(ac, "membership_write_key.state", "done", state, evidence)
        db.close()

    # AC1 negative: unknown type writes nothing
    db = fresh(engine)
    fx = load_fixture("contract_unknown.json")
    contract = seed_contract(db, fx)
    res = process_event(db, fx["event"], CRMStub(), sleep=no_sleep)
    db.refresh(contract)
    rec("AC1-neg", "result status for an unclassifiable snapshot", "pending_review", res.status, "docs/checks/pytest-ac1.log")
    rec("AC1-neg", "membership rows written", 0, count(db, Membership), "docs/checks/pytest-ac1.log")
    rec("AC1-neg", "doc_contract.membership_id", "NULL", contract.membership_id, "docs/checks/pytest-ac1.log")
    db.close()

    # AC2: three deliveries, one write
    db = fresh(engine)
    fx = load_fixture("contract_new.json")
    seed_contract(db, fx)
    client = CRMStub()
    r = [process_event(db, fx["event"], client, sleep=no_sleep) for _ in range(3)]
    rec("AC2", "status of delivery 1/2/3", "created/skipped/skipped", "/".join(x.status for x in r), "docs/checks/pytest-ac2.log")
    rec("AC2", "membership rows after 3 deliveries", 1, count(db, Membership), "docs/checks/pytest-ac2.log")
    rec("AC2", "same membership id echoed 3 times", True, len({x.membership_id for x in r}) == 1, "docs/checks/pytest-ac2.log")
    db.close()

    # AC3: five CRM failures -> dead letter
    db = fresh(engine)
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)
    delays: list[int] = []
    res = process_event(db, fx["event"], CRMStub(default="server_error"), policy=RetryPolicy(), sleep=delays.append)
    db.refresh(contract)
    rec("AC3", "result status after 5 CRM failures", "failed", res.status, "docs/checks/pytest-ac3.log")
    rec("AC3", "CRM attempts", 5, res.attempts, "docs/checks/pytest-ac3.log")
    rec("AC3", "backoff waits (seconds)", "[60, 300, 1800]", delays, "docs/checks/pytest-ac3.log")
    rec("AC3", "dead_letter rows", 1, count(db, DeadLetter), "docs/checks/pytest-ac3.log")
    rec("AC3", "doc_contract.membership_write_status", "failed", contract.membership_write_status, "docs/checks/pytest-ac3.log")
    rec("AC3", "membership rows", 0, count(db, Membership), "docs/checks/pytest-ac3.log")
    db.close()

    # AC4: term discontinuity -> warn row
    db = fresh(engine)
    fx = load_fixture("contract_renewal.json")
    seed_contract(db, fx)
    process_event(db, fx["event"], CRMStub(), sleep=no_sleep)
    warn = db.execute(select(MembershipWarn)).scalars().first()
    rec("AC4", "membership_warn rows for a 5-day gap", 1, count(db, MembershipWarn), "docs/checks/pytest-ac4.log")
    rec("AC4", "warn reason", "gap", warn.reason if warn else None, "docs/checks/pytest-ac4.log")
    rec("AC4", "warn gap_days", 5, warn.gap_days if warn else None, "docs/checks/pytest-ac4.log")
    db.close()

    # crash / resume invariants
    db = fresh(engine)
    fx = load_fixture("contract_new.json")
    contract = seed_contract(db, fx)

    class Crash(BaseException):
        pass

    try:
        process_event(db, fx["event"], CRMStub(), before_finalize=lambda s: (_ for _ in ()).throw(Crash()))
    except Crash:
        pass
    db.rollback()
    db.refresh(contract)
    state = db.execute(text("select state from membership_write_key")).scalar_one()
    rec("AC2b", "key state after a crash before finalize", "claimed", state, "docs/checks/pytest-crash-resume.log")
    rec("AC2b", "doc_contract.membership_id after the crash", "NULL", contract.membership_id, "docs/checks/pytest-crash-resume.log")
    res = process_event(db, fx["event"], CRMStub(), sleep=no_sleep)
    db.refresh(contract)
    rec("AC2b", "re-delivery status", "resumed", res.status, "docs/checks/pytest-crash-resume.log")
    rec("AC2b", "membership rows after resume", 1, count(db, Membership), "docs/checks/pytest-crash-resume.log")
    rec("AC2b", "doc_contract.membership_id after resume", "not NULL", contract.membership_id is not None, "docs/checks/pytest-crash-resume.log")
    state = db.execute(text("select state from membership_write_key")).scalar_one()
    rec("AC2b", "key state after resume", "done", state, "docs/checks/pytest-crash-resume.log")
    bad = db.execute(text(
        "select count(*) from membership_write_key k join doc_contract c on c.id = k.contract_id "
        "where k.state = 'done' and (c.membership_id is null or c.membership_id is distinct from k.result_membership_id)"
    )).scalar_one()
    rec("AC2b", "rows with state=done but no contract back-link", 0, bad, "docs/checks/pytest-crash-resume.log")
    db.close()

    out = [
        "# Machine-readable AC state log (fixed fields: AC | item | expected | observed | evidence)",
        "# Regenerated by docs/checks/ac_states_run.py against a real PostgreSQL 16 database.",
        "# Every observed value is read back from the database after a real consumer run.",
        "AC|item|expected|observed|evidence",
    ]
    out += ["|".join(r) for r in rows]
    target = ROOT / "docs" / "checks" / "ac-states.log"
    prefix = ""
    if target.exists():
        kept = [ln for ln in target.read_text(encoding="utf-8").splitlines() if ln.startswith("#") or ln.startswith("AC|")]
        if kept and not kept[0].startswith("# Machine-readable"):
            prefix = "\n".join(kept) + "\n"
    target.write_text(prefix + "\n".join(out) + "\n", encoding="utf-8")
    print("wrote %d rows" % len(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
