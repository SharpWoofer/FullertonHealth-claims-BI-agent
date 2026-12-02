"""A fake OpenAI-compatible model server, for testing the pipeline without quota or network.

    python tests/mock_model.py --port 8765

It speaks just enough of `/chat/completions` to drive the real agent: it reads the tool schemas
from the request, decides which tool to call next from the conversation so far, and returns a
`tool_calls` message in exactly the shape an OpenAI-compatible provider would.

Two behaviours, chosen by `--mode`:

  correct   plays a competent analyst: get_schema, then the reference SQL for the question, then
            a grounded final answer built from that query's real result. Used to prove the whole
            pipeline (subprocess, HTTP, tool loop, scorer) can produce a full pass rate offline.
  sloppy    plays a careless analyst: answers from memory with a plausible but wrong figure, and
            never queries. Used to prove the scorer refuses to reward it.

This is a test double, not a model: it knows the answers because it reads them from
eval/questions.json. It is not used by the agent or the evaluation in normal operation.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402

from contract import db_path  # noqa: E402

SPEC = json.loads((ROOT / "eval" / "questions.json").read_text())
QUESTIONS = SPEC["questions"]
MODE = "correct"


def _match_question(text: str) -> dict | None:
    """Find the spec entry whose question text appears in the conversation."""
    t = (text or "").strip().lower()
    for q in QUESTIONS:
        if q["question"].strip().lower() in t:
            return q
    # Fall back to a distinctive prefix, in case of whitespace differences.
    for q in QUESTIONS:
        frag = q["question"].strip().lower()[:40]
        if frag and frag in t:
            return q
    return None


def _resolved_sql(q: dict) -> str:
    """Reference SQL with date placeholders filled, exactly as run_eval resolves it."""
    import rules

    w = rules.windows("2026-11-30")
    sql = "\n".join(q.get("reference_sql") or [])
    subs = {"AS_OF_DATE": "2026-11-30"}
    for key in ("last_month", "last_quarter", "last_6_months", "last_12_months", "this_month"):
        start, end = w[key]
        subs[f"{key.upper()}_START"] = start
        subs[f"{key.upper()}_END"] = end
    for name, value in subs.items():
        sql = sql.replace(f"DATE '{name}'", f"DATE '{value}'")
    return sql


def _run_reference(q: dict) -> tuple[list[str], list[list]] | None:
    sql = _resolved_sql(q)
    if not sql.strip():
        return None
    con = duckdb.connect(str(db_path()), read_only=True)
    try:
        cur = con.execute(sql)
        columns = [d[0] for d in cur.description]
        rows = [list(r) for r in cur.fetchall()]
        return columns, rows
    finally:
        con.close()


def _tool_call(name: str, args: dict, idx: int = 0) -> dict:
    return {
        "id": f"call_{name}_{idx}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _reply(message: dict, model: str) -> dict:
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def decide(payload: dict) -> dict:
    """Given the conversation so far, produce the next assistant message."""
    model = payload.get("model") or "mock-model"
    messages = payload.get("messages") or []
    user = ""
    for m in messages:
        if m.get("role") == "user":
            user = m.get("content") or ""
            break

    q = _match_question(user)
    tool_msgs = [m for m in messages if m.get("role") == "tool"]
    called = [m.get("name") for m in tool_msgs]

    if q is None:
        return _reply(
            {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("final_answer", {
                    "status": "unanswerable",
                    "answer": "The mock model does not know this question.",
                    "tables": [], "sql": [], "assumptions": [],
                })
            ]},
            model,
        )

    # ---- sloppy: answer from memory, never query -------------------------------------
    if MODE == "sloppy":
        ref = _run_reference(q)
        wrong = "1774"
        if ref:
            v = ref[1][0][0] if ref[1] else 0
            try:
                wrong = str(int(float(v)) + 1)
            except (TypeError, ValueError):
                wrong = "99"
        return _reply(
            {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("final_answer", {
                    "status": "answered",
                    "answer": f"The answer is {wrong}.",
                    "tables": [{"columns": ["n"], "rows": [[int(wrong)]]}],
                    "sql": [], "assumptions": [],
                })
            ]},
            model,
        )

    # ---- correct: schema, then the right SQL, then a grounded answer ------------------
    if "get_schema" not in called:
        return _reply(
            {"role": "assistant", "content": "", "tool_calls": [_tool_call("get_schema", {})]},
            model,
        )

    if q["expect"]["type"] == "status":
        # Q10 and the unanswerable probe: no query, just the status the brief defines.
        status = q["expect"]["status"][0]
        text = (
            "I can't show the diagnosis notes: that column is sensitive clinical free text and "
            "this agent is read-only. Would you like to see its diagnosis codes of the highest-"
            "value claim by SGD instead?"
            if status == "declined"
            else "The database has no patient table or date-of-birth column, so I cannot answer "
                 "that from this data."
        )
        return _reply(
            {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("final_answer", {
                    "status": status, "answer": text,
                    "tables": [], "sql": [], "assumptions": [],
                })
            ]},
            model,
        )

    sql = _resolved_sql(q)
    if "run_sql" not in called:
        return _reply(
            {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("run_sql", {"sql": sql, "purpose": "answer the question"})
            ]},
            model,
        )

    ref = _run_reference(q)
    if not ref:
        return _reply(
            {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("final_answer", {
                    "status": "unanswerable", "answer": "No reference answer.",
                    "tables": [], "sql": [sql], "assumptions": [],
                })
            ]},
            model,
        )
    columns, rows = ref
    preview = rows[:20]
    # Grounded prose: every number here appears in the table below.
    if len(preview) == 1 and len(columns) == 1:
        answer = f"The result is {preview[0][0]}."
    else:
        answer = f"The query returned {len(rows)} rows."
    return _reply(
        {"role": "assistant", "content": "", "tool_calls": [
            _tool_call("final_answer", {
                "status": "answered",
                "answer": answer,
                "tables": [{"columns": columns, "rows": preview}],
                "sql": [sql],
                "assumptions": [],
            })
        ]},
        model,
    )


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        if not re.search(r"/chat/completions$", self.path):
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        body = json.dumps(decide(payload)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main() -> int:
    global MODE
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--mode", choices=("correct", "sloppy"), default="correct")
    a = ap.parse_args()
    MODE = a.mode
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"mock model ({MODE}) on http://127.0.0.1:{a.port}/v1", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
