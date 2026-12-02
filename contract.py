"""Small helpers for the submission contract (brief, section 7).

Taken from the starter kit and kept deliberately thin, so the contract plumbing
is identical to what the graders expect.
"""
import datetime as dt
import decimal
import json
import os
import sys


def db_path() -> str:
    """The grader sets CLAIMS_DB. The fallback is only for running locally."""
    return os.environ.get("CLAIMS_DB", "claims.duckdb")


def to_json(obj) -> str:
    """json.dumps for the contract: Decimal -> JSON number, dates/times -> ISO strings."""
    return json.dumps(obj, default=_plain)


def _plain(x):
    if isinstance(x, decimal.Decimal):
        return float(x)
    if isinstance(x, (dt.date, dt.datetime, dt.time)):
        return x.isoformat()
    return str(x)


def trace(kind: str, **fields) -> None:
    """Append one event to the trace file (brief 7.3).

    kind is "tool_call" or "tool_result".
    """
    path = os.environ.get("TRACE_FILE")
    if not path:
        return
    try:
        with open(path, "a") as f:
            f.write(to_json({"type": kind, **fields}) + "\n")
    except OSError:
        pass  # tracing must never break a run


def log(*args) -> None:
    """Print to stderr. stdout is reserved for the single JSON object."""
    print(*args, file=sys.stderr, flush=True)
