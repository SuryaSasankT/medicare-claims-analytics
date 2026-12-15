"""Load one DE-SynPUF sample into a DuckDB claims mart.

Tables built
------------
beneficiary      one row per member per year (enrollment, demographics, chronic flags)
inpatient        one row per inpatient stay (claim segments collapsed)
outpatient       one row per outpatient claim, with an ED flag
carrier_line     one row per professional service line (13 line slots unpivoted)
pde              one row per Part D prescription drug event
medical_claims   inpatient + outpatient + carrier at claim level in one shape
diagnosis        long table of claim diagnoses (claim_id, position, icd9)
"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

import duckdb

from mca import config

CHRONIC_COLS = list(config.CHRONIC)


def _csv(folder: Path, pattern: str) -> str:
    hits = sorted(folder.glob(pattern))
    if not hits:
        raise FileNotFoundError(f"no file matching {pattern} in {folder}; run python -m mca.download first")
    return "[" + ", ".join(f"'{h.as_posix()}'" for h in hits) + "]"


def _read(src: str) -> str:
    return f"read_csv({src}, header=true, all_varchar=true, union_by_name=true, filename=true)"


def _date(col: str) -> str:
    return f"try_strptime(nullif({col}, ''), '%Y%m%d')::DATE"


def _num(col: str) -> str:
    return f"coalesce(try_cast(nullif({col}, '') AS DOUBLE), 0)"


def connect(db_path: Path = config.DB_PATH, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db_path), read_only=read_only)
    if not read_only:
        tmp = db_path.parent / "duckdb_tmp"
        tmp.mkdir(exist_ok=True)
        con.execute(f"SET temp_directory='{tmp.as_posix()}'; SET memory_limit='4GB'; SET threads=2;"
                    "SET preserve_insertion_order=false;")
    return con


def build(sample: int = config.SAMPLE, db_path: Path = config.DB_PATH, raw_dir: Path | None = None) -> None:
    folder = raw_dir or (config.RAW_DIR / f"sample_{sample}")
    con = connect(db_path)
    t0 = time.time()

    flags = ",\n".join(f"  ({c} = '1') AS {c.lower()}" for c in CHRONIC_COLS)
    con.execute(f"""
CREATE OR REPLACE TABLE beneficiary AS
SELECT
  CAST(regexp_extract(filename, '(20[0-9]{{2}})_Beneficiary', 1) AS INTEGER) AS year,
  DESYNPUF_ID AS member_id,
  {_date('BENE_BIRTH_DT')} AS birth_date,
  {_date('BENE_DEATH_DT')} AS death_date,
  CASE BENE_SEX_IDENT_CD WHEN '1' THEN 'Male' WHEN '2' THEN 'Female' ELSE 'Unknown' END AS sex,
  CASE BENE_RACE_CD WHEN '1' THEN 'White' WHEN '2' THEN 'Black' WHEN '3' THEN 'Other'
       WHEN '5' THEN 'Hispanic' ELSE 'Unknown' END AS race,
  (BENE_ESRD_IND = 'Y') AS esrd,
  SP_STATE_CODE AS state_code,
  BENE_COUNTY_CD AS county_code,
  CAST({_num('BENE_HI_CVRAGE_TOT_MONS')} AS INTEGER) AS months_part_a,
  CAST({_num('BENE_SMI_CVRAGE_TOT_MONS')} AS INTEGER) AS months_part_b,
  CAST({_num('BENE_HMO_CVRAGE_TOT_MONS')} AS INTEGER) AS months_hmo,
  CAST({_num('PLAN_CVRG_MOS_NUM')} AS INTEGER) AS months_part_d,
{flags},
  {_num('MEDREIMB_IP')} AS reimb_ip, {_num('MEDREIMB_OP')} AS reimb_op, {_num('MEDREIMB_CAR')} AS reimb_car,
  {_num('BENRES_IP')} + {_num('BENRES_OP')} + {_num('BENRES_CAR')} AS member_resp
FROM {_read(_csv(folder, '*Beneficiary_Summary_File*.csv'))}
""")

    dx_ip = ", ".join(f"max(nullif(ICD9_DGNS_CD_{i}, '')) AS dx{i}" for i in range(1, 11))
    con.execute(f"""
CREATE OR REPLACE TABLE inpatient AS
SELECT
  CLM_ID AS claim_id, DESYNPUF_ID AS member_id,
  min({_date('CLM_FROM_DT')}) AS from_date, max({_date('CLM_THRU_DT')}) AS thru_date,
  min({_date('CLM_ADMSN_DT')}) AS admit_date, max({_date('NCH_BENE_DSCHRG_DT')}) AS discharge_date,
  sum({_num('CLM_PMT_AMT')}) AS paid,
  sum({_num('NCH_BENE_IP_DDCTBL_AMT')}) AS member_deductible,
  max(CAST({_num('CLM_UTLZTN_DAY_CNT')} AS INTEGER)) AS utilization_days,
  max(nullif(CLM_DRG_CD, '')) AS drg, max(nullif(PRVDR_NUM, '')) AS provider_id,
  max(nullif(ADMTNG_ICD9_DGNS_CD, '')) AS admit_dx, {dx_ip}
FROM {_read(_csv(folder, '*Inpatient_Claims*.csv'))}
GROUP BY 1, 2
""")
    # Fill missing admit/discharge dates from claim dates
    con.execute("""
UPDATE inpatient SET admit_date = coalesce(admit_date, from_date),
                     discharge_date = coalesce(discharge_date, thru_date)
