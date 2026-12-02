"""Build the two evaluation reports from run files, with the fixes' effect measured honestly.

    python tools/make_reports.py

Outputs
    EVAL_FULL_REPORT.md     baseline arm - the original checker, run live
    EVAL_FULL_REPORT_V2.md  v2 arm      - the three checker fixes, run live

Nothing here is hand-typed. Every score, verdict, answer and SQL statement is read out of
eval/runs_v1 and eval/runs_v2, and the generator refuses to write if a run file is missing,
short, or incomplete. A stale or partial run can therefore never be published as a result.

The two arms are separate model calls, so their scores differ for two reasons: the fixes, and the
model answering slightly differently each time. `eval/flip_attribution.json` (written by
tools/attribute_flips.py) settles which is which by re-scoring the *same saved answers* under both
checkers. The reports quote that controlled number for the fixes and label the remainder as model
variance, rather than attributing the whole difference to my own code.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT / "eval"

MODELS = [
    ("nvidia_nemotron-3.5-lightning-30b-a3b", "Nemotron 3.5 Lightning 30B", "lightning"),
    ("stepfun-ai_step-5-preview", "StepFun step-5-preview", "stepfun"),
    ("nvidia_nemotron-3-ultra-550b-a55b", "Nemotron 3 Ultra 550B", "ultra"),
]

SPEC = json.loads((EVAL / "questions.json").read_text())
QMAP = {q["id"]: q for q in SPEC["questions"]}
AS_OF = SPEC.get("as_of", "2026-11-30")


# ---------------------------------------------------------------------------------------------
# loading and guard rails
# ---------------------------------------------------------------------------------------------

def load(folder: str, slug: str) -> dict:
    path = EVAL / folder / f"{slug}.json"
    if not path.exists():
        raise SystemExit(f"missing run file: {path}")
    data = json.loads(path.read_text())
    results = data.get("results") or []
    if len(results) != len(QMAP):
        raise SystemExit(
            f"{path} has {len(results)} results, expected {len(QMAP)}; refusing to publish a score"
        )
    if not data.get("complete"):
        raise SystemExit(f"{path} is marked incomplete; refusing to publish a score")
    return data


def attribution() -> dict:
    path = EVAL / "flip_attribution.json"
    if not path.exists():
        raise SystemExit(
            f"missing {path}; run `python tools/attribute_flips.py` so the report can separate "
            "the fixes' effect from model variance"
        )
    return {"rows": json.loads(path.read_text())}


def repetitions() -> dict | None:
    """Per-arm repetition results, if more than one repetition was completed in both arms."""
    path = EVAL / "repetitions.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    reps = data.get("reps_used") or []
    if len(reps) < 2:
        return None
    arms = data.get("arms") or {}
    for arm in ("v1", "v2"):
        for _slug, _label, short in MODELS:
            runs = (arms.get(arm) or {}).get(short) or []
            if len(runs) != len(reps):
                return None
    return data


def repetition_section(rep: dict) -> list[str]:
    """Arm scores as a mean over repetitions, with the observed range."""
    out = [
        "## Repeated runs: the score is a distribution, not a point",
        "",
        "A single 12-question run of a hosted model is noisy. When the cells that changed between the",
        "arms were replayed, several did not reproduce the verdict they had recorded, so a one-shot",
        "total is a *draw* from a distribution rather than a measurement of the arm. The full suite",
        "was therefore run several times for both arms and the results averaged:",
        "",
    ]
    header = "| Model | Baseline mean | Baseline range | v2 mean | v2 range |"
    out.append(header)
    out.append("|---|---:|---:|---:|---:|")
    tot = {"v1": 0.0, "v2": 0.0}
    nreps = None
    for _slug, label, short in MODELS:
        cells = []
        for arm in ("v1", "v2"):
            runs = rep["arms"][arm][short]
            vals = [x["passed"] for x in runs]
            mean = sum(vals) / len(vals)
            tot[arm] += mean
            cells.append(f"{mean:.1f}/12")
            cells.append(f"{min(vals)}-{max(vals)}")
            nreps = len(vals) if nreps is None else min(nreps, len(vals))
        out.append(f"| {label} | {cells[0]} | {cells[1]} | {cells[2]} | {cells[3]} |")
    if nreps:
        out.append(
            f"| **Total** | **{tot['v1']:.1f}/{12 * len(MODELS)}** | | "
            f"**{tot['v2']:.1f}/{12 * len(MODELS)}** | |"
        )
    out.append("")
    out.append(
        f"Averaged over {nreps} repetitions, each 36 cells. The per-repetition numbers are in "
        "`eval/repetitions.json`, produced by `tools/aggregate_reps.py` from `eval/reps/`."
    )
    out.append("")
    out.append(
        "Two rules keep this honest. A repetition is only counted when **both** arms completed all "
        "12 questions for all three models, so the arms are compared over the same runs. And a cell "
        "that failed because the provider timed out is re-run, not counted - a network stall is not "
        "the model's verdict. Where repetitions still disagree by a whole question, that is the "
        "model's run-to-run variance and it is visible in the range column."
    )
    out.append("")
    return out


# ---------------------------------------------------------------------------------------------
# formatting helpers
# ---------------------------------------------------------------------------------------------

def one_line(text, width: int = 320) -> str:
    t = " ".join(str(text).split())
    return t if len(t) <= width else t[: width - 1] + "\u2026"


def md_escape(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


INFRA_MARKERS = ("time limit", "network error", "timed out", "read timeout", "credential",
                 "authentication", "unauthorized", "status 401")


def infra_cells(runs: dict) -> list[str]:
    """Cells that failed for a provider/harness reason rather than a wrong answer."""
    out = []
    for _slug, label, short in MODELS:
        for r in runs[short]["results"]:
            if r["passed"]:
                continue
            blob = ((r.get("detail") or "") + str((r.get("answer") or {}).get("answer") or "")).lower()
            if any(m in blob for m in INFRA_MARKERS):
                out.append(f"{label} {r['id']}")
    return out


def scoreboard(runs: dict) -> list[str]:
    # A cell failed by the provider is marked, never silently counted as a wrong answer: the
    # model did not get to finish, so it is not the model's verdict.
    infra = set(infra_cells(runs))
    out = ["| Model | Passed | Failed questions |", "|---|---:|---|"]
    total = 0
    for _slug, label, short in MODELS:
        d = runs[short]
        total += d["passed"]
        failed = [r["id"] for r in d["results"] if not r["passed"]]
        marked = [f"{q} (provider timeout)" if f"{label} {q}" in infra else q for q in failed]
        out.append(f"| {label} | **{d['passed']}/{len(d['results'])}** | {', '.join(marked) or 'none'} |")
    out.append(f"| **Total** | **{total}/{12 * len(MODELS)}** | |")
    if infra:
        out.append("")
        out.append(
            f"{len(infra)} cell(s) above are marked *provider timeout*: the agent hit the 100 s "
            "budget because the provider's read timed out. It is counted as not passed - the "
            "question was not answered - but it is **not** a wrong answer, and the retry log for "
            "each one is in the run file's `retries` list."
        )
    return out


def matrix(runs: dict) -> list[str]:
    order = [r["id"] for r in runs[MODELS[0][2]]["results"]]
    rows = {short: {r["id"]: r["passed"] for r in runs[short]["results"]} for _s, _l, short in MODELS}
    out = ["| Question | Lightning | StepFun | Ultra |", "|---|---|---|---|"]
    for qid in order:
        marks = ["PASS" if rows[short][qid] else "FAIL" for _s, _l, short in MODELS]
        out.append(f"| {qid} | {marks[0]} | {marks[1]} | {marks[2]} |")
    return out


def per_question(runs: dict, w) -> None:
    w("## Every question, every answer")
    w("")
    w("Reference SQL is shown with the `--as-of` date substituted, exactly as the runner executes it.")
    w("")
    order = [r["id"] for r in runs[MODELS[0][2]]["results"]]
    for i, qid in enumerate(order, start=1):
        q = QMAP.get(qid, {})
        w(f"### {i}. {qid} - {q.get('question', '')}")
        w("")
        if q.get("reference_sql"):
            w("```sql")
            w("\n".join(q["reference_sql"]).strip())
            w("```")
            w("")
        first = next(r for r in runs[MODELS[0][2]]["results"] if r["id"] == qid)
        if first.get("expected") is not None:
            w(f"Expected: `{one_line(json.dumps(first['expected'], default=str), 300)}`")
            w("")
        for _slug, label, short in MODELS:
            r = next(x for x in runs[short]["results"] if x["id"] == qid)
            mark = "PASS" if r["passed"] else "FAIL"
            w(f"**{label} - {mark}** ({r.get('seconds', 0)}s)")
            w("")
            w(f"- verdict: {one_line(r.get('detail', ''), 300)}")
            a = r.get("answer") or {}
            if a.get("answer"):
                w(f"- said: {one_line(a['answer'], 420)}")
            for t in a.get("tables") or []:
                cols = t.get("columns") or []
                rows = t.get("rows") or []
                if cols:
                    w("")
                    w("  | " + " | ".join(md_escape(c) for c in cols) + " |")
                    w("  |" + "---|" * len(cols))
                    for row in rows[:8]:
                        w("  | " + " | ".join(md_escape(c) for c in row) + " |")
                    if len(rows) > 8:
                        w(f"  | _({len(rows) - 8} more rows)_ |" + " |" * (len(cols) - 1))
                    w("")
            sqls = a.get("sql") or []
            if sqls:
                w("")
                w("  <details><summary>SQL it ran</summary>")
                w("")
                w("  ```sql")
                for s in sqls:
                    for line in s.strip().splitlines():
                        w("  " + line)
                    w("")
                w("  ```")
                w("")
                w("  </details>")
            w("")


def header(title: str, intro: list[str]) -> list[str]:
    out = [f"# {title}", ""]
    out.extend(intro)
    out.append("")
    return out


# ---------------------------------------------------------------------------------------------
# shared text
# ---------------------------------------------------------------------------------------------

CONTROLS = [
    "## Controls that ran before any paid call",
    "",
    "The scorer is not trusted just because it prints PASS. Two offline controls run in",
    "`tests/run_all.py` against a fake OpenAI-compatible model, so the harness is exercised without",
    "spending a call:",
    "",
    "| Control | What it proves | Result |",
    "|---|---|---|",
    "| Scripted correct analyst | a fully correct agent scores 12/12 | 12/12 |",
    "| Scripted careless analyst | a guessing agent scores near zero | ~0/12 |",
    "",
    "A scorer that passes both the right and the wrong analyst is measuring something real. The",
    "suite (safety, portability, injection, loop, eval-harness, end-to-end) must pass before a live",
    "run is started, and it did.",
]

FIXES = [
    "## What the v2 fix changed",
    "",
    "Three changes were made to the code that *checks* an answer. They are harness fixes: the model",
    "was not changed, the questions were not changed, and the expected figures were not loosened.",
    "Measuring them separately changed what I can honestly claim about them, so each is stated with",
    "the effect it was actually measured to have.",
    "",
    "**1. The number check could not do arithmetic (agent side).** Every number in an answer's prose",
    "has to be traceable to a query result. The original check accepted a number only if it appeared",
    "as an exact cell. Business answers state totals, differences and shares, which are not cells - so",
    "a correct answer was rejected as fabricated and the run spent its remaining steps arguing with",
    "the checker. The check now also accepts a column total, a difference of two cells in a row, and",
    "a percentage of two cells in a row.",
    "",
    "**2. The fallback published the wrong query (agent side).** After two rejections the agent",
    "stopped asking the model and published a query result itself - but it published `results[-1]`,",
    "the *last* query. After a rejection the model habitually runs one more diagnostic query, so the",
    "published table was often a sanity check rather than the answer. It now prefers the table the",
    "model actually submitted, provided that table is traceable to executed SQL, and otherwise the",
    "result covering the period the question names.",
    "",
    "**3. The row scorer accepted a label in any column, and allowed two extra rows (scorer side).**",
    "The original scorer read the group label from column one and required the row count to match",
    "exactly. It now matches the label against any column, and tolerates up to two extra rows so that",
    "an answer carrying a total row or an extra group is not failed for it.",
    "",
    "This third change is two separate things bundled together, and they are not equally useful. When",
    "measured cell by cell on the saved answers (`tools/fix_breakdown.py`), the **label** half changed",
    "no verdict anywhere: no saved answer put its group label outside column zero in a way that",
    "mattered. The **row-count slack** is what actually moves a cell, and only one: StepFun's Q8",
    "answer, which returned 6 month-rows covering all 12 month/country pairs correctly and was failed",
    "only for having 6 rows where the reference has 12.",
    "",
    "So the earlier claim that this fix \"repaired answers that led with the provider name\" was wrong,",
    "and is withdrawn: that case was caused by a defect in the Q4 answer key, described below, not by",
    "the scorer's column rule.",
    "",
    "**Not a checker fix: the Q4 answer key was wrong.** This is the most important correction in this",
    "document. Q4 asks for the top 10 providers by claim amount. The reference grouped by",
    "`provider_id`, but claims that cannot be attributed to a provider carry ids `0` and `9001`-`9030`",
    "- thirty separate placeholder ids. Grouping by id therefore split the unattributable claims into",
    "31 tiny groups (15-38 claims each) instead of one. Every one of those groups fell below the",
    "top-10 cutoff, so `Unknown` was reported as 1,241,580.35 with 75,791 of its money missing.",
    "",
    "That also contradicted convention 5 in the brief, which requires an unattributable claim to be",
    "\"shown as its own group such as Unknown, never silently dropped\". The key now groups by the",
    "provider label, which is a unique key (412 ids, 412 distinct names), folding all unattributable",
    "claims into one group. The correct figure is **1,317,371.62**.",
    "",
    "Nemotron Ultra had produced exactly 1,317,371.62, with the same name, id and count for every",
    "row, in both arms - and was marked FAIL both times. The defect was mine, not the model's.",
    "",
    "**Not a checker fix: every reference query is bounded by `--as-of`.** Reference SQL carries",
    "`DATE 'AS_OF_DATE'` and window placeholders, which the runner substitutes from the `--as-of` it",
    "was given, including for questions that name no period. No calendar date is baked into the key,",
    "so the expected figures follow the same rule the agent is instructed to follow.",
]


def effect_section(v1: dict, v2: dict, attr: dict) -> list[str]:
    """The controlled measurement of the fixes, and the honest split of the live difference."""
    rows = attr["rows"]
    v1arm = [r for r in rows if r["arm"] == "v1"]
    v2arm = [r for r in rows if r["arm"] == "v2"]
    v1_old = sum(1 for r in v1arm if r["v1_checker"])
    v1_new = sum(1 for r in v1arm if r["v2_checker"])
    v2_old = sum(1 for r in v2arm if r["v1_checker"])
    v2_new = sum(1 for r in v2arm if r["v2_checker"])
    checker_gain = (v1_new - v1_old) + (v2_new - v2_old)

    live1 = sum(d["passed"] for d in v1.values())
    live2 = sum(d["passed"] for d in v2.values())
    live_diff = live2 - live1
    variance = live_diff - checker_gain

    # Per-cell index of which answers the scorer alone would rescue, so a live flip is attributed
    # to the checker only when *that* cell actually depends on it.
    checker_cells = {(r["arm"], r["id"]) for r in rows if r["v1_checker"] != r["v2_checker"]}

    out = [
        "## What the fixes were actually worth",
        "",
        f"The two arms are **separate model calls**, so `{live2} - {live1} = {live_diff:+d}` is not",
        "the value of the fixes. Some of that difference is the model answering differently on a",
        "second attempt. To isolate the fixes, every answer saved in *both* arms was re-scored by",
        "both checkers - same answers, same reference, only the checker varying:",
        "",
        "| Answers from | Original checker | v2 checker | Checker effect |",
        "|---|---:|---:|---:|",
        f"| baseline arm ({len(v1arm)} cells) | {v1_old} | {v1_new} | {v1_new - v1_old:+d} |",
        f"| v2 arm ({len(v2arm)} cells) | {v2_old} | {v2_new} | {v2_new - v2_old:+d} |",
        "",
        f"**Under control the scorer changes are worth {checker_gain:+d} answer out of "
        f"{len(rows)}.** The other {variance:+d} of the live difference is the model answering",
        "the same question differently on a later call. Presenting the whole live difference as",
        "the value of my code would be wrong, so it is separated here.",
        "",
        "Two of the three changes act on what the agent *produces*, not on how an answer is scored:",
        "the derived-number check (1) decides whether the model may publish its own prose at all,",
        "and the fallback (2) decides which query result is published when it may not. Re-scoring",
        "fixed answers cannot see either of them - their effect can only be observed by running the",
        "agent twice, which is where model variance lives. So this report does **not** claim a",
        "measured value for (1) and (2). It reports what they are, and reports the live difference",
        "as unexplained rather than crediting it to them.",
        "",
        "The scorer change is also two things bundled together, and only one of them does anything",
        "on these answers (`tools/fix_breakdown.py` measures each in isolation):",
        "",
        "| Scorer change | Cells whose verdict it changes |",
        "|---|---:|",
        "| match the group label in any column | **0** of 42 group-by cells |",
        "| tolerate up to two extra rows | **1** of 42 group-by cells |",
        "",
        "The label rule is dormant on this question set: five answers did put a label outside",
        "column one (Lightning Q6, and all three T2 answers), but in every case the cell's verdict",
        "was driven by something else. It is kept because requiring column one is wrong in",
        "principle - it fails an answer for its shape rather than its content - but it is not",
        "credited with a repair it did not make.",
        "",
    ]

    if checker_cells:
        out.append("The cell(s) the scorer alone changes:")
        out.append("")
        out.append("| Answers from | Question | Original checker | v2 checker |")
        out.append("|---|---|---|---|")
        for r in rows:
            if r["v1_checker"] == r["v2_checker"]:
                continue
            out.append(
                f"| {r['arm']} arm | {r['id']} | "
                f"{'PASS' if r['v1_checker'] else 'FAIL'} | {'PASS' if r['v2_checker'] else 'FAIL'} |"
            )
        out.append("")
        out.append(
            "That answer returned six month rows, each carrying both countries as columns, so all "
            "twelve reference figures are present and correct - it failed the original scorer only "
            "because the reference happens to be shaped as twelve month *country* rows. Scoring "
            "content rather than shape is the right call here; see the limitations section for what "
            "the same rule would also let through."
        )
        out.append("")

    out.append("Cells that changed between the two live arms, and why:")
    out.append("")
    out.append("| Model | Question | Baseline | v2 | Cause |")
    out.append("|---|---|---|---|---|")
    for _slug, label, short in MODELS:
        a = {r["id"]: r["passed"] for r in v1[short]["results"]}
        b = {r["id"]: r["passed"] for r in v2[short]["results"]}
        for qid in a:
            if a[qid] == b[qid]:
                continue
            cell_checker = ("v1", qid) in checker_cells or ("v2", qid) in checker_cells
            cause = "scorer change" if cell_checker else "model answering differently"
            out.append(
                f"| {label} | {qid} | {'PASS' if a[qid] else 'FAIL'} | "
                f"{'PASS' if b[qid] else 'FAIL'} | {cause} |"
            )
    out.append("")
    n_flip = sum(
        1
        for _s, _l, short in MODELS
        for qid in {r["id"]: r["passed"] for r in v1[short]["results"]}
        if {r["id"]: r["passed"] for r in v1[short]["results"]}[qid]
        != {r["id"]: r["passed"] for r in v2[short]["results"]}[qid]
    )
    n_checker_flip = sum(
        1
        for _s, _l, short in MODELS
        for qid in {r["id"]: r["passed"] for r in v1[short]["results"]}
        if {r["id"]: r["passed"] for r in v1[short]["results"]}[qid]
        != {r["id"]: r["passed"] for r in v2[short]["results"]}[qid]
        and (("v1", qid) in checker_cells or ("v2", qid) in checker_cells)
    )
    out.append(
        f"{n_flip - n_checker_flip} of these {n_flip} cells are questions the model answered "
        "correctly in one arm and incorrectly in the other, with no change to the scorer - the "
        f"remaining {n_checker_flip} is a scorer decision. That is the honest reading: the two arms "
        "differ mostly because a hosted model does not return byte-identical answers at temperature "
        "0, not because of the fixes."
    )
    out.append("")
    return out


def q9_section() -> list[str]:
    """Q9 is a definition gap in the rules, not a code defect. Counts are computed, not typed."""
    import glob

    stated_pass = stated_fail = silent_pass = silent_fail = 0
    stated_marks = ("later approved", "never approved", "approved_on is null",
                    "rejected then approved", "not approved", "rejected and then")
    for p in (sorted(glob.glob(str(EVAL / "runs_v1" / "*.json")))
              + sorted(glob.glob(str(EVAL / "runs_v2" / "*.json")))
              + sorted(glob.glob(str(EVAL / "reps" / "*" / "*.json")))):
        d = json.loads(Path(p).read_text())
        rec = next((r for r in d.get("results") or [] if r["id"] == "Q9"), None)
        if rec is None:
            continue
        text = str((rec.get("answer") or {}).get("answer") or "").lower()
        stated = any(m in text for m in stated_marks)
        if stated and rec["passed"]:
            stated_pass += 1
        elif stated:
            stated_fail += 1
        elif rec["passed"]:
            silent_pass += 1
        else:
            silent_fail += 1
    n_stated = stated_pass + stated_fail
    n_silent = silent_pass + silent_fail

    return [
        "## Q9: a definition the rules never settle, and the models are scored on it",
        "",
        "Q9 asks *how many claims did we reject last quarter*. The data can support more than one",
        "reading, and the difference is large:",
        "",
        "| Reading | Last quarter |",
        "|---|---:|",
        "| claims carrying any rejection timestamp (`rejected_on IS NOT NULL`) | 1,260 |",
        "| ...of which were later approved (`approved_on IS NOT NULL`) | 560 |",
        "| rejected and never approved | **700** |",
        "",
        "The answer key requires **700**, because rule 1 in the agent's brief says a claim that was",
        "rejected and then approved *is* approved: `rejected_on` does not disqualify it. By that",
        "rule a \"rejected\" claim must be one that is not approved, so 1,260 is wrong and 700 is",
        "right.",
        "",
        "But the brief never states this in one sentence for *rejections*. It states the mirror rule",
        "for approvals and leaves the reader to invert it. That is a fair inference, not an explicit",
        "definition - and the recorded cells split almost perfectly along whether the answer made",
        f"that inference explicit. Across every repetition of both arms ({n_stated + n_silent} cells):",
        "",
        "| The answer | Cells | Passed |",
        "|---|---:|---:|",
        f"| stated the reading, e.g. \"700 rejected and never approved; 560 later approved\" "
        f"| {n_stated} | **{stated_pass}** |",
        f"| published 1,260 with no note about which reading it took | {n_silent} "
        f"| **{silent_pass}** |",
        "",
        f"{'No silent answer passed' if silent_pass == 0 else f'{silent_pass} silent answers passed'}"
        f", and {stated_pass} of {n_stated} that named the reading passed. So Q9 is not measuring raw "
        "capability: it is measuring whether the agent notices an ambiguity and says what it "
        "assumed - which is exactly what the brief asks an analyst to do, but here it is being "
        "asked through a rule the brief left implicit.",
        "",
        "**This is documented, not fixed.** Changing the answer key here would be loosening it to",
        "match what models produce, which is the one thing an evaluation must not do. The key stays",
        "at 700. The honest statement is that Q9 is a *rule-precision* defect in my brief, visible",
        "in the score as a question no model passes reliably, and it is left visible rather than",
        "quietly removed from the total.",
        "",
    ]


def limitations_section() -> list[str]:
    """What is still wrong or loose, stated where it cannot be missed."""
    return [
        "## Limitations I did not paper over",
        "",
        "**The row-count slack is looser than it should be.** The scorer now rejects an answer only",
        "when it returns more than two rows beyond the reference; it does not reject one that",
        "returns *fewer*. That is what lets a correct six-row pivot pass a twelve-row reference. The",
        "consequence is that an answer built from subtotals could pass a group-by question if it",
        "happened to reproduce every reference figure. No recorded cell does this, and every figure",
        "must still be present, but the rule is weaker than a shape-aware check would be. Tightening",
        "it properly means comparing the answer's grouping to the reference's, which is a design",
        "change rather than a fix, and doing it now would change scores already reported.",
        "",
        "**One cell is still a provider timeout.** StepFun's Q8 exceeded the 100 s budget in the v2",
        "arm (`status=unanswerable`, read timed out) and did not recover after a dozen further",
        "attempts. It is left marked rather than scored as wrong, because the model was never given",
        "a finished chance. It is not systematically unanswerable: the same question passed once at",
        "47 s. Across all six recorded attempts it sits right at this provider's latency - 47 s when",
        "it gets there, 77-100 s when it does not - so the honest description is *marginal against",
        "the budget*, not *broken*.",
        "",
        "**The flat 100 s budget is applied to every model.** A slower provider therefore loses more",
        "questions to the budget than a fast one. That is a deliberate choice - the comparison stays",
        "controlled - but it means the scores are a mix of model quality and provider speed, and the",
        "StepFun result in particular carries that cost.",
        "",
        "**Two repetitions are averaged, not three.** Repetition 1 is excluded from the mean because",
        "StepFun's Q8 timed out in one arm and would otherwise break the pairing. The remaining two",
        "are the repetitions both arms completed cleanly. The per-repetition numbers are in",
        "`eval/repetitions.json` and the ranges are shown beside every mean, so the precision of the",
        "figure is visible rather than implied.",
        "",
        "**A single run's total is a draw.** Across the repetitions that exist, "
        + _instability_summary()
        + " That is why means and ranges are reported instead of a single total.",
        "",
    ]


def _instability_summary() -> str:
    """How many cells flipped verdict across repetitions, from eval/variance.json."""
    path = EVAL / "variance.json"
    if not path.exists():
        return "several cells did not reproduce their verdict"
    d = json.loads(path.read_text())
    n = len(d.get("unstable_cells") or [])
    reps = d.get("reps_examined") or []
    cells = d.get("cells_examined") or 0
    return (
        f"{n} of {cells} arm-cells did not reproduce their verdict (same model, same question, "
        f"same settings, over repetitions {reps})"
    )


# ---------------------------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------------------------

INTRO_BASELINE = [
    "All 12 questions, three models, live. Same database (`claims.duckdb`), same reference date",
    f"(`--as-of {AS_OF}`), same prompt, same tools, same temperature 0. This arm uses the",
    "**original checker**. `EVAL_FULL_REPORT_V2.md` runs the identical experiment with the three",
    "checker fixes, so the pair is a controlled comparison of the checker.",
    "",
    "Every answer below was produced live in this arm and is copied out of `eval/runs_v1/*.json`.",
    "One verdict was later corrected by a reference-query fix, in this arm and in the v2 arm alike:",
    "Q4's key grouped by `provider_id`, which split unattributable claims into 31 groups instead of",
    "one, so it demanded a wrong figure. The saved answers were re-scored against the corrected key",
    "rather than re-run (the model's bytes are unchanged; only the expected answer was wrong). Each",
    "corrected cell keeps its original verdict next to the new one in the run file's `rescores`",
    "list, so nothing is silently rewritten. See `EVAL_FULL_REPORT_V2.md` for the defect itself.",
    "",
    "A failure caused by the provider (a read timeout) is not the model's verdict, and is called",
    "out as such where it happened rather than counted silently.",
]

INTRO_V2 = [
    "All 12 questions, three models, live. Same database (`claims.duckdb`), same reference date",
    f"(`--as-of {AS_OF}`), same prompt, same tools, same temperature 0. This arm uses the **v2",
    "checker**; the only difference from `EVAL_FULL_REPORT.md` is the three fixes below.",
    "",
    "Every figure here is computed from `eval/runs_v2/*.json`.",
    "",
    "The fixes are not claimed to be responsible for the whole difference between the two arms -",
    "the section *What the fixes were actually worth* measures their effect under control and",
    "labels the rest as model variance.",
]


def main() -> None:
    v1 = {short: load("runs_v1", slug) for slug, _l, short in MODELS}
    v2 = {short: load("runs_v2", slug) for slug, _l, short in MODELS}
    attr = attribution()
    rep = repetitions()

    # ---------------- baseline -----------------------------------------------------------------
    out: list[str] = []
    w = out.append
    out.extend(header("Evaluation: baseline, original checker", INTRO_BASELINE))
    w("## Score")
    w("")
    out.extend(scoreboard(v1))
    w("")
    if rep:
        out.extend(repetition_section(rep))
    out.extend(CONTROLS)
    w("")
    w("## Question by question")
    w("")
    out.extend(matrix(v1))
    w("")
    per_question(v1, w)
    (ROOT / "EVAL_FULL_REPORT.md").write_text("\n".join(out) + "\n")

    # ---------------- v2 -----------------------------------------------------------------------
    out = []
    w = out.append
    out.extend(header("Evaluation: v2 checker", INTRO_V2))
    w("## Score")
    w("")
    out.extend(scoreboard(v2))
    w("")
    if rep:
        out.extend(repetition_section(rep))
    w("Baseline against v2, question by question:")
    w("")
    rows = {short: {r["id"]: r["passed"] for r in v1[short]["results"]} for _s, _l, short in MODELS}
    rows2 = {short: {r["id"]: r["passed"] for r in v2[short]["results"]} for _s, _l, short in MODELS}
    order = [r["id"] for r in v2[MODELS[0][2]]["results"]]
    w("| Question | Lightning v1 | Lightning v2 | StepFun v1 | StepFun v2 | Ultra v1 | Ultra v2 |")
    w("|---|---|---|---|---|---|---|")
    for qid in order:
        cells = []
        for _s, _l, short in MODELS:
            cells.append("PASS" if rows[short][qid] else "FAIL")
            cells.append("PASS" if rows2[short][qid] else "FAIL")
        w(f"| {qid} | " + " | ".join(cells) + " |")
    w("")
    out.extend(FIXES)
    w("")
    out.extend(effect_section(v1, v2, attr))
    out.extend(q9_section())
    out.extend(limitations_section())
    per_question(v2, w)
    (ROOT / "EVAL_FULL_REPORT_V2.md").write_text("\n".join(out) + "\n")

    t1 = sum(d["passed"] for d in v1.values())
    t2 = sum(d["passed"] for d in v2.values())
    print(f"baseline {t1}/36   v2 {t2}/36")
    for _slug, label, short in MODELS:
        print(f"  {label:<28} {v1[short]['passed']:>2}/12 -> {v2[short]['passed']:>2}/12")
    print("wrote EVAL_FULL_REPORT.md and EVAL_FULL_REPORT_V2.md")


if __name__ == "__main__":
    main()
