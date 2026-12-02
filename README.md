# Claims BI agent

A read-only agent that answers business questions over the insurer's claims database with SQL,
and shows the SQL it ran. One LLM in a tool-calling loop, three tools, four independent safety
layers.

## Quick start

```bash
python3 -m venv .venv && . .venv/bin/activate   # fails on images without ensurepip - see below
pip install -r requirements.txt

cp .env.example .env && $EDITOR .env      # set CLAIMS_DB and LLM_API_KEY

export $(grep -v '^#' .env | xargs)
python3 run_agent.py --question "How many approved claims were there last month?" --as-of 2026-11-30
```

Dependencies are two packages (`duckdb`, `sqlglot`); the LLM client is stdlib `urllib`, so there is
no SDK to install and nothing to build. Python 3.10+ (tested on 3.12 and 3.14).

**If `python3 -m venv` is unavailable.** Some Debian/Ubuntu images ship Python without `ensurepip`,
where `python3 -m venv` fails with "ensurepip is not available". Any one of these works; the first is
the one I ran on a machine in exactly that state:

```bash
# 1. uv, if present - verified: creates the venv and installs both deps in ~1s
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt

# 2. install the missing venv support, then retry the normal line
sudo apt install python3-venv

# 3. a venv with no pip, if you can supply the two packages another way
python3 -m venv --without-pip .venv
```

The contract does not require a virtual environment at all: `run_agent.py` and `run_sql.py` only need
`duckdb` and `sqlglot` importable by whatever interpreter runs them. If your platform provides `pip`,
`python3 -m pip install --user --break-system-packages -r requirements.txt` also works - I could not
run that one here because this image ships Python without pip, so it is listed as an option rather
than a verified step.

Two contract commands:

```bash
python3 run_agent.py --question "..." --as-of 2026-11-30   # the agent
python3 run_sql.py   --sql "SELECT count(*) AS n FROM claim"  # the SQL runner, no model
```

Both print exactly one JSON object on stdout; logs go to stderr. `submission.json` names the same
two commands using `python3`, because `python` is not guaranteed to exist (`python3` is). If your
grader invokes the literal `python`, either interpreter name works once the dependencies are
installed - `python3 run_agent.py` and `python run_agent.py` are the same entry point.

A note on `tables`, because the contract is graded on it: every figure the agent reports is in
`tables`, never only in the prose. A model sometimes writes the numbers into the sentence and
leaves `tables` empty, which is technically an answer the grader cannot read. When that happens
the query result those numbers came from is published unedited beside the prose, and the
assumption says so — the figures are still the model's, so a wrong one stays wrong and is scored
wrong. `check_contract.py` confirms the shape end to end.

## What is in here

| File | Role |
|---|---|
| `run_agent.py` | The agent. Three tool schemas as JSON dicts (`get_schema`, `run_sql`, `final_answer`) and the loop that drives them. |
| `run_sql.py` | Contract command 2. The SQL runner, no model involved. |
| `sql_tool.py` | `execute_sql()` — the shared safety layer both commands use. Builds the read-only scratch schema. |
| `sql_guard.py` | Parser guard: single SELECT, table allow-list, sensitive-column deny, dangerous-function deny. |
| `rules.py` | Business rules and the pre-computed date windows for `--as-of`. |
| `grounding.py` | Checks every number in an answer against what the queries returned. Sums, differences and percentages of returned figures count too. |
| `llm.py` | Stdlib OpenAI-compatible client: retries, model fallbacks, fail-fast on daily quota. |
| `eval/` | `questions.json` (questions + hand-written reference SQL) and `run_eval.py`. |
| `DESIGN.md` | Design note, data findings, models and AI usage. |
| `tests/` | 90 offline checks: safety, portability, injection, the loop, the scorer, and an end-to-end run against a local fake model. |
| `submission.json` | How the graders run it. |

## Running the evaluation

```bash
python eval/run_eval.py                                   # all questions, configured model
python eval/run_eval.py --only Q1 Q5 Q10                   # a subset
python eval/run_eval.py --dry-run                          # reference SQL only, no model calls
python eval/run_eval.py --resume                           # continue a run after an interruption
python eval/run_eval.py --model nvidia/nemotron-3.5-lightning-30b-a3b
```

