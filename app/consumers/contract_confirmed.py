"""Consumer for the doc.contract.confirmed outbox event.

Flow for a single event:
  1. load the doc_contract row (the confirmed snapshot)
  2. resolve contract_type: the human-confirmed value on the contract wins;
     if it is still unknown, classify; when the classifier is also unknown the
     contract is parked in pending_review and nothing is written.
  3. idempotency: insert the (contract_id, snapshot_id) key inside a SAVEPOINT.
     A unique violation means the event was already processed -> skip.
  4. call the S2-CRM membership write (retried under the backoff policy).
  5. on CRM success, apply the local write path, point doc_contract to the
     membership id, and set the write status to success.

After the attempt budget is exhausted the event is copied into dead_letter and
the contract is marked failed so the task list shows 写入失败.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.crm.membership_client import CRMError
from app.db.models import DeadLetter, DocContract, IdempotencyKey
from app.services import contract_type as ct
from app.services.membership_writer import WRITERS, WritePlanError
from app.services.retry import RetryPolicy


@dataclass
class ConsumeResult:
    status: str  # created | skipped | pending_review | failed
    contract_type: str
    membership_id: uuid.UUID | None = None
    attempts: int = 0
    delays_used: list[int] | None = None
    detail: str = ""


def _resolve_type(contract: DocContract) -> str:
    """Human-confirmed value wins; otherwise use the classifier suggestion."""
    if contract.contract_type in ct.KNOWN:
        return contract.contract_type
    suggestion = ct.classify(contract.title, contract.header_text, contract.referenced_contract_no)
    if suggestion in ct.KNOWN:
        return suggestion
    return ct.UNKNOWN


def _claim_idempotency(db: Session, contract_id: uuid.UUID, snapshot_id: str) -> bool:
    """Insert the (contract_id, snapshot_id) key. True == this caller owns the write."""
    try:
        with db.begin_nested():
            db.add(IdempotencyKey(contract_id=contract_id, snapshot_id=snapshot_id))
            db.flush()
        return True
    except IntegrityError:
        return False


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
) -> ConsumeResult:
    """Process one doc.contract.confirmed event. Idempotent and retry-aware.

    event: { event_id, contract_id, snapshot_id, start_date, end_date, benefits }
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

    # idempotency gate
    if not _claim_idempotency(db, contract_id, snapshot_id):
        db.commit()
        existing = db.execute(
            select(IdempotencyKey).where(
                IdempotencyKey.contract_id == contract_id,
                IdempotencyKey.snapshot_id == snapshot_id,
            )
        ).scalars().first()
        mid = existing.result_membership_id if existing else None
        return ConsumeResult(status="skipped", contract_type=resolved, membership_id=mid, detail="duplicate_event")

    delays_used: list[int] = []
    attempts = 0
    last_error = ""
    crm_id: str | None = None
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
        # exhausted (or permanent failure) -> dead letter
        db.rollback()
        contract = db.get(DocContract, contract_id)
        contract.membership_write_status = "failed"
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

    # CRM write succeeded -> apply the local write path
    snapshot = {"start_date": event.get("start_date"), "end_date": event.get("end_date"), "benefits": event.get("benefits")}
    writer = WRITERS[resolved]
    supplied_id = uuid.UUID(crm_id)
    try:
        result = writer(db, contract, snapshot, supplied_id)
        membership_id = result["membership_id"]
        # a supplement edits a live membership; flag it so its (contract_no,
        # snapshot) uniqueness does not collide with the membership it edits.
        contract.is_supplement_link = resolved == ct.SUPPLEMENT
        contract.membership_id = membership_id
        contract.membership_write_status = "success"
        contract.review_status = "confirmed"
        key = db.execute(
            select(IdempotencyKey).where(
                IdempotencyKey.contract_id == contract_id,
                IdempotencyKey.snapshot_id == snapshot_id,
            )
        ).scalars().first()
        if key is not None:
            key.result_membership_id = membership_id
        db.flush()
        db.commit()
        return ConsumeResult(status="created", contract_type=resolved, membership_id=membership_id, attempts=attempts, delays_used=delays_used)
    except WritePlanError as exc:
        db.rollback()
        contract = db.get(DocContract, contract_id)
        contract.membership_write_status = "failed"
        contract.review_status = "pending_review"
        db.flush()
        db.commit()
        return ConsumeResult(status="pending_review", contract_type=resolved, attempts=attempts, delays_used=delays_used, detail=str(exc))
