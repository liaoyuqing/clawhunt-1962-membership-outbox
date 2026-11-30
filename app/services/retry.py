"""Retry / backoff / dead-letter policy.

The backoff table is deliberately data, not code: it is injected so tests can
assert the *exact* schedule without ever sleeping for 36 minutes, and so an
operator can change the cadence via RETRY_DELAYS without a redeploy.

Schedule: 1 minute, 5 minutes, 30 minutes. After RETRY_MAX_ATTEMPTS failed
deliveries the event is parked in the dead-letter table and the contract row
is marked failed so the task list goes red.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_RETRY_DELAYS = [60, 300, 1800]
DEFAULT_MAX_ATTEMPTS = 5


@dataclass(frozen=True)
class RetryPolicy:
    retry_delays: list[int] = field(default_factory=lambda: list(DEFAULT_RETRY_DELAYS))
    max_attempts: int = DEFAULT_MAX_ATTEMPTS

    @classmethod
    def from_env(cls) -> "RetryPolicy":
        raw = os.getenv("RETRY_DELAYS", "").strip()
        delays = [int(x) for x in raw.split(",") if x.strip()] if raw else list(DEFAULT_RETRY_DELAYS)
        attempts = int(os.getenv("RETRY_MAX_ATTEMPTS", str(DEFAULT_MAX_ATTEMPTS)))
        return cls(retry_delays=delays, max_attempts=attempts)

    def delay_before_retry(self, retry_index: int) -> int:
        """Seconds to wait before the Nth retry (0-based). The final delay is capped."""
        if not self.retry_delays:
            return 0
        idx = min(retry_index, len(self.retry_delays) - 1)
        return self.retry_delays[idx]
