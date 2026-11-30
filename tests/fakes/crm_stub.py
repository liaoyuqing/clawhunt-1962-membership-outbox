"""Programmable S2-CRM membership double.

Shares the MembershipClient.upsert_membership signature. You can script an
arbitrary sequence of outcomes (success or a failure mode) so the retry and
dead-letter paths are exercised deterministically without real sleep.
"""
from __future__ import annotations

import uuid

from app.crm.membership_client import CRMError, MembershipWriteResult


class CRMStub:
    def __init__(self, outcomes=None, *, default="success"):
        # outcomes: list of success | server_error | timeout | client_error
        self._outcomes = list(outcomes or [])
        self._default = default
        self.calls = 0
        self.payloads: list[dict] = []
        self._ids: dict[str, str] = {}
        # id -> key of the last successful write, so the existence probe can
        # tell "already at the CRM" from "never written" (resume path).
        self.persisted: dict[str, str] = {}

    def fail_next(self, mode: str, times: int = 1):
        self._outcomes.extend([mode] * times)

    def _next_outcome(self) -> str:
        self.calls += 1
        if self._outcomes:
            return self._outcomes.pop(0)
        return self._default

    def upsert_membership(self, payload: dict) -> MembershipWriteResult:
        self.payloads.append(payload)
        key = str(payload.get("contract_id")) + ":" + str(payload.get("snapshot_id"))
        outcome = self._next_outcome()
        if outcome == "server_error":
            raise CRMError("500 internal server error", retryable=True, status_code=500)
        if outcome == "timeout":
            raise CRMError("read timeout", retryable=True)
        if outcome == "client_error":
            raise CRMError("422 unprocessable entity", retryable=False, status_code=422)
        # success: idempotent by key
        if key not in self._ids:
            self._ids[key] = str(uuid.uuid4())
        self.persisted[self._ids[key]] = key
        return MembershipWriteResult(membership_id=self._ids[key])

    def membership_exists(self, membership_id) -> bool:
        self.calls += 1
        return str(membership_id) in self.persisted
