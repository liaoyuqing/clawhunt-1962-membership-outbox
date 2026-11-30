"""Consumer for the doc.contract.confirmed outbox event.

Flow for a single event (two-phase, crash-safe):
  1. load the doc_contract row (the confirmed snapshot)
  2. resolve contract_type: the human-confirmed value on the contract wins;
     if it is still unknown, classify; when the classifier is also unknown the
     contract is parked in pending_review and nothing is written.
  3. T1 CLAIM: insert the (contract_id, snapshot_id) key with state="claimed",
     committed on its own. The claim says "someone owns this event"; it does
     NOT say the write is finished.
       * unique violation on a state="done" row  -> genuine re-delivery: echo
         the stored result_membership_id and write nothing.
       * unique violation on a state="claimed" row -> the previous worker died
         mid-flight: take over and RESUME (if a result_membership_id is
         already recorded, only the write-back is replayed).
  4. call the S2-CRM membership write (retried under the backoff policy). The
     external call is idempotent on its own via the Idempotency-Key header, so
     a resumed attempt is safe.
  5. T2 FINALIZE: one transaction writes membership / membership_change,
     flips the key to state="done" with result_membership_id + completed_at,
     and writes doc_contract.membership_id + membership_write_status="success".
     A single COMMIT covers all of it, so at no instant can the key read
     "done" while doc_contract still has no membership id. A crash before or
     during T2 leaves the key "claimed" and the next delivery resumes.

A claim left behind by a dead worker is taken over by the next delivery. When
the row carries no result_membership_id there is nothing to salvage, so the
takeover is unconditional (and counted in attempts). When it DOES carry one --
the worker died after the CRM accepted the write -- the takeover waits for
CLAIM_STEAL_AFTER_SECONDS (default 900, env CLAIM_TTL_SECONDS) so a worker that
is merely slow is not raced by a second one; test_claimed_key_older_than_ttl_is_reclaimable
pins that behaviour down. A claimed row that is never re-delivered simply stays
claimed; inspect_claims() / the query in the README lists them.

After the attempt budget is exhausted the event is copied into dead_letter,
the contract is marked failed and the claim is released (key deleted) so the
operator replay is a clean re-attempt instead of a silent skip.
"""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.crm.membership_client import CRMError
from app.db.models import DeadLetter, DocContract, IdempotencyKey, Membership
from app.services import contract_type as ct
from app.services.membership_writer import WRITERS, WritePlanError
from app.services.retry import RetryPolicy

CLAIMED = "claimed"
DONE = "done"
# How long a claim that already carries a CRM membership id must sit untouched
# before another delivery may take it over. 0 disables the wait (tests).
DEFAULT_CLAIM_TTL_SECONDS = 900


@dataclass
class ConsumeResult:
    status: str  # created | skipped | resumed | in_flight | pending_review | failed
    contract_type: str
    membership_id: uuid.UUID | None = None
    attempts: int = 0
    delays_used: list[int] | None = None
    detail: str = ""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _resolve_type(contract: DocContract) -> str:
    """Human-confirmed value wins; otherwise use the classifier suggestion."""
    if contract.contract_type in ct.KNOWN:
        return contract.contract_type
    suggestion = ct.classify(contract.title, contract.header_text, contract.referenced_contract_no)
    if suggestion in ct.KNOWN:
        return suggestion
    return ct.UNKNOWN


def _read_key(db: Session, contract_id: uuid.UUID, snapshot_id: str) -> IdempotencyKey | None:
    return db.execute(
        select(IdempotencyKey).where(
            IdempotencyKey.contract_id == contract_id,
            IdempotencyKey.snapshot_id == snapshot_id,
        )
    ).scalars().first()


def claim_ttl_seconds() -> int:
    raw = os.getenv("CLAIM_TTL_SECONDS", "").strip()
    if not raw:
        return DEFAULT_CLAIM_TTL_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CLAIM_TTL_SECONDS


def is_claim_stealable(key: IdempotencyKey, now: datetime | None = None, ttl_seconds: int | None = None) -> bool:
    """True when a state=claimed row belongs to a worker that is demonstrably gone.

    * no result_membership_id -> nothing to salvage, the takeover is free;
    * with a result_membership_id -> the previous worker already had the CRM
      id, so it may simply be slow; wait CLAIM_TTL_SECONDS of silence first.
    """
    if key.state != CLAIMED:
        return False
    if key.result_membership_id is None:
        return True
    ttl = claim_ttl_seconds() if ttl_seconds is None else ttl_seconds
    if ttl <= 0:
        return True
    now = now or _now()
    claimed_at = key.claimed_at
    if claimed_at.tzinfo is None:
        claimed_at = claimed_at.replace(tzinfo=timezone.utc)
    return (now - claimed_at).total_seconds() >= ttl


