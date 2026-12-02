"""Attribute every verdict change to either the checker or the model.

The two live arms (runs_v1, runs_v2) are separate model calls, so a question can flip because the
checker changed *or* because the model answered differently that time. Comparing the two arm
scores therefore overstates the checker's effect.

This script removes that confound. It takes the answers actually saved in each run and scores
every one of them twice - once with the original checker, once with the v2 checker. Same answers,
same reference, only the checker varies, so each difference is the checker's effect alone.
Anything that changed between the two arms but not within this paired scoring is model variance.

    python tools/attribute_flips.py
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


def score(question: dict, answer: dict, reference, v1: bool) -> tuple[bool, str]:
    if v1:
        os.environ["EVAL_V1_COMPAT"] = "1"
        try:
            return compare_v1.compare(question, answer, reference)
        finally:
            os.environ.pop("EVAL_V1_COMPAT", None)
    os.environ.pop("EVAL_V1_COMPAT", None)
    return run_eval.compare(question, answer, reference)


def main() -> int:
    spec = json.loads((ROOT / "eval" / "questions.json").read_text())
    as_of = spec.get("as_of", "2026-11-30")
    qmap = {q["id"]: q for q in spec["questions"]}
    refs = {qid: run_eval._reference(q, as_of) for qid, q in qmap.items()}

    rows = []
    for slug, label in MODELS:
        for arm in ("runs_v1", "runs_v2"):
            path = ROOT / "eval" / arm / f"{slug}.json"
            data = json.loads(path.read_text())
            for rec in data["results"]:
                qid = rec["id"]
                answer = rec.get("answer") or {}
                ref = refs.get(qid)
                old_ok, _ = score(qmap[qid], answer, ref, v1=True)
                new_ok, _ = score(qmap[qid], answer, ref, v1=False)
                rows.append(
                    {
                        "model": label,
                        "arm": arm.replace("runs_", ""),
                        "id": qid,
                        "recorded": rec["passed"],
                        "v1_checker": old_ok,
                        "v2_checker": new_ok,
                    }
                )

    print("Paired scoring of the SAME saved answers under both checkers")
    print("=" * 74)

    # Per-arm paired score: the controlled experiment is "these answers, two checkers".
    for arm in ("v1", "v2"):
        rs = [r for r in rows if r["arm"] == arm]
        o = sum(1 for r in rs if r["v1_checker"])
        n = sum(1 for r in rs if r["v2_checker"])
        print(f"{arm} arm answers ({len(rs)} cells): original checker {o}, v2 checker {n}, "
              f"checker effect {n - o:+d}")
    print("-" * 74)

    by_model = {}
    for r in rows:
        by_model.setdefault(r["model"], []).append(r)

    total_v1 = total_v2 = 0
    for _slug, label in MODELS:
        rs = by_model[label]
        o = sum(1 for r in rs if r["v1_checker"])
        n = sum(1 for r in rs if r["v2_checker"])
        total_v1 += o
        total_v2 += n
        print(f"{label:<10} original checker {o:>2}/{len(rs)}   v2 checker {n:>2}/{len(rs)}")
        for r in rs:
            if r["v1_checker"] != r["v2_checker"]:
                print(
                    f"    {r['arm']:<3} {r['id']:<15} "
                    f"{'PASS' if r['v1_checker'] else 'FAIL'} -> "
                    f"{'PASS' if r['v2_checker'] else 'FAIL'}  (checker)"
                )
    print("-" * 74)
    print(f"{'TOTAL':<10} original checker {total_v1:>2}/{len(rows)}   v2 checker {total_v2:>2}/{len(rows)}")
    print()
    print("Checker-only gain:", total_v2 - total_v1)

    # Live-arm difference, for contrast.
    live = {}
    for r in rows:
        live.setdefault(r["arm"], []).append(r["recorded"])
    l1 = sum(live.get("v1", []))
    l2 = sum(live.get("v2", []))
    print(f"Live arm totals : v1 {l1}/{len(live.get('v1', []))}  v2 {l2}/{len(live.get('v2', []))}  "
          f"difference {l2 - l1:+d}")
    print(f"Of that {l2 - l1:+d}, {total_v2 - total_v1:+d} is the checker and "
          f"{(l2 - l1) - (total_v2 - total_v1):+d} is model variance between the two arms.")

    # Any recorded verdict that disagrees with both re-scores is a data problem, not a result.
    bad = [
        r for r in rows
        if r["recorded"] not in (r["v1_checker"], r["v2_checker"])
    ]
    if bad:
        print("\nWARNING: recorded verdict matches neither checker for:")
        for r in bad:
            print(f"  {r['model']} {r['arm']} {r['id']} recorded={r['recorded']}")
        return 1

    out = ROOT / "eval" / "flip_attribution.json"
    out.write_text(json.dumps(rows, indent=2) + "\n")
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
