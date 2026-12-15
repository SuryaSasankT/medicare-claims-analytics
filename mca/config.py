"""Paths, data sources and analysis settings."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW_DIR = ROOT / "data" / "raw"
DB_PATH = ROOT / "data" / "claims.duckdb"
CACHE_DIR = ROOT / "data" / "cache"
RESULTS_DIR = ROOT / "results"

SAMPLE = 2                       # DE-SynPUF has 20 independent samples; each is ~5% of the synthetic population
YEARS = (2008, 2009, 2010)

_CMS = "https://www.cms.gov/research-statistics-data-and-systems/downloadable-public-use-files/synpufs/downloads"
_DL = "https://downloads.cms.gov/files"


def source_files(sample: int = SAMPLE) -> dict[str, str]:
    """File name -> download URL for one DE-SynPUF sample (CMS 2008-2010 Data Entrepreneurs' Synthetic PUF)."""
    s = sample
    files = {f"DE1_0_{y}_Beneficiary_Summary_File_Sample_{s}.zip":
             f"{_CMS}/de1_0_{y}_beneficiary_summary_file_sample_{s}.zip" for y in YEARS}
    files[f"DE1_0_2008_to_2010_Inpatient_Claims_Sample_{s}.zip"] = f"{_CMS}/de1_0_2008_to_2010_inpatient_claims_sample_{s}.zip"
    files[f"DE1_0_2008_to_2010_Outpatient_Claims_Sample_{s}.zip"] = f"{_CMS}/de1_0_2008_to_2010_outpatient_claims_sample_{s}.zip"
    for part in ("A", "B"):
        files[f"DE1_0_2008_to_2010_Carrier_Claims_Sample_{s}{part}.zip"] = f"{_DL}/DE1_0_2008_to_2010_Carrier_Claims_Sample_{s}{part}.zip"
    files[f"DE1_0_2008_to_2010_Prescription_Drug_Events_Sample_{s}.zip"] = f"{_DL}/DE1_0_2008_to_2010_Prescription_Drug_Events_Sample_{s}.zip"
    return files


# Chronic condition flags in the beneficiary summary file (1 = yes, 2 = no)
CHRONIC = {
    "SP_ALZHDMTA": "Alzheimer's or related dementia", "SP_CHF": "Heart failure",
    "SP_CHRNKIDN": "Chronic kidney disease", "SP_CNCR": "Cancer", "SP_COPD": "COPD",
    "SP_DEPRESSN": "Depression", "SP_DIABETES": "Diabetes", "SP_ISCHMCHT": "Ischemic heart disease",
    "SP_OSTEOPRS": "Osteoporosis", "SP_RA_OA": "Rheumatoid arthritis or osteoarthritis",
    "SP_STRKETIA": "Stroke or transient ischemic attack",
}

# Part D adherence measures (CMS star-rating style): ATC class prefixes that define each measure
ADHERENCE_CLASSES = {
    "Statins": ("C10AA", "C10BA", "C10BX"),
    "RAS antagonists": ("C09A", "C09B", "C09C", "C09D", "C09XA"),
    "Diabetes (non-insulin)": ("A10B",),
}
PDC_THRESHOLD = 0.80
READMIT_WINDOW_DAYS = 30
HIGH_COST_TOP_SHARE = 0.10     # target: next year's top 10% of total spending
