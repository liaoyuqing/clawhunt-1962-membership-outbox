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

SUITES = [
    ("pytest-ac1.log", ["tests/test_membership_consumer.py"]),
    ("pytest-ac2.log", ["tests/test_dedup.py"]),
    ("pytest-ac3.log", ["tests/test_retry_deadletter.py"]),
    ("pytest-ac4.log", ["tests/test_renewal_gap_warn.py"]),
    ("pytest-crash-resume.log", ["tests/test_crash_resume.py"]),
    ("pytest-all.log", []),
]


def _run(cmd: list[str], log_name: str, extra_env: dict | None = None) -> int:
    env = dict(os.environ)
    env.setdefault("TEST_DATABASE_URL", "postgresql+psycopg://postgres@127.0.0.1:55432/clawhunt1962")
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
    print(log_name, "exit", proc.returncode, "elapsed %.2fs" % elapsed)
    return proc.returncode


def main() -> int:
    py = sys.executable
    failures = 0
    for log_name, targets in SUITES:
        failures += _run([py, "-m", "pytest", "-v", *targets], log_name)
    failures += _run([py, "-m", "alembic", "upgrade", "head"], "alembic-upgrade.log")
    failures += _run([py, "docs/checks/mutation_run.py"], "mutation-controls.log")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())