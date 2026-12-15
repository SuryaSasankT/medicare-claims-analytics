"""Part D drug classes, adherence (PDC) and polypharmacy.

Drug classes come from the NLM RxNav APIs, walking from an ATC class to its ingredients, then to every
clinical/branded product of those ingredients, then to every NDC ever linked to those products.
Going class -> NDC (rather than NDC -> class) matters here: the PDE file has ~270k distinct NDCs
with a long tail, so mapping NDCs by volume would leave most fills unclassified.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

from mca import config

RXNAV = "https://rxnav.nlm.nih.gov/REST"
CACHE = config.CACHE_DIR / "rxnav.json"

# Therapeutic classes shown in the dashboards: label -> ATC prefixes.
# The three adherence classes come first and match config.ADHERENCE_CLASSES.
DRUG_CLASSES: dict[str, tuple[str, ...]] = {
    **config.ADHERENCE_CLASSES,
    "Insulins": ("A10A",),
    "Beta blockers": ("C07",),
    "Calcium channel blockers": ("C08",),
    "Diuretics": ("C03",),
    "Antithrombotics": ("B01A",),
    "Proton pump inhibitors": ("A02BC",),
    "Thyroid hormones": ("H03A",),
    "Antidepressants": ("N06A",),
    "Opioids": ("N02A",),
    "Antiepileptics": ("N03A",),
    "Inhaled respiratory": ("R03A", "R03B"),
    "Bisphosphonates": ("M05BA", "M05BB"),
}
PRODUCT_TTYS = "SCD SBD GPCK BPCK"  # urlencode turns spaces into +


class _RxNav:
    """Small cached, rate-limited RxNav client (NLM asks for at most 20 requests/second)."""

    def __init__(self, rate: float = 15.0):
        self.cache: dict[str, object] = json.loads(CACHE.read_text()) if CACHE.exists() else {}
        self.lock = threading.Lock()
        self.min_gap = 1.0 / rate
        self.last = 0.0

    def get(self, path: str, **params) -> dict:
        url = f"{RXNAV}/{path}?{urllib.parse.urlencode(params)}"
        if url in self.cache:
            return self.cache[url]
        with self.lock:
            wait = self.last + self.min_gap - time.time()
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "medicare-claims-analytics"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.load(r)
                break
            except urllib.error.HTTPError as e:
                if e.code in (400, 404):      # unknown class or concept: treat as empty
                    data = {}
                    break
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
        with self.lock:
            self.cache[url] = data
        return data

    def save(self) -> None:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(self.cache))


def _ingredients(rx: _RxNav, atc: str) -> dict[str, str]:
    data = rx.get("rxclass/classMembers.json", classId=atc, relaSource="ATC", ttys="IN MIN PIN")
    members = (data.get("drugMemberGroup") or {}).get("drugMember", [])
    return {m["minConcept"]["rxcui"]: m["minConcept"]["name"] for m in members}


def _products(rx: _RxNav, ingredient: str) -> list[str]:
    data = rx.get(f"rxcui/{ingredient}/related.json", tty=PRODUCT_TTYS)
    out = []
    for grp in (data.get("relatedGroup") or {}).get("conceptGroup", []) or []:
        out += [c["rxcui"] for c in grp.get("conceptProperties", []) or []]
    return out


def _ndcs(rx: _RxNav, product: str) -> list[str]:
    data = rx.get(f"rxcui/{product}/allhistoricalndcs.json", history=2)
    out = []
    for t in (data.get("historicalNdcConcept") or {}).get("historicalNdcTime", []) or []:
        for nd in t.get("ndcTime", []) or []:
            out += nd.get("ndc", [])
    return out


def build_ndc_classes() -> pd.DataFrame:
    """NDC -> drug class and ingredient, for every class in DRUG_CLASSES."""
    rx = _RxNav()
    rows = []
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for label, prefixes in DRUG_CLASSES.items():
                ingr: dict[str, str] = {}
                for p in prefixes:
                    ingr.update(_ingredients(rx, p))
                prods = dict(zip(ingr, pool.map(lambda i: _products(rx, i), ingr)))
                pairs = [(i, p) for i, ps in prods.items() for p in ps]
                for (i, _), nd in zip(pairs, pool.map(lambda ip: _ndcs(rx, ip[1]), pairs)):
                    rows += [(n, label, ingr[i]) for n in nd]
                print(f"  {label:<26} {len(ingr):>3} ingredients {len(pairs):>5} products")
    finally:
        rx.save()
    df = pd.DataFrame(rows, columns=["ndc", "drug_class", "ingredient"]).drop_duplicates()
    # An NDC can map to two ingredients of the same class (combination products): keep one row per NDC+class
    df = df.groupby(["ndc", "drug_class"], as_index=False)["ingredient"].agg(lambda s: " / ".join(sorted(set(s))))
    return df


def load_classes(con) -> None:
    df = build_ndc_classes()
    con.register("ndc_df", df)
    con.execute("CREATE OR REPLACE TABLE ndc_class AS SELECT * FROM ndc_df")
    con.unregister("ndc_df")
    cov = con.execute("""
        SELECT count(DISTINCT p.event_id) * 100.0 / (SELECT count(*) FROM pde)
        FROM pde p JOIN ndc_class c USING (ndc)""").fetchone()[0]
    print(f"  {len(df):,} NDCs classified; {cov:.1f}% of PDE fills fall in a tracked class")


def build_adherence(con) -> None:
    """Proportion of days covered per member, year and adherence class (CMS star-measure style).

    Denominator: first fill date to Dec 31 (or death). Members need two or more fills in the class.
    Overlapping supply from early refills is shifted forward, as in the PQA method.
    """
    classes = ", ".join(f"'{c}'" for c in config.ADHERENCE_CLASSES)
    con.execute(f"""
