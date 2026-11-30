"""Refresh every machine-readable log under docs/checks from real runs.

Usage (from the repo root):
    python docs/checks/run_checks.py

Each log records the exact command, timestamps, python/build info, the full
output and the exit code. Nothing here invents numbers: if a run fails, the
failure and its exit code are what get written.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECKS = ROOT / "docs" / "checks"

BOOTSTRAP_URL = "postgresql+psycopg://postgres@127.0.0.1:55432/clawhunt1962_boot"


def _create_database(url: str) -> None:
    """Drop+create the scratch database bootstrap is demonstrated on."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    admin = create_engine(parsed.set(database="postgres"), future=True, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text('drop database if exists "' + str(parsed.database) + '" with (force)'))
        conn.execute(text('create database "' + str(parsed.database) + '"'))
    admin.dispose()
    print("scratch database recreated:", parsed.database)


SUITES = [
    ("pytest-ac1.log", ["tests/test_membership_consumer.py"]),
    ("pytest-ac2.log", ["tests/test_dedup.py"]),
    ("pytest-ac3.log", ["tests/test_retry_deadletter.py"]),
    ("pytest-ac4.log", ["tests/test_renewal_gap_warn.py"]),
    ("pytest-crash-resume.log", ["tests/test_crash_resume.py"]),
    ("pytest-all.log", []),
]

FIELD_NAMES = {
    "pytest-ac1.log": "AC1",
    "pytest-ac2.log": "AC2",
    "pytest-ac3.log": "AC3",
    "pytest-ac4.log": "AC4",
    "pytest-crash-resume.log": "INVARIANT",
    "pytest-all.log": "TOTAL",
    "bootstrap.log": "BOOTSTRAP",
    "bootstrap-check.log": "BOOTSTRAP-CHECK",
    "alembic-upgrade.log": "MIGRATION",
    "mutation-controls.log": "REVERSE",
    "create-test-db.log": "TESTDB",
}


def _last_result_line(out: str) -> str:
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if " passed" in ln or " failed" in ln or ln.startswith("# result:") or ln.startswith("# exit code"):
            return ln.lstrip("# ").strip()
    return lines[-1] if lines else "(no output)"


def _run(cmd: list[str], log_name: str, extra_env: dict | None = None) -> int:
    env = dict(os.environ)
    env.setdefault("TEST_DATABASE_URL", "postgresql+psycopg://postgres@127.0.0.1:55432/clawhunt1962_test")
    env.setdefault("DATABASE_URL", "postgresql+psycopg://postgres@127.0.0.1:55432/clawhunt1962")
    if extra_env:
        env.update(extra_env)
    started = datetime.now().astimezone().isoformat(timespec="seconds")
    t0 = time.time()
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True)
    elapsed = time.time() - t0
    out = (proc.stdout or "") + (proc.stderr or "")
    header = [
        "# " + " ".join(cmd),
        "# started       : " + started,
        "# elapsed       : %.2fs" % elapsed,
        "# python        : " + sys.version.split()[0] + " (" + platform.platform() + ")",
        "# database      : " + env.get("TEST_DATABASE_URL", ""),
        "# exit code     : %d" % proc.returncode,
        "",
    ]
    (CHECKS / log_name).write_text("\n".join(header) + out + "\n# exit code : %d\n" % proc.returncode, encoding="utf-8")
    field = FIELD_NAMES.get(log_name, log_name)
    expect = "exit code 0"
    actual = "exit code %d; %s" % (proc.returncode, _last_result_line(out))
    (CHECKS / "ac-states.log").open("a", encoding="utf-8").write(
        "AC|" + field + "|" + expect + "|" + actual + "|docs/checks/" + log_name + "\n"
    )
    print(log_name, "exit", proc.returncode, "elapsed %.2fs" % elapsed)
    return proc.returncode


def main() -> int:
    py = sys.executable
    failures = 0
    # ac-states.log is the fixed-field transcript behind the AC table: every row
    # is written by the run that produced it, so it can never drift from the logs.
    (CHECKS / "ac-states.log").write_text(
        "# Fixed-field AC transcript for ticket 1962\n"
        "# format: AC|check|expected|observed|evidence file\n"
        "# written by docs/checks/run_checks.py during the same run as the logs it points at.\n",
        encoding="utf-8",
    )
    for log_name, targets in SUITES:
        failures += _run([py, "-m", "pytest", "-v", *targets], log_name)
    failures += _run([py, "-m", "alembic", "upgrade", "head"], "alembic-upgrade.log")
    env_db = dict(os.environ)
    env_db.setdefault("TEST_DATABASE_URL", "postgresql+psycopg://postgres@127.0.0.1:55432/clawhunt1962_test")
    failures += _run([py, "scripts/create_test_db.py"], "create-test-db.log", extra_env={"TEST_DATABASE_URL": env_db["TEST_DATABASE_URL"]})
    # bootstrap is the fresh-clone path: point it at a FRESH database, because
    # the pytest runs above drop the schema in the test database on teardown.
    env_boot = dict(os.environ)
    env_boot["DATABASE_URL"] = env_boot.get("BOOTSTRAP_DATABASE_URL", BOOTSTRAP_URL)
    _create_database(BOOTSTRAP_URL)
    failures += _run([py, "scripts/bootstrap.py"], "bootstrap.log", extra_env={"DATABASE_URL": BOOTSTRAP_URL})
    failures += _run([py, "scripts/bootstrap.py", "--check"], "bootstrap-check.log")
    failures += _run([py, "docs/checks/mutation_run.py"], "mutation-controls.log")
    spec = subprocess.run(
        [py, "docs/checks/ac_states_run.py"], cwd=str(ROOT), env=env_db, capture_output=True, text=True
    )
    print("ac-states-run.py exit", spec.returncode, (spec.stdout or "").strip().splitlines()[-1:] or "")
    failures += spec.returncode
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
