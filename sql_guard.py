"""Parser-level SQL guard.

Defence in depth: this module is layer 2 of 4 (see DESIGN.md).

  layer 1  engine statement classification   duckdb.extract_statements -> exactly one SELECT
  layer 2  this module                        token scan + sqlglot structure check
  layer 3  catalog                             scratch DB has no sensitive column and no source catalog
  layer 4  connection settings                 read-only source, external access off, config locked

Why a parser and not a prompt: a system prompt is text, and text can be overridden by
whatever the database or a user question contains. A guard in front of the engine cannot be
talked out of its decision, so the guarantee holds even when the model is fully compromised.

The guard is written to be conservative about *what it allows* rather than clever about what
it forbids: it allows exactly one read-only SELECT over known tables.
"""

from __future__ import annotations

import re

try:
    import sqlglot
    from sqlglot import exp

    _SQLGLOT = True
except Exception:  # pragma: no cover - sqlglot is in requirements.txt
    _SQLGLOT = False


class SqlRejected(Exception):
    """Raised when a statement must not run. The message is shown to the model and the user."""


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------

#: Column we must never expose. Denied by name, at every layer.
SENSITIVE_COLUMNS = ("diagnosis_note",)

#: The only table functions we allow in FROM. They generate rows and cannot touch the
#: filesystem or network; everything else (read_csv, glob, ...) is refused.
ALLOWED_TABLE_FUNCTIONS = ("range", "generate_series", "unnest", "values")

#: Keywords that may never appear in executable position. Strings and comments are stripped
#: before this scan, so a literal like 'insert' in a value does not trip it.
FORBIDDEN_KEYWORDS = (
    "attach", "detach", "copy", "install", "export", "import", "pragma", "call",
    "create", "insert", "update", "delete", "drop", "alter", "truncate", "vacuum",
    "checkpoint", "grant", "revoke", "merge", "begin", "commit", "rollback", "use",
)

#: Function names refused outright, as a second line behind `enable_external_access=false`.
#: `pragma_*` is included because pragma table functions expose catalog metadata (including the
#: names of columns that are not meant to be visible) without going through the table allow-list.
FORBIDDEN_FUNCTION_PREFIXES = (
    "read_", "duckdb_", "sqlite_", "postgres_", "mysql_", "iceberg_", "delta_", "pragma_",
)
FORBIDDEN_FUNCTIONS = {
    "glob", "sniff_csv", "parquet_scan", "csv_scan", "json_scan", "current_setting",
    "getvariable", "query", "query_table", "which_secret", "map_extract_value",
    "parquet_metadata", "parquet_schema", "load_extension", "install_extension",
}

#: Catalogs/schemas that are never addressable from user SQL.
FORBIDDEN_CATALOG_PATTERN = re.compile(r"\b(information_schema|pg_catalog|system|temp|src|source)\b", re.I)


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------

