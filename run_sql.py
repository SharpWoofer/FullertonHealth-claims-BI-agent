"""Contract command 2:  python run_sql.py --sql "SELECT count(*) AS n FROM claim"

Prints {"ok": true, "columns": [...], "rows": [[...]]} or {"ok": false, "error": "..."}.

This goes through the same `execute_sql` the agent uses - the same guard, the same read-only
connection, the same scratch schema. There is no second code path, which is the point: the
graders can test the safety layer with no model involved and get the agent's real behaviour.
"""

from __future__ import annotations

import argparse
import sys
import traceback

from contract import log, to_json
from sql_tool import execute_sql


def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only SQL runner (same guard as the agent)")
    ap.add_argument("--sql", required=True)
    a = ap.parse_args()

    try:
        res = execute_sql(a.sql)
        out = {
            "ok": True,
            "columns": res["columns"],
            "rows": res["rows"],
        }
        if res.get("truncated"):
            out["truncated"] = True
    except Exception as e:
        log(traceback.format_exc())
        out = {"ok": False, "error": str(e)[:300]}
    print(to_json(out))


if __name__ == "__main__":
    main()
