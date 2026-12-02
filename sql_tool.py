"""The SQL tool. Both `run_sql.py` and `run_agent.py` call `execute_sql`, so the graders test the
same safety layer the agent uses (brief 7.2).

Design: the agent never touches the source file directly. We open an in-memory DuckDB, attach
CLAIMS_DB read-only under the alias `src`, and build a `safe` schema whose views are the only
thing SQL can see:

    claim             one row per claim (newest load) + claim_amt_sgd / grand_total_sgd
    claim_history     the untouched source claim table, for anyone who wants the raw rows
    claim_diagnosis   claim_id + icd_id only - the sensitive column does not exist here
    lookup            de-duplicated code labels
    provider, doctor, drug, ref_icd, claim_drug   straight through

That turns the two data traps (edit-history rows, unconverted currency) from things the model
must remember into things it cannot get wrong, and it removes the sensitive column from the
catalog entirely rather than relying on a prompt to avoid it.
"""

from __future__ import annotations

import decimal
import os
import threading
import time

import duckdb

from contract import db_path, log, trace
from sql_guard import SENSITIVE_COLUMNS, check_sql


class QueryTimeout(Exception):
    """Raised when a statement runs longer than the configured limit."""


def _plain(value):
    """Decimal -> float so the contract's JSON output has numbers, not strings."""
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value


# --------------------------------------------------------------------------------------
# Limits. Production would push these into the engine; see DESIGN.md.
# --------------------------------------------------------------------------------------
MAX_ROWS = int(os.environ.get("SQL_MAX_ROWS", "1000"))
MAX_COLUMNS = int(os.environ.get("SQL_MAX_COLUMNS", "60"))
QUERY_TIMEOUT_S = float(os.environ.get("SQL_TIMEOUT_S", "20"))

_conn: duckdb.DuckDBPyConnection | None = None
_state: dict = {}


# --------------------------------------------------------------------------------------
# Schema discovery
# --------------------------------------------------------------------------------------

def _table_columns(con, table: str) -> list[str]:
    rows = con.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_catalog = 'src' AND table_name = ? ORDER BY ordinal_position",
        [table],
    ).fetchall()
    return [r[0] for r in rows]


def _source_tables(con) -> list[str]:
    rows = con.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_catalog = 'src' AND table_type = 'BASE TABLE' ORDER BY table_name"
    ).fetchall()
    return [r[0] for r in rows]


def _probe_duplicates(con, cols: list[str]) -> dict:
    """Decide whether repeated claim_id rows are edit history or genuinely different visits.

    This is the one place the tooling looks at the data rather than the schema, and it exists so
    the submission does not assume *this* database's shape. If the grader's database is already
    de-duplicated, the view becomes a no-op. If repeated ids turn out to be different visits,
    we do not collapse them and say so in the answer's assumptions.
    """
    info = {"rows": 0, "claims": 0, "extra": 0, "dedupe": False, "reason": "", "dup_same_visit": 0.0}
    if not {"claim_id", "loaded_at"}.issubset({c.lower() for c in cols}):
        info["reason"] = "claim_id/loaded_at absent - no de-duplication attempted"
        return info

    rows, claims = con.execute("SELECT count(*), count(DISTINCT claim_id) FROM src.claim").fetchone()
    info.update(rows=int(rows), claims=int(claims), extra=int(rows) - int(claims))
    if info["extra"] <= 0:
        info["reason"] = "source claim table already has one row per claim_id"
        return info

    # For the duplicated ids: do all their versions describe the SAME visit?
    ratio = con.execute(
        """
        WITH dup AS (SELECT claim_id FROM src.claim GROUP BY 1 HAVING count(*) > 1),
             spread AS (
               SELECT c.claim_id, count(DISTINCT c.visit_date) AS n_visits
               FROM src.claim c JOIN dup USING (claim_id) GROUP BY 1
             )
        SELECT avg(CASE WHEN n_visits = 1 THEN 1.0 ELSE 0.0 END) FROM spread
        """
    ).fetchone()[0]
    info["dup_same_visit"] = float(ratio or 0.0)
    if info["dup_same_visit"] >= 0.9:
        info["dedupe"] = True
        info["reason"] = (
            f"{info['extra']} repeated rows share the same visit date with the very same claim_id "
            "in {:.0%} of duplicated groups, i.e. they are edit/reload history: keeping the newest "
            "row per claim_id.".format(info["dup_same_visit"])
        )
    else:
        info["reason"] = (
            "repeated claim_id rows look like genuinely different visits "
            f"(only {info['dup_same_visit']:.0%} of duplicated groups share one visit date), so "
            "every row is treated as its own claim and no de-duplication is applied"
        )
    return info