""")

    hcpcs_any_ed = " OR ".join(f"HCPCS_CD_{i} IN ('99281','99282','99283','99284','99285')" for i in range(1, 46))
    dx_op = ", ".join(f"nullif(ICD9_DGNS_CD_{i}, '') AS dx{i}" for i in range(1, 11))
    con.execute(f"""
CREATE OR REPLACE TABLE outpatient AS
SELECT
  CLM_ID AS claim_id, DESYNPUF_ID AS member_id, CAST(SEGMENT AS INTEGER) AS segment,
  {_date('CLM_FROM_DT')} AS from_date, {_date('CLM_THRU_DT')} AS thru_date,
  {_num('CLM_PMT_AMT')} AS paid,
  {_num('NCH_BENE_PTB_DDCTBL_AMT')} + {_num('NCH_BENE_PTB_COINSRNC_AMT')} AS member_resp,
  nullif(PRVDR_NUM, '') AS provider_id,
  ({hcpcs_any_ed}) AS is_ed, {dx_op}
FROM {_read(_csv(folder, '*Outpatient_Claims*.csv'))}
""")

    # Carrier: unpivot the 13 line slots. Read once into a slim staging table first.
    slot_cols = []
    for i in range(1, 14):
        slot_cols += [f"HCPCS_CD_{i}", f"LINE_NCH_PMT_AMT_{i}", f"LINE_ALOWD_CHRG_AMT_{i}",
                      f"LINE_BENE_PTB_DDCTBL_AMT_{i}", f"LINE_COINSRNC_AMT_{i}", f"LINE_ICD9_DGNS_CD_{i}"]
    keep = ["DESYNPUF_ID", "CLM_ID", "CLM_FROM_DT", "CLM_THRU_DT", "ICD9_DGNS_CD_1", "ICD9_DGNS_CD_2"] + slot_cols
    con.execute(f"CREATE OR REPLACE TEMP TABLE carrier_raw AS SELECT {', '.join(keep)} "
                f"FROM {_read(_csv(folder, '*Carrier_Claims*.csv'))}")
    lines = " UNION ALL ".join(f"""
SELECT CLM_ID AS claim_id, DESYNPUF_ID AS member_id, {_date('CLM_FROM_DT')} AS from_date,
       {i} AS line_no, nullif(HCPCS_CD_{i}, '') AS hcpcs,
       {_num(f'LINE_NCH_PMT_AMT_{i}')} AS paid, {_num(f'LINE_ALOWD_CHRG_AMT_{i}')} AS allowed,
       {_num(f'LINE_BENE_PTB_DDCTBL_AMT_{i}')} + {_num(f'LINE_COINSRNC_AMT_{i}')} AS member_resp,
       coalesce(nullif(LINE_ICD9_DGNS_CD_{i}, ''), nullif(ICD9_DGNS_CD_1, '')) AS dx
FROM carrier_raw WHERE nullif(HCPCS_CD_{i}, '') IS NOT NULL OR {_num(f'LINE_NCH_PMT_AMT_{i}')} <> 0""" for i in range(1, 14))
    con.execute(f"CREATE OR REPLACE TABLE carrier_line AS {lines}")
    con.execute("DROP TABLE carrier_raw")

    con.execute(f"""
CREATE OR REPLACE TABLE pde AS
SELECT PDE_ID AS event_id, DESYNPUF_ID AS member_id, {_date('SRVC_DT')} AS service_date,
       nullif(PROD_SRVC_ID, '') AS ndc, {_num('QTY_DSPNSD_NUM')} AS quantity,
       CAST({_num('DAYS_SUPLY_NUM')} AS INTEGER) AS days_supply,
       {_num('PTNT_PAY_AMT')} AS patient_pay, {_num('TOT_RX_CST_AMT')} AS total_cost
FROM {_read(_csv(folder, '*Prescription_Drug_Events*.csv'))}
""")

    con.execute("""
CREATE OR REPLACE TABLE medical_claims AS
SELECT claim_id, member_id, 'Inpatient' AS setting, admit_date AS service_date, paid,
       member_deductible AS member_resp, dx1 AS primary_dx, provider_id
FROM inpatient
UNION ALL
SELECT claim_id, member_id, CASE WHEN is_ed THEN 'Outpatient ED' ELSE 'Outpatient' END,
       from_date, paid, member_resp, dx1, provider_id
FROM outpatient
UNION ALL
SELECT claim_id, member_id, 'Professional', min(from_date), sum(paid), sum(member_resp),
       arg_min(dx, line_no), NULL
FROM carrier_line GROUP BY claim_id, member_id
""")
    con.execute("DELETE FROM medical_claims WHERE service_date IS NULL OR year(service_date) NOT BETWEEN 2008 AND 2010")

    dx_union = " UNION ALL ".join(
        f"SELECT claim_id, member_id, '{t}' AS setting, {i} AS position, dx{i} AS icd9 FROM {t} WHERE dx{i} IS NOT NULL"
        for t in ("inpatient", "outpatient") for i in range(1, 11))
    con.execute(f"CREATE OR REPLACE TABLE diagnosis AS {dx_union}")

    for t in ("beneficiary", "inpatient", "outpatient", "carrier_line", "pde", "medical_claims", "diagnosis"):
        n = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        print(f"  {t:<15} {n:>12,} rows")
    print(f"built {db_path.name} in {time.time() - t0:.0f}s")
    con.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sample", type=int, default=config.SAMPLE)
    args = ap.parse_args()
    build(args.sample)


if __name__ == "__main__":
    main()
