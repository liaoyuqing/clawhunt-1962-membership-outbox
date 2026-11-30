"""S2-CRM membership interface.

Two implementations share one signature so the consumer never knows which is
live:
  * MembershipClient   -- real HTTP client (httpx), POSTs to the S2-CRM
                          membership endpoint with a bearer token.
  * (tests) CRMStub    -- programmable double in tests/fakes/crm_stub.py.

Integration contract with the real S2-CRM service (README repeats this):
  POST {CRM_BASE_URL}/memberships
  Authorization: Bearer {CRM_TOKEN}
  Idempotency-Key: {contract_id}:{snapshot_id}
  Body: { member_enterprise_id, contract_no, start_date, end_date,
          benefits, renewed_from }
  Success: 201 with { id }  |  Idempotent replay: 200 with the same { id }
  Existence probe used by the resume path:
  GET  {CRM_BASE_URL}/memberships/{id}  -> 200 exists | 404 absent
  Errors: 409 duplicate idempotency key (treated as success + reuse id)
          5xx / timeout (retryable), 4xx other (permanent, straight to dead letter)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class CRMError(Exception):
    """Raised by the CRM client; .retryable distinguishes transient vs permanent."""

    def __init__(self, message: str, *, retryable: bool = True, status_code: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


@dataclass
class MembershipWriteResult:
    membership_id: str


class MembershipClientProtocol(Protocol):
    def upsert_membership(self, payload: dict) -> MembershipWriteResult: ...

    def membership_exists(self, membership_id) -> bool: ...


class MembershipClient:
    """Real S2-CRM HTTP client. Requires httpx and network access."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 10.0):
        import httpx  # local import keeps the pure-python layer import-light

        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._httpx = httpx

    def upsert_membership(self, payload: dict) -> MembershipWriteResult:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Idempotency-Key": f"{payload['contract_id']}:{payload['snapshot_id']}",
        }
        try:
            resp = self._httpx.post(
                f"{self._base}/memberships",
                json=payload,
                headers=headers,
                timeout=self._timeout,
            )
        except Exception as exc:  # network failure -> retryable
            raise CRMError(f"transport error: {exc}", retryable=True) from exc
        if resp.status_code in (200, 201):
            return MembershipWriteResult(membership_id=resp.json()["id"])
        if resp.status_code == 409:
            return MembershipWriteResult(membership_id=resp.json()["id"])
        if 500 <= resp.status_code < 600:
            raise CRMError(f"server error {resp.status_code}", retryable=True, status_code=resp.status_code)
        raise CRMError(f"client error {resp.status_code}", retryable=False, status_code=resp.status_code)

    def membership_exists(self, membership_id) -> bool:
        """True when the S2-CRM already holds this membership id.

        Called by the resume path after a worker died between the CRM write and
        the local finalize: it lets the consumer repair the local tail without
        creating a second set of rows.
        """
        try:
            resp = self._httpx.get(
                f"{self._base}/memberships/{membership_id}",
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=self._timeout,
            )
        except Exception as exc:
            raise CRMError(f"transport error: {exc}", retryable=True) from exc
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            return False
        if 500 <= resp.status_code < 600:
            raise CRMError(f"server error {resp.status_code}", retryable=True, status_code=resp.status_code)
        raise CRMError(f"client error {resp.status_code}", retryable=False, status_code=resp.status_code)
