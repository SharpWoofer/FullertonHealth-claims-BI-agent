"""Measure whether a verdict is stable, for every question that changed between the two arms.

The two live arms are separate model calls. A question that flips can flip because the checker or
the agent changed, or simply because the model answered differently that time - temperature 0 does
not guarantee identical output from a hosted endpoint.

For each changed question this replays it a few times under each arm's settings and records the
verdicts. A cell that does not reproduce its recorded verdict is unstable, and its contribution to
the arm difference is noise rather than an effect.

    python tools/stability.py            # 2 extra trials per arm per changed question
    python tools/stability.py --trials 3
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODELS = [
    ("nvidia_nemotron-3.5-lightning-30b-a3b", "nvidia_nemotron-3.5-lightning-30b-a3b"),
    ("stepfun-ai_step-5-preview", "stepfun-ai_step-5-preview"),
    ("nvidia_nemotron-3-ultra-550b-a55b", "nvidia_nemotron-3-ultra-550b-a55b"),
]


def load(arm: str, slug: str) -> dict:
    return json.loads((ROOT / "eval" / arm / f"{slug}.json").read_text())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=2)
    a = ap.parse_args()

    if not (os.environ.get("LLM_API_KEY") or os.environ.get("NVIDIA_API_KEY")):
        print("refusing to run: no LLM API key in the environment")
        return 2

    plan = []
    for slug, _ in MODELS:
        v1, v2 = load("runs_v1", slug), load("runs_v2", slug)
        v1map = {r["id"]: r["passed"] for r in v1["results"]}
        v2map = {r["id"]: r["passed"] for r in v2["results"]}
        for qid in v1map:
            if v1map[qid] != v2map[qid]:
                plan.append({"model": slug, "id": qid,
                             "recorded_v1": v1map[qid], "recorded_v2": v2map[qid],
                             "trials": {"v1": [], "v2": []}})

    print(f"replaying {len(plan)} changed cells x {a.trials} trials x 2 arms")
    for item in plan:
        for arm, flag in (("v1", ["--v1-agent"]), ("v2", [])):
            for i in range(a.trials):
                tmp = ROOT / "eval" / "_stability_tmp.json"
                tmp.unlink(missing_ok=True)
                cmd = [sys.executable, "eval/run_eval.py", "--model", item["model"],
                       "--only", item["id"], "--timeout", "180", "--out", str(tmp)] + flag
                print(f"  {item['model'][:34]:36} {item['id']:<15} {arm} trial {i + 1} ...",
                      flush=True)
                subprocess.run(cmd, cwd=ROOT, env=os.environ.copy(),
                               capture_output=True, timeout=600)
                verdict = None
                if tmp.exists():
                    d = json.loads(tmp.read_text())
                    rec = next((r for r in d.get("results") or [] if r["id"] == item["id"]), None)
                    verdict = None if rec is None else bool(rec["passed"])
                item["trials"][arm].append(verdict)
                tmp.unlink(missing_ok=True)
        print(f"    -> recorded v1={'PASS' if item['recorded_v1'] else 'FAIL'} "
              f"v2={'PASS' if item['recorded_v2'] else 'FAIL'} | "
              f"replay v1={item['trials']['v1']} v2={item['trials']['v2']}", flush=True)

    out = ROOT / "eval" / "stability.json"
    out.write_text(json.dumps(plan, indent=2) + "\n")

    print("\nSummary")
    unstable = 0
    for item in plan:
        for arm in ("v1", "v2"):
            got = item["trials"][arm]
            recorded = item["recorded_v1"] if arm == "v1" else item["recorded_v2"]
            if any(g is not None and g != recorded for g in got):
                unstable += 1
                print(f"  UNSTABLE {item['model'][:28]:30} {item['id']:<15} {arm} "
                      f"recorded={'PASS' if recorded else 'FAIL'} replay={got}")
    print(f"{unstable} of {len(plan) * 2} arm-cells did not reproduce their recorded verdict")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
