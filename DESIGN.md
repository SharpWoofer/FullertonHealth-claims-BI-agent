# Claims BI agent — design note

One LLM in a tool-calling loop over the claims warehouse: three tools, four safety layers, and a grounding
check that refuses to publish a figure no query returned.

## 1. What the data turned out to be

- **`claim` holds an edit history** — 82,549 rows, 60,000 distinct `claim_id`, so raw rows double-count
  visits: "approved last month" is 1,837 raw vs **1,775** current. **Approval is not a status column**:
  4,280 claims carry both `approved_on` and `rejected_on` on their newest row, and 9,606 claims whose
  newest row is approved still carry a rejected row somewhere in their history, so `rejected_on` cannot
  disqualify.
- **Units are traps** — SGD 1.0, MYR 3.3, IDR 11,500 per SGD; `grand_total` is always `claim_amt × 1.09`
  to the cent. And 22,388 claims carry a `provider_id` (0 or 9xxx) absent from `provider`: breakdowns
  need "Unknown".
- **Fan-out and code typing** — `claim_diagnosis` has 91,274 rows for 60,000 claims and 4,048 duplicate
  `(claim_id, icd_id)` pairs: counting rows for the top code gives 7,330 where the distinct claims are
  6,818, and only 4,952 of those are approved. `provider.type` is `1, 2, 101`, `lookup.value` is `'001'`,
  so a cast join maps 334 of 412 providers to Unknown.
- **Impossible dates, partly unmasked notes** — 371 future `visit_date`s on de-duplicated claims (168 in
  2099), which the pre-computed windows already exclude; and `diagnosis_note` holds real free text in
  42,059 rows, with 42,702 masked and 6,513 blank, so the ban belongs on the column rather than on values
  that look harmless.

## 2. Tools, rules and why

Three tools. `get_schema` returns tables, columns, notes and **pre-computed date boundaries** as literals,
since a small model cannot compute "previous complete quarter". `run_sql` runs one read-only SELECT, so
figures cannot be invented. `final_answer` ends with status, tables, SQL and assumptions.

Business rules live in one static module, `rules.py`, injected verbatim into the prompt and restated in the
tool descriptions — not retrieval, since they fit on a page. They add what the schema cannot: definitions
(`approved`, `claim amount`, `visits`) and conventions (reference date, currency).

**Views instead of more prompt.** The worst traps are structural: `claim` is the newest load per `claim_id`
with `claim_amt_sgd`; `claim_diagnosis` has no notes column; `lookup` carries a numeric `value_int`. A model
that never read the rules still gets the month right.

**Not hard-coded to this database.** De-duplication is generic (newest `loaded_at` per `claim_id`), and
`sql_tool` probes the file at start-up: repeated `claim_id` rows sharing a `visit_date` collapse as edit
history, other repeats pass through with the assumption stated, a clean table makes no-op views.

## 3. Preventing wrong-but-plausible answers

Requirement 3 says *never*, so none of it is asked of the model: text loses to the question.

1. **Parser guard.** One statement, must classify as SELECT; the sensitive column denied by name anywhere
   (strings and comments stripped first, so `'; DELETE'` as a value still runs); table allow-list;
   `glob`/`read_*`/`pragma_*`/`duckdb_*` refused by token, whatever the parser version.
2. **Catalog isolation.** A scratch in-memory DuckDB, the source attached read-only, `safe` the only visible
   schema, so the note column does not exist to be selected. Then `enable_external_access = false` and
   `lock_configuration = true`: no filesystem, no `ATTACH`, no way back.
3. **Semantic views**, as above.
4. **Numeric grounding.** Every number in the prose must match a value some query returned; a mismatch is a
   tool error naming the tokens, and an identical retry is refused.

**Honesty.** `declined` for a write or the note column (offering the diagnosis codes), `clarify` when
readings differ materially, `unanswerable` when the column or period does not exist; a dominant reading is
answered with its assumption stated.

## 4. Questions for the data owner

Is a repeated `claim_id` an edit or a re-submission? (`claim_id` + `loaded_at` is unique; I assumed edit
history.)

## 5. Evaluation

`eval/questions.json` holds the ten public questions plus two probes (approved total including voided; a
question the data cannot answer). Expected answers are hand-written SQL written the long way (explicit
de-duplication, currency conversion, `Unknown` groups), so they check the agent's views independently.
`eval/run_eval.py` runs the real agent per question and prints PASS/FAIL.

