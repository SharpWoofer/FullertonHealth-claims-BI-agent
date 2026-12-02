"""Regenerate every published summary file from the run files that back the reports.

    python tools/sync_summaries.py           # show what differs
    python tools/sync_summaries.py --write    # rewrite them

Why this exists: `eval_summary.json` and `eval/eval_summary_<model>.json` are the brief's required
artefacts and are shipped to a reviewer. They must agree with `eval/runs_v2/` exactly - same
verdicts, same expected answers, same checker label. When the answer key or a verdict is corrected,
these files do not update themselves, and a stale copy would report a number the report contradicts.

The copy is total, not partial: the summary is the run file. Nothing is recomputed here, so a
summary can never say something the run file does not.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT / "eval"

# The run files that back EVAL_FULL_REPORT_V2.md - the arm the brief's summary must describe.
MODELS = [
    "nvidia_nemotron-3.5-lightning-30b-a3b",
    "stepfun-ai_step-5-preview",
    "nvidia_nemotron-3-ultra-550b-a55b",
]
DEFAULT = "nvidia_nemotron-3.5-lightning-30b-a3b"


def load(slug: str) -> dict:
    p = EVAL / "runs_v2" / f"{slug}.json"
    if not p.exists():
        raise SystemExit(f"missing run file: {p}")
    d = json.loads(p.read_text())
    if len(d.get("results") or []) != 12 or not d.get("complete"):
        raise SystemExit(f"{p} is not a complete 12-question run; refusing to publish it")
    return d


def main() -> int:
    write = "--write" in __import__("sys").argv
    plan = []
    for slug in MODELS:
        d = load(slug)
        dest = EVAL / f"eval_summary_{slug}.json"
        plan.append((dest, d))
    root = ROOT / "eval_summary.json"
    plan.append((root, load(DEFAULT)))

    for dest, d in plan:
        old = json.loads(dest.read_text()) if dest.exists() else None
        same = old == d
        passed = d.get("passed")
        n = len(d.get("results") or [])
        print(f"{'same ' if same else 'DIFF '} {dest.relative_to(ROOT)}  {passed}/{n}  checker={d.get('checker')}")
        if not same:
            if old is not None:
                print(f"        was {old.get('passed')}/{len(old.get('results') or [])} "
                      f"checker={old.get('checker')}")
            if write:
                dest.write_text(json.dumps(d, indent=2) + "\n")
    if not write:
        print("\nre-run with --write to update")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
