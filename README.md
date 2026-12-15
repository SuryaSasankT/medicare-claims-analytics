# Medicare Claims Analytics

An end-to-end claims analytics pipeline on CMS synthetic Medicare data. It covers cost, utilization, readmissions, Part D adherence and a next-year high-cost member model. Raw CSVs are loaded into a DuckDB claims mart, payer-style measures are computed in SQL, and the result is exported as a star schema for BI tools.

**Data:** CMS 2008-2010 Data Entrepreneurs' Synthetic Public Use File (DE-SynPUF), sample 2:
- 116k beneficiaries
- 66k inpatient stays
- 793k outpatient claims
- 9.2M professional service lines
- 5.6M Part D drug events

The data is synthetic. CMS states that it has very limited inferential research value. Results here demonstrate methods, not findings about Medicare.

## What it does

| Step | Module | Output |
|---|---|---|
| Download one DE-SynPUF sample (8 files) | `mca/download.py` | `data/raw/sample_N/*.csv` |
| Load into a claims mart | `mca/load.py` | `beneficiary`, `inpatient` (segments collapsed to stays), `outpatient` (ED flag from HCPCS 99281-99285), `carrier_line` (13 line slots unpivoted), `pde`, `medical_claims`, `diagnosis` |
| Drug classes, adherence, polypharmacy | `mca/pharmacy.py` | `ndc_class`, `adherence` (PDC), `polypharmacy` |
| Cost and utilization measures | `mca/metrics.py` | `readmission`, `member_year`, PMPM, cost concentration, admits and ED visits per 1,000 |
| High-cost member model | `mca/model.py` | `high_cost_scores`, metrics, permutation importance |
| BI export | `mca/export.py` | Parquet star schema in `powerbi/data/` |
| Power BI report | `powerbi/MedicareClaims.pbip` | 4-page report on a star-schema model with 40 DAX measures |
| Interactive dashboard | `app/streamlit_app.py` | Cost, utilization, pharmacy and model tabs with year, age, sex and state filters |

## Method notes

**Member months.**
- Medical PMPM divides by Part A/B months, using the larger of the two each year.
- Pharmacy PMPM divides by Part D months.

**30-day readmissions.**
- Index stays: every inpatient stay discharged alive with at least 30 days of follow-up in the data (discharged on or before 2010-12-01).
- A new stay 2 to 30 days after discharge counts as a readmission.
- A same-day or next-day admission is treated as a transfer.

**Drug classes.**
- Built from the ATC hierarchy via the NLM RxNav APIs.
- The walk goes class → ingredients (IN, MIN, PIN) → clinical and branded products → every historical NDC.
- The PDE file has about 270k distinct NDCs with a long tail, so mapping NDC-to-class by fill volume would leave most fills unclassified (the top 40k NDCs cover only 43% of fills). Going class-to-NDC classifies 192k NDCs and 50% of all fills into 15 therapeutic classes.

**Adherence.** Proportion of days covered, following the CMS Part D star measures:
- Statins, RAS antagonists, and non-insulin diabetes drugs.
- Members need two or more fills.
- Coverage runs from the first fill to Dec 31 (or death).
- Early refills carry their supply forward.
- Adherent means PDC ≥ 0.80.

**High-cost model.**
- Features from year t predict membership in the top 10% of total spend in year t+1.
- Trained on 2008 → 2009 and tested on 2009 → 2010, so the test year is never seen in training.
- Baselines: last year's spend alone, and a logistic regression.

## Results (sample 2)

**PMPM**

| Year | Medical PMPM | Inpatient | Outpatient | Professional | Part D PMPM |
|---|---|---|---|---|---|
| 2008 | $365 | $196 | $56 | $113 | $154 |
| 2009 | $384 | $190 | $68 | $127 | $129 |
| 2010 | $219 | $101 | $38 | $80 | $77 |

**Utilization and cost concentration**