def claim_key(db: Session, contract_id: uuid.UUID, snapshot_id: str) -> tuple[IdempotencyKey, bool]:
    """T1. Insert-or-read the claim key. Returns (key, claimed_now).

    Semantics of the return:
      claimed_now=True  -> no key existed; this delivery owns the write.
      claimed_now=False -> a key already existed; the caller must look at
                           key.state (done = duplicate, claimed = resume).

    Uses INSERT ... ON CONFLICT DO NOTHING so concurrent workers never raise.
    """
    inserted = db.execute(
        pg_insert(IdempotencyKey)
        .values(
            contract_id=contract_id,
            snapshot_id=snapshot_id,
            state=CLAIMED,
            claimed_at=_now(),
            attempts=0,
        )
        .on_conflict_do_nothing(index_elements=["contract_id", "snapshot_id"])
        .returning(IdempotencyKey.id)
    ).scalar_one_or_none()
    db.commit()
    key = _read_key(db, contract_id, snapshot_id)
    if key is None:  # pragma: no cover - defensive
        raise RuntimeError("claim row vanished")
    return key, inserted is not None

def _crm_payload(contract: DocContract, event: dict) -> dict:
    return {
        "contract_id": str(contract.id),
        "snapshot_id": contract.snapshot_id,
        "contract_no": contract.contract_no,
        "member_enterprise_id": str(contract.member_enterprise_id),
        "start_date": event.get("start_date"),
        "end_date": event.get("end_date"),
        "benefits": event.get("benefits") or {},
        "referenced_contract_no": contract.referenced_contract_no,
    }


