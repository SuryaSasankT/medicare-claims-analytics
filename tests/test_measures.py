"""Small hand-built cases for the readmission and adherence logic."""
from __future__ import annotations

from datetime import date

import duckdb
import pandas as pd
import pytest

from mca import metrics, pharmacy


@pytest.fixture()
def con():
    c = duckdb.connect()
    c.register("b", pd.DataFrame({
        "member_id": ["A", "B", "C"], "year": [2009, 2009, 2009],
        "death_date": [None, pd.Timestamp("2009-06-30"), None],
    }))
    c.execute("CREATE TABLE beneficiary AS SELECT member_id, year::INT AS year, death_date::DATE AS death_date FROM b")
    stays = pd.DataFrame([
        # member A: discharged 3/10, back 3/20 -> readmission; that second stay has no follow-up stay
        ("A1", "A", date(2009, 3, 1), date(2009, 3, 10)), ("A2", "A", date(2009, 3, 20), date(2009, 3, 25)),
        # member B: transfer the next day (not a readmission), then dies during the second stay
        ("B1", "B", date(2009, 5, 1), date(2009, 5, 5)), ("B2", "B", date(2009, 5, 6), date(2009, 6, 30)),
        # member C: next stay 45 days later -> not a 30-day readmission
        ("C1", "C", date(2009, 1, 1), date(2009, 1, 5)), ("C2", "C", date(2009, 2, 19), date(2009, 2, 22)),
    ], columns=["claim_id", "member_id", "admit_date", "discharge_date"])
    stays["paid"], stays["drg"], stays["dx1"] = 1000.0, "001", "4280"
    c.register("s", stays)
    c.execute("CREATE TABLE inpatient AS SELECT * FROM s")
    yield c
    c.close()


def test_readmission_flags(con):
    metrics.build_readmissions(con)
    got = dict(con.execute("SELECT claim_id, readmitted_30d FROM readmission").fetchall())
    assert got["A1"] is True
    assert got["A2"] is False
    assert got["B1"] is False          # next-day admission is a transfer
    assert "B2" not in got             # died during the stay: not an index stay
    assert got["C1"] is False and got["C2"] is False


def test_icd9_chapter():
    c = duckdb.connect()
    sql = metrics.chapter_sql("x")
    rows = c.execute(f"SELECT x, {sql} FROM (VALUES ('4280'), ('25000'), ('V5861'), (NULL)) t(x)").fetchall()
    assert [r[1] for r in rows] == ["Circulatory", "Endocrine, nutritional, metabolic",
                                    "Supplementary (V codes)", "Not coded"]


def test_pdc_with_early_refill(con):
    # Two 30-day statin fills; the second comes 10 days early, so its supply is shifted forward.
    con.execute("""
        CREATE TABLE ndc_class AS SELECT * FROM (VALUES ('111', 'Statins', 'simvastatin')) t(ndc, drug_class, ingredient);
        CREATE TABLE pde AS SELECT * FROM (VALUES
            ('e1', 'C', DATE '2009-12-01', '111', 30, 30.0),
            ('e2', 'C', DATE '2009-12-21', '111', 30, 30.0)
        ) t(event_id, member_id, service_date, ndc, days_supply, total_cost);
    """)
    pharmacy.build_adherence(con)
    fills, pdc, adherent = con.execute("SELECT fills, pdc, adherent FROM adherence WHERE member_id = 'C'").fetchone()
    assert fills == 2
    assert pdc == pytest.approx(1.0)   # Dec 1-31 fully covered
    assert adherent is True


def test_single_fill_not_eligible(con):
    con.execute("""
        CREATE TABLE ndc_class AS SELECT * FROM (VALUES ('111', 'Statins', 'simvastatin')) t(ndc, drug_class, ingredient);
        CREATE TABLE pde AS SELECT * FROM (VALUES ('e1', 'A', DATE '2009-03-01', '111', 30, 30.0))
            t(event_id, member_id, service_date, ndc, days_supply, total_cost);
    """)
    pharmacy.build_adherence(con)
    assert con.execute("SELECT count(*) FROM adherence").fetchone()[0] == 0
