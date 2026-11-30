# clawhunt-1962 membership outbox writer

Consumes the `doc.contract.confirmed` outbox event and writes membership
records into the S2-CRM-backed ledger, splitting a confirmed contract into
three paths: **new**, **renewal** and **supplement**. Every write is
idempotent on `(contract_id, snapshot_id)`, failed CRM calls back off on a
1 / 5 / 30 minute schedule, and an event that exhausts its retries lands in a
dead-letter table while the contract row is flagged 写入失败 (write failed).

## What it does

| contract type | what is written |
| --- | --- |
| `new` | one `membership` row (start/end date, benefits, `source_contract_id`) |
| `renewal` | a new `membership` row, and the PREVIOUS membership's `renewed_by` points at it; a `membership_warn` row is added when the two terms are more than one day apart (or overlap, or the prior end date is missing) |
| `supplement` | **no** new membership; one `membership_change` row holding the `before` / `after` of benefits and term, applied to the existing membership |
| `unknown` | nothing is written; the contract is parked in `pending_review` for a human |

Contract-type priority is fixed: 补充协议 (supplement) > 续签/续约 or a referenced
original contract number (renewal) > otherwise new. A supplement that also
carries renewal wording must stay a supplement, otherwise a second parallel
membership would be created and the enterprise's benefits would double.

## Requirements

- Python 3.10 or newer (developed on 3.11.9)
- PostgreSQL 16 (the idempotency and unique-constraint behaviour relied on here
  does not hold on SQLite, so tests run against a real PostgreSQL instance)
- Docker, *or* any existing PostgreSQL 16 you can point `DATABASE_URL` at

Python packages (`requirements.txt`): SQLAlchemy 2.0.x, psycopg 3.x,
alembic 1.13.x, pytest 8.x, httpx 0.27.x, fastapi 0.115.x.

## Quick start (from zero)

```
docker compose up -d --wait          # PostgreSQL 16 on port 55432 (creates db clawhunt1962)
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # Windows: .venv\Scripts\pip
python scripts/create_test_db.py     # the suite gets its own database (clawhunt1962_test)
python scripts/bootstrap.py          # creates db if missing -> env checks -> alembic upgrade head -> schema report
python -m pytest -q                  # expected tail: 34 passed
```

`scripts/bootstrap.py` reads `DATABASE_URL`; with no variable set it falls back
to the compose defaults, so the quick start needs no configuration. On a machine
without Docker, point `DATABASE_URL` (and `TEST_DATABASE_URL`) at any
PostgreSQL 16 that your role can connect to; `bootstrap.py` then creates the
application database if it is missing (it uses the `postgres` maintenance
database with AUTOCOMMIT), and `create_test_db.py` creates the test one. No
manual `createdb` step is required on either path.

The tests WIPE every table they touch, which is why they use a database of their
own (`clawhunt1962_test`) and never the one `bootstrap.py` migrated.

## Configure

Copy `.env.example` and set the values as environment variables:

| variable | meaning |
| --- | --- |
| `DATABASE_URL` | SQLAlchemy URL for the ledger database (driver `postgresql+psycopg`) |
| `RETRY_DELAYS` | backoff schedule in seconds, default `60,300,1800` |
| `RETRY_MAX_ATTEMPTS` | attempts before dead-lettering, default `5` |
| `CRM_BASE_URL` | base URL of the S2-CRM membership service |
| `CRM_TOKEN` | bearer token for S2-CRM |
| `CLAIM_TTL_SECONDS` | how long a claim that already holds a CRM id must sit untouched before another delivery may take it over, default `900`; `0` disables the wait |

For the test suite, `TEST_DATABASE_URL` selects the database the tests rebuild
per test (default: port 55432, database `clawhunt1962_test`, created by
`scripts/create_test_db.py`).

## Create the schema

```
python -m alembic upgrade head
```

Expected tail: `Running upgrade  -> 0001, initial membership outbox schema`, and these tables exist:
`doc_contract`, `membership`, `membership_change`, `membership_write_key`,
`dead_letter`, `membership_warn`.

## Run the tests

```
python -m pytest -q
```

Expected tail: `34 passed`. The suites can be run individually:

```
python -m pytest -v tests/test_membership_consumer.py   # 6 passed  (AC1 + classifier)
python -m pytest -v tests/test_dedup.py                 # 4 passed  (AC2)
python -m pytest -v tests/test_retry_deadletter.py      # 6 passed  (AC3)
python -m pytest -v tests/test_renewal_gap_warn.py      # 5 passed  (AC4)
python -m pytest -v tests/test_crash_resume.py          # 13 passed (crash/resume, TTL takeover, concurrency, invariant)
```

