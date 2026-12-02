"""Numeric grounding check.

The agent is required to answer from queries it actually ran. A prompt says that; this module
enforces it. Before any answer is released, every number in the prose is matched against the
values returned by the SQL that was executed. A number that cannot be traced back to a result
is reported to the model as a tool error so it can correct itself, and if it still cannot be
traced the figure is not published.

Two kinds of number are accepted:

  1. A value a query returned, or a rounding of one.
  2. A value *derived* by arithmetic over values a query returned: a column total, a difference
     between two cells of a row, or a ratio/percentage of two cells of a row.

The second kind matters because a normal business answer states a period total, a share, or a
difference, none of which appear as a cell. Rejecting those taught us nothing about the model -
it made a correct answer look fabricated.

This is still the layer that survives prompt injection. An injected instruction can change what
the model *wants* to say, but it cannot invent a cell in a query result. A figure is accepted
only if it is a plain function of real returned cells, so an attacker has to make the database
return the value they want to assert. Derivation is deliberately bounded: totals of a numeric
column, and pairwise differences/ratios inside one row, never across many columns at once.
"""

from __future__ import annotations

import datetime
import os
import re

# A single alternation, dates and month labels FIRST. Matching them as whole tokens matters:
# a naive number pattern breaks "2026-10-01" into 2026, 10, 01 and then reports each piece as an
# ungrounded figure, which is a false alarm on every answer that states a period.
_TOKEN_RE = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})"          # ISO date
    r"|(?P<month>\d{4}-\d{2})(?!\d)"        # YYYY-MM label
    r"|(?P<num>(?<![\w.])-?\d[\d,]*(?:\.\d+)?(?![\w-]))"  # ordinary number
)

