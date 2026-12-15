"""Export a star schema of Parquet files for BI tools (Power BI, Tableau, Excel).

Facts are pre-aggregated where row-level detail is not needed, so the model stays small:
  fact_member_year   one row per member-year (cost, utilization, chronic flags, spend tier)
  fact_claims_month  medical spend by month x setting x diagnosis chapter x state x age band x sex
  fact_rx_month      Part D spend by month x drug class
  fact_adherence     one row per member-year-class in a PDC measure
  fact_readmission   one row per index inpatient stay
  fact_high_cost     model scores for 2010 (features from 2009)
  fact_condition     one row per member-year per chronic condition flag
  dim_member, dim_date, dim_year, dim_state, dim_age_band, dim_sex, model metrics, feature importance
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from mca import config
from mca.metrics import chapter_sql

# SSA state codes used in the beneficiary summary file
SSA_STATES = {
    "01": ("Alabama", "AL"), "02": ("Alaska", "AK"), "03": ("Arizona", "AZ"), "04": ("Arkansas", "AR"),
    "05": ("California", "CA"), "06": ("Colorado", "CO"), "07": ("Connecticut", "CT"), "08": ("Delaware", "DE"),
    "09": ("District of Columbia", "DC"), "10": ("Florida", "FL"), "11": ("Georgia", "GA"), "12": ("Hawaii", "HI"),
    "13": ("Idaho", "ID"), "14": ("Illinois", "IL"), "15": ("Indiana", "IN"), "16": ("Iowa", "IA"),
    "17": ("Kansas", "KS"), "18": ("Kentucky", "KY"), "19": ("Louisiana", "LA"), "20": ("Maine", "ME"),
    "21": ("Maryland", "MD"), "22": ("Massachusetts", "MA"), "23": ("Michigan", "MI"), "24": ("Minnesota", "MN"),
    "25": ("Mississippi", "MS"), "26": ("Missouri", "MO"), "27": ("Montana", "MT"), "28": ("Nebraska", "NE"),
    "29": ("Nevada", "NV"), "30": ("New Hampshire", "NH"), "31": ("New Jersey", "NJ"), "32": ("New Mexico", "NM"),
    "33": ("New York", "NY"), "34": ("North Carolina", "NC"), "35": ("North Dakota", "ND"), "36": ("Ohio", "OH"),
    "37": ("Oklahoma", "OK"), "38": ("Oregon", "OR"), "39": ("Pennsylvania", "PA"), "40": ("Puerto Rico", "PR"),
    "41": ("Rhode Island", "RI"), "42": ("South Carolina", "SC"), "43": ("South Dakota", "SD"),
    "44": ("Tennessee", "TN"), "45": ("Texas", "TX"), "46": ("Utah", "UT"), "47": ("Vermont", "VT"),
    "48": ("Virgin Islands", "VI"), "49": ("Virginia", "VA"), "50": ("Washington", "WA"),
    "51": ("West Virginia", "WV"), "52": ("Wisconsin", "WI"), "53": ("Wyoming", "WY"), "54": ("Other", "--"),
}

EXPORT_DIR = config.ROOT / "powerbi" / "data"

FEATURE_LABELS = {
    "log_op_paid": "Outpatient spend", "log_ip_paid": "Inpatient spend", "log_prof_paid": "Professional spend",
    "log_rx_paid": "Part D spend", "log_total_paid": "Total spend", "prof_claims": "Professional claims",
    "ip_stays": "Inpatient stays", "ed_visits": "ED visits", "rx_fills": "Part D fills",
    "readmissions": "Readmissions", "chronic_count": "Chronic condition count", "medical_months": "Medical months",
    "rx_months": "Part D months", "hmo_months": "HMO months", "rx_classes": "Drug classes filled",
    "rx_ingredients": "Distinct ingredients", "age": "Age", "female": "Female", "esrd": "ESRD",
    "race_black": "Race: Black", "race_hispanic": "Race: Hispanic", "race_other": "Race: Other",
    **{c.lower(): f"Condition: {label}" for c, label in config.CHRONIC.items()},
}


def _states(con) -> None:
    df = pd.DataFrame([(k, v[0], v[1]) for k, v in SSA_STATES.items()], columns=["state_code", "state", "state_abbr"])
    con.register("states_df", df)
    con.execute("CREATE OR REPLACE TABLE dim_state AS SELECT * FROM states_df")
    con.unregister("states_df")


QUERIES = {
    "fact_member_year": """
SELECT year::BIGINT AS year, member_id, age, age_band, sex, race, state_code, esrd::INT AS esrd, died_in_year::INT AS died_in_year,
       medical_months, rx_months, hmo_months, chronic_count,
       {chronic},
       ip_paid, op_paid, prof_paid, rx_paid, medical_paid, total_paid,
       ip_stays, ed_visits, prof_claims, rx_fills, index_stays, readmissions::BIGINT AS readmissions, spend_tier
FROM member_year""",
    "fact_claims_month": """
SELECT CAST(date_trunc('month', c.service_date) AS DATE) AS month, c.setting,
       {chapter} AS dx_chapter, m.state_code, m.age_band, m.sex,
       count(*) AS claims, count(DISTINCT c.member_id) AS members, round(sum(c.paid), 2) AS paid,
       round(sum(c.member_resp), 2) AS member_resp
