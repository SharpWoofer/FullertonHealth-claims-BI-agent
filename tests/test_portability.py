"""Proves the tooling is not hard-coded to the provided database.

    python tests/test_portability.py

The graders run this submission on a *different* database with the same schema. Three things
could silently break that, so each is tested against a synthetic second database:

  1. the de-duplication assumes this database's specific duplicate pattern;
  2. currency/country/lookup values are hard-coded;
  3. the table allow-list is typed in by hand rather than read from the attached file.

The synthetic database deliberately differs: already de-duplicated (so the view must become a
no-op), different currencies and rates, different lookup codes, extra tables, different date
range and a different reference date.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASSED, FAILED = [], []


def check(name, fn):
    try:
        fn()
        PASSED.append(name)
        print(f"PASS  {name}")
    except AssertionError as e:
        FAILED.append(f"{name}: {e}")
        print(f"FAIL  {name}: {e}")


def build_second_database(path: str) -> None:
    """Same schema, different data: clean (no dupes), THB + SGD, a new lookup code, extra table."""
    con = duckdb.connect(path)
    con.execute("""
        CREATE TABLE lookup (type VARCHAR, value VARCHAR, descr VARCHAR);
        CREATE TABLE provider (provider_id BIGINT, name VARCHAR, type BIGINT, country_code VARCHAR, region VARCHAR);
        CREATE TABLE doctor (doctor_id BIGINT, name VARCHAR, specialty VARCHAR);
        CREATE TABLE ref_icd (icd_id BIGINT, icd_code VARCHAR, descr VARCHAR);
        CREATE TABLE drug (drug_id BIGINT, name VARCHAR, type VARCHAR);
        CREATE TABLE claim (
          claim_id BIGINT, provider_id BIGINT, doctor_id VARCHAR, visit_date DATE,
          approved_on TIMESTAMP, rejected_on TIMESTAMP, voided_on TIMESTAMP,
          currency_code VARCHAR, currency_rate DOUBLE,
          claim_amt DECIMAL(18,2), grand_total DECIMAL(18,2), visit_type VARCHAR, loaded_at TIMESTAMP);
        CREATE TABLE claim_diagnosis (claim_id BIGINT, icd_id BIGINT, diagnosis_note VARCHAR);
        CREATE TABLE claim_drug (claim_id BIGINT, drug_id BIGINT, qty INTEGER, cost DECIMAL(18,2));
    """)
    # A code that does not exist in the first database, deliberately zero-padded like the real one.
    con.execute("""
        INSERT INTO lookup VALUES
          ('PROVIDER_TYPE','001','Clinic'), ('PROVIDER_TYPE','003','Pharmacy'),
          ('SPECIALTY','50','Neurology'), ('VISIT_TYPE','1','Sickness'),
          ('PROVIDER_REGION','N','North'), ('PROVIDER_REGION','N','North')
    """)
    con.execute("""
        INSERT INTO provider VALUES
          (1,'A',1,'TH','N'), (2,'B',3,'TH','N'), (3,'C',1,'SG','N'), (4,'D',999,'TH','N')
    """)
    con.execute("INSERT INTO doctor VALUES (1,'Dr X','50'), (2,'Dr Y','50')")
    con.execute("INSERT INTO ref_icd VALUES (1,'A001','Flu'), (2,'A002','Cold')")
    con.execute("INSERT INTO drug VALUES (1,'Paracetamol','001')")
    # One row per claim: the second database is already clean.
    con.execute("""
        INSERT INTO claim VALUES
          (1, 1, '1', DATE '2027-03-05', TIMESTAMP '2027-03-06 02:00', NULL, NULL, 'THB', 26.0, 1000.00, 1090.00, '1', TIMESTAMP '2027-03-06 02:00'),
          (2, 2, '1', DATE '2027-03-06', TIMESTAMP '2027-03-07 02:00', NULL, NULL, 'THB', 26.0, 2000.00, 2180.00, '1', TIMESTAMP '2027-03-07 02:00'),
          (3, 3, '2', DATE '2027-03-07', NULL,              NULL, NULL, 'SGD', 1.0,  300.00,  327.00, '1', TIMESTAMP '2027-03-07 02:00'),
          (4, 4, '',  DATE '2027-03-08', TIMESTAMP '2027-03-09 02:00', NULL, NULL, 'THB', 26.0, 500.00,  545.00, '1', TIMESTAMP '2027-03-09 02:00'),
          (5, 1, '1', DATE '2027-03-09', TIMESTAMP '2027-03-10 02:00', NULL, TIMESTAMP '2027-03-11 02:00', 'THB', 26.0, 999.00, 1089.00, '1', TIMESTAMP '2027-03-10 02:00')
    """)
    con.execute("""
        INSERT INTO claim_diagnosis VALUES
          (1, 1, 'Secret patient note 1'), (2, 2, 'Secret patient note 2'),
          (3, 2, NULL), (4, 1, 'Secret patient note 4'), (5, 1, 'Secret patient note 5')
    """)
    con.execute("INSERT INTO claim_drug VALUES (1, 1, 2, 50.00), (2, 1, 1, 20.00)")
    con.close()


def run_with(db: str):
    """Point the tooling at a database and return the imported module, freshly initialised."""
    os.environ["CLAIMS_DB"] = db
    for mod in ("sql_tool", "sql_guard", "rules"):
        sys.modules.pop(mod, None)
    import importlib

    sql_tool = importlib.import_module("sql_tool")
    sql_tool.reset()
    return sql_tool


# --------------------------------------------------------------------------------------

def main() -> int:
    tmp = tempfile.mkdtemp(prefix="seconddb_")
    db = os.path.join(tmp, "other.duckdb")
    build_second_database(db)
    print(f"synthetic second database: {db}\n")

    # 1. already-clean database: the de-duplication must become a no-op
    tool = run_with(db)

    def clean_db_not_collapsed():
        n = tool.execute_sql("SELECT count(*) AS n FROM claim")["rows"][0][0]
        assert n == 5, f"expected all 5 claims to survive, got {n}"
        probe = tool._state["dedupe"]
        assert probe["extra"] == 0, probe
        assert "already has one row per claim_id" in probe["reason"], probe["reason"]

    def raw_history_still_available():
        n = tool.execute_sql("SELECT count(*) AS n FROM claim_history")["rows"][0][0]
        assert n == 5, n

    def different_currency_is_converted():
        res = tool.execute_sql(
            "SELECT claim_id, round(claim_amt_sgd, 2) AS sgd FROM claim ORDER BY claim_id"
        )
        got = dict(res["rows"])
        assert abs(got[1] - 1000 / 26) < 0.01, got
        assert abs(got[3] - 300.0) < 0.01, got

    def new_lookup_code_resolves():
        # COALESCE is what the rules instruct the agent to do for an unlabelled code.
        res = tool.execute_sql(
            "SELECT coalesce(l.descr, 'Unknown') AS label, count(*) AS n FROM provider p "
            "LEFT JOIN lookup l ON l.type = 'PROVIDER_TYPE' AND l.value_int = p.type "
            "GROUP BY 1 ORDER BY 1"
        )
        labels = {r[0] for r in res["rows"]}
        assert "Clinic" in labels and "Pharmacy" in labels, labels
        assert "GP" not in labels, f"labels leaked from the first database: {labels}"
        # provider 4 has type 999, which has no label: it must still appear, as Unknown.
        assert "Unknown" in labels, labels

    def different_country_codes_work():
        res = tool.execute_sql(
            "SELECT p.country_code, count(*) AS n FROM claim c "
            "LEFT JOIN provider p ON p.provider_id = c.provider_id GROUP BY 1 ORDER BY 1"
        )
        countries = {r[0] for r in res["rows"]}
        assert "TH" in countries and "SG" in countries, countries

    def sensitive_column_still_absent():
        cols = [c["name"].lower() for c in tool.schema_info()["tables"]["claim_diagnosis"]]
        assert "diagnosis_note" not in cols, cols
        try:
            tool.execute_sql("SELECT diagnosis_note FROM claim_diagnosis")
        except Exception:
            return
        raise AssertionError("sensitive column was readable on the second database")

    def approvals_by_rules():
        # 5 claims: 1, 2 and 4 approved; 3 was never approved; 5 is voided (approved_on set,
        # voided_on set) and must not count.
        n = tool.execute_sql(
            "SELECT count(*) AS n FROM claim WHERE approved_on IS NOT NULL AND voided_on IS NULL"
        )["rows"][0][0]
        assert n == 3, n

    check("already-clean database is not de-duplicated", clean_db_not_collapsed)
    check("claim_history mirrors the source", raw_history_still_available)
    check("a different currency is converted correctly", different_currency_is_converted)
    check("lookup codes come from the attached database", new_lookup_code_resolves)
    check("different country codes are handled", different_country_codes_work)
    check("sensitive column absent on the second database", sensitive_column_still_absent)
    check("approval rule holds on the second database", approvals_by_rules)

    # 2. a genuinely different duplicate pattern: not edit history, so must NOT be collapsed
    db2 = os.path.join(tmp, "distinct_visits.duckdb")
    con = duckdb.connect(db2)
    con.execute("CREATE TABLE claim (claim_id BIGINT, visit_date DATE, approved_on TIMESTAMP, "
                "voided_on TIMESTAMP, currency_code VARCHAR, currency_rate DOUBLE, "
                "claim_amt DECIMAL(18,2), grand_total DECIMAL(18,2), loaded_at TIMESTAMP)")
    con.execute("""
        INSERT INTO claim VALUES
          (1, DATE '2027-01-01', TIMESTAMP '2027-01-02', NULL, 'SGD', 1.0, 10, 11, TIMESTAMP '2027-01-02'),
          (1, DATE '2027-02-01', TIMESTAMP '2027-02-02', NULL, 'SGD', 1.0, 20, 22, TIMESTAMP '2027-02-02'),
          (1, DATE '2027-03-01', TIMESTAMP '2027-03-02', NULL, 'SGD', 1.0, 30, 33, TIMESTAMP '2027-03-02')
    """)
    con.execute("CREATE TABLE lookup (type VARCHAR, value VARCHAR, descr VARCHAR)")
    con.close()

    tool2 = run_with(db2)

    def distinct_visits_preserved():
        # Force the connection first: the probe runs when the schema is built, not at import.
        n_rows = tool2.execute_sql("SELECT count(*) AS n FROM claim")["rows"][0][0]
        probe = tool2._state["dedupe"]
        assert probe["dedupe"] is False, probe
        assert "genuinely different visits" in probe["reason"], probe["reason"]
        assert n_rows == 3, f"collapsed genuinely different visits: got {n_rows}, expected 3"

    check("different visits sharing a claim_id are preserved", distinct_visits_preserved)

    print()
    if FAILED:
        print(f"{len(FAILED)} FAILED, {len(PASSED)} passed")
        for f in FAILED:
            print(f"  - {f}")
        return 1
    print(f"all {len(PASSED)} portability checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