CREATE OR REPLACE TABLE adherence AS
WITH RECURSIVE fills AS (
  SELECT p.member_id, year(p.service_date) AS year, c.drug_class, p.service_date,
         greatest(p.days_supply, 1) AS days
  FROM pde p JOIN ndc_class c USING (ndc)
  WHERE c.drug_class IN ({classes}) AND p.service_date IS NOT NULL
),
ordered AS (
  SELECT *, row_number() OVER (PARTITION BY member_id, year, drug_class ORDER BY service_date) AS rn
  FROM fills
),
shifted AS (  -- recursive carry-forward of supply so early refills extend coverage
  SELECT member_id, year, drug_class, rn, service_date AS start_date, service_date + days AS end_date
  FROM ordered WHERE rn = 1
  UNION ALL
  SELECT o.member_id, o.year, o.drug_class, o.rn,
         greatest(o.service_date, s.end_date), greatest(o.service_date, s.end_date) + o.days
  FROM ordered o JOIN shifted s
    ON o.member_id = s.member_id AND o.year = s.year AND o.drug_class = s.drug_class AND o.rn = s.rn + 1
),
bounded AS (
  SELECT s.*, least(make_date(s.year, 12, 31), coalesce(b.death_date, make_date(s.year, 12, 31))) AS period_end
  FROM shifted s LEFT JOIN beneficiary b ON b.member_id = s.member_id AND b.year = s.year
),
member_year AS (
  SELECT member_id, year, drug_class, count(*) AS fills, min(start_date) AS first_fill, max(period_end) AS period_end,
         sum(greatest(0, least(end_date, period_end + 1) - start_date)) AS covered
  FROM bounded GROUP BY 1, 2, 3
)
SELECT member_id, year, drug_class, fills, first_fill,
       (period_end - first_fill + 1) AS days_in_period,
       least(1.0, covered * 1.0 / (period_end - first_fill + 1)) AS pdc,
       least(1.0, covered * 1.0 / (period_end - first_fill + 1)) >= {config.PDC_THRESHOLD} AS adherent
FROM member_year
WHERE fills >= 2 AND period_end > first_fill
""")


def build_polypharmacy(con) -> None:
    """Distinct ingredients filled per member-year (classified fills) and total fills."""
    con.execute("""
CREATE OR REPLACE TABLE polypharmacy AS
SELECT p.member_id, year(p.service_date) AS year,
       count(*) AS fills, sum(p.total_cost) AS rx_cost,
       count(DISTINCT c.ingredient) AS classified_ingredients,
       count(DISTINCT c.drug_class) AS classes
FROM pde p LEFT JOIN ndc_class c USING (ndc)
GROUP BY 1, 2
""")


def build(con) -> None:
    load_classes(con)
    build_adherence(con)
    build_polypharmacy(con)
