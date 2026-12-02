"""Measure each of the v1 -> v2 checker changes separately, on the saved answers.

    python tools/fix_breakdown.py

`tools/attribute_flips.py` treats v2 as one undifferentiated checker. But the two arms differ by
three changes, and they do not act at the same layer:

  fix 1  derived numbers    agent side  - decides whether the model may publish its own prose
  fix 2  fallback choice    agent side  - decides which table is published when it may not
  fix 3a label in any col   scorer side - the group label is matched against any column
  fix 3b row-count slack    scorer side - up to two extra/fewer rows are tolerated

Only the scorer-side changes can be isolated by re-scoring saved answers, because only they are
pure functions of the finished answer. Fixes 1 and 2 change what the answer IS, so they can only
be observed by running the agent twice.

This script therefore reports:

  * fix 3a and fix 3b measured directly and separately, by scoring the same answers with each
    applied alone and both applied together;
  * fixes 1+2 bounded, from the live arms, and labelled as containing model variance;
  * an explicit count of cells where a change made no difference at all.

It also checks the claim that the label half is *needed*. If no saved answer anywhere puts its
group label in a non-first column in a way that changes the verdict, the label half is currently
worth zero - and saying it "repaired answers" would be false.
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

import compare_v1  # noqa: E402
import run_eval  # noqa: E402

MODELS = [
    ("nvidia_nemotron-3.5-lightning-30b-a3b", "Lightning"),
    ("stepfun-ai_step-5-preview", "StepFun"),
    ("nvidia_nemotron-3-ultra-550b-a55b", "Ultra"),
]


def score(question, answer, reference, v1: bool):
    """Score one answer with the original checker (v1=True) or the shipped one."""
    if v1:
        os.environ["EVAL_V1_COMPAT"] = "1"
        try:
            return compare_v1.compare(question, answer, reference)
        finally:
            os.environ.pop("EVAL_V1_COMPAT", None)
    os.environ.pop("EVAL_V1_COMPAT", None)
    return run_eval.compare(question, answer, reference)


def rows_score(question, answer, reference, label_any_col: bool, row_slack: bool):
    """The rows branch with the two scorer changes toggled independently.

    This mirrors `run_eval.compare`'s rows branch exactly; it exists only so the two bundled
    changes can be measured one at a time. `label_any_col` off means "read column 0 only" (v1).
    `row_slack` off means "row count must equal the reference" (v1).
    """
    if answer.get("status") != "answered":
        return False, f"status={answer.get('status')}"
    cells = run_eval._all_cells(answer.get("tables"))
    got_rows = run_eval._row_cells(answer.get("tables"))
    ref_labels = [str(r[0]).strip().lower().rstrip(".") for r in reference]

    if label_any_col:
        pool = {c for row in got_rows for c in row}
    else:
        pool = {str(row[0]).strip().lower().rstrip(".") for row in got_rows if row}
    missing = [l for l in ref_labels if l not in pool]
    if missing:
        return False, f"missing groups {missing[:4]}"

    if row_slack:
        if len(got_rows) > len(ref_labels) + 2:
            return False, f"{len(got_rows)} groups returned, expected {len(ref_labels)}"
    else:
        if len(got_rows) != len(ref_labels):
            return False, f"{len(got_rows)} groups returned, expected {len(ref_labels)}"

    ref_numbers = [c for row in reference for c in row[1:]
                   if isinstance(c, (int, float)) and not isinstance(c, bool)]
    got_numbers = [c for c in cells if isinstance(c, (int, float)) and not isinstance(c, bool)]
    absent = [n for n in ref_numbers if not any(run_eval._close(n, g) for g in got_numbers)]
    if absent:
        return False, f"{len(absent)} reference figures absent"
    return True, f"{len(ref_labels)} groups matched"


def label_columns(answer: dict) -> list[int]:
    """For every published table, the index of the first column holding text labels."""
    out = []
    for t in answer.get("tables") or []:
        cols = t.get("columns") or []
        rows = t.get("rows") or []
        for i in range(len(cols)):
            if any(isinstance(r[i], str) for r in rows if i < len(r)):
                out.append(i)
                break
    return out


def main() -> int:
    spec = json.loads((ROOT / "eval" / "questions.json").read_text())
    as_of = spec.get("as_of", "2026-11-30")
    qmap = {q["id"]: q for q in spec["questions"]}
    refs = {k: run_eval._reference(q, as_of) for k, q in qmap.items()}

    cells = []
    for slug, label in MODELS:
        for arm in ("runs_v1", "runs_v2"):
            p = ROOT / "eval" / arm / f"{slug}.json"
            d = json.loads(p.read_text())
            for rec in d["results"]:
                qid = rec["id"]
                ans = rec.get("answer") or {}
                old, _ = score(qmap[qid], ans, refs[qid], v1=True)
                new, _ = score(qmap[qid], ans, refs[qid], v1=False)
                row = {
                    "model": label,
                    "arm": arm.replace("runs_", ""),
                    "id": qid,
                    "kind": qmap[qid]["expect"]["type"],
                    "recorded": rec["passed"],
                    "v1": old,
                    "v2": new,
                    "label_col": label_columns(ans),
                }
                if row["kind"] == "rows" and refs[qid] is not None:
                    row["label_only"] = rows_score(qmap[qid], ans, refs[qid], True, False)[0]
                    row["slack_only"] = rows_score(qmap[qid], ans, refs[qid], False, True)[0]
                cells.append(row)

    total = len(cells)
    print("=" * 78)
    print("SCORER-SIDE CHANGES, measured one at a time on the same saved answers")
    print("=" * 78)
    rows_cells = [c for c in cells if c["kind"] == "rows"]
    print(f"  {total} cells, of which {len(rows_cells)} are scored on the rows branch")
    print(f"  non-rows cells cannot be affected by either scorer change: "
          f"{total - len(rows_cells)}")

    for name, key in (("label half alone", "label_only"), ("row-count slack alone", "slack_only")):
        moved = [c for c in cells if c.get(key) is not None and c[key] != c["v1"]]
        print(f"\n{name}: moves {len(moved)} of {len(rows_cells)} rows cells")
        for c in moved:
            print(f"    {c['model']:<10} {c['arm']} arm  {c['id']:<15} "
                  f"{'PASS' if c['v1'] else 'FAIL'} -> {'PASS' if c[key] else 'FAIL'}")

    both = [c for c in cells if c["v1"] != c["v2"]]
    print(f"\nboth halves together (the shipped v2 scorer): moves {len(both)} of {total} cells")
    for c in both:
        print(f"    {c['model']:<10} {c['arm']} arm  {c['id']:<15} "
              f"{'PASS' if c['v1'] else 'FAIL'} -> {'PASS' if c['v2'] else 'FAIL'}")

    nonfirst = [c for c in cells if c["label_col"] and c["label_col"][0] != 0]
    print(f"\nanswers that put their group label outside column 0: {len(nonfirst)}")
    for c in nonfirst:
        print(f"    {c['model']:<10} {c['arm']} {c['id']:<15} label in column {c['label_col'][0]}")

    # Does the label half ever matter for a cell whose label IS in column 0? It cannot, so the
    # honest statement is that it is dormant, not that it is wrong: it protects an answer shape
    # that these three models did not produce on this question set.
    print()
    print("=" * 78)
    print("FIXES 1+2 (agent side) - bounded from the live arms, model variance included")
    print("=" * 78)
    t1 = sum(1 for c in cells if c["arm"] == "v1" and c["recorded"])
    t2 = sum(1 for c in cells if c["arm"] == "v2" and c["recorded"])
    p1 = sum(1 for c in cells if c["arm"] == "v1" and c["v1"])
    p2 = sum(1 for c in cells if c["arm"] == "v2" and c["v1"])
    print(f"  live totals              : v1 arm {t1}/36   v2 arm {t2}/36   difference {t2 - t1:+d}")
    print(f"  same answers, v1 checker : v1 arm {p1}/36   v2 arm {p2}/36   difference {p2 - p1:+d}")
    print("  The second row removes the scorer from the comparison, so what remains is agent-side")
    print("  change plus model variance. It cannot be split further without re-running the agent.")

    out = ROOT / "eval" / "fix_breakdown.json"
    out.write_text(json.dumps(cells, indent=2) + "\n")
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