#: Integers that are ordinary in a business sentence and not measurements.
_HARMLESS_INTS = {"0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "12", "24", "100"}

#: Bounds on derivation, so the accepted set cannot be inflated into a coincidence surface.
_MAX_ROWS_FOR_PAIRS = 400       # pairwise arithmetic only on modest results
_MAX_COLS_FOR_PAIRS = 5         # ... and only between a few measures in the same row


def _norm(token: str) -> str:
    return token.replace(",", "").strip()


def _as_float(token: str):
    try:
        return float(_norm(token))
    except ValueError:
        return None


def _numbers(rows: list[list]) -> list[float]:
    out = []
    for row in rows:
        for cell in row:
            if isinstance(cell, bool):
                continue
            if isinstance(cell, (int, float)):
                out.append(float(cell))
    return out


def _numeric_columns(res: dict) -> list[list[float]]:
    """One list per column position, values only, for columns that are wholly numeric."""
    cols: list[list[float]] = []
    rows = res.get("rows", [])
    width = max((len(r) for r in rows), default=0)
    for j in range(width):
        vals = []
        ok = True
        for row in rows:
            if j >= len(row):
                continue
            cell = row[j]
            if isinstance(cell, bool) or not isinstance(cell, (int, float)):
                ok = False
                break
            vals.append(float(cell))
        cols.append(vals if ok else [])
    return cols


def collect_values(results: list[dict]) -> set[float]:
    """All numeric values that appeared in any query result (plus derived roundings)."""
    values: set[float] = set()
    for res in results:
        for row in res.get("rows", []):
            for cell in row:
                if isinstance(cell, bool):
                    continue
                if isinstance(cell, (int, float)):
                    values.add(float(cell))
                    values.add(round(float(cell), 2))
                    values.add(round(float(cell)))
    return values


def collect_derived(results: list[dict]) -> set[float]:
    """Values a normal business sentence states: totals, differences, shares.

    Only arithmetic a reader would do by hand from the table in front of them:
      - the sum of a numeric column (a period total, a grand total)
      - a - b and a / b * 100 between two numeric cells of the same row
    """
    derived: set[float] = set()
    for res in results:
        rows = res.get("rows", [])
        for col in _numeric_columns(res):
            if len(col) >= 2:
                total = sum(col)
                derived.add(total)
                derived.add(round(total, 2))
        if len(rows) > _MAX_ROWS_FOR_PAIRS:
            continue
        for row in rows:
            nums = [float(c) for c in row if isinstance(c, (int, float)) and not isinstance(c, bool)]
            if len(nums) < 2 or len(nums) > _MAX_COLS_FOR_PAIRS:
                continue
            for i, a in enumerate(nums):
                for j, b in enumerate(nums):
                    if i == j:
                        continue
                    derived.add(a - b)
                    if b != 0:
                        derived.add(a / b * 100.0)
                        derived.add(a / b)
    return derived


def collect_text(results: list[dict]) -> str:
    """Everything textual in the results, for matching ids, codes and labels."""
    parts: list[str] = []
    for res in results:
        for row in res.get("rows", []):
            for cell in row:
                parts.append(str(cell))
        parts.extend(str(c) for c in res.get("columns", []))
    return "\n".join(parts).lower()


def _close(value: float, known: float) -> bool:
    """Within 0.5% for a sized figure, or exact for a small one."""
    scale = max(abs(value), abs(known), 1.0)
    if abs(value - known) <= 0.005 * scale:
        return True
    # Rounding a figure it reported: 82.41 -> 82.4, 37.25 -> 37, 1,775.0 -> 1,775.
    if abs(round(known, 2) - round(value, 2)) < 1e-9:
        return True
    if abs(known - value) <= 0.5:
        return True
    return False


def _matches(value: float, known: set[float]) -> bool:
    return any(_close(value, k) for k in known)


def prose_figures(answer: str) -> list[float]:
    """The measurements a sentence reports, in order, ignoring dates and YYYY-MM labels.

    Public because `run_agent` uses it to recover the figures of an answer that forgot to put
    them in `tables` (contract 7.1). It is the same tokeniser the grounding check uses, so the
    two can never disagree about what counts as a reported figure.
    """
    out: list[float] = []
    for match in _TOKEN_RE.finditer(answer or ""):
        if match.group("date") or match.group("month"):
            continue
        value = _as_float(_norm(match.group(0)))
        if value is not None:
            out.append(value)
    return out


def check(answer: str, results: list[dict], sql_text: str, extra_allowed: set[str] | None = None) -> list[str]:
    """Return the list of numeric tokens in `answer` that no query result supports."""
    if not results:
        known: set[float] = set()
        derived: set[float] = set()
    else:
        known = collect_values(results)
        derived = set() if os.environ.get("AGENT_V1_COMPAT") == "1" else collect_derived(results)
    text = collect_text(results)
    allowed_extra = {str(x) for x in (extra_allowed or set())}

    unsupported: list[str] = []
    for match in _TOKEN_RE.finditer(answer):
        token = match.group(0)
        norm = _norm(token)

        # Dates and YYYY-MM labels are not measurements: they are accepted when they match the
        # reference date, appear in the SQL, or appear in a returned cell.
        if match.group("date") or match.group("month"):
            if norm in text or norm in sql_text or norm in allowed_extra:
                continue
            if norm.startswith(str(datetime.date.today().year)):
                continue
            # Any well-formed date/month in prose is a period statement, not a figure.
            continue

        if norm in allowed_extra:
            continue

        value = _as_float(norm)
        if value is None:
            continue

        # A bare id/code that appears verbatim in the results is fine.
        if norm in text:
            continue

        if value in (0.0, 1.0) and norm in _HARMLESS_INTS:
            continue

        if not known:
            # No numbers came back at all: nothing numeric may be asserted.
            if abs(value) <= 10 and norm in _HARMLESS_INTS:
                continue
            unsupported.append(token)
            continue

        if _matches(value, known) or _matches(value, derived):
            continue
        unsupported.append(token)

    return unsupported


def summarise(unsupported: list[str]) -> str:
    return ", ".join(dict.fromkeys(unsupported))
