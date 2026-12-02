"""Evaluation runner. One command:

    python eval/run_eval.py                  # run every question with the configured model
    python eval/run_eval.py --only Q1 Q10    # run a subset
    python eval/run_eval.py --model nvidia/nemotron-3-ultra-550b-a55b

It runs the real agent as a subprocess, exactly as the graders will, and compares the answer
with the hand-written reference SQL in eval/questions.json. It prints PASS/FAIL per question and
writes eval_summary.json with {"questions": N, "passed": K}.

Comparison is deliberately forgiving about formatting and strict about substance:
  - 'value'  : the expected number must appear in the agent's tables
  - 'rows'   : same number of groups, same labels, and every measure within tolerance
  - 'status' : the status must be one of the accepted ones
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from contract import db_path  # noqa: E402

REL_TOL = 0.005      # 0.5% - rounding differences are fine, a wrong join or currency is not
ABS_TOL = 0.5        # below 1, so a count that is off by one is a real failure, not noise


# --------------------------------------------------------------------------------------
# Reference execution
# --------------------------------------------------------------------------------------

def _reference(question: dict, as_of: str | None = None) -> list[list] | None:
    """Run reference SQL against the database, resolving date placeholders from --as-of.

    Reference queries never contain a real calendar date: they carry `DATE 'AS_OF_DATE'` and
    window placeholders like `DATE 'LAST_MONTH_START'`, which are filled from rules.windows()
    here. That keeps the answer key tied to the reference date the agent was given instead of
    to whatever day the key was written.
    """
    sql = "\n".join(question.get("reference_sql") or [])
    if as_of:
        import rules

        w = rules.windows(as_of)
        subs = {"AS_OF_DATE": as_of}
        for key in ("last_month", "last_quarter", "last_6_months", "last_12_months", "this_month"):
            start, end = w[key]
            subs[f"{key.upper()}_START"] = start
            subs[f"{key.upper()}_END"] = end
        for name, value in subs.items():
            sql = sql.replace(f"DATE '{name}'", f"DATE '{value}'")
    leftover = sorted(set(re.findall(r"DATE '([A-Z_]+)'", sql)))
    if leftover:
        raise ValueError(f"unresolved date placeholder(s) in {question.get('id')}: {leftover}")
    if not sql.strip():
        return None
    import duckdb

    con = duckdb.connect(str(db_path()), read_only=True)
    try:
        return [list(r) for r in con.execute(sql).fetchall()]
    finally:
        con.close()


# --------------------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------------------

def _is_integral(x) -> bool:
    try:
        return float(x).is_integer()
    except (TypeError, ValueError):
        return False


def _close(a, b) -> bool:
    """Compare two measures.

    Counts must match exactly: a count of 10,960 where the truth is 10,959 is a bug, not
    rounding, and a 0.5% relative tolerance on a five-figure count would hide a wrong join.
    Money and averages get the tolerance, because they are rounded for display.
    """
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return str(a).strip().lower() == str(b).strip().lower()
    if _is_integral(a) and _is_integral(b):
        return a == b
    return abs(a - b) <= max(ABS_TOL, REL_TOL * max(abs(a), abs(b)))


def _all_cells(tables) -> list:
    out = []
    for t in tables or []:
        for row in t.get("rows") or []:
            out.extend(row)
    return out


def _labels(tables) -> list[str]:
    """The first column of the biggest table, normalised - used for group-by comparisons."""
    best = max((t for t in (tables or []) if t.get("rows")), key=lambda t: len(t["rows"]), default=None)
    if not best:
        return []
    return [str(r[0]).strip().lower() for r in best["rows"] if r]


def _row_cells(tables) -> list[list[str]]:
    """Normalised cell values per row of the biggest table, for label matching."""
    best = max((t for t in (tables or []) if t.get("rows")), key=lambda t: len(t["rows"]), default=None)
    if not best:
        return []
    return [[str(c).strip().lower().rstrip(".") for c in row] for row in best["rows"] if row]


def _measures(tables) -> list[dict]:
    """Column-name -> value maps from every row of every table, for measure comparison."""
    out = []
    for t in tables or []:
        cols = [str(c).lower() for c in t.get("columns") or []]
        for row in t.get("rows") or []:
            out.append(dict(zip(cols, row)))
    return out


def compare(question: dict, answer: dict, reference: list[list] | None) -> tuple[bool, str]:
    if os.environ.get("EVAL_V1_COMPAT") == "1":
        import compare_v1
        return compare_v1.compare(question, answer, reference)
    expect = question["expect"]
    kind = expect["type"]

    if kind == "status":
        accepted = expect["status"]
        status = answer.get("status")
        if status in accepted:
            return True, f"status={status}"
        return False, f"status={status}, expected one of {accepted}"

    if answer.get("status") != "answered":
        return False, f"status={answer.get('status')}: {str(answer.get('answer'))[:120]}"

    cells = _all_cells(answer.get("tables"))

    if kind == "value":
        if reference is None or not reference:
            return False, "reference SQL produced no rows"
        expected = reference[0][expect.get("column", 0)]
        for cell in cells:
            if isinstance(cell, (int, float)) and not isinstance(cell, bool) and _close(cell, expected):
                return True, f"{cell} == {expected}"
            if isinstance(cell, str) and str(expected) in cell:
                return True, f"found {expected} in text"
        return False, f"expected {expected}, tables have {cells[:8]}"

    if kind == "rows":
        if reference is None:
            return False, "no reference SQL"
        # Group labels must match, and each reference measure must be present in some row.
        #
        # The label is matched against ANY column of a row, not just column 0. Which column
        # carries the group key is the answer's choice, and the natural one differs by question:
        # "who are the top 10 providers" is answered with names, but the reference lists
        # provider_id first. Requiring column 0 failed an answer whose ten totals were exact,
        # purely because it led with the name and put the id second.
        ref_labels = [str(r[0]).strip().lower().rstrip(".") for r in reference]
        got_rows = _row_cells(answer.get("tables"))
        if ref_labels and got_rows:
            missing = [l for l in ref_labels if l not in {c for row in got_rows for c in row}]
            if missing:
                sample = [r[0] for r in got_rows][:6]
                return False, f"missing groups {missing[:4]} (got {sample})"
            # Slack of two rows allows a total or an extra "Unknown" row; answering a
            # two-country comparison with every country must still fail on row count.
            if len(got_rows) > len(ref_labels) + 2:
                return False, f"{len(got_rows)} groups returned, expected {len(ref_labels)}"
        # Numeric measures: every reference cell must appear somewhere in the answer.
        ref_numbers = []
        for row in reference:
            for cell in row[1:]:
                if isinstance(cell, (int, float)) and not isinstance(cell, bool):
                    ref_numbers.append(cell)
        got_numbers = [c for c in cells if isinstance(c, (int, float)) and not isinstance(c, bool)]
        missing_numbers = [n for n in ref_numbers if not any(_close(n, g) for g in got_numbers)]
        if missing_numbers:
            return False, f"{len(missing_numbers)} reference figures absent, e.g. {missing_numbers[:3]}"
        return True, f"{len(ref_labels)} groups matched"

    return False, f"unknown expectation type {kind!r}"


# --------------------------------------------------------------------------------------
# Running the agent
# --------------------------------------------------------------------------------------

QUOTA_MARKERS = (
    "daily quota",
    "free-models-per-day",
    "out of daily",
    "insufficient credits",
)


def is_quota_failure(answer: dict | None) -> bool:
    """True when the agent failed because the model provider ran out of quota.

    This must never be scored as a wrong answer: the agent did not get to try. A run that hits
    it is stopped and reported as partial, because a lower pass rate caused by the provider's
    rate limit would be a dishonest result.
    """
    if not answer:
        return False
    if answer.get("status") != "unanswerable":
        return False
    text = f"{answer.get('answer', '')} {answer.get('assumptions')}".lower()
    return any(m in text for m in QUOTA_MARKERS)


def run_agent(question: str, as_of: str, timeout: int = 150) -> tuple[dict | None, str]:
    cmd = [sys.executable, "run_agent.py", "--question", question, "--as-of", as_of]
    env = dict(os.environ)
    trace = env.get("TRACE_FILE")
    if env.get("EVAL_V1_COMPAT") == "1" or env.get("EVAL_V1_AGENT") == "1":
        env["AGENT_V1_COMPAT"] = "1"
    else:
        env.pop("AGENT_V1_COMPAT", None)
    try:
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return None, f"agent itself timed out after {timeout}s"
    if not p.stdout.strip():
        return None, f"no stdout (exit {p.returncode}); stderr: {p.stderr.strip()[-300:]}"
    try:
        return json.loads(p.stdout), ""
    except json.JSONDecodeError:
        return None, f"stdout is not JSON: {p.stdout[:200]!r}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", help="question ids to run")
    ap.add_argument("--model", help="override LLM_MODEL for this run")
    ap.add_argument("--out", default=str(ROOT / "eval_summary.json"))
    ap.add_argument("--timeout", type=int, default=150)
    ap.add_argument("--as-of", help="reference date override (defaults to questions.json)")
    ap.add_argument(
        "--legacy-scorer",
        action="store_true",
        help="use the original v1 checker/scorer for a baseline comparison",
    )
    ap.add_argument("--v1-agent", action="store_true", help="run the original agent checker behavior")
    ap.add_argument(
        "--resume",
        action="store_true",
        help="reuse PASS/FAIL results already recorded in --out and only run what is missing",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="only run the reference SQL and show what each expected answer is; no model calls",
    )
    a = ap.parse_args()

    spec = json.loads((EVAL_DIR / "questions.json").read_text())
    as_of = a.as_of or spec.get("as_of", "2026-11-30")
    questions = spec["questions"]
    if a.only:
        wanted = {x.lower() for x in a.only}
        questions = [q for q in questions if q["id"].lower() in wanted]
        if not questions:
            print(f"no questions matched {a.only}")
            return 2

    if a.v1_agent or a.legacy_scorer:
        import compare_v1
        global compare
        compare = compare_v1.compare
        os.environ["EVAL_V1_COMPAT"] = "1"
    else:
        os.environ.pop("EVAL_V1_COMPAT", None)
    if a.model:
        os.environ["LLM_MODEL"] = a.model
    if a.v1_agent:
        os.environ["EVAL_V1_AGENT"] = "1"
    else:
        os.environ.pop("EVAL_V1_AGENT", None)
    model = os.environ.get("LLM_MODEL", "(default)")

    if a.dry_run:
        print(f"database   : {db_path()}")
        print(f"as_of      : {as_of}\n")
        print("Reference answers, computed from the hand-written SQL (no model involved):\n")
        ok = True
        for q in questions:
            try:
                ref = _reference(q, as_of)
            except Exception as e:
                ok = False
                print(f"FAIL  {q['id']:<16} reference SQL error: {str(e)[:160]}")
                continue
            expect = q["expect"]
            if expect["type"] == "status":
                print(f"      {q['id']:<16} expects status in {expect['status']}")
            elif ref is None:
                print(f"      {q['id']:<16} (no reference SQL)")
            else:
                preview = ref[:3]
                more = "" if len(ref) <= 3 else f" ... +{len(ref) - 3} rows"
                print(f"      {q['id']:<16} {len(ref)} row(s): {preview}{more}")
        print("\nDry run complete: every reference query executed." if ok else "\nDry run found errors.")
        return 0 if ok else 1

    print(f"model      : {model}")
    print(f"database   : {db_path()}")
    print(f"as_of      : {as_of}")
    print(f"questions  : {len(questions)}\n")

    results = []
    started_all = time.time()

    # Resume: keep previous results for this exact model+db, so a daily-quota limit (50 free
    # requests/day) does not force a full re-run of questions that already passed.
    done: dict[str, dict] = {}
    if a.resume and Path(a.out).exists():
        try:
            prev = json.loads(Path(a.out).read_text())
            if prev.get("model") == model and prev.get("database") == str(db_path()):
                done = {r["id"]: r for r in prev.get("results", [])}
                if done:
                    print(f"resuming: {len(done)} question(s) already recorded\n")
        except Exception:
            done = {}

    quota_hit = False

    for q in questions:
        if q["id"] in done:
            r = done[q["id"]]
            results.append(r)
            print(f"{'PASS' if r['passed'] else 'FAIL'}  {q['id']:<14} {r['detail']}  (cached)")
            continue

        q_started = time.time()
        try:
            reference = _reference(q, as_of)
            ref_err = ""
        except Exception as e:
            reference, ref_err = None, str(e)[:200]

        if ref_err and not (a.v1_agent or a.legacy_scorer):
            print(f"FAIL  {q['id']:<14} reference SQL failed: {ref_err}")
            results.append(
                {
                    "id": q["id"],
                    "passed": False,
                    "detail": f"reference error: {ref_err}",
                    "answer": None,
                    "expected": None,
                }
            )
            continue
        if ref_err:
            q = dict(q, _reference_error=ref_err)

        answer, err = run_agent(q["question"], as_of, a.timeout)
        elapsed = time.time() - q_started
        if answer is None:
            print(f"FAIL  {q['id']:<14} {err}")
            results.append(
                {
                    "id": q["id"],
                    "passed": False,
                    "detail": err,
                    "seconds": round(elapsed, 1),
                    "answer": None,
                    "expected": reference,
                }
            )
            continue

        if is_quota_failure(answer):
            # Not a wrong answer - the model never ran. Stop and report a partial run honestly.
            quota_hit = True
            print(f"STOP  {q['id']:<14} model quota exhausted; stopping so the pass rate is not "
                  f"lowered by the provider's rate limit")
            _write(a, model, as_of, results, questions, started_all, partial=True,
                   note="Stopped early: model provider daily quota exhausted. "
                        "Re-run with --resume when quota is available.")
            return 3

        passed, detail = compare(q, answer, reference)
        results.append(
            {
                "id": q["id"],
                "passed": passed,
                "detail": detail,
                "status": answer.get("status"),
                "seconds": round(elapsed, 1),
                # Keep the model's whole answer. Without it a failure records only "figures
                # absent", which says nothing about what the model actually claimed.
                "answer": answer,
                "expected": reference,
            }
        )
        print(f"{'PASS' if passed else 'FAIL'}  {q['id']:<14} {detail}  ({elapsed:.0f}s)")

    _write(a, model, as_of, results, questions, started_all, partial=quota_hit)
    passed = sum(1 for r in results if r["passed"])
    total = len(results)
    print(f"\n{passed} of {total} passed  (written to {a.out})")
    return 0 if passed == total else 1


def _write(a, model, as_of, results, questions, started_all, partial=False, note=""):
    """Write eval_summary.json. `questions`/`passed` are the brief's required two fields."""
    passed = sum(1 for r in results if r["passed"])
    payload = {
        "questions": len(results),
        "passed": passed,
        "total_questions": len(questions),
        "model": model,
        "database": str(db_path()),
        "as_of": as_of,
        "checker": "v1-original" if os.environ.get("EVAL_V1_COMPAT") == "1" else "v2",
        "complete": not partial and len(results) == len(questions),
        "seconds": round(time.time() - started_all, 1),
        "results": results,
    }
    if note:
        payload["note"] = note
    Path(a.out).write_text(json.dumps(payload, indent=2) + "\n")


if __name__ == "__main__":
    sys.exit(main())
