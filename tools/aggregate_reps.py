"""Aggregate repetitions into a mean score per arm, over repetitions both arms actually completed.

    python tools/aggregate_reps.py

Reads
    eval/runs_v1/*.json, eval/runs_v2/*.json          repetition 1 (the original live runs)
    eval/reps/<arm>_rep<N>/<slug>.json                repetitions added by tools/run_reps.sh

Writes
    eval/repetitions.json                             per-model, per-arm, per-repetition scores

Why this exists: a single 12-question run of a hosted model is noisy. When the same cells were
replayed, half did not reproduce their verdict, so one run's total is a draw from a distribution,
not a measurement of the arm. Averaging over repetitions and reporting the observed range is the
honest way to compare the two checkers.

Correctness rules enforced here:
  * a repetition is only counted if *every* model, in *both* arms, has a complete 12-question run
    for it. Comparing arms over different repetition sets would silently bias the result;
  * a run is complete only when it has all 12 questions and `complete` is true;
  * the denominator is 12 x models x repetitions actually used, never a mixture.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT / "eval"

MODELS = [
    ("nvidia_nemotron-3.5-lightning-30b-a3b", "Nemotron 3.5 Lightning 30B", "lightning"),
    ("stepfun-ai_step-5-preview", "StepFun step-5-preview", "stepfun"),
    ("nvidia_nemotron-3-ultra-550b-a55b", "Nemotron 3 Ultra 550B", "ultra"),
]
EXPECTED_Q = 12

# A cell that failed because the provider stopped responding says nothing about the model. A
# repetition containing one is not a measurement of the arm, so it is excluded rather than
# averaged in - otherwise a network stall in one arm would be reported as the other arm winning.
#
# HTTP codes are matched only with HTTP context. A bare "503" also occurs inside ordinary figures
# ("205,503.23"), which once marked a plain wrong answer as a provider timeout. A timeout marker
# must also be a failure reason, never merely a number the model reported.
INFRA_PATTERNS = (
    "time limit",
    "network error",
    "timed out",
    "connection reset",
    "read operation timed out",
)
INFRA_HTTP = re.compile(r"(?:http|status)\s*(?:code\s*)?(?:50[234])\b|\b50[234]\s+(?:bad gateway|service unavailable|gateway timeout)")


def is_infra_blob(blob: str) -> bool:
    low = blob.lower()
    if any(m in low for m in INFRA_PATTERNS):
        return True
    return bool(INFRA_HTTP.search(low))


def infra_cells(data: dict) -> list[str]:
    bad = []
    for r in data.get("results") or []:
        if r.get("passed"):
            continue
        blob = ((r.get("detail") or "") + " " + str((r.get("answer") or {}).get("answer") or ""))
        if is_infra_blob(blob):
            bad.append(r["id"])
    return bad


def read_run(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        d = json.loads(path.read_text())
    except json.JSONDecodeError:
        return None
    results = d.get("results") or []
    if len(results) != EXPECTED_Q or not d.get("complete"):
        return None
    return d


def find_sources() -> dict[str, dict[int, Path]]:
    """arm -> repetition number -> folder holding that repetition's run files."""
    src: dict[str, dict[int, Path]] = {"v1": {1: EVAL / "runs_v1"}, "v2": {1: EVAL / "runs_v2"}}
    base = EVAL / "reps"
    if base.exists():
        for p in sorted(base.iterdir()):
            m = re.fullmatch(r"(v1|v2)_rep(\d+)", p.name)
            if p.is_dir() and m:
                src[m.group(1)][int(m.group(2))] = p
    return src


def main() -> int:
    src = find_sources()

    # A repetition counts only if both arms have a valid run for every model, and no cell in it
    # failed for an infrastructure reason.
    usable: list[int] = []
    excluded: dict[int, list[str]] = {}
    for n in sorted(set(src["v1"]) & set(src["v2"])):
        problems = []
        for arm in ("v1", "v2"):
            for slug, _l, _s in MODELS:
                d = read_run(src[arm][n] / f"{slug}.json")
                if d is None:
                    problems.append(f"{arm}/{slug}: missing or incomplete")
                    continue
                bad = infra_cells(d)
                if bad:
                    problems.append(f"{arm}/{slug}: provider timeout {bad}")
        if problems:
            excluded[n] = problems
        else:
            usable.append(n)

    for n in sorted(excluded):
        print(f"rep {n} excluded:")
        for p in excluded[n]:
            print(f"   {p}")
    print()

    if not usable:
        print("no repetition is complete in both arms yet")
        return 1

    report: dict = {"reps_used": usable, "models": {}, "arms": {}}
    for _slug, label, short in MODELS:
        report["models"][short] = label

    for arm in ("v1", "v2"):
        report["arms"][arm] = {}
        for slug, _label, short in MODELS:
            runs = []
            for n in usable:
                d = read_run(src[arm][n] / f"{slug}.json")
                runs.append({"rep": n, "passed": d["passed"], "of": EXPECTED_Q})
            report["arms"][arm][short] = runs

    print(f"repetitions used (complete in both arms): {usable}")
    print()
    print(f"{'Model':<30} {'baseline mean':>14} {'range':>8} {'v2 mean':>10} {'range':>8}")
    totals = {"v1": 0.0, "v2": 0.0}
    for _slug, label, short in MODELS:
        cells = []
        for arm in ("v1", "v2"):
            vals = [r["passed"] for r in report["arms"][arm][short]]
            mean = sum(vals) / len(vals)
            totals[arm] += mean
            cells.extend([f"{mean:.2f}/12", f"{min(vals)}-{max(vals)}"])
        print(f"{label:<30} {cells[0]:>14} {cells[1]:>8} {cells[2]:>10} {cells[3]:>8}")

    n_models = len(MODELS)
    denom = EXPECTED_Q * n_models
    print()
    print(f"per repetition (of {denom} cells): baseline {totals['v1']:.2f}/{denom} "
          f"({totals['v1'] / denom:.1%}), v2 {totals['v2']:.2f}/{denom} ({totals['v2'] / denom:.1%})")
    print(f"mean difference per repetition: {totals['v2'] - totals['v1']:+.2f} cells")
    print(f"over {len(usable)} repetitions that is {(totals['v2'] - totals['v1']) * len(usable):+.1f} cells")

    out = EVAL / "repetitions.json"
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
