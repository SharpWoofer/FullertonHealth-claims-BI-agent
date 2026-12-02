#!/usr/bin/env bash
# Repair every cell that failed for a provider reason, across all run and repetition files.
#
#   ./tools/repair_all.sh
#
# A cell that timed out at the provider is not the model's verdict. For each such cell this
# replays just that question, under the same arm settings and budget, and replaces the record only
# if the retry produced a real answer. Every substitution is appended to the file's `retries` list,
# so the repair is auditable. A retry that fails the same way leaves the original record alone.
#
# Exits non-zero if any cell is still a provider timeout afterwards, because an unrepaired cell must
# not be averaged into a score.
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ -f ../.claims_eval_env ]]; then
  set -a; . ../.claims_eval_env; set +a
fi
export LLM_API_KEY="${LLM_API_KEY:-${NVIDIA_API_KEY:-}}"
export LLM_BASE_URL="${LLM_BASE_URL:-https://integrate.api.nvidia.com/v1}"
export LLM_MIN_INTERVAL_S="${LLM_MIN_INTERVAL_S:-1.5}"
export LLM_ENABLE_THINKING="${LLM_ENABLE_THINKING:-0}"
export AGENT_TEMPERATURE="${AGENT_TEMPERATURE:-0}"
export AGENT_MAX_STEPS="${AGENT_MAX_STEPS:-10}"
export AGENT_TIME_BUDGET_S="${AGENT_TIME_BUDGET_S:-100}"
export AGENT_MAX_TOKENS="${AGENT_MAX_TOKENS:-1400}"
export CLAIMS_DB="${CLAIMS_DB:-claims.duckdb}"

if [[ -z "${LLM_API_KEY}" ]]; then
  echo "no LLM API key in the environment; refusing to run" >&2
  exit 2
fi

LIST=$(mktemp)
.venv/bin/python - > "$LIST" <<'PY'
import json, glob
INFRA=("time limit","network error","timed out","connection reset","502","503","504")
files=["eval/runs_v1/"+p.split("/")[-1] for p in glob.glob("eval/runs_v2/*.json")]
files+=sorted(glob.glob("eval/runs_v1/*.json"))+sorted(glob.glob("eval/runs_v2/*.json"))+sorted(glob.glob("eval/reps/*/*.json"))
for p in sorted(set(files)):
    try: d=json.load(open(p))
    except Exception: continue
    bad=[]
    for r in d.get("results") or []:
        if r.get("passed"): continue
        blob=((r.get("detail") or "")+" "+str((r.get("answer") or {}).get("answer") or "")).lower()
        if any(m in blob for m in INFRA): bad.append(r["id"])
    if bad:
        arm="v1" if "/runs_v1/" in p or "/v1_rep" in p else "v2"
        for q in bad:
            print(f"{p}\t{arm}\t{q}")
PY

if [[ ! -s "$LIST" ]]; then
  echo "no provider-timeout cells to repair"
  rm -f "$LIST"
  exit 0
fi

echo "cells to repair: $(wc -l < "$LIST")"
while IFS=$'\t' read -r path arm qid; do
  echo "== $path : $qid ($arm)"
  if [[ "$arm" == "v1" ]]; then
    .venv/bin/python tools/retry_infra.py "$path" "$qid" --v1-agent 2>&1 | grep -E "retried|retry failed|refusing|skip|after retries" || true
  else
    .venv/bin/python tools/retry_infra.py "$path" "$qid" 2>&1 | grep -E "retried|retry failed|refusing|skip|after retries" || true
  fi
  sleep 10
done < "$LIST"
rm -f "$LIST"

echo
echo "remaining provider-timeout cells:"
.venv/bin/python - <<'PY'
import json, glob
INFRA=("time limit","network error","timed out","connection reset","502","503","504")
left=0
for p in sorted(glob.glob('eval/reps/*/*.json'))+sorted(glob.glob('eval/runs_v*/*.json')):
    try: d=json.load(open(p))
    except Exception: continue
    bad=[r['id'] for r in d.get('results') or [] if not r['passed'] and any(m in ((r.get('detail') or '')+str((r.get('answer') or {}).get('answer') or '')).lower() for m in INFRA)]
    if bad:
        left+=len(bad); print(f"  {p}: {bad}")
print(f"total {left}")
raise SystemExit(1 if left else 0)
PY
