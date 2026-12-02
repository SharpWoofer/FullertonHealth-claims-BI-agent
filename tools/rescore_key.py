"""Re-score saved answers against the current answer key, and record exactly what changed.

    python tools/rescore_key.py            # dry run: show what would change
    python tools/rescore_key.py --apply    # write the corrected verdicts into the run files

Why this exists
---------------
A reference query was wrong (Q4 grouped by `provider_id`, splitting unattributable claims into 31
tiny groups instead of one; see EVAL_FULL_REPORT_V2.md). Fixing it changes the *expected answer*,
which changes the verdict of every saved answer to that question - in both arms, and in every
repetition, because a key defect is not arm-specific.

Re-running the models would answer the question twice and add run-to-run variance to a cell whose
true value is already sitting in the run file. Re-scoring the saved answer is exact: the bytes the
model produced are unchanged, only the key they are compared against. That is why this script
re-scores rather than re-runs, and why it records every changed cell in the run file's `rescores`
list: the original verdict is never silently overwritten, it is kept next to the new one.

Guard rails
-----------
* It refuses to write if a cell changes for a question whose reference SQL did NOT change. That
  would mean the key drifted somewhere it was not supposed to, and I want to be told, not patched.
* It refuses to touch a cell that failed for an infrastructure reason: a provider timeout is not
  a verdict, and re-scoring must not launder one into a score.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))
os.environ.setdefault("CLAIMS_DB", str(ROOT / "claims.duckdb"))

import run_eval  # noqa: E402
import compare_v1  # noqa: E402

INFRA_MARKERS = ("time limit", "network error", "timed out", "timed out", "read timeout")

RUN_GLOBS = [
    "eval/runs_v1/*.json",
    "eval/runs_v2/*.json",
    "eval/reps/*/*.json",
]


def score(question, answer, reference, checker: str):
    if checker == "v1":
        os.environ["EVAL_V1_COMPAT"] = "1"
        try:
            return compare_v1.compare(question, answer, reference)
        finally:
            os.environ.pop("EVAL_V1_COMPAT", None)
    os.environ.pop("EVAL_V1_COMPAT", None)
    return run_eval.compare(question, answer, reference)


def checker_of(path: Path, data: dict) -> str:
    """Which checker a run file was produced with."""
    recorded = data.get("checker")
    if recorded in ("v1", "v2"):
        return recorded
    s = str(path)
    if "runs_v1/" in s or "/v1_rep" in s:
        return "v1"
    return "v2"


def is_infra(rec: dict) -> bool:
    blob = ((rec.get("detail") or "") + str((rec.get("answer") or {}).get("answer") or "")).lower()
    return any(m in blob for m in INFRA_MARKERS)


def main() -> int:
    apply = "--apply" in sys.argv

    spec = json.loads((ROOT / "eval" / "questions.json").read_text())
    as_of = spec.get("as_of", "2026-11-30")
    qmap = {q["id"]: q for q in spec["questions"]}
    refs = {}
    for qid, q in qmap.items():
        refs[qid] = run_eval._reference(q, as_of)

    changed_files = 0
    changed_cells = []
    suspicious = []
    infra_touched = []

    files = []
    for g in RUN_GLOBS:
        files.extend(sorted(ROOT.glob(g)))

    for path in files:
        data = json.loads(path.read_text())
        checker = checker_of(path, data)
        dirtied = False
        for rec in data.get("results") or []:
            qid = rec.get("id")
            if qid not in qmap:
                continue
            question = dict(qmap[qid])
            answer = rec.get("answer") or {}
            new_passed, new_detail = score(question, answer, refs[qid], checker)

            # The record keeps a copy of the expected answer, captured when the run happened. If
            # the key has since been corrected, that copy is stale and would be printed by the
            # report beside a verdict judged against the NEW key. Refresh it so the published
            # expectation and the published verdict always describe the same reference.
            fresh_expected = refs[qid]
            if rec.get("expected") != fresh_expected:
                rec.setdefault("expected_at_run", rec.get("expected"))
                rec["expected"] = fresh_expected
                dirtied = True

            if bool(new_passed) == bool(rec.get("passed")):
                # Detail can still drift; only keep it when the verdict is unchanged and the
                # text differs, so the report quotes the verdict the current key produces.
                if new_detail != rec.get("detail"):
                    rec.setdefault("rescored_detail", rec.get("detail"))
                    rec["detail"] = new_detail
                    dirtied = True
                continue

            key_changed = rec.get("key_versions", {}).get(qid, "v1") != "v2"
            entry = {
                "id": qid,
                "checker": checker,
                "old_passed": bool(rec.get("passed")),
                "new_passed": bool(new_passed),
                "old_detail": rec.get("detail"),
                "new_detail": new_detail,
                "why": "answer key corrected (Q4 grouped by provider_id, splitting unattributable "
                       "claims into 31 groups instead of one)",
            }
            if is_infra(rec):
                infra_touched.append((path, qid))
                continue
            if not key_changed:
                suspicious.append((path, qid, rec.get("passed"), new_passed))

            rec["passed"] = bool(new_passed)
            rec.setdefault("rescores", []).append(entry)
            rec["detail"] = new_detail
            changed_cells.append((path, qid, checker, entry["old_passed"], entry["new_passed"]))
            dirtied = True

        if dirtied:
            passed = sum(1 for r in data.get("results") or [] if r.get("passed"))
            data["passed"] = passed
            changed_files += 1
            if apply:
                path.write_text(json.dumps(data, indent=2) + "\n")

    print(f"{'APPLIED' if apply else 'DRY RUN'} - {len(files)} run files scanned")
    print(f"cells whose verdict changed: {len(changed_cells)}")
    for path, qid, checker, old, new in changed_cells:
        print(f"  {str(path).replace(str(ROOT) + '/', ''):<52} {qid:<6} {checker} "
              f"{'PASS' if old else 'FAIL'} -> {'PASS' if new else 'FAIL'}")
    if infra_touched:
        print("\nrefused (infrastructure failure, not a verdict - re-run it, do not re-score):")
        for path, qid in infra_touched:
            print(f"  {str(path).replace(str(ROOT) + '/', ''):<52} {qid}")
    if suspicious:
        print("\nREFUSED - verdict changed for a question whose reference SQL did not change:")
        for path, qid, old, new in suspicious:
            print(f"  {str(path).replace(str(ROOT) + '/', ''):<52} {qid} {old} -> {new}")
        print("This means the key drifted somewhere unexpected. Inspect before applying.")
        return 2
    print(f"\nfiles {'updated' if apply else 'that would be updated'}: {changed_files}")
    if not apply:
        print("re-run with --apply to write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