def process_event(
    db: Session,
    event: dict,
    crm_client,
    *,
    policy: RetryPolicy | None = None,
    sleep: Callable[[int], None] | None = None,
    before_finalize: Callable[[Session], None] | None = None,
    before_commit: Callable[[Session], None] | None = None,
    claim_ttl_seconds: int | None = None,
) -> ConsumeResult:
    """Process one doc.contract.confirmed event. Idempotent, resumable, retry-aware.

    event: { event_id, contract_id, snapshot_id, start_date, end_date, benefits }

    before_finalize / before_commit are fault-injection hooks used by the tests to
    model a worker dying between T1 and T2, or between T2 and its COMMIT.
    """
    policy = policy or RetryPolicy.from_env()
    contract_id = uuid.UUID(str(event["contract_id"]))
    snapshot_id = str(event["snapshot_id"])

    contract = db.get(DocContract, contract_id)
    if contract is None:
        raise ValueError(f"contract {contract_id} not found")

    resolved = _resolve_type(contract)
    contract.contract_type = resolved
    if resolved == ct.UNKNOWN:
        contract.review_status = "pending_review"
        contract.membership_write_status = "pending"
        db.flush()
        db.commit()
        return ConsumeResult(status="pending_review", contract_type=resolved, detail="unknown_type")

    # ---- T1: claim (its own short transaction) ----
    key, claimed_now = claim_key(db, contract_id, snapshot_id)
    if not claimed_now:
        if key.state == DONE:
            # genuine duplicate delivery: the write already committed, echo it
            return ConsumeResult(
                status="skipped",
                contract_type=resolved,
                membership_id=key.result_membership_id,
                attempts=key.attempts,
                detail="duplicate_event",
            )
        # state == claimed: a previous worker holds (or held) this event.
        if not is_claim_stealable(key, ttl_seconds=claim_ttl_seconds):
            # it already has a CRM id and is still inside the takeover window:
            # not a duplicate, not yet abandoned -- leave it alone.
            return ConsumeResult(
                status="in_flight",
                contract_type=resolved,
                membership_id=key.result_membership_id,
                attempts=key.attempts,
                detail="claim_within_ttl",
            )
        # abandoned attempt -> resume below
        resumed = True
        replay_membership_id = key.result_membership_id
    else:
        resumed = False
        replay_membership_id = None

    # an abandoned attempt left by a dead worker counts as one more try
    key.attempts = (key.attempts or 0) + 1
    db.flush()
    db.commit()

    delays_used: list[int] = []
    attempts = 0
    last_error = ""
    crm_id: str | None = str(replay_membership_id) if replay_membership_id else None
    if crm_id is None:
        while True:
            attempts += 1
            try:
                crm_result = crm_client.upsert_membership(_crm_payload(contract, event))
                crm_id = crm_result.membership_id
                break
            except CRMError as exc:
                last_error = str(exc)
                if not exc.retryable or attempts >= policy.max_attempts:
                    break
                delay = policy.delay_before_retry(attempts - 1)
                delays_used.append(delay)
                if sleep is not None:
                    sleep(delay)

    if crm_id is None:
        # exhausted (or permanent failure) -> dead letter + release the claim
        db.rollback()
        contract = db.get(DocContract, contract_id)
        contract.membership_write_status = "failed"
        stale = _read_key(db, contract_id, snapshot_id)
        if stale is not None:
            db.delete(stale)
        db.add(
            DeadLetter(
                contract_id=contract_id,
                snapshot_id=snapshot_id,
                event_id=uuid.UUID(str(event["event_id"])),
                attempts=attempts,
                last_error=last_error,
            )
        )
        db.flush()
        db.commit()
        return ConsumeResult(status="failed", contract_type=resolved, attempts=attempts, delays_used=delays_used, detail=last_error)

    # ---- T2: finalize in ONE transaction ----
    snapshot = {"start_date": event.get("start_date"), "end_date": event.get("end_date"), "benefits": event.get("benefits")}
    writer = WRITERS[resolved]
    supplied_id = uuid.UUID(str(crm_id))
    try:
        if before_finalize is not None:
            before_finalize(db)
        # end any read transaction opened by the queries above so that T2 runs
        # in a fresh transaction: its single COMMIT must cover every write.
        db.commit()
        contract = db.get(DocContract, contract_id)
        key = _read_key(db, contract_id, snapshot_id)
        # A crash can leave the CRM holding the membership while the local T2
        # never ran; only then must the rows be adopted instead of re-created.
        already_written = (
            crm_client.membership_exists(supplied_id)
            and db.get(Membership, supplied_id) is not None
        )
        if already_written:
            # resumed after a previous T2 landed but the write-back did not:
            # do not duplicate the rows, only repair the tail of the chain.
            membership_id = supplied_id
        else:
            result = writer(db, contract, snapshot, supplied_id)
            membership_id = result["membership_id"]
        # a supplement edits a live membership; flag it so its (contract_no,
        # snapshot) uniqueness does not collide with the membership it edits.
        contract.is_supplement_link = resolved == ct.SUPPLEMENT
        contract.membership_id = membership_id
        contract.membership_write_status = "success"
        contract.review_status = "confirmed"
        key.result_membership_id = membership_id
        key.state = DONE
        key.completed_at = _now()
        db.flush()
        if before_commit is not None:
            before_commit(db)
        db.commit()  # membership + change + key=done + write-back, atomically
        return ConsumeResult(
            status="resumed" if resumed else "created",
            contract_type=resolved,
            membership_id=membership_id,
            attempts=attempts,
            delays_used=delays_used,
        )
    except WritePlanError as exc:
        db.rollback()
        contract = db.get(DocContract, contract_id)
        contract.membership_write_status = "failed"
        contract.review_status = "pending_review"
        stale = _read_key(db, contract_id, snapshot_id)
        if stale is not None:
            db.delete(stale)
        db.flush()
        db.commit()
        return ConsumeResult(status="pending_review", contract_type=resolved, attempts=attempts, delays_used=delays_used, detail=str(exc))


CLAIMED_OLDER_THAN = """
select k.contract_id, k.snapshot_id, k.claimed_at, k.attempts,
       k.result_membership_id, c.contract_no, c.membership_write_status
from membership_write_key k
join doc_contract c on c.id = k.contract_id
where k.state = 'claimed'
  and k.claimed_at < now() - make_interval(secs => :ttl)
order by k.claimed_at
"""


def inspect_claims(db: Session, ttl_seconds: int | None = None) -> list[dict]:
    """Operator view: claims left untouched for longer than the TTL.

    These are events a worker abandoned without the event being re-delivered.
    An outbox delivers at least once, so they are normally repaired by the next
    delivery; anything listed here is a candidate for an explicit replay or a
    manual look, never for a silent delete. Read-only.
    """
    ttl = claim_ttl_seconds() if ttl_seconds is None else ttl_seconds
    rows = db.execute(text(CLAIMED_OLDER_THAN), {"ttl": ttl}).mappings().all()
    return [dict(r) for r in rows]