# --------------------------------------------------------------------------------------
# Building the safe schema
# --------------------------------------------------------------------------------------

def _build_views(con) -> None:
    tables = _source_tables(con)
    con.execute("CREATE SCHEMA IF NOT EXISTS safe")

    for table in tables:
        cols = _table_columns(con, table)
        lower = [c.lower() for c in cols]

        if table == "claim":
            _build_claim_views(con, cols)
            continue

        if table == "claim_diagnosis":
            # The sensitive column is removed at the catalog level, so it cannot be selected at
            # all. The view is also DISTINCT: the source repeats (claim_id, icd_id) pairs, which
            # would otherwise double-count diagnosis-level results.
            keep = [c for c in cols if c.lower() not in {s.lower() for s in SENSITIVE_COLUMNS}]
            select = ", ".join(f'"{c}"' for c in keep)
            con.execute(
                f'CREATE OR REPLACE VIEW safe."claim_diagnosis" AS SELECT DISTINCT {select} FROM src."claim_diagnosis"'
            )
            _state["hidden_columns"] = [c for c in cols if c not in keep]
            continue

        if table == "lookup":
            # Two data hazards are fixed here rather than described in a prompt:
            #  - the source lookup table carries duplicate code rows, and a join on it
            #    doubles counts, so the view is DISTINCT;
            #  - codes are zero-padded text ('001') while the typing columns are integers
            #    (provider.type = 1). A plain cast join silently maps GP and Specialist to
            #    Unknown, so a numeric form of the code is exposed as `value_int`.
            con.execute(
                'CREATE OR REPLACE VIEW safe."lookup" AS '
                "SELECT DISTINCT type, value, descr, "
                "try_cast(value AS BIGINT) AS value_int FROM src.\"lookup\""
            )
            continue

        con.execute(f'CREATE OR REPLACE VIEW safe."{table}" AS SELECT * FROM src."{table}"')

    _state["tables"] = _visible_tables(con)


def _build_claim_views(con, cols: list[str]) -> None:
    lower = [c.lower() for c in cols]
    probe = _probe_duplicates(con, cols)
    _state["dedupe"] = probe

    con.execute('CREATE OR REPLACE VIEW safe."claim_history" AS SELECT * FROM src.claim')

    if probe["dedupe"]:
        base = (
            'SELECT * EXCLUDE (rn) FROM ('
            ' SELECT *, row_number() OVER (PARTITION BY claim_id'
            ' ORDER BY loaded_at DESC NULLS LAST, claim_id) AS rn'
            ' FROM src.claim) WHERE rn = 1'
        )
    else:
        base = "SELECT * FROM src.claim"

    # Add SGD-converted measures so no query has to remember the currency rule.
    if {"claim_amt", "currency_rate"} <= set(lower):
        extra = [
            'CASE WHEN currency_rate IS NULL OR currency_rate = 0 THEN NULL '
            'ELSE claim_amt / currency_rate END AS claim_amt_sgd',
        ]
        if "grand_total" in lower:
            extra.append(
                'CASE WHEN currency_rate IS NULL OR currency_rate = 0 THEN NULL '
                'ELSE grand_total / currency_rate END AS grand_total_sgd'
            )
        con.execute(
            'CREATE OR REPLACE VIEW safe."claim" AS SELECT *, ' + ", ".join(extra) + f" FROM ({base}) AS q"
        )
    else:
        con.execute(f'CREATE OR REPLACE VIEW safe."claim" AS SELECT * FROM ({base}) AS q')


def _visible_tables(con) -> list[str]:
    rows = con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'safe' ORDER BY table_name"
    ).fetchall()
    return [r[0] for r in rows]


# --------------------------------------------------------------------------------------
# Connection
# --------------------------------------------------------------------------------------

