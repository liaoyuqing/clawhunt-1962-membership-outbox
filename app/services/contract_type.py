"""Contract-type classification for the confirmed-contract consumer.

Priority order is fixed and load-bearing:
  1. supplement  -- the title or header literally contains 补充协议
  2. renewal     -- the title/header contains 续签 or 续约, OR the snapshot
                    references an original contract number
  3. new         -- everything else
  4. unknown     -- no title / header / reference at all: nothing to decide on

A supplement agreement that also carries renewal keywords MUST be treated as a
supplement: creating a second parallel membership would double the benefits.

The classifier produces a *suggestion*. It is written into the review page's
contract_type field for a human to confirm; the consumer only writes when the
confirmed contract_type is a concrete value (never when it is unknown).
"""
from __future__ import annotations

NEW = "new"
RENEWAL = "renewal"
SUPPLEMENT = "supplement"
UNKNOWN = "unknown"

KNOWN = (NEW, RENEWAL, SUPPLEMENT)


def classify(title: str | None, header_text: str | None, referenced_contract_no: str | None) -> str:
    """Return one of new / renewal / supplement / unknown from the snapshot fields."""
    title = (title or "").strip()
    header_text = (header_text or "").strip()
    haystack = f"{title} {header_text}"
    if "补充协议" in haystack:
        return SUPPLEMENT
    if "续签" in haystack or "续约" in haystack:
        return RENEWAL
    if referenced_contract_no:
        return RENEWAL
    if not title and not header_text:
        return UNKNOWN
    return NEW