Captured run logs (command, timestamp, exit code and full output) live in
`docs/checks/`: `pytest-ac1.log` … `pytest-ac4.log`, `pytest-crash-resume.log`,
`pytest-all.log`, `alembic-upgrade.log`, `bootstrap.log`, `bootstrap-check.log`,
`create-test-db.log`, the fixed-field state table `ac-states.log`, and
`mutation-controls.log` (ten deliberately broken
builds, each caught by its guarding test — including one that flips the key to
`done` before the write-back commits and one that never resumes a claim).

## Project layout

```
app/consumers/contract_confirmed.py  outbox consumer, three-way dispatch, retry, dead letter
app/services/contract_type.py        type classifier (supplement > renewal > new > unknown)
app/services/membership_writer.py    the three write paths + term-gap calculation
app/services/retry.py                injectable backoff policy (data, not code)
app/crm/membership_client.py         S2-CRM HTTP client + shared result/error types
app/db/models.py                     SQLAlchemy models and all unique constraints
alembic/versions/0001_*.py           initial schema migration
fixtures/                            fictional contract snapshots (new/renewal/supplement/unknown)
tests/fakes/crm_stub.py              programmable CRM double (success / 500 / timeout / 4xx)
tests/test_crash_resume.py           crash / resume / atomicity + the table-wide invariant
tests/                               pytest suites for the four acceptance criteria
docs/checks/                         machine-readable run logs
```

## Integration point: the real S2-CRM service

`app/crm/membership_client.py` is a stub-friendly wrapper. `MembershipClient`
and the test double `CRMStub` share one method signature, so swapping the stub
for the live service changes nothing in the consumer:

- `POST {CRM_BASE_URL}/memberships`
- `Authorization: Bearer {CRM_TOKEN}`
- `Idempotency-Key: {contract_id}:{snapshot_id}`
- Body: `member_enterprise_id, contract_no, start_date, end_date, benefits, referenced_contract_no`
- `201` with `{"id": ...}` on create, `200` with the same `id` on an idempotent replay,
  `409` on a duplicate idempotency key (treated as success, id reused),
  `5xx` / timeout => retryable, other `4xx` => permanent (straight to dead letter).
- `GET /memberships/{id}` -> `200` exists | `404` absent. Used only by the
  resume path, to adopt a membership the CRM already holds instead of creating
  a duplicate after a crash.

The CRM-assigned `id` is what the consumer stores as `membership.id`, so the
external system remains the source of truth for membership identity. To go
live, instantiate `MembershipClient(base_url, token)` and pass it to
`process_event(...)` in place of `CRMStub`.

## Notes on the design

The backoff table is injected rather than hard-coded so tests can assert the
exact `[60, 300, 1800]` second schedule without waiting 36 minutes, and so an
operator can change the cadence through `RETRY_DELAYS` without a redeploy.

Idempotency is a database unique constraint on `membership_write_key`
`(contract_id, snapshot_id)`, and the row it guards is a **two-state claim**
rather than a single "seen this" flag:

| state | meaning |
| --- | --- |
| `claimed` | a worker owns this event; the membership and the write-back have NOT committed yet |
| `done` | the membership, the write-back and `result_membership_id` committed together |

The write runs in three steps:

1. **claim** — `INSERT ... ON CONFLICT DO NOTHING` the key with `state='claimed'`,
   committed on its own. A conflict is disambiguated by reading the row:
   `done` means a genuine redelivery and the stored `result_membership_id` is
   echoed back with nothing written; `claimed` means an earlier worker owns (or
   owned) the event. Only `done` short-circuits a delivery. For `claimed`:
   with no `result_membership_id` nothing can be salvaged, so the takeover is
   immediate; with one, the previous worker already had the CRM id and may
   still be finishing, so the takeover waits `CLAIM_TTL_SECONDS` (default 900)
   and meanwhile the delivery answers `in_flight` instead of writing twice.
2. **CRM write** — the external call carries `Idempotency-Key: contract:snapshot`
   so a resumed attempt cannot create a second CRM membership.
3. **finalize** — one transaction writes `membership` / `membership_change`,
   flips the key to `done` with `result_membership_id` + `completed_at`, and
   writes `doc_contract.membership_id` + `membership_write_status='success'`,
   closed by a single `COMMIT`.

Because step 3 is atomic there is no instant at which the key reads `done` while
the contract still lacks its membership id; a crash before or during the commit
leaves the key `claimed` and the next delivery resumes. That invariant is
asserted table-wide by one SQL statement in `tests/test_crash_resume.py`
(`state='done'` rows whose contract has no matching membership id must count 0).

A claim abandoned by a worker and never re-delivered stays `claimed`. The outbox
delivers at least once, so the next delivery repairs it; `inspect_claims()` in
`app/consumers/contract_confirmed.py` lists claims older than the TTL so an
operator can replay them deliberately. Nothing deletes a claim silently.

All data is fictional. No real person, enterprise or customer name appears in
the fixtures or tests.
