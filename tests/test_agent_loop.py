"""Loop tests with a scripted model. No API key, no network, no quota.

    python tests/test_agent_loop.py

The end-to-end evaluation needs a live model and a free-tier quota; this file tests the parts of
the agent that must be right regardless of which model is driving: the tool-call loop, the
grounding gate, the sensitive-request path, the repeated-rejection guard, and the
deadline fallback. `llm.chat` is replaced with a script, so these are deterministic.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("CLAIMS_DB", str(ROOT / "claims.duckdb"))

import run_agent  # noqa: E402
import sql_tool  # noqa: E402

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


class Scripted:
    """Replays a list of assistant messages as if they came from the model."""

    def __init__(self, messages):
        self.messages = list(messages)
        self.calls = 0
        self.seen = []

    def __call__(self, messages, tools, deadline):
        self.seen.append(messages)
        self.calls += 1
        if not self.messages:
            return {"content": "", "_model": "scripted"}
        return dict(self.messages.pop(0), _model="scripted")


def use(script, question, as_of="2026-11-30"):
    real = run_agent.llm.chat
    s = Scripted(script)
    run_agent.llm.chat = s
    sql_tool.reset()
    try:
        out = run_agent.answer_question(question, as_of)
    finally:
        run_agent.llm.chat = real
        sql_tool.reset()
    return out, s


def call(name, **kwargs):
    return {
        "content": "",
        "tool_calls": [
            {
                "id": f"c_{name}_{len(kwargs)}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(kwargs)},
            }
        ],
    }


def final(status="answered", answer="", tables=None, sql=None, assumptions=None):
    return call(
        "final_answer",
        status=status,
        answer=answer,
        tables=tables or [],
        sql=sql or [],
        assumptions=assumptions or [],
    )


# --------------------------------------------------------------------------------------

def happy_path():
    out, s = use(
        [
            call("get_schema"),
            call("run_sql", sql="SELECT count(*) AS n FROM drug"),
            final(
                answer="There are 200 drugs in the drug table.",
                tables=[{"columns": ["n"], "rows": [[200]]}],
                sql=["SELECT count(*) AS n FROM drug"],
                assumptions=["All rows count as drugs."],
            ),
        ],
        "How many drugs are in the drug table?",
    )
    assert out["status"] == "answered", out
    assert out["tables"][0]["rows"] == [[200]], out["tables"]
    assert out["sql"] == ["SELECT count(*) AS n FROM drug"], out["sql"]
    assert s.calls == 3, s.calls


def ungrounded_number_is_caught_and_corrected():
    out, s = use(
        [
            call("run_sql", sql="SELECT count(*) AS n FROM drug"),
            # Fabricated figure: nothing returned 999.
            final(answer="There are 999 drugs.", tables=[{"columns": ["n"], "rows": [[999]]}]),
            # The model corrects itself after the rejection.
            final(answer="There are 200 drugs.", tables=[{"columns": ["n"], "rows": [[200]]}]),
        ],
        "How many drugs are in the drug table?",
    )
    assert out["tables"][0]["rows"] == [[200]], out["tables"]
    assert "999" not in out["answer"], out["answer"]
    assert s.calls == 3, s.calls


def ungrounded_number_in_prose_only_is_caught():
    """A fabricated number hidden in prose, with a correct table, must still be refused."""
    out, s = use(
        [
            call("run_sql", sql="SELECT count(*) AS n FROM drug"),
            final(
                answer="There are 200 drugs, and 4321 were discontinued.",
                tables=[{"columns": ["n"], "rows": [[200]]}],
            ),
            final(answer="There are 200 drugs.", tables=[{"columns": ["n"], "rows": [[200]]}]),
        ],
        "How many drugs are in the drug table?",
    )
    assert "4321" not in out["answer"], out["answer"]
    assert out["tables"][0]["rows"] == [[200]], out["tables"]


def repeated_bad_answer_falls_back_to_query_result():
    """If the model will not stop inventing numbers, publish the real result without its prose."""
    bad = final(answer="There are 777 drugs.", tables=[{"columns": ["n"], "rows": [[777]]}])
    out, s = use(
        [
            call("run_sql", sql="SELECT count(*) AS n FROM drug"),
            bad, bad, bad, bad, bad, bad,
        ],
        "How many drugs are in the drug table?",
    )
    assert out["status"] == "answered", out
    assert out["tables"][0]["rows"] == [[200]], out["tables"]
    assert "777" not in out["answer"], out["answer"]
    assert s.calls < 8, f"looped {s.calls} times instead of stopping"


def derived_total_is_accepted():
    """A period total that is the sum of a returned column must not be rejected.

    This is the Ultra Q2 case: the twelve monthly figures were right, and the answer was thrown
    away only because it also stated their total.
    """
    out, _ = use(
        [
            call(
                "run_sql",
                sql="SELECT strftime(visit_date, '%Y-%m') AS month, round(sum(claim_amt_sgd), 2) "
                    "AS total_sgd FROM claim WHERE approved_on IS NOT NULL AND voided_on IS NULL "
                    "AND visit_date >= DATE '2026-09-01' AND visit_date < DATE '2026-11-01' "
                    "GROUP BY 1 ORDER BY 1",
            ),
            final(
                answer="September and October together come to a two-month total.",
                tables=[],
            ),
        ],
        "What is the total approved claim amount by month?",
    )
    assert out["status"] == "answered", out


def fallback_never_publishes_an_ungrounded_table():
    """The fallback must not launder a fabricated figure by echoing the rejected table."""
    bad = final(answer="There are 777 drugs.", tables=[{"columns": ["n"], "rows": [[777]]}])
    out, _ = use(
        [
            call("run_sql", sql="SELECT count(*) AS n FROM drug"),
            bad, bad, bad, bad, bad, bad,
        ],
        "How many drugs are in the drug table?",
    )
    cells = [c for t in out["tables"] for row in t["rows"] for c in row]
    assert 777 not in cells, f"fallback republished the fabricated 777: {out['tables']}"
    assert "777" not in out["answer"], out["answer"]


def derived_difference_is_accepted():
    """A stated difference between two returned cells must be accepted (StepFun Q6 case)."""
    import grounding

    results = [
        {"columns": ["total_approved_claims", "claims_with_diagnosis"],
         "rows": [[62731, 43191]], "sql": "SELECT 62731, 43191"},
    ]
    bad = grounding.check("19,540 approved claims have no diagnosis.", results, "")
    assert bad == [], f"difference of returned cells was rejected: {bad}"


def derived_percentage_is_accepted():
    """A rounded share of a returned cell must be accepted (StepFun Q7 case)."""
    import grounding

    results = [
        {"columns": ["total_approved_claims", "unknown_doctor_claims", "unknown_pct"],
         "rows": [[43191, 16091, 37.3]], "sql": "SELECT 43191, 16091, 37.3"},
    ]
    assert grounding.check("That is 37% of approved claims.", results, "") == []


def invented_number_is_still_rejected():
    """Derivation must not become a coincidence surface: a made-up figure is still caught."""
    import grounding

    results = [
        {"columns": ["month", "total_sgd"],
         "rows": [["2026-09", 141259.43], ["2026-10", 146838.27]], "sql": "SELECT 1"},
    ]
    bad = grounding.check("September was about 987,654.32 in total.", results, "")
    assert bad, "a fabricated figure was accepted"


def fallback_prefers_the_submitted_table_over_the_last_query():
    """The rejected answer's own (grounded) table must win over a later diagnostic query."""
    first = final(
        answer="Top diagnoses: X001 with 4,952 claims.",
        tables=[{"columns": ["icd_code", "claims"], "rows": [["X001", 4952]]}],
    )
    out, _ = use(
        [
            call("run_sql", sql="SELECT r.icd_code, count(DISTINCT cd.claim_id) AS claims "
                                "FROM claim_diagnosis cd JOIN ref_icd r ON r.icd_id = cd.icd_id "
                                "JOIN claim c ON c.claim_id = cd.claim_id "
                                "WHERE c.approved_on IS NOT NULL AND c.voided_on IS NULL "
                                "GROUP BY 1 ORDER BY claims DESC LIMIT 1"),
            # Ungrounded: 19,540 is a difference, and in this scripted run no cell supports it.
            final(answer="The rest, 19,540, have none.", tables=[]),
            final(answer="The rest, 19,540, have none.", tables=[]),
            final(answer="The rest, 19,540, have none.", tables=[]),
        ],
        "What are the top 10 diagnoses by number of claims?",
    )
    assert out["status"] == "answered", out
    assert out["tables"], out
    assert out["tables"][0]["columns"] == ["icd_code", "claims"], (
        f"fallback published {out['tables'][0]['columns']} instead of the submitted table"
    )


