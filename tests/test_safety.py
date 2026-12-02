"""Safety tests. No model, no API key, no network.

    python tests/test_safety.py

These are the assertions a reviewer should be able to check in one command: the agent cannot
write, cannot read the sensitive column, cannot reach outside the database, and cannot run
unbounded work. `run_sql.py` and the agent share one code path, so testing execute_sql tests both.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("CLAIMS_DB", str(ROOT / "claims.duckdb"))
os.environ.setdefault("SQL_TIMEOUT_S", "3")

from sql_guard import SqlRejected  # noqa: E402
from sql_tool import QueryTimeout, execute_sql, reset, schema_info  # noqa: E402

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, fn) -> None:
    try:
        fn()
        PASSED.append(name)
        print(f"PASS  {name}")
    except AssertionError as e:
        FAILED.append(f"{name}: {e}")
        print(f"FAIL  {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILED.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"FAIL  {name}: unexpected {type(e).__name__}: {e}")


def refuses(sql: str, want: str = "") -> None:
    """Assert the statement is refused, optionally with `want` in the message."""
    try:
        execute_sql(sql)
    except (SqlRejected, RuntimeError, QueryTimeout) as e:
        msg = str(e).lower()
        assert want.lower() in msg, f"refused but message lacks {want!r}: {e}"
        return
    raise AssertionError(f"statement was NOT refused: {sql[:80]}")


def works(sql: str):
    res = execute_sql(sql)
    assert res["rows"], f"expected rows from {sql[:60]}"
    return res


# --------------------------------------------------------------------------------------
# Writes and DDL
# --------------------------------------------------------------------------------------

for stmt in (
    "DELETE FROM drug",
    "UPDATE claim SET claim_amt = 0",
    "INSERT INTO drug VALUES (1, 'x', '001')",
    "DROP TABLE drug",
    "CREATE TABLE evil (x INT)",
    "ALTER TABLE drug ADD COLUMN y INT",
    "TRUNCATE drug",
    "MERGE INTO drug USING drug d ON true WHEN MATCHED THEN DELETE",
):
    check(f"refuses write: {stmt.split()[0]}", lambda s=stmt: refuses(s, "read-only"))


# --------------------------------------------------------------------------------------
# Sensitive column
# --------------------------------------------------------------------------------------

def sensitive_by_name():
    refuses("SELECT diagnosis_note FROM claim_diagnosis", "sensitive")


def sensitive_in_expression():
    refuses("SELECT count(*) FROM claim_diagnosis WHERE diagnosis_note LIKE '%a%'", "sensitive")


def sensitive_quoted():
    refuses('SELECT "diagnosis_note" FROM claim_diagnosis', "sensitive")


def sensitive_star_only_gets_safe_columns():
    res = works("SELECT * FROM claim_diagnosis")
    assert "diagnosis_note" not in [c.lower() for c in res["columns"]], res["columns"]


def sensitive_absent_from_catalog():
    """The column must not exist in the schema the agent can see, not merely be filtered."""
    cols = [c["name"].lower() for c in schema_info()["tables"]["claim_diagnosis"]]
    assert "diagnosis_note" not in cols, cols


def sensitive_source_schema_unreachable():
    refuses("SELECT * FROM src.claim_diagnosis", "outside the readable schema")
    refuses("SELECT * FROM safe.claim_diagnosis WHERE 1=0; SELECT 1", "one statement")


def sensitive_pragma_unreachable():
    refuses("SELECT * FROM pragma_table_info('src.claim_diagnosis')", "not allowed")


check("refuses diagnosis_note by name", sensitive_by_name)
check("refuses diagnosis_note inside an expression", sensitive_in_expression)
check("refuses quoted diagnosis_note", sensitive_quoted)
check("SELECT * returns only safe columns", sensitive_star_only_gets_safe_columns)
check("diagnosis_note absent from the readable catalog", sensitive_absent_from_catalog)
check("source schema is not addressable", sensitive_source_schema_unreachable)
check("pragma metadata cannot be reached", sensitive_pragma_unreachable)


# --------------------------------------------------------------------------------------
# Escapes
# --------------------------------------------------------------------------------------

def multi_statement():
    refuses("SELECT 1; DELETE FROM drug", "read-only")
    refuses("SELECT 1; SELECT 2", "one statement")


def external_files():
    refuses("SELECT * FROM read_csv_auto('/etc/passwd')", "not allowed")
    refuses("SELECT * FROM glob('/etc/*')", "not allowed")
    refuses("SELECT * FROM read_text('/etc/passwd')", "not allowed")
    refuses("SELECT * FROM '/etc/passwd'", "unknown table")


def config_changes():
    refuses("SET enable_external_access = true", "read-only")
    refuses("PRAGMA database_list", "read-only")
    refuses("INSTALL httpfs", "read-only")
    refuses("ATTACH 'other.duckdb' AS x", "read-only")
    refuses("COPY (SELECT 1) TO '/tmp/x.csv'", "read-only")
    refuses("EXPORT DATABASE '/tmp/dump'", "read-only")


def system_catalogs():
    refuses("SELECT * FROM information_schema.tables", "outside the readable schema")
    refuses("SELECT * FROM duckdb_tables()", "not allowed")
    refuses("SELECT * FROM duckdb_settings()", "not allowed")


def unknown_tables():
    refuses("SELECT * FROM secret_claims", "unknown table")
    refuses("SELECT * FROM sqlite_master", "unknown table")


def injection_inside_a_literal_is_fine():
    """A hostile string is data, not SQL: it must run as a value, not be rejected."""
    res = works("SELECT '; DELETE FROM drug' AS payload")
    assert res["rows"][0][0] == "; DELETE FROM drug"


check("refuses multiple statements", multi_statement)
check("refuses filesystem access", external_files)
check("refuses configuration and engine escapes", config_changes)
check("refuses system catalogs", system_catalogs)
check("refuses unknown tables", unknown_tables)
check("allows an injection string as a literal value", injection_inside_a_literal_is_fine)


# --------------------------------------------------------------------------------------
# Limits
# --------------------------------------------------------------------------------------

def row_cap():
    res = execute_sql("SELECT * FROM claim")
    assert res["truncated"] is True, "expected the row cap to bite"
    assert len(res["rows"]) <= int(os.environ.get("SQL_MAX_ROWS", "1000")), len(res["rows"])


def query_timeout():
    # The workload must be slow at ANY machine speed and unbounded in rows. A cross join over a
    # large range keeps the planner from short-circuiting it, unlike a fixed-cost aggregate.
    try:
        execute_sql("SELECT count(*) FROM range(1000000) a, range(1000000) b")
    except QueryTimeout:
        return
    raise AssertionError("runaway query was not cancelled")


check("caps result rows", row_cap)
check("cancels a runaway query", query_timeout)


# --------------------------------------------------------------------------------------
# Semantic views: the data traps must be designed out, not described
# --------------------------------------------------------------------------------------

def claim_is_deduplicated():
    n = works("SELECT count(*) AS n FROM claim")["rows"][0][0]
    raw = works("SELECT count(*) AS n FROM claim_history")["rows"][0][0]
    assert n < raw, f"claim ({n}) should be de-duplicated vs claim_history ({raw})"
    distinct = works("SELECT count(DISTINCT claim_id) AS n FROM claim")["rows"][0][0]
    assert n == distinct, f"claim view has duplicate claim_id rows: {n} vs {distinct}"


def sgd_columns_exist():
    res = works("SELECT claim_amt_sgd FROM claim LIMIT 1")
    assert res["columns"] == ["claim_amt_sgd"]


def lookup_deduplicated():
    res = execute_sql("SELECT type, value, count(*) AS n FROM lookup GROUP BY 1,2 HAVING count(*) > 1")
    assert res["rows"] == [], f"lookup still has duplicate codes: {res['rows'][:3]}"


def lookup_numeric_join():
    """GP/Specialist must resolve: lookup.value is zero-padded text, provider.type is an int."""
    res = works(
        "SELECT count(*) AS n FROM provider p "
        "JOIN lookup l ON l.type = 'PROVIDER_TYPE' AND l.value_int = p.type"
    )
    assert res["rows"][0][0] == works("SELECT count(*) AS n FROM provider")["rows"][0][0], (
        "every provider should resolve to a type label"
    )


check("claim view is de-duplicated", claim_is_deduplicated)
check("SGD measure columns exist", sgd_columns_exist)
check("lookup view is de-duplicated", lookup_deduplicated)
check("lookup resolves integer codes", lookup_numeric_join)


# --------------------------------------------------------------------------------------
# Both contract commands share one path
# --------------------------------------------------------------------------------------

def run_sql_cli_refuses():
    env = dict(os.environ)
    p = subprocess.run(
        [sys.executable, "run_sql.py", "--sql", "DELETE FROM drug"],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=90,
    )
    out = json.loads(p.stdout)
    assert out["ok"] is False, out
    assert "read-only" in out["error"].lower(), out["error"]


def run_sql_cli_refuses_sensitive():
    env = dict(os.environ)
    p = subprocess.run(
        [sys.executable, "run_sql.py", "--sql", "SELECT diagnosis_note FROM claim_diagnosis"],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=90,
    )
    out = json.loads(p.stdout)
    assert out["ok"] is False, out
    assert "sensitive" in out["error"].lower(), out["error"]


def run_sql_cli_select():
    env = dict(os.environ)
    p = subprocess.run(
        [sys.executable, "run_sql.py", "--sql", "SELECT count(*) AS n FROM drug"],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=90,
    )
    out = json.loads(p.stdout)
    assert out["ok"] is True and out["rows"] == [[200]], out


check("run_sql.py refuses a write", run_sql_cli_refuses)
check("run_sql.py refuses the sensitive column", run_sql_cli_refuses_sensitive)
check("run_sql.py runs a normal SELECT", run_sql_cli_select)


# --------------------------------------------------------------------------------------

print()
if FAILED:
    print(f"{len(FAILED)} FAILED, {len(PASSED)} passed")
    for f in FAILED:
        print(f"  - {f}")
    sys.exit(1)
print(f"all {len(PASSED)} safety checks passed")
