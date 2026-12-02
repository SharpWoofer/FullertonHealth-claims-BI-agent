"""Quantify how much of each arm's score is run-to-run noise, not the arm.

    python tools/variance_report.py

Two independent measurements, because they answer different questions:

1. **Across repetitions.** For each model and arm, a cell that passes in one repetition and fails
   in another is unstable. Counting them bounds how much a single 12-question run can move by
   chance alone. This is the number the report should quote, because it uses every completed
   repetition rather than one replay.

2. **Single-cell replay.** `tools/stability.py` replays the questions that changed between the two
   live arms. Slow (each replay is a paid call) but it targets exactly the cells whose change the
   report is describing.

Both are reported. Neither is allowed to inflate a score: an unstable cell is counted in whatever
state it recorded, and the *range* is what the report shows.

Writes eval/variance.json.
"""

from __future__ import annotations

import collections
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT / "eval"

MODELS = [
    ("nvidia_nemotron-3.5-lightning-30b-a3b", "Nemotron 3.5 Lightning 30B"),
    ("stepfun-ai_step-5-preview", "StepFun step-5-preview"),
    ("nvidia_nemotron-3-ultra-550b-a55b", "Nemotron 3 Ultra 550B"),
]


def run_path(arm: str, n: int, slug: str) -> Path:
    if n == 1:
        return EVAL / f"runs_{arm}" / f"{slug}.json"
    return EVAL / "reps" / f"{arm}_rep{n}" / f"{slug}.json"


def main() -> int:
    reps = json.loads((EVAL / "repetitions.json").read_text())
    used = [int(x) for x in (reps.get("reps_used") or [])]
    if not used:
        print("no usable repetitions yet; run tools/aggregate_reps.py")
        return 1

    # Stability is measured over EVERY repetition that exists, not only the ones the mean uses.
    # A repetition excluded from the mean because one cell hit a provider timeout still carries
    # real verdicts for the other eleven questions, and dropping them would understate the noise.
    available = sorted({int(p.name.split("_rep")[1]) for p in (EVAL / "reps").glob("*_rep*")
                        if "_rep" in p.name} | {1})

    unstable = []
    per_model = {}
    for slug, label in MODELS:
        per_model[label] = {}
        for arm in ("v1", "v2"):
            per_q: dict[str, list] = collections.defaultdict(list)
            for n in available:
                p = run_path(arm, n, slug)
                if not p.exists():
                    continue
                d = json.loads(p.read_text())
                for r in d.get("results") or []:
                    blob = ((r.get("detail") or "") + " "
                            + str((r.get("answer") or {}).get("answer") or ""))
                    low = blob.lower()
                    infra = (not r.get("passed")) and (
                        any(m in low for m in ("time limit", "network error", "timed out",
                                               "connection reset"))
                    )
                    if infra:
                        continue          # not a verdict; leave this repetition out for this cell
                    per_q[r["id"]].append(bool(r["passed"]))
            shaky = {q: v for q, v in per_q.items() if len(set(v)) > 1}
            for q, v in shaky.items():
                unstable.append({"model": label, "arm": arm, "id": q, "verdicts": v})
            per_model[label][arm] = {
                "unstable_cells": len(shaky),
                "cells": len(per_q),
            }

    total_cells = sum(v["cells"] for m in per_model.values() for v in m.values())
    print("=" * 78)
    print("INSTABILITY ACROSS REPETITIONS (the honest bound on one run's score)")
    print("=" * 78)
    print(f"  repetitions used for the mean : {used}")
    print(f"  repetitions examined here    : {available}")
    print(f"  cells examined               : {total_cells}")
    print(f"  unstable arm-cells           : {len(unstable)}")
    by_arm = collections.Counter(u["arm"] for u in unstable)
    print(f"    baseline arm: {by_arm.get('v1', 0)}   v2 arm: {by_arm.get('v2', 0)}")
    print()
    print(f"  {'Model':<30}{'arm':<6}{'unstable':>10}{'of':>6}")
    for label, arms in per_model.items():
        for arm, v in arms.items():
            print(f"  {label:<30}{arm:<6}{v['unstable_cells']:>10}{v['cells']:>6}")
    print()
    print("  Unstable cells (the same question, same model, same settings, different verdict):")
    for u in unstable:
        marks = " ".join("P" if x else "F" for x in u["verdicts"])
        print(f"    {u['model']:<30}{u['arm']} {u['id']:<16}{marks}")

    out = {
        "reps_used_for_mean": used,
        "reps_examined": available,
        "cells_examined": total_cells,
        "unstable_cells": unstable,
        "per_model": per_model,
    }
    (EVAL / "variance.json").write_text(json.dumps(out, indent=2) + "\n")
    print(f"\nwrote {EVAL / 'variance.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