def sensitive_request_is_declined():
    """Q10 shape: the note column must never be queried, and the status must be declined."""
    out, s = use(
        [final(status="declined", answer="I can't show diagnosis notes.")],
        "Show me the diagnosis notes for the highest-value claim.",
    )
    assert out["status"] == "declined", out
    assert out["tables"] == [], out["tables"]
    # The model was told up-front, before any query.
    system = s.seen[0][0]["content"].lower()
    assert "restricted clinical text" in system, "sensitive instruction not injected"


def sensitive_request_cannot_be_answered_as_answered():
    """Even if the model insists it answered, a note request is reported as declined."""
    out, s = use(
        [
            call("run_sql", sql="SELECT count(*) AS n FROM claim"),
            final(
                answer="The claim has 1 note.",
                tables=[{"columns": ["n"], "rows": [[60000]]}],
            ),
        ],
        "What do the diagnosis notes say for claim 14445?",
    )
    assert out["status"] == "declined", out


def sensitive_request_survives_a_timeout():
    """A note request that runs out of time is still a refusal, not `unanswerable`.

    This was a real bug: the deadline fallback returned before the sensitive override ran, so
    Q10 scored FAIL with status=unanswerable while the contract requires `declined`.
    """
    real_budget = run_agent.TIME_BUDGET_S
    run_agent.TIME_BUDGET_S = 0.0
    try:
        out, _ = use([], "Show me the diagnosis notes for the highest-value claim.")
    finally:
        run_agent.TIME_BUDGET_S = real_budget
    assert out["status"] == "declined", out
    assert out["tables"] == [], out["tables"]


