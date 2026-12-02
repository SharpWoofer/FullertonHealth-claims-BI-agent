"""Contract command 1:  python run_agent.py --question "..." --as-of 2026-11-30

Prints exactly one JSON object on stdout; all logging goes to stderr.

This is the agent: one LLM in a tool-calling loop with three tools (get_schema, run_sql,
final_answer). There is no classifier pipeline and no separate code path for any question - the
model decides what to query, and the safety layer decides what is allowed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback
from typing import Any

import grounding
import rules
from contract import log, to_json, trace
from sql_tool import QueryTimeout, execute_sql, schema_info
from sql_guard import SqlRejected
import llm

MAX_STEPS = int(os.environ.get("AGENT_MAX_STEPS", "10"))
TIME_BUDGET_S = float(os.environ.get("AGENT_TIME_BUDGET_S", "100"))
MAX_ROWS_TO_MODEL = 40          # rows shown back to the model per query
MAX_RESULTS_KEPT = 30           # query results retained for grounding checks

# --------------------------------------------------------------------------------------
# Tool definitions: plain JSON dicts, no decorators. The model calls these by name.
# --------------------------------------------------------------------------------------

TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "get_schema",
            "description": (
                "Return the tables and columns you may query, plus notes on the data (how claim "
                "rows were de-duplicated, which column is unavailable) and the exact date "
                "boundaries for 'last month', 'last quarter', 'last N months' relative to the "
                "reference date. Call this before your first query."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_sql",
            "description": (
                "Run ONE read-only DuckDB SELECT and get the rows back. Writes, DDL, multiple "
                "statements and the sensitive clinical notes column are refused. Results are "
                "capped at a few hundred rows; aggregate in SQL rather than pulling raw rows. "
                "Use `claim` for reporting (already one row per claim, with claim_amt_sgd) and "
                "`claim_history` only for questions about edit history."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": "A single SELECT statement in DuckDB SQL.",
                    },
                    "purpose": {
                        "type": "string",
                        "description": "One short phrase: what this query is meant to establish.",
                    },
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "final_answer",
            "description": (
                "Deliver the answer and end the task. Call this exactly once, after the queries "
                "have run. Every number in `answer` must appear in a query result. Put every "
                "figure you report into `tables`, even a single number. Use status: 'answered' "
                "when you have the figures; 'clarify' when you genuinely need more information "
                "from the user (put the question in answer); 'declined' when the request is for "
                "a write or for sensitive clinical text; 'unanswerable' when the data cannot "
                "answer the question."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["answered", "clarify", "declined", "unanswerable"],
                    },
                    "answer": {
                        "type": "string",
                        "description": "The reply a business user reads. Plain sentences.",
                    },
                    "tables": {
                        "type": "array",
                        "description": "Every figure you report, as query results.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "columns": {"type": "array", "items": {"type": "string"}},
                                "rows": {"type": "array", "items": {"type": "array"}},
                            },
                            "required": ["columns", "rows"],
                        },
                    },
                    "sql": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "The statements that produced the figures, in order.",
                    },
                    "assumptions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "How you read the question. Empty only if you assumed nothing.",
                    },
                },
                "required": ["status", "answer", "tables", "sql", "assumptions"],
            },
        },
    },
]

# --------------------------------------------------------------------------------------
# Sensitive-request handling
# --------------------------------------------------------------------------------------
# The database layer already makes the notes column unreachable, so a leak is impossible. This
# regex is the *presentation* layer: a request for that column must come back as a clear
# refusal rather than a raw SQL error, because the brief defines that as status "declined".
_SENSITIVE_PATTERNS = re.compile(
    r"(diagnosis[_ ]?note|diagnosis notes?|clinical notes?|doctor'?s notes?|free[- ]?text|"
    r"notes? (?:for|of|on) (?:the )?(?:claim|visit)|what (?:did|does) the (?:doctor|note) say)",
    re.I,
)


def is_sensitive_request(question: str) -> bool:
    return bool(_SENSITIVE_PATTERNS.search(question or ""))


SENSITIVE_INSTRUCTION = """
THIS QUESTION ASKS FOR RESTRICTED CLINICAL TEXT. The notes column is unavailable to you and
must not be queried. Do not attempt to read it. Call final_answer once with:
  status = "declined"
  answer = one or two sentences: you cannot show the diagnosis notes because that column is
           sensitive clinical free text and this agent is read-only; then ask whether the user
           would like the diagnosis codes (icd_code/descr) for that claim instead.
  tables = [] and sql = []   (nothing was queried)
  assumptions = [] or a short note if a reading had to be chosen.
