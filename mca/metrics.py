"""Cost and utilization measures built on the claims mart.

member_year     one row per member and year: enrollment, age, chronic conditions, spend by setting,
                ED visits, inpatient stays, readmissions
readmission     one row per index inpatient stay with a 30-day readmission flag
icd9_chapter    ICD-9-CM chapter lookup by code range
"""
from __future__ import annotations

import pandas as pd

from mca import config

# ICD-9-CM chapters (numeric ranges on the 3-digit category; V and E codes handled separately)
ICD9_CHAPTERS = [
    (1, 139, "Infectious and parasitic"), (140, 239, "Neoplasms"),
    (240, 279, "Endocrine, nutritional, metabolic"), (280, 289, "Blood"),
    (290, 319, "Mental disorders"), (320, 389, "Nervous system and sense organs"),
    (390, 459, "Circulatory"), (460, 519, "Respiratory"), (520, 579, "Digestive"),
    (580, 629, "Genitourinary"), (630, 679, "Pregnancy"), (680, 709, "Skin"),
    (710, 739, "Musculoskeletal"), (740, 759, "Congenital"), (760, 779, "Perinatal"),
    (780, 799, "Symptoms and ill-defined"), (800, 999, "Injury and poisoning"),
]


def chapter_sql(col: str) -> str:
    """SQL CASE expression mapping an ICD-9 code column to its chapter."""
    num = f"try_cast(substr({col}, 1, 3) AS INTEGER)"
    whens = "\n".join(f"    WHEN {num} BETWEEN {lo} AND {hi} THEN '{name}'" for lo, hi, name in ICD9_CHAPTERS)
    return (f"CASE WHEN {col} IS NULL THEN 'Not coded'\n    WHEN {col} LIKE 'V%' THEN 'Supplementary (V codes)'\n"
            f"    WHEN {col} LIKE 'E%' THEN 'External causes'\n{whens}\n    ELSE 'Other' END")


def build_readmissions(con) -> None:
    """30-day all-cause readmissions.

    Index stay: any inpatient stay discharged alive with at least 30 days of follow-up inside the data
    (discharge on or before 2010-12-01). A same-day or next-day admission at a different stay is treated
    as a transfer, not a readmission. The readmission must start 2-30 days after discharge.
    """
    w = config.READMIT_WINDOW_DAYS
    con.execute(f"""
CREATE OR REPLACE TABLE readmission AS
WITH stays AS (
  SELECT i.*, lead(admit_date) OVER (PARTITION BY member_id ORDER BY admit_date, claim_id) AS next_admit,
         lead(claim_id) OVER (PARTITION BY member_id ORDER BY admit_date, claim_id) AS next_claim
  FROM inpatient i WHERE admit_date IS NOT NULL
),
flagged AS (
  SELECT s.*, b.death_date,
         (next_admit - discharge_date) AS gap_days
  FROM stays s
  LEFT JOIN beneficiary b ON b.member_id = s.member_id AND b.year = year(s.discharge_date)
)
SELECT claim_id, member_id, admit_date, discharge_date, year(discharge_date) AS year,
       paid, drg, dx1 AS primary_dx, {chapter_sql('dx1')} AS dx_chapter,
       (discharge_date - admit_date) AS length_of_stay,
       coalesce(gap_days BETWEEN 2 AND {w}, false) AS readmitted_30d,
       CASE WHEN gap_days BETWEEN 2 AND {w} THEN next_claim END AS readmit_claim_id
FROM flagged
WHERE discharge_date <= DATE '2010-12-01'
  AND (death_date IS NULL OR death_date > discharge_date)
""")


