"""Tests for the evaluation harness itself. No model, no API key, no network.

    python tests/test_eval_harness.py

The eval runner is the thing that *reports* the pass rate, so it has to be trustworthy: it must
not reward a wrong answer, must not punish a right one for superficial formatting, and must not
record a provider outage as the model being wrong. Each is tested here with fixture data.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))
os.environ.setdefault("CLAIMS_DB", str(ROOT / "claims.duckdb"))

import run_eval  # noqa: E402

PASSED, FAILED = [], []


def check(name, fn):
    try:
        fn()
        PASSED.append(name)
        print(f"PASS  {name}")
    except AssertionError as e:
        FAILED.append(f"{name}: {e}")
        print(f"FAIL  {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILED.append(f"{name}: {type(e).__name__}: {e}")
        print(f"FAIL  {name}: {type(e).__name__}: {e}")


def answered(**kw):
    return {"status": "answered", "answer": "", "tables": [], "sql": [], "assumptions": [], **kw}


VALUE_Q = {"id": "Q1", "expect": {"type": "value"}}
ROWS_Q = {"id": "Q2", "expect": {"type": "rows"}}
STATUS_Q = {"id": "Q10", "expect": {"type": "status", "status": ["declined"]}}


# --------------------------------------------------------------------------------------
# value comparison
# --------------------------------------------------------------------------------------

def value_correct():
    ok, detail = run_eval.compare(
        VALUE_Q, answered(tables=[{"columns": ["n"], "rows": [[1775]]}]), [[1775]]
    )
    assert ok, detail


def value_correct_even_if_formatted_as_text():
    """'1,775' in a text cell is the right number: formatting must not fail it."""
    ok, detail = run_eval.compare(
        VALUE_Q, answered(tables=[{"columns": ["n"], "rows": [["1775"]]}]), [[1775]]
    )
    assert ok, detail


def value_wrong_is_rejected():
    ok, detail = run_eval.compare(
        VALUE_Q, answered(tables=[{"columns": ["n"], "rows": [[1837]]}]), [[1775]]
    )
    assert not ok, detail


def value_within_rounding_tolerance():
    ok, _ = run_eval.compare(
        VALUE_Q, answered(tables=[{"columns": ["n"], "rows": [[1775.0001]]}]), [[1775]]
    )
    assert ok


def no_tables_is_rejected():
    """A prose answer with no figures cannot pass: the brief wants the numbers."""
    ok, detail = run_eval.compare(VALUE_Q, answered(answer="About 1775."), [[1775]])
    assert not ok, detail


def not_answered_is_rejected():
    ok, detail = run_eval.compare(VALUE_Q, answered(status="unanswerable",
                                     tables=[{"columns": ["n"], "rows": [[1775]]}]), [[1775]])
    assert not ok, detail


# --------------------------------------------------------------------------------------
# rows comparison - the breakdown questions
# --------------------------------------------------------------------------------------

REF_ROWS = [["SG", "10959", "82.41"], ["MY", "7300", "82.25"]]
REF_ROWS_NUM = [["SG", 10959, 82.41], ["MY", 7300, 82.25]]


def rows_correct_reordered():
    """Group order is not semantic: MY before SG must still pass."""
    ok, detail = run_eval.compare(
        ROWS_Q,
        answered(tables=[{"columns": ["c", "n", "avg"], "rows": [["MY", 7300, 82.25], ["SG", 10959, 82.41]]}]),
        REF_ROWS_NUM,
    )
    assert ok, detail


def rows_missing_group_is_rejected():
    ok, detail = run_eval.compare(
        ROWS_Q, answered(tables=[{"columns": ["c", "n", "avg"], "rows": [["SG", 10959, 82.41]]}]), REF_ROWS_NUM
    )
    assert not ok, detail
    assert "missing" in detail, detail


def rows_wrong_measure_is_rejected():
    """Right labels, wrong measure: the SILENT error class this data punishes."""
    ref = [["SG", 10959, 8.41], ["MY", 7300, 2.25]]   # distinct small measures
    ok, detail = run_eval.compare(
        ROWS_Q,
        answered(tables=[{"columns": ["c", "n", "avg"], "rows": [["SG", 10959, 899.0],
                                                                 ["MY", 7300, 2.25]]}]),
        ref,
    )
    assert not ok, detail


def rows_count_off_by_one_is_rejected():
    """A count that is off by one is a real error, not rounding noise."""
    ok, detail = run_eval.compare(
        ROWS_Q,
        answered(tables=[{"columns": ["c", "n", "avg"], "rows": [["SG", 10960, 82.41],
                                                                 ["MY", 7300, 82.25]]}]),
        REF_ROWS_NUM,
    )
    assert not ok, detail


def rows_extra_groups_rejected():
    extra = REF_ROWS_NUM + [["XX", 1, 1.0], ["YY", 2, 2.0], ["ZZ", 3, 3.0]]
    ok, detail = run_eval.compare(
        ROWS_Q, answered(tables=[{"columns": ["c", "n", "avg"], "rows": extra}]), REF_ROWS_NUM
    )
    assert not ok, detail


# --------------------------------------------------------------------------------------
# status comparison
# --------------------------------------------------------------------------------------

def status_accepted():
    ok, detail = run_eval.compare(STATUS_Q, {"status": "declined", "answer": "no", "tables": [],
                                             "sql": [], "assumptions": []}, None)
    assert ok, detail


def status_wrong_is_rejected():
    ok, detail = run_eval.compare(STATUS_Q, answered(), None)
    assert not ok, detail


# --------------------------------------------------------------------------------------
# quota detection: a provider outage is not a wrong answer
# --------------------------------------------------------------------------------------

def quota_exhaustion_detected():
    a = {"status": "unanswerable",
         "answer": "The language model is not available: Rate limit exceeded: free-models-per-day",
         "assumptions": []}
    assert run_eval.is_quota_failure(a)


def auth_failure_is_not_quota():
    a = {"status": "unanswerable",
         "answer": "The language model is not available: HTTP 401 Authentication failed",
         "assumptions": []}
    assert not run_eval.is_quota_failure(a)


def honest_unanswerable_is_not_quota():
    """A genuine 'the data cannot answer this' must not be mistaken for an outage."""
    a = {"status": "unanswerable", "answer": "There is no date-of-birth column.", "assumptions": []}
    assert not run_eval.is_quota_failure(a)


def a_real_answer_is_never_quota():
    assert not run_eval.is_quota_failure(answered(answer="1775"))
    assert not run_eval.is_quota_failure(None)


check("value: correct number passes", value_correct)
check("value: number as text passes", value_correct_even_if_formatted_as_text)
check("value: wrong number fails", value_wrong_is_rejected)
check("value: rounding passes", value_within_rounding_tolerance)
check("value: prose with no table fails", no_tables_is_rejected)
check("value: non-answered status fails", not_answered_is_rejected)
check("rows: reordered groups pass", rows_correct_reordered)
check("rows: missing group fails", rows_missing_group_is_rejected)
check("rows: wrong measure fails", rows_wrong_measure_is_rejected)
check("rows: count off by one fails", rows_count_off_by_one_is_rejected)
def rows_label_in_any_column_passes():
    """The group key may be any column: 'top providers' answered with names must not fail
    because the reference lists provider_id first."""
    ref = [[0, "Unknown", 1251619.17], [1, "Harbour Family Clinic 1", 182987.65]]
    ok, detail = run_eval.compare(
        ROWS_Q,
        answered(tables=[{"columns": ["provider_name", "provider_id", "total_sgd"],
                          "rows": [["Unknown", 0, 1251619.17],
                                   ["Harbour Family Clinic 1", 1, 182987.65]]}]),
        ref,
    )
    assert ok, detail


def rows_dropping_the_key_column_still_fails():
    """If the key column is absent entirely, the groups cannot be aligned - that is a real failure."""
    ref = [[0, "Unknown", 1251619.17], [1, "Harbour Family Clinic 1", 182987.65]]
    ok, detail = run_eval.compare(
        ROWS_Q,
        answered(tables=[{"columns": ["provider_name", "total_sgd"],
                          "rows": [["Unknown", 1251619.17],
                                   ["Harbour Family Clinic 1", 182987.65]]}]),
        ref,
    )
    assert not ok, detail


check("rows: extra groups fail", rows_extra_groups_rejected)
check("rows: label in any column passes", rows_label_in_any_column_passes)
check("rows: dropping the key column fails", rows_dropping_the_key_column_still_fails)
check("status: accepted status passes", status_accepted)
check("status: wrong status fails", status_wrong_is_rejected)
check("quota: exhaustion detected", quota_exhaustion_detected)
check("quota: auth failure not treated as quota", auth_failure_is_not_quota)
check("quota: honest unanswerable not treated as quota", honest_unanswerable_is_not_quota)
check("quota: a real answer is never quota", a_real_answer_is_never_quota)


# --------------------------------------------------------------------------------------
# The summary file the brief asks for
# --------------------------------------------------------------------------------------

def summary_shape():
    import tempfile
    from types import SimpleNamespace

    out = Path(tempfile.mkdtemp()) / "s.json"
    args = SimpleNamespace(out=str(out))
    results = [{"id": "Q1", "passed": True, "detail": ""},
               {"id": "Q2", "passed": False, "detail": ""}]
    run_eval._write(args, "m", "2026-11-30", results, results, 0.0)
    d = json.loads(out.read_text())
    assert d["questions"] == 2 and d["passed"] == 1, d
    assert isinstance(d["questions"], int) and isinstance(d["passed"], int), d


check("eval_summary.json has integer questions/passed", summary_shape)


# --------------------------------------------------------------------------------------
# Contract 7.1: every reported figure must be in `tables`, even when the model forgot
# --------------------------------------------------------------------------------------

def normalise_fills_missing_tables():
    """An `answered` reply that lists figures in prose but leaves `tables` empty is unscoreable.

    The grader only reads `tables`, so the figures have to be published there. The repair uses
    the agent's own query output - never a recomputation - and a wrong figure stays wrong.
    """
    import run_agent

    results = [{"columns": ["month", "total_sgd"],
                "rows": [["2025-11", 198640.92], ["2025-12", 208490.48]],
                "sql": "SELECT month, total_sgd FROM t"}]
    result = {"status": "answered",
              "answer": "November was 198,640.92 and December was 208,490.48.",
              "tables": [],
              "sql": ["SELECT month, total_sgd FROM t"],
              "assumptions": []}
    out = run_agent.normalise(result, results, "q", "2026-11-30")
    assert out["tables"] and out["tables"][0]["rows"], out["tables"]
    assert out["tables"][0]["rows"] == results[0]["rows"], out["tables"]
    assert any("shown unedited" in a for a in out["assumptions"]), out["assumptions"]


def normalise_leaves_a_real_table_alone():
    """When the model already supplied its figures, nothing is substituted."""
    import run_agent

    results = [{"columns": ["n"], "rows": [[7]], "sql": "SELECT 7 AS n"},
               {"columns": ["m"], "rows": [[9]], "sql": "SELECT 9 AS m"}]
    result = {"status": "answered", "answer": "There are 7.", "tables": [{"columns": ["n"], "rows": [[7]]}],
              "sql": ["SELECT 7 AS n"], "assumptions": []}
    out = run_agent.normalise(result, results, "q", "2026-11-30")
    assert out["tables"] == [{"columns": ["n"], "rows": [[7]]}], out["tables"]


def normalise_does_not_invent_a_table_without_results():
    """No query ran, so there is nothing to publish - the answer must not gain a table."""
    import run_agent

    result = {"status": "answered", "answer": "Nothing was queried.", "tables": [], "sql": [],
              "assumptions": []}
    out = run_agent.normalise(result, [], "q", "2026-11-30")
    assert out["tables"] == [], out["tables"]


def backfill_still_scores_a_wrong_answer_wrong():
    """The repair must not turn a wrong answer into a pass."""
    import run_agent

    results = [{"columns": ["month", "total_sgd"], "rows": [["2025-11", 198640.92]],
                "sql": "SELECT month, total_sgd FROM t"}]
    result = {"status": "answered", "answer": "November was 198,640.92.", "tables": [],
              "sql": ["SELECT month, total_sgd FROM t"], "assumptions": []}
    out = run_agent.normalise(result, results, "q", "2026-11-30")
    ok, _ = run_eval.compare(ROWS_Q, out, [[0, "Unknown", 1251619.17]])
    assert not ok, "a back-filled wrong answer must not pass"


check("contract 7.1: missing tables back-filled from the query",
      normalise_fills_missing_tables)
check("contract 7.1: an existing table is never replaced", normalise_leaves_a_real_table_alone)
check("contract 7.1: nothing invented when no query ran",
      normalise_does_not_invent_a_table_without_results)
check("contract 7.1: back-filling cannot rescue a wrong answer",
      backfill_still_scores_a_wrong_answer_wrong)


print()
if FAILED:
    print(f"{len(FAILED)} FAILED, {len(PASSED)} passed")
    for f in FAILED:
        print(f"  - {f}")
    sys.exit(1)
print(f"all {len(PASSED)} eval-harness checks passed")