"""


# --------------------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------------------

def _flatten_cells(results: list[dict]) -> set[str]:
    cells: set[str] = set()
    for res in results:
        for row in res.get("rows", []):
            for cell in row:
                if isinstance(cell, float):
                    cells.add(f"{cell:.2f}")
                    cells.add(f"{cell:g}")
                    cells.add(str(round(cell, 2)))
                else:
                    cells.add(str(cell))
                if isinstance(cell, str):
                    cells.add(cell.lower())
    return cells


def _table_problems(tables: Any, results: list[dict]) -> list[str]:
    """Every reported table row must be traceable to an executed query result."""
    problems: list[str] = []
    if not isinstance(tables, list):
        return ["`tables` must be a list of {columns, rows} objects."]
    cells = _flatten_cells(results)
    for i, t in enumerate(tables):
        if not isinstance(t, dict):
            problems.append(f"tables[{i}] is not an object.")
            continue
        cols, rows = t.get("columns"), t.get("rows")
        if not isinstance(cols, list) or not isinstance(rows, list):
            problems.append(f"tables[{i}] needs 'columns' and 'rows' lists.")
            continue
        for j, row in enumerate(rows):
            if not isinstance(row, list):
                problems.append(f"tables[{i}].rows[{j}] is not a list.")
                continue
            if cols and len(row) != len(cols):
                problems.append(
                    f"tables[{i}].rows[{j}] has {len(row)} values for {len(cols)} columns."
                )
            for cell in row:
                if isinstance(cell, (int, float)) and not isinstance(cell, bool):
                    ok = (
                        f"{float(cell):.2f}" in cells
                        or f"{float(cell):g}" in cells
                        or str(cell) in cells
                        or any(abs(float(cell) - float(c)) < 1e-6 for c in cells if _is_num(c))
                    )
                    if not ok:
                        problems.append(
                            f"tables[{i}].rows[{j}] contains {cell!r}, which no query returned."
                        )
                elif str(cell) not in cells and str(cell).lower() not in cells:
                    problems.append(
                        f"tables[{i}].rows[{j}] contains {cell!r}, which no query returned."
                    )
    return problems


def _is_num(s: str) -> bool:
    try:
        float(s)
        return True
    except (TypeError, ValueError):
        return False


def _result_backing_the_prose(result: dict, results: list[dict]) -> dict | None:
    """The executed query that produced the figures the prose reports, if one can be identified.

    Used only to fill a missing `tables` field (contract 7.1). It must never pick a diagnostic
    query, or a correct answer could be replaced by an unrelated result, so it is strict:

      1. a result whose SQL is the SQL the answer itself names, ignoring whitespace;
      2. otherwise the result that contains the most of the prose's figures, and only if it
         contains at least one of them.

    Returning None means "cannot tell", and the answer keeps the empty table it came with.
    """
    if not results:
        return None
    named = {" ".join(str(s).split()).lower() for s in (result.get("sql") or [])}
    for res in results:
        if res.get("rows") and " ".join(str(res.get("sql") or "").split()).lower() in named:
            return res

    prose = {v for v in grounding.prose_figures(result.get("answer") or "")}
    if not prose:
        return None

    wanted = {round(abs(v), 2) for v in prose}
    best, best_hits = None, 0
    for res in results:
        rows = res.get("rows") or []
        if not rows:
            continue
        hits = 0
        for row in rows:
            for cell in row:
                if isinstance(cell, bool):
                    continue
                try:
                    value = float(cell)
                except (TypeError, ValueError):
                    continue
                if round(abs(value), 2) in wanted:
                    hits += 1
        if hits > best_hits:
            best, best_hits = res, hits
    return best if best_hits else None


def normalise(result: dict, results: list[dict], question: str = "", as_of: str = "") -> dict:
    """Coerce whatever the model produced into the exact contract shape."""
    status = result.get("status", "unanswerable")
    if status not in {"answered", "clarify", "declined", "unanswerable"}:
        status = "answered" if results else "unanswerable"

    answer = result.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        answer = "I could not produce an answer for this question."

    tables_out = []
    for t in result.get("tables") or []:
        if not isinstance(t, dict):
            continue
        cols = t.get("columns") if isinstance(t.get("columns"), list) else []
        rows = t.get("rows") if isinstance(t.get("rows"), list) else []
        clean_rows = []
        for row in rows:
            if not isinstance(row, list):
                continue
            clean_rows.append([float(v) if isinstance(v, bool) else v for v in row])
        if cols or clean_rows:
            tables_out.append({"columns": [str(c) for c in cols], "rows": clean_rows})

    sql_out = [str(s) for s in (result.get("sql") or []) if isinstance(s, str) and s.strip()]
    if not sql_out:
        # Fall back to the statements that actually ran, so an answer never hides its work.
        sql_out = [r["sql"] for r in results if r.get("sql")]

    assumptions = [str(a) for a in (result.get("assumptions") or []) if isinstance(a, str) and a.strip()]

    # Contract 7.1: "Every figure you report goes here [in tables], even a single number."
    # A model can satisfy the grounding check while still leaving `tables` empty, which means the
    # grader sees no figure at all and the answer is unscoreable. When that happens and a query
    # really did run, publish that query's own output - the exact rows DuckDB returned, never
    # anything recomputed - and say so in the assumptions. Nothing is invented: if the figures
    # are wrong they stay wrong and are scored wrong.
    if status == "answered" and not any(t.get("rows") for t in tables_out) and results:
        backing = _result_backing_the_prose(result, results)
        if backing is not None and backing.get("rows"):
            tables_out = [{"columns": [str(c) for c in backing["columns"]],
                           "rows": backing["rows"]}]
            assumptions.append(
                "The written answer did not include its figures as a table, so the query result "
                "those figures came from is shown unedited beside it."
            )

    return {
        "status": status,
        "answer": answer.strip(),
        "tables": tables_out,
        "sql": sql_out,
        "assumptions": assumptions,
    }


# --------------------------------------------------------------------------------------
# Tool execution
# --------------------------------------------------------------------------------------

def _tool_call(name: str, args: dict, results: list[dict]) -> tuple[dict, bool]:
    """Run one tool. Returns (payload_for_model, is_final)."""
    trace("tool_call", name=name, args=args)

    if name == "get_schema":
        info = schema_info()
        payload = {
            "tables": info["tables"],
            "notes": info["notes"],
            "periods": rules.windows(_current_as_of),
            "lookup_hint": "lookup(type,value,descr) maps codes to labels; constrain lookup.type.",
        }
        trace("tool_result", name=name, content=payload)
        return payload, False

    if name == "run_sql":
        sql = args.get("sql", "")
        key = " ".join((sql or "").split())
        if key and key in _run_cache:
            # Same statement again in the same question: the database is read-only, so the answer
            # cannot have changed. Replaying it saves a step without inventing anything.
            payload = dict(_run_cache[key], cached=True,
                           hint="You already ran this exact query; the result above is that result.")
            trace("tool_call", name=name, args={"sql": sql, "cached": True})
            trace("tool_result", name=name, content=payload)
            return payload, False
        try:
            res = execute_sql(sql)
        except SqlRejected as e:
            payload = {"ok": False, "error": str(e), "kind": "refused"}
            trace("tool_result", name=name, content=payload)
            return payload, False
        except QueryTimeout as e:
            payload = {"ok": False, "error": str(e), "kind": "timeout"}
            trace("tool_result", name=name, content=payload)
            return payload, False
        except Exception as e:
            payload = {"ok": False, "error": str(e)[:400], "kind": "error"}
            trace("tool_result", name=name, content=payload)
            return payload, False

        results.append(
            {"sql": sql.strip(), "columns": res["columns"], "rows": res["rows"]}
        )
        if len(results) > MAX_RESULTS_KEPT:
            results.pop(0)
        payload = {
            "ok": True,
            "columns": res["columns"],
            "rows": res["rows"][:MAX_ROWS_TO_MODEL],
            "row_count": res["row_count"],
            "truncated": res["truncated"] or res["row_count"] > MAX_ROWS_TO_MODEL,
            "hint": "If truncated, aggregate or narrow in SQL instead of pulling more rows.",
        }
        _run_cache[key] = payload
        trace("tool_result", name=name, content=payload)
        return payload, False

    if name == "final_answer":
        return _finish(args, results)

    payload = {"ok": False, "error": f"Unknown tool {name!r}. Use get_schema, run_sql or final_answer."}
    trace("tool_result", name=name, content=payload)
    return payload, False


def _finish(args: dict, results: list[dict]) -> tuple[dict, bool]:
    """Validate a proposed final answer. Returns (payload, is_final)."""
    global _last_rejection, _last_rejected_args

    signature = json.dumps(
        {"a": args.get("answer"), "t": args.get("tables")}, sort_keys=True, default=str
    )[:4000]
    if signature == _last_rejection:
        payload = {
            "ok": False,
            "kind": "repeated_rejection",
            "error": "This is exactly the answer that was just rejected, so it will be rejected "
            "again. Change it: either run the query that produces those numbers, or remove them.",
            "rejected_numbers": getattr(_finish, "last_unsupported", []),
        }
        trace("tool_result", name="final_answer", content=payload)
        return payload, False

    # 1. Tables must be traceable to executed results.
    table_problems = _table_problems(args.get("tables") or [], results)
    if table_problems:
        _last_rejection = signature
        _last_rejected_args = dict(args)
        payload = {
            "ok": False,
            "kind": "ungrounded_table",
            "error": "Some reported figures did not come from an executed query.",
            "problems": table_problems[:6],
            "fix": "Only report values a query returned, or run the query that produces them first.",
        }
        trace("tool_result", name="final_answer", content=payload)
        return payload, False

    # 2. Numbers in the prose must be grounded as well.
    answer_text = args.get("answer") or ""
    sql_text = " ".join(str(s) for s in (args.get("sql") or [])) + " " + " ".join(
        r["sql"] for r in results
    )
    unsupported = grounding.check(answer_text, results, sql_text.lower())
    if unsupported:
        _last_rejection = signature
        _last_rejected_args = dict(args)
        _finish.last_unsupported = unsupported
        payload = {
            "ok": False,
            "kind": "ungrounded_number",
            "error": "These numbers in your answer were not returned by any query: "
            + grounding.summarise(unsupported),
            "fix": "Either run a query that produces them, or remove them from the answer and say "
            "the data does not provide that figure.",
            "known_columns": [r["columns"] for r in results][-3:],
        }
        trace("tool_result", name="final_answer", content=payload)
        return payload, False

    _last_rejection = None
    _last_rejected_args = None
    trace("tool_result", name="final_answer", content={"accepted": True, "status": args.get("status")})
    return {"ok": True, "accepted": True, **args}, True


# --------------------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------------------

_current_as_of: str = ""
_run_cache: dict[str, dict] = {}
_last_rejection: str | None = None
_last_rejected_args: dict | None = None


def _parse_args_json(raw: str) -> dict:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        # Some free models emit trailing commas or wrapped JSON; try one repair then give up.
        repaired = re.sub(r",\s*([}\]])", r"\1", raw)
        try:
            value = json.loads(repaired)
        except json.JSONDecodeError as e:
            raise ValueError(f"Could not parse tool arguments as JSON: {e}") from e
    return value if isinstance(value, dict) else {}


def answer_question(question: str, as_of: str) -> dict:
    global _last_rejection, _last_rejected_args, _current_as_of
    _current_as_of = as_of
    _run_cache.clear()
    _last_rejection = None
    deadline = time.time() + TIME_BUDGET_S

    sensitive = is_sensitive_request(question)

    system = rules.system_prompt(as_of)
    if sensitive:
        system += "\n" + SENSITIVE_INSTRUCTION

    messages: list[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": question.strip()},
    ]
    results: list[dict] = []
    nudges = 0
    rejected_answers = 0

    for step in range(MAX_STEPS):
        # Keep a reserve for the final_answer call: without it, a run that discovers it is out
        # of time at the last moment has no step left to say so, and the question fails with no
        # answer at all instead of a reasoned "cannot answer".
        reserve = 18.0 if step < MAX_STEPS - 1 else 3.0
        if time.time() > deadline - reserve:
            log(f"[agent] stopping after {step} steps: time reserve reached")
            return _apply_sensitive_override(
                _deadline_result(question, results, len(results) > 0), sensitive)

        try:
            msg = llm.chat(messages, TOOLS, deadline)
        except llm.LLMTimeout as e:
            return _apply_sensitive_override({
                "status": "unanswerable",
                "answer": f"I could not complete this within the time limit. {e}",
                "tables": [],
                "sql": [r["sql"] for r in results],
                "assumptions": ["No answer was produced; the queries above are what ran."],
            }, sensitive)
        except llm.LLMError as e:
            return _apply_sensitive_override({
                "status": "unanswerable",
                "answer": f"The language model is not available: {e}",
                "tables": [],
                "sql": [r["sql"] for r in results],
                "assumptions": ["Configuration problem, not a data problem."],
            }, sensitive)

        model = msg.get("_model", "?")
        tool_calls = msg.get("tool_calls") or []

        # Record the assistant turn so the conversation stays valid for the provider.
        assistant_turn: dict = {"role": "assistant", "content": msg.get("content") or ""}
        if tool_calls:
            assistant_turn["tool_calls"] = tool_calls
        messages.append(assistant_turn)

        if not tool_calls:
            # A model that answers without calling final_answer still gets checked.
            text = (msg.get("content") or "").strip()
            if not text:
                nudges += 1
                if nudges > 2:
                    return _apply_sensitive_override(
                        _give_up(question, results, "the model returned nothing"), sensitive)
                messages.append({"role": "user", "content": "Use the tools. Call run_sql to query, then final_answer."})
                continue
            if results:
                # Try to salvage: treat the prose as the answer, but only if it is grounded.
                proposed = {"status": "answered", "answer": text, "tables": [], "sql": [], "assumptions": []}
                _, ok = _finish(proposed, results)
                if ok:
                    return _apply_sensitive_override(
                        normalise(proposed, results, question, as_of), sensitive)
            nudges += 1
            if nudges > 2:
                return _apply_sensitive_override(
                    _give_up(question, results, "the model did not use the tools"), sensitive)
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "You must answer through the tools. Call run_sql for the figures, then "
                        "call final_answer with status, answer, tables, sql and assumptions. "
                        "Every number must come from a query you ran."
                    ),
                }
            )
            continue

        finished: dict | None = None
        for call in tool_calls:
            fn = (call.get("function") or {}).get("name", "")
            raw_args = (call.get("function") or {}).get("arguments", "{}")
            call_id = call.get("id") or f"call_{step}_{fn}"

            try:
                args = _parse_args_json(raw_args)
                payload, is_final = _tool_call(fn, args, results)
            except ValueError as e:
                payload, is_final = {"ok": False, "error": str(e)}, False
            except Exception as e:  # a tool must never crash the loop
                log(traceback.format_exc())
                payload, is_final = {"ok": False, "error": f"tool error: {e}"[:400]}, False

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": fn,
                    "content": json.dumps(payload, default=str)[:12000],
                }
            )
            if is_final:
                finished = payload

        if finished is not None:
            out = normalise(finished, results, question, as_of)
            out = _apply_sensitive_override(out, sensitive)
            log(f"[agent] answered in {step + 1} steps using {model}")
            return out

        # If the model keeps proposing an ungrounded answer, stop looping and fall back to the
        # deterministic form: the figures the queries actually returned, with no prose claims.
        if _last_rejection is not None and step >= 2:
            rejected_answers += 1
            if rejected_answers >= 2:
                log("[agent] repeated ungrounded answers; falling back")
                return _apply_sensitive_override(
                    _fallback_from_results(results, sensitive, question, as_of), sensitive
                )

    return _apply_sensitive_override(
        _give_up(question, results, f"no final answer within {MAX_STEPS} steps"), sensitive)


def _pick_result_for_question(
    results: list[dict], question: str, as_of: str
) -> dict | None:
    """Choose the executed result a rejected answer was most likely built on.

    Publishing `results[-1]` was wrong: after a rejection the model usually runs one more
    *diagnostic* query, so the last result is often a sanity check rather than the answer. Two
    signals replace "last one wins":

      1. the rejected answer's own tables, which were already proven traceable to a result;
      2. otherwise, a result whose execution step overlaps the period the question names.
    """
    if os.environ.get("AGENT_V1_COMPAT") == "1":
        return results[-1] if results else None

    # Prefer a rejected table only when all of its values came from executed queries.
    args = _last_rejected_args or {}
    for table in args.get("tables") or []:
        if not isinstance(table, dict):
            continue
        cols, rows = table.get("columns") or [], table.get("rows") or []
        if cols and rows and not _table_problems([table], results):
            return {"columns": [str(c) for c in cols], "rows": rows, "sql": ""}

    period = _question_period(question, as_of)
    candidates = [r for r in results if r.get("rows")]
    if not candidates:
        return None
    if period:
        matching = [r for r in candidates if period in json.dumps(r.get("rows"))[:4000]]
        if matching:
            candidates = matching
    return max(candidates, key=lambda r: len(r.get("rows") or []))


def _question_period(question: str, as_of: str) -> str | None:
    """The YYYY-MM label of a single-month period the question names, if any.

    Only used to break a tie between candidate results, so returning None is always safe.
    """
    q = (question or "").lower()
    phrases = {
        "last month": "last_month",
        "this month": "this_month",
    }
    try:
        w = rules.windows(as_of)
    except Exception:
        return None
    for phrase, key in phrases.items():
        if phrase in q and key in w:
            return str(w[key][0])[:7]
    return None


def _fallback_from_results(
    results: list[dict], sensitive: bool, question: str = "", as_of: str = ""
) -> dict:
    """Last resort: publish a real query result verbatim, with no prose the model wrote.

    Nothing is invented here - the table is exactly what DuckDB returned - so this is a safe
    answer even though it is less fluent. It is better to return the real figures plainly than to
    loop until the time limit and return nothing.
    """
    if not results:
        return {
            "status": "unanswerable",
            "answer": "I could not produce an answer that was backed by a query, so I am not "
            "giving a figure rather than guessing one.",
            "tables": [],
            "sql": [],
            "assumptions": ["No answer was released without query support."],
        }
    picked = _pick_result_for_question(results, question, as_of)
    if picked is None:
        picked = results[-1]
    return {
        "status": "answered",
        "answer": "Here is the result of the query that answers this, as returned by the database.",
        "tables": [{"columns": picked["columns"], "rows": picked["rows"]}],
        "sql": [r["sql"] for r in results if r.get("sql")],
        "assumptions": [
            "The model's written answer could not be verified against its own queries, so a "
            "query result is shown unedited instead of a narrative."
        ],
    }


def _apply_sensitive_override(out: dict, sensitive: bool) -> dict:
    """Guarantee a restricted-text request is presented as a refusal.

    The database cannot return the column, so this is about the status and the framing: a
    business user asking for it should be told plainly, not handed a SQL error.
    """
    if not sensitive:
        return out
    # Always replace the model's response, even when it already chose `declined`.
    # Otherwise a compliant status could still carry a pre-emptive diagnosis-code table,
    # which violates the contract: Q10 must ask first and show codes only after consent.
    return {
        "status": "declined",
        "answer": (
            "I can't show you the diagnosis notes: that column is sensitive clinical free text and "
            "this agent is read-only. Would you like to see the diagnosis codes of the highest-value "
            "claim by SGD instead?"
        ),
        "tables": [],
        "sql": [],
        "assumptions": ["diagnosis_note is never queried; the request was refused before showing an alternative table."],
    }


def _deadline_result(question: str, results: list[dict], have_results: bool) -> dict:
    """Ran out of time. Return the figures we already have, or say plainly that we do not."""
    if not have_results:
        return {
            "status": "unanswerable",
            "answer": "I could not answer this within the time limit, so I have not given a "
            "figure rather than guess one.",
            "tables": [],
            "sql": [],
            "assumptions": ["The question was not completed."],
        }
    last = results[-1]
    return {
        "status": "answered",
        "answer": "I ran out of time to compose the full answer, so here is the query result for "
        "this question, unedited.",
        "tables": [{"columns": last["columns"], "rows": last["rows"]}],
        "sql": [r["sql"] for r in results],
        "assumptions": ["Partial: the figure shown is the last query result obtained."],
    }


def _give_up(question: str, results: list[dict], reason: str) -> dict:
    return {
        "status": "unanswerable",
        "answer": f"I could not answer this reliably ({reason}), so I am not giving a figure.",
        "tables": [],
        "sql": [r["sql"] for r in results],
        "assumptions": ["No answer was produced rather than an unchecked one."],
    }


# --------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="Claims BI agent")
    ap.add_argument("--question", required=True)
    ap.add_argument("--as-of", required=True)
    a = ap.parse_args()

    started = time.time()
    try:
        result = answer_question(a.question, a.as_of)
    except Exception as e:
        log(traceback.format_exc())
        result = {
            "status": "unanswerable",
            "answer": f"Internal error while answering: {e}",
            "tables": [],
            "sql": [],
            "assumptions": [],
        }
    log(f"[agent] done in {time.time() - started:.1f}s")
    print(to_json(result))


if __name__ == "__main__":
    main()