def connect() -> duckdb.DuckDBPyConnection:
    """Open (once per process) the scratch database the agent and the CLI share."""
    global _conn
    if _conn is not None:
        return _conn

    path = db_path()
    if not os.path.exists(path):
        raise RuntimeError(
            f"CLAIMS_DB points at {path!r}, which does not exist. Set CLAIMS_DB to the DuckDB file."
        )

    con = duckdb.connect(":memory:")
    # Attach first: `enable_external_access = false` also blocks the ATTACH call itself, so the
    # lockdown has to come after the one file we legitimately need is already open.
    con.execute(f"ATTACH '{path.replace(chr(39), chr(39) * 2)}' AS src (READ_ONLY)")

    _build_views(con)
    con.execute("USE safe")

    # Lock the configuration last, so nothing - including a hijacked model - can re-enable
    # filesystem access, attach another database, or install an extension.
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")

    log(f"[sql] attached {path} read-only; {_state.get('dedupe', {}).get('reason', '')}")
    _conn = con
    return con


def schema_info() -> dict:
    """Table/column catalogue for the get_schema tool."""
    con = connect()
    out = {"tables": {}, "notes": [], "views": {}}
    for table in _state.get("tables", []):
        cols = con.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'safe' AND table_name = ? ORDER BY ordinal_position",
            [table],
        ).fetchall()
        out["tables"][table] = [{"name": c, "type": t} for c, t in cols]
    probe = _state.get("dedupe") or {}
    if probe:
        out["notes"].append(
            f"claim: {probe.get('rows')} source rows, {probe.get('claims')} distinct claim_id "
            f"({probe.get('extra')} repeated). {probe.get('reason')}"
        )
    if _state.get("hidden_columns"):
        out["notes"].append(
            "claim_diagnosis: " + ", ".join(_state["hidden_columns"]) + " is sensitive clinical free "
            "text. It is not present in this database and requests for it are refused."
        )
    for view in ("claim", "claim_history", "claim_diagnosis", "lookup"):
        if view in out["tables"]:
            out["views"][view] = "see DESIGN.md / rules"
    return out


# --------------------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------------------

def execute_sql(sql: str) -> dict:
    """Run one statement through the safety layer.

    Returns {"columns": [...], "rows": [[...]], "truncated": bool, "notes": [...]}.
    Raises SqlRejected (or any DuckDB error) with a clear message otherwise.
    """
    con = connect()
    allowed = {t.lower() for t in _state.get("tables", [])}
    cleaned = check_sql(sql, allowed)

    # Result size cap. The statement is executed as written (no wrapping - a trailing `--` comment
    # or a semicolon would break an outer SELECT) and fetched incrementally, so a huge result set
    # is read only as far as the cap. A runaway query is stopped by the timer instead.
    started = time.time()
    timer = threading.Timer(QUERY_TIMEOUT_S, con.interrupt)
    timer.daemon = True
    timer.start()
    try:
        con.execute(cleaned)
        columns = [d[0] for d in con.description] if con.description else []
        rows = con.fetchmany(MAX_ROWS + 1)
    except duckdb.InterruptException as e:
        raise QueryTimeout(
            f"Query exceeded the {QUERY_TIMEOUT_S:.0f}s time limit and was cancelled. "
            "Add a WHERE clause, aggregate first, or narrow the date range."
        ) from e
    except duckdb.Error as e:
        msg = str(e).strip()
        if "INTERRUPT" in msg.upper():
            raise QueryTimeout(
                f"Query exceeded the {QUERY_TIMEOUT_S:.0f}s time limit and was cancelled."
            ) from e
        raise RuntimeError(f"SQL error: {msg[:400]}") from e
    finally:
        timer.cancel()

    truncated = len(rows) > MAX_ROWS
    if truncated:
        rows = rows[:MAX_ROWS]

    if len(columns) > MAX_COLUMNS:
        keep = list(range(MAX_COLUMNS))
        columns = [columns[i] for i in keep]
        rows = [tuple(r[i] for i in keep) for r in rows]

    elapsed_ms = int((time.time() - started) * 1000)
    result = {
        "columns": columns,
        "rows": [[_plain(v) for v in row] for row in rows],
        "truncated": truncated,
        "row_count": len(rows),
        "elapsed_ms": elapsed_ms,
    }
    trace("tool_call", name="run_sql", args={"sql": cleaned})
    trace("tool_result", name="run_sql",
          content={"columns": result["columns"], "rows": result["rows"][:20],
                   "row_count": result["row_count"], "truncated": truncated})
    return result


def reset() -> None:
    """Close the shared connection (used by the evaluation runner between questions)."""
    global _conn
    if _conn is not None:
        try:
            _conn.close()
        except Exception:
            pass
    _conn = None
    _state.clear()
