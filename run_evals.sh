#!/usr/bin/env bash
# Run the evaluation for one model and keep the result in the right directory.
#
#   ./run_evals.sh <model> [baseline|v2]
#
# baseline : the original checker (v1) - what the agent did before the three fixes
# v2       : the current checker with the three fixes
#
# The result is written to eval/runs_<baseline|v2>/<model-slug>.json, and the brief's
# eval_summary.json is updated from it. Keys are read from ../.claims_eval_env if present.
set -euo pipefail
cd "$(dirname "$0")"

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

model="${1:?usage: ./run_evals.sh <model> [baseline|v2]}"
mode="${2:-v2}"
slug=$(printf '%s' "$model" | tr '/' '_')

case "$mode" in
  baseline) dir="runs_v1"; flag="--v1-agent" ;;
  v2)       dir="runs_v2"; flag="" ;;
  *) echo "mode must be baseline or v2" >&2; exit 2 ;;
esac

mkdir -p "eval/$dir"
out="eval/$dir/$slug.json"
echo "== $mode: $model -> $out"
.venv/bin/python eval/run_eval.py $flag --model "$model" --timeout 180 --out "$out" || true

# The brief requires eval_summary.json at the repository root for the default model.
if [[ "$slug" == "nvidia_nemotron-3.5-lightning-30b-a3b" ]]; then
  cp "$out" eval_summary.json
  cp "$out" "eval/eval_summary_$slug.json"
  echo "   eval_summary.json updated"
fi
