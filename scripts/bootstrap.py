"""End-to-end bootstrap: check the environment, build the schema, report it.

Usage (from the repo root, after pip install -r requirements.txt):

    python scripts/bootstrap.py          # check + alembic upgrade head + report
    python scripts/bootstrap.py --check  # only validate the environment

It reads DATABASE_URL (and optionally TEST_DATABASE_URL, RETRY_DELAYS,
RETRY_MAX_ATTEMPTS, CLAIM_TTL_SECONDS) from the environment. When DATABASE_URL
is unset it falls back to the docker-compose default, so a fresh clone needs no
variables at all. Nothing else is assumed: every missing piece is reported by
name with the command that fixes it, and the script exits 1.

Exits: 0 = schema up to date and verified, 1 = a check failed (reason printed),
       2 = arguments were wrong.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_DATABASE_URL = "postgresql+psycopg://postgres:postgres@127.0.0.1:55432/clawhunt1962"
REQUIRED_MODULES = [
    ("sqlalchemy", "SQLAlchemy"),
    ("psycopg", "psycopg (psycopg3 driver)"),
    ("alembic", "alembic"),
    ("pytest", "pytest"),
    ("httpx", "httpx"),
]

PROBLEMS: list[str] = []


def fail(message: str) -> None:
    PROBLEMS.append(message)
    print("  [FAIL] " + message)


def ok(message: str) -> None:
    print("  [ok]   " + message)


def database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        ok("DATABASE_URL provided by the environment")
        return url
    ok("DATABASE_URL unset -> using the docker-compose default (no variables needed)")
    return DEFAULT_DATABASE_URL


def check_python() -> None:
    if sys.version_info < (3, 10):
        fail("python >= 3.10 required, found " + sys.version.split()[0])
    else:
        ok("python " + sys.version.split()[0])


def check_modules() -> None:
    for module_name, label in REQUIRED_MODULES:
        try:
            __import__(module_name)
        except Exception as exc:
            fail(label + " not importable (" + type(exc).__name__ + "); run: pip install -r requirements.txt")
        else:
            version = getattr(sys.modules[module_name], "__version__", "?")
            ok(label + " " + str(version))


def check_alembic_files() -> None:
    if not (ROOT / "alembic.ini").is_file():
        fail("alembic.ini missing from the repo root")
    versions = sorted((ROOT / "alembic" / "versions").glob("*.py"))
    if not versions:
        fail("no migration script found under alembic/versions")
    else:
        ok(str(len(versions)) + " migration script(s): " + ", ".join(p.stem for p in versions))


def ensure_database(url: str) -> bool:
    """Create the target database if it does not exist yet.

    docker-compose creates it via POSTGRES_DB, but on a plain PostgreSQL 16 the
    database has to exist before alembic can connect. Creating it here (from the
    "postgres" maintenance database, AUTOCOMMIT) keeps the non-Docker path in the
    README literally runnable with no manual createdb step. Idempotent.
    """
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    try:
        parsed = make_url(url)
    except Exception as exc:
        fail("DATABASE_URL is not a valid URL: " + type(exc).__name__ + ": " + str(exc)[:160])
        return False
    database = parsed.database
    if not database:
        return True
    admin_url = parsed.set(database="postgres")
    try:
        engine = create_engine(admin_url, future=True, isolation_level="AUTOCOMMIT")
        with engine.connect() as conn:
            exists = conn.execute(
                text("select 1 from pg_database where datname = :n"), {"n": database}
            ).scalar_one_or_none()
            if not exists:
                conn.execute(text('create database "' + str(database) + '"'))
                ok("created database " + str(database) + " (it did not exist yet)")
            else:
                ok("database " + str(database) + " already present")
        engine.dispose()
        return True
    except Exception as exc:
        fail(
            "cannot create database " + str(database) + ": " + type(exc).__name__ + ": " + str(exc)[:200]
            + "\n         start it with: docker compose up -d --wait"
            + "\n         (or point DATABASE_URL at an existing PostgreSQL 16 with CREATEDB rights)"
        )
        return False


def check_database(url: str) -> None:
    from sqlalchemy import create_engine, text

    try:
        engine = create_engine(url, future=True)
        with engine.connect() as conn:
            version = conn.execute(text("select version()")).scalar_one()
    except Exception as exc:
        fail(
            "cannot connect to the database: " + type(exc).__name__ + ": " + str(exc)[:200]
            + "\n         start it with: docker compose up -d --wait"
            + "\n         (or point DATABASE_URL at an existing PostgreSQL 16)"
        )
        return
    ok("connected: " + str(version).split(",")[0])
    if "PostgreSQL 16" not in str(version):
        fail("PostgreSQL 16 is required, connected server is: " + str(version).split(",")[0])


def run_migrations() -> bool:
    cmd = [sys.executable, "-m", "alembic", "upgrade", "head"]
    print("  $ " + " ".join(cmd))
    proc = subprocess.run(cmd, cwd=str(ROOT), env=dict(os.environ), capture_output=True, text=True)
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    for line in tail[-4:]:
        print("    " + line)
    if proc.returncode != 0:
        fail("alembic upgrade head failed (exit " + str(proc.returncode) + "); see the lines above")
        return False
    ok("alembic upgrade head exit 0")
    return True


def report_schema(url: str) -> bool:
    from sqlalchemy import create_engine, inspect

    engine = create_engine(url, future=True)
    inspector = inspect(engine)
    tables = sorted(inspector.get_table_names())
    expected = sorted([
        "alembic_version",
        "doc_contract",
        "membership",
        "membership_change",
        "membership_write_key",
        "dead_letter",
        "membership_warn",
    ])
    print("  schema:")
    for table in tables:
        columns = [c["name"] for c in inspector.get_columns(table)]
        print("    " + table.ljust(22) + " " + ", ".join(columns))
    missing = [t for t in expected if t not in tables]
    if missing:
        fail("tables missing after migration: " + ", ".join(missing))
        return False
    ok("all " + str(len(expected)) + " expected tables present")
    key_columns = [c["name"] for c in inspector.get_columns("membership_write_key")]
    for column in ("state", "claimed_at", "completed_at", "attempts"):
        if column not in key_columns:
            fail("membership_write_key has no column " + column)
    print("  note: pytest rebuilds the schema itself; run it as: python -m pytest -q")
    return True


def report_settings() -> None:
    for name, default in (
        ("RETRY_DELAYS", "60,300,1800"),
        ("RETRY_MAX_ATTEMPTS", "5"),
        ("CLAIM_TTL_SECONDS", "900"),
    ):
        value = os.getenv(name)
        print("  setting " + name.ljust(18) + " = " + (value if value else default + " (default)"))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Validate the environment and build the schema.")
    parser.add_argument("--check", action="store_true", help="only validate, do not migrate")
    args = parser.parse_args(argv)

    print("bootstrap: repository " + str(ROOT))
    print("bootstrap: 1/4 python and files")
    check_python()
    check_alembic_files()
    print("bootstrap: 2/4 python packages")
    check_modules()
    print("bootstrap: 3/4 database")
    url = database_url()
    if not PROBLEMS:
        ensure_database(url)
    if not PROBLEMS:
        check_database(url)
    if PROBLEMS:
        print("bootstrap: FAILED - " + str(len(PROBLEMS)) + " check(s) failed:")
        for problem in PROBLEMS:
            print("  - " + problem)
        return 1
    if args.check:
        print("bootstrap: environment OK (no migration requested)")
        return 0
    print("bootstrap: 4/4 schema")
    report_settings()
    if not run_migrations():
        return 1
    if not report_schema(url):
        return 1
    print("bootstrap: OK - schema is up to date; next: python -m pytest -q")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
