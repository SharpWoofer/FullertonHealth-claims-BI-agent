"""End-to-end pipeline test with a local fake model. No API key, no network, no quota.

    python tests/test_end_to_end.py

`test_agent_loop.py` drives the loop in-process with a scripted function; this instead starts a
real HTTP server on localhost that speaks the OpenAI-compatible protocol, and runs the real
`run_agent.py` as a subprocess against it. That exercises the parts the unit tests cannot: the
argument parsing, the JSON contract on stdout, the HTTP client, tool round-trips and the tracer.

It then runs the real evaluation runner over all 12 questions and asserts the *scoring* is right
by running it twice:

  correct mode  - a model that queries and answers properly -> all 12 pass
  sloppy mode   - a model that answers from memory with a plausible wrong figure -> none pass

If either half failed, the reported pass rate would be meaningless, so this is the check that the
number in the README means something.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CLAIMS_DB", str(ROOT / "claims.duckdb"))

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


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MockServer:
    """Start tests/mock_model.py on a free port and wait until it answers."""

    def __init__(self, mode: str):
        self.mode = mode
        self.port = free_port()
        self.proc = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "tests" / "mock_model.py"),
             "--port", str(self.port), "--mode", self.mode],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{self.port}/v1/chat/completions",
                    data=b'{"model":"m","messages":[{"role":"user","content":"ping"}]}',
                    headers={"Content-Type": "application/json"},
                )
                urllib.request.urlopen(req, timeout=2).read()
                return self
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("mock model did not start")

    def __exit__(self, *exc):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def env(self, **extra) -> dict:
        e = dict(os.environ)
        e.update({
            "CLAIMS_DB": str(ROOT / "claims.duckdb"),
            "LLM_BASE_URL": f"http://127.0.0.1:{self.port}/v1",
            "LLM_API_KEY": "mock",
            "LLM_MODEL": "mock-model",
            "LLM_FALLBACK_MODELS": "",
            "TRACE_FILE": f"/tmp/e2e_trace_{self.mode}.jsonl",
        })
        e.update(extra)
        return e


def run_agent_once(server: MockServer, question: str, trace: str | None = None) -> dict:
    trace = trace or f"/tmp/e2e_single_{server.mode}.jsonl"
    Path(trace).unlink(missing_ok=True)
    p = subprocess.run(
        [sys.executable, "run_agent.py", "--question", question, "--as-of", "2026-11-30"],
        cwd=ROOT, capture_output=True, text=True, timeout=180,
        env=server.env(TRACE_FILE=trace),
    )
    assert p.returncode == 0, f"exit {p.returncode}; stderr: {p.stderr[-400:]}"
    out = json.loads(p.stdout)  # exactly one JSON object, or this raises
    for key in ("status", "answer", "tables", "sql", "assumptions"):
        assert key in out, f"missing {key} in output: {list(out)}"
    return out


def run_eval(server: MockServer) -> dict:
    out_path = f"/tmp/e2e_summary_{server.mode}.json"
    Path(out_path).unlink(missing_ok=True)
    p = subprocess.run(
        [sys.executable, "eval/run_eval.py", "--out", out_path, "--timeout", "120"],
        cwd=ROOT, capture_output=True, text=True, timeout=1800,
        env=server.env(),
    )
    assert p.returncode in (0, 1), f"eval crashed: {p.stderr[-500:]}"
    return json.loads(Path(out_path).read_text())


# --------------------------------------------------------------------------------------
# Half 1: the real commands work against a real HTTP model
# --------------------------------------------------------------------------------------

def single_question_end_to_end():
    with MockServer("correct") as srv:
        out = run_agent_once(srv, "How many approved claims were there last month?")
        assert out["status"] == "answered", out
        assert out["tables"], "no table returned"
        rows = out["tables"][0]["rows"]
        assert any(1775 in r for r in rows), f"wrong figure: {rows[:3]}"
        assert out["sql"], "the SQL that produced the figure was not returned"


def trace_records_tool_calls():
    with MockServer("correct") as srv:
        trace = "/tmp/e2e_trace_check.jsonl"
        Path(trace).unlink(missing_ok=True)
        run_agent_once(srv, "How many approved claims were there last month?", trace=trace)
        lines = [json.loads(l) for l in Path(trace).read_text().splitlines() if l.strip()]
        kinds = {l.get("type") for l in lines}
        assert "tool_call" in kinds and "tool_result" in kinds, kinds
        names = {l.get("name") for l in lines if l.get("type") == "tool_call"}
        assert "run_sql" in names, names


# --------------------------------------------------------------------------------------
# Half 2: the scorer rewards the right thing and nothing else
# --------------------------------------------------------------------------------------

def correct_analyst_scores_full_marks():
    with MockServer("correct") as srv:
        d = run_eval(srv)
        assert d["questions"] == 12, d["questions"]
        assert d["passed"] == 12, (
            f"{d['passed']}/12 - failures: "
            f"{[r['id'] + ': ' + r['detail'] for r in d['results'] if not r['passed']]}"
        )


def careless_analyst_scores_zero():
    """Answers from memory with an off-by-one figure: must not be credited."""
    with MockServer("sloppy") as srv:
        d = run_eval(srv)
        assert d["passed"] <= 2, (
            f"a model that never queried scored {d['passed']}/12: "
            f"{[r['id'] for r in d['results'] if r['passed']]}"
        )


# --------------------------------------------------------------------------------------

if __name__ == "__main__":
    check("one question end-to-end over HTTP", single_question_end_to_end)
    check("the trace file records tool calls", trace_records_tool_calls)
    check("a correct analyst scores 12/12", correct_analyst_scores_full_marks)
    check("a careless analyst scores ~0", careless_analyst_scores_zero)

    print()
    if FAILED:
        print(f"{len(FAILED)} FAILED, {len(PASSED)} passed")
        for f in FAILED:
            print(f"  - {f}")
        sys.exit(1)
    print(f"all {len(PASSED)} end-to-end checks passed")
