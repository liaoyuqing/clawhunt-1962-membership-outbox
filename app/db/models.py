"""SQLAlchemy 2.0 ORM models for contract-confirmed membership writing.

Every business table carries the common envelope columns required by the
platform convention: id (UUID), org_id, site_id, created_at, created_by,
updated_at, deleted_at (soft delete).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OrgScoped:
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    site_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)


class DocContract(Base, TimestampMixin, OrgScoped):
    """The confirmed contract document snapshot that drives the write."""
    __tablename__ = "doc_contract"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    contract_no: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    header_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    referenced_contract_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    member_enterprise_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    contract_type: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    review_status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending_review")
    membership_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    membership_write_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    snapshot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # True while this row is a supplement agreement that edits an existing membership
    is_supplement_link: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    __table_args__ = (
        UniqueConstraint("org_id", "contract_no", name="uq_doc_contract_no"),
    )


class Membership(Base, TimestampMixin, OrgScoped):
    """A membership record created from a new or renewal contract."""
    __tablename__ = "membership"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    member_enterprise_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    contract_no: Mapped[str] = mapped_column(String(64), nullable=False)
    source_contract_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("doc_contract.id"), nullable=False)
    start_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    benefits: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    renewed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("membership.id"), nullable=True)
    source_contract_event: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    source_snapshot_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    __table_args__ = (
        UniqueConstraint("contract_no", "source_snapshot_id", name="uq_membership_snapshot"),
    )


class MembershipChange(Base, TimestampMixin, OrgScoped):
    """A supplement-agreement change record (before / after over benefits or term)."""
    __tablename__ = "membership_change"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    membership_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("membership.id"), nullable=False)
    source_contract_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("doc_contract.id"), nullable=False)
    change_type: Mapped[str] = mapped_column(String(32), nullable=False, default="supplement")
    before_value: Mapped[dict] = mapped_column(JSON, nullable=False)
    after_value: Mapped[dict] = mapped_column(JSON, nullable=False)
    source_snapshot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    __table_args__ = (
        UniqueConstraint("source_contract_id", "source_snapshot_id", name="uq_membership_change_key"),
    )


class IdempotencyKey(Base, TimestampMixin):
    """Database-level unique guard for the (contract_id, snapshot_id) key."""
    __tablename__ = "membership_write_key"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    contract_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    snapshot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    result_membership_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Two-phase claim: 'claimed' = a worker owns this event and the final
    # write-back has NOT committed yet; 'done' = membership + doc_contract
    # write-back committed together. Only 'done' may short-circuit a re-delivery.
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="claimed")
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    __table_args__ = (
        UniqueConstraint("contract_id", "snapshot_id", name="uq_membership_write_key"),
        CheckConstraint("state in ('claimed', 'done')", name="ck_membership_write_key_state"),
    )


class DeadLetter(Base, TimestampMixin):
    """An event that exhausted its retry budget."""
    __tablename__ = "dead_letter"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    contract_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    snapshot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    last_error: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="dead")
    __table_args__ = (
        UniqueConstraint("contract_id", "snapshot_id", "event_id", name="uq_dead_letter_event"),
        CheckConstraint("attempts >= 0", name="ck_dead_letter_attempts"),
    )


class MembershipWarn(Base, TimestampMixin):
    """A reminder raised when a renewal leaves a term gap of more than 1 day."""
    __tablename__ = "membership_warn"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    membership_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("membership.id"), nullable=False)
    previous_membership_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    contract_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    warn_type: Mapped[str] = mapped_column(String(16), nullable=False, default="warn")
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    prev_end_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    new_start_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    gap_days: Mapped[int] = mapped_column(Integer, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        UniqueConstraint("membership_id", name="uq_warn_membership"),
    )