It runs the real agent as a subprocess, compares each answer with the reference SQL in
`eval/questions.json`, prints PASS/FAIL, and writes `eval_summary.json`
(`{"questions": N, "passed": K}` plus per-question detail).

Two details that keep the reported rate honest:

- **A provider quota error is never scored as a wrong answer.** The agent gets no chance to try,
  so the runner stops with exit code 3 and records the run as incomplete rather than reporting a
  pass rate lowered by someone else's rate limit.
- **Counts must match exactly.** Money and averages get 0.5% tolerance for rounding; a count off
  by one fails, because at five figures a 0.5% band would hide a wrong join.

## Tests (no model, no API key, no network)

```bash
python tests/run_all.py
```

90 checks in six suites. The last one is the important one: it starts a local fake model on
localhost and runs the real `run_agent.py` and the real `eval/run_eval.py` against it, so the whole
pipeline — subprocess, HTTP, tool loop, scorer — is exercised without spending a request.

| Suite | What it proves |
|---|---|
| `test_safety.py` | Writes and DDL refused; `diagnosis_note` unreachable by name and by `SELECT *`; system catalogs, `pragma_*`, file functions and `ATTACH` unreachable; row caps; query timeout. |
| `test_portability.py` | Nothing is hard-coded to the given database — proven against a synthetic second database with different currencies, lookup codes, tables and duplicate pattern. |
| `test_injection.py` | A hijacked model, a hostile question and a poisoned row still cannot publish a wrong figure. |
| `test_agent_loop.py` | The tool loop, the grounding gate, and every fallback, driven by a scripted model. |
| `test_eval_harness.py` | The scorer itself: right answers pass, wrong ones fail, and a provider outage is not counted as an error. |
| `test_end_to_end.py` | A correct analyst scores **12/12** through the real commands; a model that answers from memory without querying scores **0/12**. |

That last pair is the argument that the pass rate means something: the same runner, the same
scorer, and the same subprocess produce full marks for a model that queries and no marks for one
that guesses.

## Models

The submission is configured for NVIDIA NIM. The endpoint, key and model are environment variables:

```bash
LLM_BASE_URL=https://integrate.api.nvidia.com/v1
LLM_API_KEY=nvapi-...your-key...
LLM_MODEL=nvidia/nemotron-3.5-lightning-30b-a3b
LLM_ENABLE_THINKING=0
LLM_MIN_INTERVAL_S=1.5       # 40 RPM limit
```

The NVIDIA endpoint is the default test configuration. Thinking is disabled because hidden
reasoning can consume the completion budget before a tool call or visible answer. The client
paces requests at 1.5 seconds when configured, retries transient 429s, and stops immediately
on authentication or daily-quota errors. Any OpenAI-compatible endpoint can still be selected
with `LLM_BASE_URL`, `LLM_API_KEY`, and `LLM_MODEL`.

### Measured results

`eval/eval_summary_<model>.json` holds each model's run; `eval_summary.json` at the repository
root is the brief's required artefact, copied from the default model's run. A run stopped by the
provider's daily cap is written with `"complete": false` and the runner exits 3 — it is not a
pass rate.

The experiment below is one controlled comparison. **Same models, same questions, same database,
same reference date, same temperature.** The only difference between the two arms is the checker:

| Arm | Checker | Run files |
|---|---|---|
| Baseline | original: numbers had to match a cell exactly, fallback used the last query, group labels read from column one, row count had to match exactly | `eval/runs_v1/` |
| v2 | derived totals, submitted-table fallback, label in any column, up to two extra rows tolerated | `eval/runs_v2/` |

Both arms use the same answer key, in which every reference query bounds `visit_date` by the
`--as-of` reference date.

**Measured** (2 repetitions that both arms completed cleanly, 36 cells per repetition; mean and
observed range):

