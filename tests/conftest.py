"""Test harness: a real PostgreSQL 16 database, schema rebuilt per test.

The idempotency and unique-constraint behaviour this task depends on does NOT
hold on SQLite, so the tests run against a real PostgreSQL instance selected by
TEST_DATABASE_URL. The default points at the database the docker-compose file
creates for testing (clawhunt1962_test on port 55432); run
"python scripts/create_test_db.py" once to create it. The suite WIPES every table
it touches, which is exactly why it must never share a database with the one
scripts/bootstrap.py migrated.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.db.models import Base, DocContract, Membership

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _db_url() -> str:
    return os.getenv(
        "TEST_DATABASE_URL",
        "postgresql+psycopg://postgres@127.0.0.1:55432/clawhunt1962_test",
    )


@pytest.fixture(scope="session")
def engine():
    eng = create_engine(_db_url(), future=True)
    try:
        with eng.connect() as conn:
            conn.execute(text("select 1"))
    except Exception as exc:  # pragma: no cover
        pytest.skip(
            f"PostgreSQL not reachable at {_db_url()}: {exc} -- "
            "start it (docker compose up -d --wait) and run "
            "python scripts/create_test_db.py"
        )
    yield eng
    eng.dispose()


@pytest.fixture()
def db(engine):
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    session = Session(engine, future=True)
    try:
        yield session
    finally:
        session.close()
    Base.metadata.drop_all(engine)


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def seed_contract(db: Session, fixture: dict) -> DocContract:
    c = fixture["contract"]
    contract = DocContract(
        id=uuid.UUID(fixture["event"]["contract_id"]),
        org_id=uuid.UUID(c["org_id"]),
        site_id=uuid.UUID(c["site_id"]),
        created_by="fixture-loader",
        contract_no=c["contract_no"],
        title=c["title"],
        header_text=c["header_text"],
        referenced_contract_no=c["referenced_contract_no"],
        member_enterprise_id=uuid.UUID(c["member_enterprise_id"]),
        contract_type=c["contract_type"],
        review_status="pending_review",
        membership_write_status="pending",
        snapshot_id=fixture["event"]["snapshot_id"],
    )
    db.add(contract)
    seed = fixture.get("seed_membership")
    if seed:
        m = Membership(
            org_id=uuid.UUID(c["org_id"]),
            site_id=uuid.UUID(c["site_id"]),
            created_by="fixture-loader",
            member_enterprise_id=uuid.UUID(seed["member_enterprise_id"]),
            contract_no=seed["contract_no"],
            source_contract_id=uuid.UUID(fixture["event"]["contract_id"]),
            start_date=datetime.fromisoformat(seed["start_date"]).replace(tzinfo=timezone.utc),
            end_date=datetime.fromisoformat(seed["end_date"]).replace(tzinfo=timezone.utc),
            benefits=seed["benefits"],
            status="active",
        )
        db.add(m)
    db.flush()
    db.commit()
    return contract