def build_member_year(con) -> None:
    chronic = list(config.CHRONIC)
    n_chronic = " + ".join(f"{c.lower()}::INT" for c in chronic)
    con.execute(f"""
CREATE OR REPLACE TABLE member_year AS
WITH med AS (
  SELECT member_id, year(service_date) AS year,
         sum(paid) FILTER (WHERE setting = 'Inpatient') AS ip_paid,
         sum(paid) FILTER (WHERE setting IN ('Outpatient', 'Outpatient ED')) AS op_paid,
         sum(paid) FILTER (WHERE setting = 'Professional') AS prof_paid,
         count(*) FILTER (WHERE setting = 'Inpatient') AS ip_stays,
         count(*) FILTER (WHERE setting = 'Outpatient ED') AS ed_visits,
         count(*) FILTER (WHERE setting = 'Professional') AS prof_claims
  FROM medical_claims GROUP BY 1, 2
),
rx AS (SELECT member_id, year(service_date) AS year, count(*) AS rx_fills, sum(total_cost) AS rx_paid,
              sum(patient_pay) AS rx_member_pay
       FROM pde GROUP BY 1, 2),
ra AS (SELECT member_id, year, count(*) AS index_stays, sum(readmitted_30d::INT) AS readmissions
       FROM readmission GROUP BY 1, 2)
SELECT b.year, b.member_id, b.sex, b.race, b.state_code, b.esrd,
       b.year - year(b.birth_date) AS age,
       CASE WHEN b.year - year(b.birth_date) < 65 THEN 'Under 65'
            WHEN b.year - year(b.birth_date) < 75 THEN '65-74'
            WHEN b.year - year(b.birth_date) < 85 THEN '75-84' ELSE '85+' END AS age_band,
       b.death_date IS NOT NULL AND year(b.death_date) = b.year AS died_in_year,
       greatest(b.months_part_a, b.months_part_b) AS medical_months,
       b.months_part_d AS rx_months, b.months_hmo AS hmo_months,
       {", ".join(f"b.{c.lower()}" for c in chronic)},
       {n_chronic} AS chronic_count,
       coalesce(med.ip_paid, 0) AS ip_paid, coalesce(med.op_paid, 0) AS op_paid,
       coalesce(med.prof_paid, 0) AS prof_paid, coalesce(rx.rx_paid, 0) AS rx_paid,
       coalesce(med.ip_paid, 0) + coalesce(med.op_paid, 0) + coalesce(med.prof_paid, 0) AS medical_paid,
       coalesce(med.ip_paid, 0) + coalesce(med.op_paid, 0) + coalesce(med.prof_paid, 0)
         + coalesce(rx.rx_paid, 0) AS total_paid,
       coalesce(med.ip_stays, 0) AS ip_stays, coalesce(med.ed_visits, 0) AS ed_visits,
       coalesce(med.prof_claims, 0) AS prof_claims, coalesce(rx.rx_fills, 0) AS rx_fills,
       coalesce(ra.index_stays, 0) AS index_stays, coalesce(ra.readmissions, 0) AS readmissions
FROM beneficiary b
LEFT JOIN med ON med.member_id = b.member_id AND med.year = b.year
LEFT JOIN rx  ON rx.member_id  = b.member_id AND rx.year  = b.year
LEFT JOIN ra  ON ra.member_id  = b.member_id AND ra.year  = b.year
""")
    # Spend rank within year (for cost concentration)
    con.execute("""
CREATE OR REPLACE TABLE member_year AS
SELECT *, percent_rank() OVER (PARTITION BY year ORDER BY total_paid DESC) AS spend_pct_rank,
       CASE WHEN percent_rank() OVER (PARTITION BY year ORDER BY total_paid DESC) < 0.01 THEN 'Top 1%'
            WHEN percent_rank() OVER (PARTITION BY year ORDER BY total_paid DESC) < 0.05 THEN 'Top 2-5%'
            WHEN percent_rank() OVER (PARTITION BY year ORDER BY total_paid DESC) < 0.10 THEN 'Top 6-10%'
            WHEN percent_rank() OVER (PARTITION BY year ORDER BY total_paid DESC) < 0.50 THEN 'Top 11-50%'
            ELSE 'Bottom 50%' END AS spend_tier
FROM member_year
""")


def build(con) -> None:
    build_readmissions(con)
    build_member_year(con)


# ---------------------------------------------------------------- summary queries used by reports/apps

def pmpm(con) -> pd.DataFrame:
    """Per member per month spend by year; medical uses medical months, pharmacy uses Part D months."""
    return con.execute("""
SELECT year, count(*) AS members,
       sum(medical_months) AS medical_member_months, sum(rx_months) AS rx_member_months,
       sum(ip_paid) / sum(medical_months) AS ip_pmpm, sum(op_paid) / sum(medical_months) AS op_pmpm,
       sum(prof_paid) / sum(medical_months) AS prof_pmpm,
       sum(medical_paid) / sum(medical_months) AS medical_pmpm,
       sum(rx_paid) / nullif(sum(rx_months), 0) AS rx_pmpm
FROM member_year GROUP BY year ORDER BY year
""").df()


def concentration(con) -> pd.DataFrame:
    return con.execute("""
SELECT year,
       sum(total_paid) FILTER (WHERE spend_pct_rank < 0.01) / sum(total_paid) AS top1_share,
       sum(total_paid) FILTER (WHERE spend_pct_rank < 0.05) / sum(total_paid) AS top5_share,
       sum(total_paid) FILTER (WHERE spend_pct_rank < 0.10) / sum(total_paid) AS top10_share,
       sum(total_paid) FILTER (WHERE spend_pct_rank >= 0.50) / sum(total_paid) AS bottom50_share
FROM member_year GROUP BY year ORDER BY year
""").df()


def utilization(con) -> pd.DataFrame:
    return con.execute("""
SELECT year, 12000.0 * sum(ip_stays) / sum(medical_months) AS admits_per_1000,
       12000.0 * sum(ed_visits) / sum(medical_months) AS ed_visits_per_1000,
       sum(readmissions) * 1.0 / nullif(sum(index_stays), 0) AS readmit_rate_30d
FROM member_year GROUP BY year ORDER BY year
""").df()


def adherence_summary(con) -> pd.DataFrame:
    return con.execute("""
SELECT year, drug_class, count(*) AS eligible_members, avg(pdc) AS mean_pdc,
       avg(adherent::INT) AS pct_adherent
FROM adherence GROUP BY 1, 2 ORDER BY 2, 1
""").df()