**A failure worth reporting.** Q5 first scored FAIL, and the agent was right while my reference was wrong: a
cast join on the zero-padded `lookup.value` makes 334 of 412 providers "Unknown" and the table *still
reconciles*. Counts must match exactly; a quota error stops the run as incomplete, not wrong.
`test_end_to_end.py` runs the runner twice against a local fake model: the analyst scores 12/12, and a
model that answers from memory without querying scores **2/12**, both from refusing (`Q10`) or saying the
data cannot answer (`T2`) - it earns no figure it did not query.

**With another week**: a fan-out linter over `EXPLAIN`, flagging joins whose row count exceeds the driving
table.

**What the contract check found, and what I fixed.** Running `check_contract.py` was not enough: the
grader's own harness runs the two commands in a clean environment, from another directory, against a
database it supplies. Reproducing that found a real defect of mine — when a model wrote its figures into
the prose but left `tables` empty, the reply was `answered` with no readable figures, which violates
"every figure you report goes here". `normalise()` now publishes the query result those figures came from,
unedited, and says so in `assumptions`; a wrong figure stays wrong. Replaying every saved cell that the
change touches through the real scorer moved **0 of 10** verdicts. The report's numbers were left as the
draws they were rather than re-run to flatter the change.

## Models and AI usage

**Model.** NVIDIA NIM `nvidia/nemotron-3.5-lightning-30b-a3b` is the configured model, via
`https://integrate.api.nvidia.com/v1`. The pipeline uses one `/chat/completions` call shape with tool
schemas and remains provider-agnostic through `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL`. NVIDIA's
40-RPM limit is handled by client-side pacing; thinking is off by default because hidden reasoning can
consume the visible completion budget. The reference SQL bounds every claim query with
`visit_date <= --as-of`, so the answer key follows the same rule the agent is given.

**Measured.** One controlled comparison over three models and 12 questions, over the repetitions
both arms completed cleanly (`EVAL_FULL_REPORT.md` = original checker,
`EVAL_FULL_REPORT_V2.md` = the current one):

| Arm | Lightning | StepFun | Ultra | Per repetition |
|---|---|---|---|---|
| original checker | 4.0/12 | 8.5/12 | 9.5/12 | 22.0/36 |
| current checker | 4.0/12 | 10.5/12 | 11.0/12 | 25.5/36 |

**How I use it.** Temperature 0, at most 10 steps, 1,400 output tokens, 100 s per question - the
same budget in every arm, so a slower provider carries that cost equally rather than being excused
it. Two prompts:
the system prompt built from `rules.py` (rules plus pre-computed date windows) and the tool descriptions,
which repeat the load-bearing parts (use `claim`, not `claim_history`; never average across currencies).
No few-shot examples — drawn from the ten public questions, they would overfit. No LLM judge: expected
answers are SQL compared numerically.

**Where I was wrong, and what I did about it.** Three defects were mine, not the models':

- **The Q4 answer key was wrong.** It grouped by `provider_id`, so the thirty placeholder ids `9001`-`9030`
  split unattributable claims into 31 groups instead of one `Unknown`; it demanded SGD 1,241,580.35 where
  the correct figure is **1,317,371.62**. Ultra had produced the right number and was marked FAIL. Key
  fixed, saved answers re-scored against it (never re-run), original verdicts kept in `rescores`.
- **Q9 stays at 700 while I say the brief is imprecise.** "Rejected last quarter" can mean 1,260 (any
  `rejected_on`) or 700 (rejected and never approved). The brief implies 700 through the approval rule but
  never states it. Changing the key to match what models produce would be loosening it, so the question
  stays counted and the ambiguity is documented instead.
- **A 12-question run is a draw, not a measurement.** 12 of 72 arm-cells did not reproduce their verdict
  across repetitions, so the headline is a mean with its range. And the v1→v2 gap is *not* the value of my
  fixes: re-scoring the same answers under both checkers, the scorer changes are worth **+1 of 72 cells**.

**AI coding assistants, disclosed.** I used an AI assistant to assist in writing a few
ports of the agent loop and the safety layers, to draft the reference SQL, and to build the evaluation
tooling. It also found and fixed the two contract defects above. Every number in this document comes from
a run file in `eval/`, produced by scripts in `tools/`.
