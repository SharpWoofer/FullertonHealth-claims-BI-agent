#!/usr/bin/env bash
# Repeat the full 12-question suite per arm, so a score is a mean over runs rather than one draw.
#
#   ./tools/run_reps.sh 2 3        # additional repetitions (rep 1 is eval/runs_v1, eval/runs_v2)
#
# Repetition 1 already exists as eval/runs_v1 (baseline) and eval/runs_v2 (v2). Each extra
# repetition writes eval/reps/<arm>_rep<N>/<slug>.json, then repairs provider timeouts cell by
# cell with tools/retry_infra.py so a network stall is never counted as a wrong answer.
#
# The arms are interleaved inside each repetition on purpose: if a provider slows down partway
# through, both arms absorb it instead of one arm looking worse than the other.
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

MODELS=(
  nvidia/nemotron-3.5-lightning-30b-a3b
  stepfun-ai/step-5-preview
  nvidia/nemotron-3-ultra-550b-a55b
)

for rep in "$@"; do
  for arm in v1 v2; do
    case "$arm" in
      v1) flag="--v1-agent" ;;
      v2) flag="" ;;
    esac
    outdir="eval/reps/${arm}_rep${rep}"
    mkdir -p "$outdir"
    for model in "${MODELS[@]}"; do
      slug=$(printf '%s' "$model" | tr '/' '_')
      out="$outdir/$slug.json"
      echo "== rep$rep $arm: $model"
      .venv/bin/python eval/run_eval.py $flag --model "$model" --timeout 180 --out "$out" || true
      # Repair provider timeouts: only cells that failed for a network reason, and only with an
      # authenticated environment (the tool refuses otherwise).
      for attempt in 1 2 3; do
        .venv/bin/python tools/retry_infra.py "$out" \
            $(.venv/bin/python - "$out" <<'PY'
import json,sys
d=json.load(open(sys.argv[1]))
INFRA=("time limit","network error","timed out","connection reset","502","503","504")
bad=[]
for r in d.get("results") or []:
    if r.get("passed"): continue
    blob=((r.get("detail") or "")+" "+str((r.get("answer") or {}).get("answer") or "")).lower()
    if any(m in blob for m in INFRA): bad.append(r["id"])
print(" ".join(bad))
PY
            ) 2>&1 | grep -E "retried|retry failed|refusing|after retries" || true
        sleep 15
      done
    done
  done
done
echo "ALL REPETITIONS DONE"