| Year | Admits / 1,000 | ED visits / 1,000 | 30-day readmission | Top 1% share of spend | Top 10% share |
|---|---|---|---|---|---|
| 2008 | 253 | 212 | 13.2% | 14.5% | 55.4% |
| 2009 | 233 | 239 | 7.3% | 11.3% | 47.4% |
| 2010 | 127 | 130 | 4.1% | 13.0% | 48.3% |

Claims-based spend reconciles with the beneficiary summary file:
- Inpatient: within 0.1-5.5%.
- Professional: within 8%.

The 2010 drop in spend and utilization is a property of the synthetic file, which has fewer 2010 claims. It is not a trend.

**High-cost model (test: 2009 features → 2010 top 10%)**

| Model | AUROC | AUPRC | Recall in top 10% flagged | Share of next-year spend captured |
|---|---|---|---|---|
| Prior-year spend rank | 0.730 | 0.214 | 23.4% | 19.6% |
| Logistic regression | 0.770 | 0.272 | 30.9% | 23.4% |
| Gradient boosting | 0.771 | 0.296 | 31.3% | 23.6% |

The strongest features by permutation importance:
- Outpatient spend.
- Professional claim count.
- Part D spend.
- Prior total spend.
- ESRD status.
- Number of chronic conditions.

**Adherence.** Mean PDC is about 0.46, and 6-12% of members are adherent. Real Part D plans run near 0.80. The synthetic file randomizes fill timing within each member, which breaks refill regularity. The PDC logic is checked by the unit tests in `tests/`.

## Run it

```bash
pip install -r requirements.txt
python -m mca.download --sample 2       # ~1.6 GB of CSVs from cms.gov
python -m mca.pipeline                  # load, measures, model, exports (~2 min plus RxNav lookups)
python -m pytest -q tests
```

Then open the dashboard:

```bash
streamlit run app/streamlit_app.py
```

### Power BI

`powerbi/MedicareClaims.pbip` is a Power BI project (TMDL model and PBIR report, readable as text). It has four pages:

- **Cost Overview:** PMPM by service and year, spend by diagnosis chapter, and share of spend by member tier.
- **Utilization:** monthly spend by setting, readmission rate by diagnosis chapter, and spend per chronic condition.
- **Pharmacy:** adherence by star-measure class, and cost by therapeutic class.
- **High-Cost Model:** model comparison, actual high-cost rate by risk decile, and feature importance.

To open it:

1. Run the pipeline so `powerbi/data/` has the Parquet exports.
2. Open `MedicareClaims.pbip` in Power BI Desktop.
3. Set the `DataFolder` parameter (Transform data > Edit parameters) to your full path to `powerbi\data\`, ending with a backslash.
4. Refresh.

The committed files are the copy saved by Power BI Desktop after it opened, refreshed and rendered all four pages. `powerbi/build_pbip.py` writes a fresh copy of the same model and pages from the export schemas, with your own data path:

```bash
python powerbi/build_pbip.py --data-folder "D:\\work\\medicare-claims-analytics\\powerbi\\data\\"
```

RxNav responses are cached in `data/cache/rxnav.json`, so reruns are fast. Use `--skip-load` and `--skip-rxnav` to reuse an existing database.

## Layout

```
app/
  streamlit_app.py  interactive dashboard on the Parquet exports
powerbi/
  MedicareClaims.pbip, *.Report, *.SemanticModel   Power BI project
  build_pbip.py     generates the model and report pages
mca/
  config.py      paths, sources, measure settings
  download.py    fetch and unzip one DE-SynPUF sample
  load.py        DuckDB claims mart
  pharmacy.py    RxNav drug classes, PDC adherence, polypharmacy
  metrics.py     readmissions, member-year table, PMPM and utilization queries
  model.py       next-year high-cost prediction
  export.py      Parquet star schema for BI tools
  pipeline.py    runs everything
results/         summary tables from the last run
tests/           unit tests on hand-built cases
```

## License

MIT for the code. DE-SynPUF data is published by CMS and is not redistributed here.