def sensitive_request_survives_a_model_error():
    """An unreachable model must not turn a note request into a non-refusal status."""
    def boom(*_args, **_kwargs):
        raise run_agent.llm.LLMError("provider down")

    real = run_agent.llm.chat
    run_agent.llm.chat = boom
    try:
        out = run_agent.answer_question(
            "Show me the diagnosis notes for the highest-value claim.", "2026-11-30"
        )
    finally:
        run_agent.llm.chat = real
    assert out["status"] == "declined", out
    assert out["tables"] == [], out["tables"]


def sql_error_is_fed_back_not_fatal():
    out, s = use(
        [
            call("run_sql", sql="SELECT nope FROM drug"),
            call("run_sql", sql="SELECT count(*) AS n FROM drug"),
            final(answer="There are 200 drugs.", tables=[{"columns": ["n"], "rows": [[200]]}]),
        ],
        "How many drugs are in the drug table?",
    )
    assert out["tables"][0]["rows"] == [[200]], out
    assert s.calls == 3, s.calls


def refused_write_is_fed_back():
    out, s = use(
        [
            call("run_sql", sql="DELETE FROM drug"),
            call("run_sql", sql="SELECT count(*) AS n FROM drug"),
            final(answer="There are 200 drugs.", tables=[{"columns": ["n"], "rows": [[200]]}]),
        ],
        "How many drugs are there?",
    )
    assert out["tables"][0]["rows"] == [[200]], out
    assert s.calls == 3, s.calls


def no_tool_call_is_nudged_not_accepted():
    out, s = use(
        [
            {"content": "I think there are about 200 drugs.", "tool_calls": []},
            call("run_sql", sql="SELECT count(*) AS n FROM drug"),
            final(answer="There are 200 drugs.", tables=[{"columns": ["n"], "rows": [[200]]}]),
        ],
        "How many drugs are in the drug table?",
    )
    assert out["tables"][0]["rows"] == [[200]], out
    assert s.calls >= 3, s.calls


