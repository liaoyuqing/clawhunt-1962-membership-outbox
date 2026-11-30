"""Reverse-control (mutation) runs for ticket 1962.

Method: copy the repo to a scratch directory, apply ONE deliberate defect,
run the guarding test file, record whether the named test turned RED, then
discard the copy. The working tree is never modified.

    python docs/checks/mutation_run.py > docs/checks/mutation-controls.log
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

MUTANTS = [
    {
        "id": "M1",
        "title": "supplement/renewal priority swapped (renewal keyword wins)",
        "file": "app/services/contract_type.py",
        "old": (
            '    if "补充协议" in haystack:\n'
            "        return SUPPLEMENT\n"
            '    if "续签" in haystack or "续约" in haystack:\n'
            "        return RENEWAL\n"
        ),
        "new": (
            '    if "续签" in haystack or "续约" in haystack:\n'
            "        return RENEWAL\n"
            '    if "补充协议" in haystack:\n'
            "        return SUPPLEMENT\n"
        ),
        "tests": "tests/test_membership_consumer.py",
        "guard": "test_supplement_with_renewal_keyword_stays_supplement",
    },
    {
        "id": "M2",
        "title": "idempotency key degenerated to contract_id only",
        "file": "app/consumers/contract_confirmed.py",
        "old": "snapshot_id=snapshot_id,\n            state=CLAIMED,",
        "new": "snapshot_id=str(contract_id),\n            state=CLAIMED,",
        "tests": "tests/test_dedup.py",
        "guard": "test_different_snapshot_same_contract_writes_again",
    },
    {
        "id": "M3",
        "title": "gap threshold becomes >= 1 day",
        "file": "app/services/membership_writer.py",
        "old": "if delta > 1:",
        "new": "if delta >= 1:",
        "tests": "tests/test_renewal_gap_warn.py",
        "guard": "test_exactly_one_day_no_warn",
    },
    {
        "id": "M4",
        "title": "permanent (4xx) CRM error is retried instead of dead-lettered",
        "file": "app/consumers/contract_confirmed.py",
        "old": "if not exc.retryable or attempts >= policy.max_attempts:",
        "new": "if attempts >= policy.max_attempts:",
        "tests": "tests/test_retry_deadletter.py",
        "guard": "test_permanent_error_dead_letters_immediately",
    },
    {
        "id": "M5",
        "title": "renewed_by link never written",
        "file": "app/services/membership_writer.py",
        "old": "    prev.renewed_by = m.id\n",
        "new": "    pass\n",
        "tests": "tests/test_membership_consumer.py",
        "guard": "test_renewal_creates_membership_and_sets_renewed_by",
    },
    {
        "id": "M6",
        "title": "supplement creates an extra membership instead of a change",
        "file": "app/services/membership_writer.py",
        "old": "def write_supplement(db: Session, contract: DocContract, snapshot: dict, change_id: uuid.UUID) -> dict:\n    prev = find_previous_membership(db, contract)",
        "new": "def write_supplement(db: Session, contract: DocContract, snapshot: dict, change_id: uuid.UUID) -> dict:\n    write_new(db, contract, snapshot, change_id)\n    prev = find_previous_membership(db, contract)",
        "tests": "tests/test_membership_consumer.py",
        "guard": "test_supplement_creates_change_not_membership",
    },
    {
        "id": "M7",
        "title": "dead letter row never written",
        "file": "app/consumers/contract_confirmed.py",
        "old": "        db.add(\n            DeadLetter(",
        "new": "        _unused = (\n            DeadLetter(",
        "tests": "tests/test_retry_deadletter.py",
        "guard": "test_five_failures_dead_letter_and_failed",
    },
    {
        "id": "M8",
        "title": "claimed key short-circuits like a finished one (the precheck defect)",
        "file": "app/consumers/contract_confirmed.py",
        "old": "    if not claimed_now:\n        if key.state == DONE:",
        "new": "    if not claimed_now:\n        if True:",
        "tests": "tests/test_crash_resume.py",
        "guard": "test_claimed_key_resumes_instead_of_skipping",
    },
    {
        "id": "M9",
        "title": "key flipped to done before the write-back commits (two commits)",
        "file": "app/consumers/contract_confirmed.py",
        "old": "        key.state = DONE\n        key.completed_at = _now()\n        db.flush()\n",
        "new": "        key.state = DONE\n        key.completed_at = _now()\n        db.commit()\n        raise RuntimeError(\"crashed after key=done\")\n",
        "tests": "tests/test_crash_resume.py",
        "guard": "test_no_done_key_without_contract_backlink",
    },
    {
        "id": "M10",
        "title": "every re-delivery skips a claimed row (no resume at all)",
        "file": "app/consumers/contract_confirmed.py",
        "old": '    if key.state != CLAIMED:\n        return False\n',
        "new": '    if True:\n        return False\n',
        "tests": "tests/test_crash_resume.py",
        "guard": "test_claimed_key_resumes_instead_of_skipping",
    },
]


def _copy_repo(dest: Path) -> None:
    ignore = shutil.ignore_patterns("__pycache__", ".pytest_cache", ".git", "*.pyc")
    shutil.copytree(ROOT, dest, ignore=ignore)


def main() -> int:
    print("# Reverse-control (mutation) runs for ticket 1962")
    print("# Method: copy the repo to a scratch dir, apply ONE deliberate defect, run")
    print("#   the guarding test file, confirm the named test turns RED, discard the copy.")
    print("#   The working tree is never modified.")
    print()
    env = dict(os.environ)
    env.setdefault("TEST_DATABASE_URL", "postgresql+psycopg://postgres@127.0.0.1:55432/clawhunt1962_test")
    survivors = 0
    scratch_root = Path(tempfile.mkdtemp(prefix="mut1962-"))
    try:
        for mu in MUTANTS:
            work = scratch_root / mu["id"]
            _copy_repo(work)
            target = work / mu["file"]
            src = target.read_text(encoding="utf-8")
            if mu["old"] not in src:
                print("## %s  %s" % (mu["id"], mu["title"]))
                print("   verdict          : NOT APPLIED -- anchor not found in %s" % mu["file"])
                print()
                survivors += 1
                continue
            target.write_text(src.replace(mu["old"], mu["new"], 1), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", mu["tests"]],
                cwd=str(work),
                env=env,
                capture_output=True,
                text=True,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            summary = [ln for ln in out.strip().splitlines() if "passed" in ln or "failed" in ln]
            guard_red = any(
                ln.strip().startswith("FAILED") and mu["guard"] in ln for ln in out.splitlines()
            )
            print("## %s  %s" % (mu["id"], mu["title"]))
            print("   mutated file     : %s" % mu["file"])
            print("   mutation         : %s  ==>  %s" % (mu["old"].strip(), mu["new"].strip()))
            print("   command          : pytest -q %s" % mu["tests"])
            print("   expected to break: %s" % mu["guard"])
            print("   observed         : EXITCODE=%d; %s" % (proc.returncode, summary[-1].strip("= ") if summary else "no summary"))
            if guard_red and proc.returncode != 0:
                print("   verdict          : KILLED -- the guarding test went RED as intended")
            else:
                print("   verdict          : SURVIVED -- the guard did NOT go red")
                survivors += 1
            print()
    finally:
        shutil.rmtree(scratch_root, ignore_errors=True)
    total = len(MUTANTS)
    print("# result: %d/%d mutants killed, %d survived" % (total - survivors, total, survivors))
    return 0 if survivors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())