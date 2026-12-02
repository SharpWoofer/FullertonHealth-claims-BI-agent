"""Would the new `tables` back-fill change any saved verdict? Deterministic, no model calls.

For each saved cell whose answer is `answered` but carries no table rows, replay the SQL the
agent actually ran (through the same safe layer the agent uses), apply
`_result_backing_the_prose` exactly as `normalise` now does, and re-score with the current
checker. Every cell is printed with whether its verdict moves.

    python tools/check_table_backfill.py
"""
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
os.environ.setdefault("CLAIMS_DB", os.path.join(ROOT, "claims.duckdb"))

import run_agent  # noqa: E402
from eval import run_eval as RE  # noqa: E402
from sql_tool import execute_sql  # noqa: E402


def replay(sqls):
    """The results the agent held, rebuilt by running its own recorded SQL again."""
    out = []
    for sql in sqls or []:
        try:
            res = execute_sql(sql)
        except Exception as e:  # a query that no longer runs simply provides no backing
            print(f"        (replay failed: {str(e)[:60]})")
            continue
        out.append({"columns": res["columns"], "rows": res["rows"], "sql": sql})
    return out


def main() -> int:
    qs = {q["id"]: q for q in json.load(open("eval/questions.json"))["questions"]}
    files = sorted(glob.glob("eval/runs_v*/*.json")) + sorted(glob.glob("eval/reps/*/*.json"))
    examined = flipped = backed = 0
    for path in files:
        data = json.load(open(path))
        for rec in data.get("results") or []:
            ans = rec.get("answer") or {}
            if ans.get("status") != "answered":
                continue
            if any(t.get("rows") for t in ans.get("tables") or []):
                continue
            examined += 1
            results = replay(ans.get("sql"))
            backing = run_agent._result_backing_the_prose(ans, results) if results else None
            tag = f"{path.split('eval/')[-1][:44]:46} {rec['id']:16}"
            if backing is None:
                print(f"  no-backing  {tag} pass={rec['passed']}  (table left empty)")
                continue
            backed += 1
            patched = dict(ans, tables=[{"columns": backing["columns"], "rows": backing["rows"]}])
            old, _ = RE.compare(qs[rec["id"]], ans, rec.get("expected"))
            new, detail = RE.compare(qs[rec["id"]], patched, rec.get("expected"))
            if old != new:
                flipped += 1
                print(f"  FLIP        {tag} {old} -> {new}   {detail[:56]}")
            else:
                print(f"  same        {tag} pass={rec['passed']}  {len(backing['rows'])} rows "
                      f"back-filled")
    print(f"\nexamined {examined}; back-filled {backed}; verdicts changed: {flipped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