| Model | Baseline (original checker) | v2 |
|---|---|---|
| Nemotron 3.5 Lightning 30B | 4.0/12 (range 4-4) | **4.0/12** (range 3-5) |
| StepFun step-5-preview | 8.5/12 (range 8-9) | **10.5/12** (range 10-11) |
| Nemotron 3 Ultra 550B | 9.5/12 (range 8-11) | **11.0/12** (range 11-11) |
| **Total per repetition** | **22.0/36** | **25.5/36** |

In the reports' single live run the totals are 21/36 and 25/36.

**How much of that is the fixes, honestly — less than the raw gap.** The two arms are separate
model calls, so the `+3.5` per repetition is not all mine. Re-scoring *the same saved answers*
under both checkers — same answers, same key, only the checker varying — the scorer changes are
worth **+1 of 72 cells**. Broken down further, the label-in-any-column rule changes **no** verdict
on this question set; the row-count slack is what moves that one cell. The rest of the live gap is
the model answering differently on a later call. Both reports label every changed cell by cause;
nothing attributes model variance to my code.

**A correction on my own side.** Q4's answer key grouped by `provider_id`, which split
unattributable claims into 31 tiny groups instead of one, so it demanded SGD 1,241,580.35 where the
right answer is **1,317,371.62**. Nemotron Ultra had produced exactly the right figure and was
marked wrong for it. The key is fixed and every affected answer was re-scored; the original verdict
stays beside the new one in each run file's `rescores` list. See `EVAL_FULL_REPORT_V2.md`.

**Q9 is a known limitation, left visible.** "How many claims did we reject last quarter" can mean
1,260 (any rejection timestamp) or 700 (rejected and never approved). The brief implies the second
but never says it outright. The key stays at 700 and the question stays in the total: across every
repetition, no answer that failed to state its reading passed, and 6 of 7 that stated it did. That
makes Q9 a measure of stated assumptions — which is what the brief wants — reached through a rule
the brief left implicit.

A single 12-question run is noisy: 12 of 72 arm-cells did not reproduce their verdict across
repetitions. That is why the table above is a mean with its range, not a single draw.

To reproduce, with a key in the environment:

```bash
./run_evals.sh nvidia/nemotron-3.5-lightning-30b-a3b baseline   # original checker
./run_evals.sh nvidia/nemotron-3.5-lightning-30b-a3b v2         # current checker
./tools/run_reps.sh 2 3                                         # further repetitions
python tools/aggregate_reps.py                                   # mean per arm, with ranges
python tools/variance_report.py                                  # how noisy a single run is
python tools/attribute_flips.py                                  # scorer effect under control
python tools/fix_breakdown.py                                    # each scorer change measured alone
python tools/rescore_key.py                                      # re-score saved answers, key-only
python tools/sync_summaries.py --write                           # align the published summaries
python tools/make_reports.py                                     # rebuild both reports
```

`./run_evals.sh` loads the key from outside the repository, runs the same runner, and writes the
brief's `eval_summary.json` plus `eval/eval_summary_<model>.json`. The reports are generated, never
hand-edited: every answer in them is copied out of the run JSON, and the generator refuses to write
if a run is incomplete, so a number cannot drift from the file it came from.

A cell that failed because the provider timed out is re-run rather than counted (`tools/retry_infra.py`,
`tools/repair_all.sh`), and every substitution is recorded in the run file's `retries` list. Where a
retry never succeeded, the cell is marked *provider timeout* in the report rather than quietly
scored as a wrong answer.


## Notes on behaviour you will see

- `claim` in the database the agent sees is **one row per claim** (newest load). The raw table is
  `claim_history`. `CLAIMS_DB` itself is never modified — it is attached read-only.
- `claim.claim_amt_sgd` / `grand_total_sgd` are provided already converted, so amounts do not have
  to be divided by `currency_rate` by hand.
- `claim_diagnosis` has no `diagnosis_note` column in the agent's view; requests for it come back
  as `status: "declined"`.
- On a new database the de-duplication is decided by probing the data, not by assumption: if
  repeated `claim_id` rows are genuinely different visits, they are not collapsed and the answer
  says so.
