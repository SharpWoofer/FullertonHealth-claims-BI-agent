# Project memory (carry across all sessions)

## Standing instruction from the user (non-negotiable)

**Do not stop iterating until the task is completed. Never return unfinished work with
excuses.** If a step is hard, blocked, or slow, keep working the problem and report progress,
not a stop. Only end a turn when the requested deliverable actually exists and is verified.

Corollary rules that come from this:

1. Verify offline (`.venv/bin/python tests/run_all.py`) before spending any paid model call.
2. Never launch a live experiment against a harness you have not just validated.
3. Never present stale, re-scored, or invalidated numbers as current results.
4. When something breaks mid-run, fix it, discard the invalid output, and continue — do not
   hand back a broken state.
5. At the end of a task, re-read the assignment (the PDF / brief) and check every requirement
   has been met before declaring completion.

## Evaluation ground rules (the one that caused the earlier mess)

- `--as-of` is the **reference date** passed to the agent. The system clock is never used.
- Every query must exclude visits after `--as-of`: `visit_date <= as-of`, including questions
  with no explicit period. Reference SQL must do the same.
- Reference SQL is written with the literal placeholder `DATE 'AS_OF_DATE'`, and
  `eval/run_eval.py` substitutes the selected `--as-of` date at execution time.

## Two configurations being compared

- **Baseline (v1)**: `--v1-agent` — original checker behaviour (no derived-number support,
  last-query fallback, label-in-column-0 scoring, exact row count).
- **v2**: the checker changes (derived numbers, submitted-table fallback, label in any column, up
  to two extra rows tolerated).

Both use the *same* corrected answer key, same questions, same models, same settings.

## Corrections that must not regress (learned the hard way)

1. **Q4's key was wrong.** It grouped by `provider_id`, splitting unattributable claims
   (`provider_id = 0` plus thirty placeholder ids `9001`-`9030`) into 31 tiny groups instead of one,
   so `Unknown` came out as SGD 1,241,580.35 with 75,791 missing. The brief's convention 5 requires
   one `Unknown` group. Correct figure: **1,317,371.62**. The key now groups by provider name
   (unique: 412/412). Ultra produced the right figure all along and was marked FAIL.
   Re-score, never re-run: `tools/rescore_key.py`. Original verdicts are kept in `rescores`.

2. **Q9 is a rule-precision defect, documented not "fixed".** "Rejected last quarter" is 1,260
   (any `rejected_on`) or 700 (rejected and never approved). The brief implies 700 via rule 1 but
   never states it. The key stays at 700. Evidence: no silent answer ever passed; 6 of 7 that
   stated the reading passed.

3. **Bare HTTP codes are not infrastructure markers.** `"503"` matched inside `205,503.23`, which
   marked a plain wrong answer as a provider timeout. Match codes with HTTP context only
   (`http 503`, `status code 502`, `502 bad gateway`).

4. **The label-in-any-column change is dormant** on this question set: 0 of 42 group-by cells change
   verdict. The row-count slack is what moves one cell (StepFun Q8). Do not credit the label rule
   with a repair it did not make — the provider-name case was the Q4 key bug.

5. **Never report the raw live gap as the fixes' value.** Paired re-scoring is the controlled
   number (+1 of 72). The live arms are separate model calls; 12 of 72 arm-cells do not reproduce
   their verdict across repetitions.

6. **Published summaries drift.** `eval_summary.json` and `eval/eval_summary_<model>.json` do not
   update themselves. Run `python tools/sync_summaries.py --write` after any verdict/key change,
   then `python tools/make_reports.py`.

7. **`check_contract.py` passing is not proof the grader can read an answer.** It checks the JSON
   shape, not whether the figures are in `tables`. A model can write its numbers into the prose and
   leave `tables: []`, which is `status: answered` with nothing scoreable — 10 saved cells did this.
   `normalise()` now back-fills `tables` from the query result the prose figures came from (never a
   recomputation; a wrong figure stays wrong). Replaying every touched cell moved **0 of 10**
   verdicts. Guarded by 4 tests in `tests/test_eval_harness.py`; audit with
   `tools/check_table_backfill.py`.

8. **Verify DESIGN.md's data claims against the database, not from memory.** A pass found `5,823`
   (irreproducible) and "memory (0/12)" (actually 2/12, via Q10 + T2). The verified figures are:
   82,549 rows / 60,000 ids; 1,837 raw vs 1,775 de-duplicated approved last month; 4,280 newest rows
   with both approved+rejected and 9,606 approved claims carrying a rejected row anywhere; 22,388
   unlinked provider claims; 91,274 diagnosis rows, 4,048 dup pairs, X001 7,330 rows / 6,818 claims /
   4,952 approved / 4,920 approved-and-in-as-of; 334 of 412 providers unmapped by a cast join; 371
   future visit dates (168 in 2099) on de-duplicated claims; notes 42,059 unmasked / 42,702 masked /
   6,513 blank.

9. **The grader runs in a clean venv from another directory.** Test that way, not from `.venv`:
   `uv venv` a throwaway at /tmp with only `requirements.txt`, run `check_contract.py` under it, and
   confirm `CLAIMS_DB` is honoured as an absolute path outside the repo. A partial-schema database
   (no `lookup`/`doctor`/`claim_drug`) must still work — it does.
