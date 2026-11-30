"""Create the database the test suite uses, if it does not exist yet.

The tests wipe every table they touch, so they run against their own database
(default: clawhunt1962_test on the docker-compose port) and never against the
one scripts/bootstrap.py migrated for the application.

    python scripts/create_test_db.py            # create clawhunt1962_test
    python scripts/create_test_db.py --url URL  # create the database in URL

Requires CREATEDB rights for the connecting role (the compose default has them).
Exits 0 when the database exists afterwards, 1 when it could not be created.
"""
from __future__ import annotations

import argparse
import os
import sys

DEFAULT_TEST_URL = "postgresql+psycopg://postgres:postgres@127.0.0.1:55432/clawhunt1962_test"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Create the test database if missing.")
    parser.add_argument("--url", default=os.getenv("TEST_DATABASE_URL", DEFAULT_TEST_URL))
    args = parser.parse_args(argv)

    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    url = make_url(args.url)
    database = url.database
    admin_url = url.set(database="postgres")
    try:
        admin = create_engine(admin_url, future=True, isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            exists = conn.execute(
                text("select 1 from pg_database where datname = :n"), {"n": database}
            ).scalar_one_or_none()
            if exists:
                print("database " + str(database) + " already present")
            else:
                conn.execute(text("create database " + '"' + str(database) + '"'))
                print("database " + str(database) + " created")
        admin.dispose()
        check = create_engine(args.url, future=True)
        with check.connect() as conn:
            conn.execute(text("select 1"))
        check.dispose()
    except Exception as exc:
        print("could not prepare " + str(database) + ": " + type(exc).__name__ + ": " + str(exc)[:200])
        print("start the database first: docker compose up -d --wait")
        return 1
    print("ready: " + str(database))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
