"""Re-run questions that failed for infrastructure reasons, and merge the retry into a run file.

A failure caused by the provider (read timeout, connection reset, 5xx) is not evidence about the
model. Those cells are re-run in isolation and the retry replaces the failed record, so the
published score reflects model behaviour rather than the network. Each retry is recorded in the
run file under `retries` so the substitution is auditable and never silent.

    python tools/retry_infra.py eval/runs_v2/stepfun-ai_step-5-preview.json Q4 Q6 Q8
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Provider-side failures. HTTP codes are matched only with HTTP context: a bare "503" also
# occurs inside ordinary figures ("205,503.23"), which would mark a plain wrong answer for retry.
INFRA_PATTERNS = (
    "time limit",
    "network error",
    "timed out",
    "connection reset",
    "read operation timed out",
)
INFRA_HTTP = re.compile(
    r"(?:http|status)\s*(?:code\s*)?(?:50[234])\b|\b50[234]\s+(?:bad gateway|service unavailable|gateway timeout)"
)
# A run made without credentials says nothing about the model, and must never overwrite a real
# answer. These are treated as "the retry itself was invalid", not as an infrastructure failure.
INVALID_RETRY = (
    "no api key",
    "credential problem",
    "authentication failed",
    "unauthorized",
    "http 401",
    "status 401",
    "401 unauthorized",
)


def is_infra(record: dict) -> bool:
    detail = (record.get("detail") or "").lower()
    answer = str((record.get("answer") or {}).get("answer") or "").lower()
    return is_infra_blob(detail) or is_infra_blob(answer)


def is_infra_blob(text: str) -> bool:
    if any(m in text for m in INFRA_PATTERNS):
        return True
    return bool(INFRA_HTTP.search(text))


def is_invalid_retry(record: dict) -> bool:
    detail = (record.get("detail") or "").lower()
    answer = str((record.get("answer") or {}).get("answer") or "").lower()
    return any(m in detail or m in answer for m in INVALID_RETRY)


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    argv = [a for a in sys.argv[1:] if not a.startswith("--")]
    v1_agent = "--v1-agent" in sys.argv
    run_path = Path(argv[0])
    qids = argv[1:]
    data = json.loads(run_path.read_text())
    model = data["model"]
    as_of = data.get("as_of", "2026-11-30")
    workload = os.environ.get("CLAIMS_DB", "claims.duckdb")

    key_available = bool(
        os.environ.get("LLM_API_KEY") or os.environ.get("NVIDIA_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
    )
    if not key_available:
        print("refusing to retry: no LLM API key in the environment")
        return 2

    for qid in qids:
        record = next((r for r in data["results"] if r["id"] == qid), None)
        if record is None:
            print(f"skip {qid}: not in run file")
            continue
        if record["passed"]:
            print(f"skip {qid}: already passed")
            continue
        if not is_infra(record):
            print(f"skip {qid}: failure is the model's, not the network ({record['detail'][:80]})")
            continue

        tmp = Path(f"/tmp/retry_{qid}.json")
        tmp.unlink(missing_ok=True)
        print(f"re-running {qid} for {model} ...")
        subprocess.run(
            [sys.executable, "eval/run_eval.py", "--model", model, "--as-of", as_of,
             "--only", qid, "--timeout", "180", "--out", str(tmp)]
            + (["--v1-agent"] if v1_agent else []),
            cwd=ROOT, env={**os.environ, "CLAIMS_DB": workload},
        )
        if not tmp.exists():
            print(f"  {qid}: retry produced no output, keeping the original record")
            continue
        retried = json.loads(tmp.read_text())
        new = next((r for r in retried.get("results") or [] if r["id"] == qid), None)
        if new is None:
            print(f"  {qid}: retry has no record, keeping the original")
            continue
        if is_infra(new):
            print(f"  {qid}: retry failed for the same network reason, keeping the original")
            continue
        if is_invalid_retry(new):
            print(f"  {qid}: retry ran without credentials - refusing to overwrite, keeping the original")
            continue
        idx = data["results"].index(record)
        data["results"][idx] = new
        data.setdefault("retries", []).append(
            {"id": qid, "reason": record["detail"][:200],
             "retried_passed": new["passed"], "retried_seconds": new.get("seconds")}
        )
        print(f"  {qid}: retried -> {'PASS' if new['passed'] else 'FAIL'} ({new.get('seconds')}s)")

    data["passed"] = sum(1 for r in data["results"] if r["passed"])
    data["questions"] = len(data["results"])
    run_path.write_text(json.dumps(data, indent=2) + "\n")
    print(f"\n{run_path.name}: {data['passed']}/{data['questions']} after retries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