FROM medical_claims c
JOIN member_year m ON m.member_id = c.member_id AND m.year = year(c.service_date)
GROUP BY ALL""",
    "fact_rx_month": """
SELECT CAST(date_trunc('month', p.service_date) AS DATE) AS month,
       coalesce(k.drug_class, 'Other / unclassified') AS drug_class,
       count(*) AS fills, count(DISTINCT p.member_id) AS members, round(sum(p.total_cost), 2) AS total_cost,
       round(sum(p.patient_pay), 2) AS patient_pay, sum(p.days_supply) AS days_supply
FROM pde p
LEFT JOIN (SELECT ndc, min(drug_class) AS drug_class FROM ndc_class GROUP BY ndc) k USING (ndc)
WHERE p.service_date IS NOT NULL
GROUP BY ALL""",
    "fact_adherence": "SELECT member_id, year, drug_class, fills, round(pdc, 4) AS pdc, adherent::INT AS adherent FROM adherence",
    "fact_readmission": """
SELECT claim_id, member_id, year, admit_date, discharge_date, length_of_stay, round(paid, 2) AS paid,
       drg, primary_dx, dx_chapter, readmitted_30d::INT AS readmitted_30d FROM readmission""",
    "fact_high_cost": """
SELECT member_id, age_band, sex, chronic_count, round(paid_2009, 2) AS paid_2009, round(paid_2010, 2) AS paid_2010,
       high_cost_2010::INT AS high_cost_2010, round(risk_score, 5) AS risk_score, risk_decile FROM high_cost_scores""",
    "dim_member": """
SELECT member_id, arg_max(sex, year) AS sex, arg_max(race, year) AS race, arg_max(state_code, year) AS state_code,
       min(year(birth_date)) AS birth_year, max(death_date) AS death_date FROM beneficiary GROUP BY member_id""",
    "dim_date": """
SELECT CAST(d AS DATE) AS date, year(d) AS year, quarter(d) AS quarter, month(d) AS month_num,
       strftime(d, '%b') AS month_name, strftime(d, '%Y-%m') AS year_month
FROM range(DATE '2008-01-01', DATE '2011-01-01', INTERVAL 1 MONTH) t(d)""",
    "fact_condition": """
SELECT year::BIGINT AS year, member_id, condition, total_paid FROM (
  UNPIVOT (SELECT year, member_id, total_paid, {chronic} FROM member_year)
  ON {chronic_names} INTO NAME flag VALUE has_flag
) u JOIN condition_names USING (flag) WHERE has_flag = 1""",
    "dim_state": "SELECT * FROM dim_state",
    "dim_year": "SELECT DISTINCT year::BIGINT AS year, 'CY ' || year AS year_label FROM member_year ORDER BY 1",
    "dim_age_band": """
SELECT * FROM (VALUES ('Under 65', 1), ('65-74', 2), ('75-84', 3), ('85+', 4)) t(age_band, sort_order)""",
    "dim_sex": "SELECT * FROM (VALUES ('Female'), ('Male')) t(sex)",
    "dim_spend_tier": """
SELECT * FROM (VALUES ('Top 1%', 1), ('Top 2-5%', 2), ('Top 6-10%', 3), ('Top 11-50%', 4), ('Bottom 50%', 5))
  t(spend_tier, sort_order)""",
}


def run(con, out: Path = EXPORT_DIR) -> dict[str, int]:
    out.mkdir(parents=True, exist_ok=True)
    _states(con)
    chronic = ", ".join(f"{c.lower()}::INT AS {c.lower()}" for c in config.CHRONIC)
    chronic_names = ", ".join(c.lower() for c in config.CHRONIC)
    names = pd.DataFrame([(c.lower(), label) for c, label in config.CHRONIC.items()], columns=["flag", "condition"])
    con.register("condition_names", names)
    sizes = {}
    for name, q in QUERIES.items():
        sql = q.format(chronic=chronic, chronic_names=chronic_names, chapter=chapter_sql("c.primary_dx"))
        path = out / f"{name}.parquet"
        con.execute(f"COPY ({sql}) TO '{path.as_posix()}' (FORMAT parquet, COMPRESSION snappy)")
        sizes[name] = con.execute(f"SELECT count(*) FROM read_parquet('{path.as_posix()}')").fetchall()[0][0]
    labels = pd.DataFrame(list(FEATURE_LABELS.items()), columns=["feature", "feature_label"])
    con.register("feature_labels", labels)
    extra = {
        "high_cost_model_metrics": "SELECT row_number() OVER () AS sort_order, * FROM read_csv('{src}')",
        "high_cost_feature_importance": "SELECT f.*, coalesce(l.feature_label, f.feature) AS feature_label "
                                        "FROM read_csv('{src}') f LEFT JOIN feature_labels l USING (feature)",
    }
    for f, q in extra.items():
        src = config.RESULTS_DIR / f"{f}.csv"
        if src.exists():
            con.execute(f"COPY ({q.format(src=src.as_posix())}) TO "
                        f"'{(out / f'{f}.parquet').as_posix()}' (FORMAT parquet, COMPRESSION snappy)")
    return sizes