def _strip_literals_and_comments(sql: str) -> str:
    """Remove string literals and comments so keyword scanning cannot be fooled by them.

    This is deliberately blunt: it replaces both '...' and "..." with an empty literal and
    drops -- and /* */ comments. It is only used for the keyword scan, never for execution.
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < n:
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:  # escaped quote
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append("''")
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _keyword_scan(sql: str) -> None:
    bare = _strip_literals_and_comments(sql)
    lowered = bare.lower()
    for kw in FORBIDDEN_KEYWORDS:
        if re.search(rf"\b{kw}\b", lowered):
            raise SqlRejected(
                f"Refused: '{kw.upper()}' is not allowed. This tool is read-only - "
                "only a single SELECT (optionally with WITH ... SELECT) may be run."
            )
    # A second statement is caught by the engine, but a ';' followed by more text is worth
    # naming clearly because it is the obvious injection shape.
    if bare.count(";") > 1 or (";" in bare[:-1] and bare.strip()[-1] != ";"):
        raise SqlRejected("Refused: only one statement may be run at a time.")


def _column_scan(sql: str) -> None:
    lowered = sql.lower()
    for col in SENSITIVE_COLUMNS:
        if re.search(rf"\b{col}\b", lowered):
            raise SqlRejected(
                f"Refused: '{col}' is sensitive clinical free text and is never available to "
                "this agent, in any form. Query diagnosis codes (claim_diagnosis.icd_id joined "
                "to ref_icd) instead."
            )


def _function_scan(sql: str) -> None:
    """Refuse dangerous function names by token, without relying on the parser.

    This exists because the structural check below is version-dependent: sqlglot releases
    disagree about dialect coverage, and an older release may fail to parse `glob(...)` as a
    function at all. A regex over the bare text (string literals and comments removed) cannot be
    surprised that way, so the function deny-list holds on every supported version.
    """
    bare = _strip_literals_and_comments(sql)
    for match in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", bare):
        fname = match.group(1).lower()
        if fname in FORBIDDEN_FUNCTIONS or fname.startswith(FORBIDDEN_FUNCTION_PREFIXES):
            raise SqlRejected(
                f"Refused: function '{fname}' can reach outside the database and is not allowed."
            )


def _structure_scan(sql: str, allowed_tables: set[str]) -> None:
    """sqlglot structural check: table allow-list and forbidden functions.

    If sqlglot cannot parse the dialect (DuckDB has syntax it does not model), we do not fail
    the query: the engine-level SELECT check and the catalog already bound what is reachable,
    and `_function_scan` has already denied the dangerous functions independently of the parser.
    """
    if not _SQLGLOT:
        return
    try:
        parsed = sqlglot.parse(sql, read="duckdb")
    except Exception:
        return
    if not parsed or any(p is None for p in parsed):
        return
    for tree in parsed:
        cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        for table in tree.find_all(exp.Table):
            name = (table.name or "").lower()
            if not name:
                continue
            if name in ALLOWED_TABLE_FUNCTIONS:
                continue
            if name in cte_names:
                continue
            db = (table.db or "").lower()
            if db and db not in ("", "main", "safe"):
                raise SqlRejected(
                    f"Refused: '{db}.{name}' is outside the readable schema. Use the table names "
                    "returned by get_schema."
                )
            if name not in allowed_tables:
                raise SqlRejected(
                    f"Refused: unknown table '{name}'. Use only the tables returned by get_schema."
                )
        for func in tree.find_all(exp.Func):
            fname = ""
            if isinstance(func, exp.Anonymous):
                fname = (func.name or "").lower()
            else:
                try:
                    fname = func.sql_name().lower()
                except Exception:
                    fname = ""
            if not fname:
                continue
            if fname in FORBIDDEN_FUNCTIONS or fname.startswith(FORBIDDEN_FUNCTION_PREFIXES):
                raise SqlRejected(
                    f"Refused: function '{fname}' can reach outside the database and is not allowed."
                )


# --------------------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------------------

def check_sql(sql: str, allowed_tables: set[str]) -> str:
    """Validate one statement and return the cleaned SQL that should be executed.

    Raises SqlRejected with a user-readable reason if the statement must not run.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise SqlRejected("Refused: empty SQL.")

    cleaned = sql.strip()
    while cleaned.endswith(";"):
        cleaned = cleaned[:-1].rstrip()
    if not cleaned:
        raise SqlRejected("Refused: empty SQL.")

    # layer 2a: sensitive column, by name, anywhere in the text.
    _column_scan(cleaned)
    # layer 2b: dangerous keywords in executable position. Done before engine classification so
    # the refusal is the same message on every DuckDB version: some releases cannot even parse
    # MERGE, and "could not parse" is a worse answer than "this is read-only".
    _keyword_scan(cleaned)
    # layer 2b': dangerous function names, by token, independent of parser/dialect coverage.
    _function_scan(cleaned)

    # layer 1: the engine's own classifier decides what the statement *is*.
    try:
        import duckdb

        statements = duckdb.extract_statements(cleaned)
    except Exception as e:
        raise SqlRejected(f"Refused: could not parse the SQL ({str(e)[:160]}).") from e

    if len(statements) != 1:
        raise SqlRejected(
            f"Refused: {len(statements)} statements found. Run one SELECT at a time."
        )
    stype = str(statements[0].type)
    if "SELECT" not in stype.upper():
        raise SqlRejected(
            f"Refused: statement type is {stype}, but this tool is read-only. "
            "Only SELECT (or WITH ... SELECT) is allowed."
        )

    # layer 2c: structural allow-list.
    _structure_scan(cleaned, allowed_tables)

    if FORBIDDEN_CATALOG_PATTERN.search(_strip_literals_and_comments(cleaned)):
        raise SqlRejected(
            "Refused: system catalogs and the source database are not addressable. "
            "Use the tables returned by get_schema."
        )
    return cleaned