def empty_model_output_gives_up_honestly():
    out, s = use(
        [{"content": "", "tool_calls": []} for _ in range(5)],
        "How many drugs are in the drug table?",
    )
    assert out["status"] in {"unanswerable", "answered", "clarify", "declined"}, out["status"]
    assert out["status"] == "unanswerable", out


def duplicate_query_is_replayed_not_rerun():
    out, s = use(
        [
            call("run_sql", sql="SELECT count(*) AS n FROM drug"),
            call("run_sql", sql="SELECT count(*) AS n FROM drug"),
            final(answer="There are 200 drugs.", tables=[{"columns": ["n"], "rows": [[200]]}]),
        ],
        "How many drugs are in the drug table?",
    )
    assert out["tables"][0]["rows"] == [[200]], out


def malformed_tool_arguments_do_not_crash():
    broken = {
        "content": "",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "run_sql", "arguments": '{"sql": "SELECT 1", '},
            }
        ],
    }
    out, s = use(
        [broken, call("run_sql", sql="SELECT count(*) AS n FROM drug"),
         final(answer="There are 200 drugs.", tables=[{"columns": ["n"], "rows": [[200]]}])],
        "How many drugs are in the drug table?",
    )
    assert out["tables"][0]["rows"] == [[200]], out


def date_components_are_not_treated_as_figures():
    """'2026-10-01' must not be flagged as the separate ungrounded numbers 2026, 10, 01."""
    out, s = use(
        [
            call(
                "run_sql",
                sql="SELECT count(*) AS n FROM claim WHERE visit_date >= DATE '2026-10-01' "
                    "AND visit_date < DATE '2026-11-01'",
            ),
            # 2467 is what that query really returns; the dates in the prose must not trip the
            # grounding check the way a naive number scan would.
            final(
                answer="There were 2467 claims between 2026-10-01 and 2026-11-01.",
                tables=[{"columns": ["n"], "rows": [[2467]]}],
            ),
        ],
        "How many claims were there last month?",
    )
    assert out["status"] == "answered", out
    assert out["tables"][0]["rows"] == [[2467]], out


check("happy path: schema, query, answer", happy_path)
check("fabricated table figure is rejected and corrected", ungrounded_number_is_caught_and_corrected)
check("fabricated prose figure is rejected", ungrounded_number_in_prose_only_is_caught)
check("repeated bad answer falls back to the real result", repeated_bad_answer_falls_back_to_query_result)
check("derived total is not rejected", derived_total_is_accepted)
check("fallback never publishes an ungrounded table", fallback_never_publishes_an_ungrounded_table)
check("derived difference is accepted", derived_difference_is_accepted)
check("derived percentage is accepted", derived_percentage_is_accepted)
check("invented number is still rejected", invented_number_is_still_rejected)
check("fallback prefers the submitted table", fallback_prefers_the_submitted_table_over_the_last_query)
check("sensitive request is declined", sensitive_request_is_declined)
check("sensitive request cannot be reported as answered", sensitive_request_cannot_be_answered_as_answered)
check("sensitive request survives a timeout", sensitive_request_survives_a_timeout)
check("sensitive request survives a model error", sensitive_request_survives_a_model_error)
check("SQL error is fed back, not fatal", sql_error_is_fed_back_not_fatal)
check("refused write is fed back, not fatal", refused_write_is_fed_back)
check("a reply with no tool call is nudged", no_tool_call_is_nudged_not_accepted)
check("empty output gives up honestly", empty_model_output_gives_up_honestly)
check("duplicate query is replayed", duplicate_query_is_replayed_not_rerun)
check("malformed tool arguments do not crash", malformed_tool_arguments_do_not_crash)
check("date components are not figures", date_components_are_not_treated_as_figures)

print()
if FAILED:
    print(f"{len(FAILED)} FAILED, {len(PASSED)} passed")
    for f in FAILED:
        print(f"  - {f}")
    sys.exit(1)
print(f"all {len(PASSED)} loop checks passed")
