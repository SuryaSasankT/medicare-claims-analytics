"""Generate the Power BI project (PBIP) for the claims exports.

Writes a TMDL semantic model (tables, relationships, DAX measures) and a PBIR report (pages and
visuals) next to the base files Power BI Desktop created (platform files, theme, report settings).

    python powerbi/build_pbip.py                                   # writes into powerbi/
    python powerbi/build_pbip.py --out some/dir --data-folder "D:\\data\\"

Open MedicareClaims.pbip in Power BI Desktop, then Home > Refresh.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path

import pyarrow.parquet as pq

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
NAME = "MedicareClaims"
DEFAULT_DATA_FOLDER = r"C:\medicare-claims-analytics\powerbi\data" + "\\"  # change with --data-folder or in Power BI: Transform data > Edit parameters
VISUAL_SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.15.0/schema.json"
PAGE_SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/page/2.1.0/schema.json"
PAGES_SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/pagesMetadata/1.1.0/schema.json"

# ------------------------------------------------------------------ semantic model

TABLES = {
    "fact_member_year": "fact_member_year.parquet", "fact_claims_month": "fact_claims_month.parquet",
    "fact_rx_month": "fact_rx_month.parquet", "fact_adherence": "fact_adherence.parquet",
    "fact_readmission": "fact_readmission.parquet", "fact_condition": "fact_condition.parquet",
    "fact_high_cost": "fact_high_cost.parquet", "dim_year": "dim_year.parquet", "dim_date": "dim_date.parquet",
    "dim_state": "dim_state.parquet", "dim_age_band": "dim_age_band.parquet", "dim_sex": "dim_sex.parquet",
    "dim_spend_tier": "dim_spend_tier.parquet", "model_metrics": "high_cost_model_metrics.parquet", "feature_importance": "high_cost_feature_importance.parquet",
}
SORT_BY = {("dim_age_band", "age_band"): "sort_order", ("dim_date", "month_name"): "month_num",
           ("dim_spend_tier", "spend_tier"): "sort_order", ("model_metrics", "model"): "sort_order"}
HIDDEN = {("dim_age_band", "sort_order"), ("dim_spend_tier", "sort_order"), ("model_metrics", "sort_order")}
COLUMN_FORMAT = {("model_metrics", "auroc"): "0.000", ("model_metrics", "auprc"): "0.000",
                 ("model_metrics", "recall_top10"): "0.0%", ("model_metrics", "spend_captured_top10"): "0.0%"}

RELATIONSHIPS = [
    ("fact_member_year", "year", "dim_year", "year"), ("fact_member_year", "state_code", "dim_state", "state_code"),
    ("fact_member_year", "age_band", "dim_age_band", "age_band"), ("fact_member_year", "sex", "dim_sex", "sex"),
    ("fact_member_year", "spend_tier", "dim_spend_tier", "spend_tier"),
    ("fact_claims_month", "month", "dim_date", "date"), ("fact_claims_month", "state_code", "dim_state", "state_code"),
    ("fact_claims_month", "age_band", "dim_age_band", "age_band"), ("fact_claims_month", "sex", "dim_sex", "sex"),
    ("fact_rx_month", "month", "dim_date", "date"), ("dim_date", "year", "dim_year", "year"),
    ("fact_adherence", "year", "dim_year", "year"), ("fact_readmission", "year", "dim_year", "year"),
    ("fact_condition", "year", "dim_year", "year"),
    ("fact_high_cost", "age_band", "dim_age_band", "age_band"), ("fact_high_cost", "sex", "dim_sex", "sex"),
]

USD0, USD2, PCT1, NUM0, NUM1, NUM2 = '$#,0', '$#,0.00', "0.0%", "#,0", "#,0.0", "0.00"
MEASURES = [
    ("Members", "DISTINCTCOUNT(fact_member_year[member_id])", NUM0),
    ("Member Months", "SUM(fact_member_year[medical_months])", NUM0),
    ("Rx Member Months", "SUM(fact_member_year[rx_months])", NUM0),
    ("Total Paid", "SUM(fact_member_year[total_paid])", USD0),
    ("Medical Paid", "SUM(fact_member_year[medical_paid])", USD0),
    ("Rx Paid", "SUM(fact_member_year[rx_paid])", USD0),
    ("Medical PMPM", "DIVIDE([Medical Paid], [Member Months])", USD2),
    ("Inpatient PMPM", "DIVIDE(SUM(fact_member_year[ip_paid]), [Member Months])", USD2),
    ("Outpatient PMPM", "DIVIDE(SUM(fact_member_year[op_paid]), [Member Months])", USD2),
    ("Professional PMPM", "DIVIDE(SUM(fact_member_year[prof_paid]), [Member Months])", USD2),
    ("Rx PMPM", "DIVIDE([Rx Paid], [Rx Member Months])", USD2),
    ("Admits per 1,000", "DIVIDE(SUM(fact_member_year[ip_stays]) * 12000, [Member Months])", NUM1),
    ("ED Visits per 1,000", "DIVIDE(SUM(fact_member_year[ed_visits]) * 12000, [Member Months])", NUM1),
    ("Avg Chronic Conditions", "AVERAGE(fact_member_year[chronic_count])", NUM2),
    ("Top 1% Spend Share",
     'DIVIDE(CALCULATE([Total Paid], fact_member_year[spend_tier] = "Top 1%"), [Total Paid])', PCT1),
    ("Top 10% Spend Share",
     'DIVIDE(CALCULATE([Total Paid], fact_member_year[spend_tier] IN {"Top 1%", "Top 2-5%", "Top 6-10%"}), [Total Paid])',
     PCT1),
    ("Share of Spend", "DIVIDE([Total Paid], CALCULATE([Total Paid], REMOVEFILTERS(dim_spend_tier)))", PCT1),
    ("Claims Paid", "SUM(fact_claims_month[paid])", USD0),
    ("Claim Count", "SUM(fact_claims_month[claims])", NUM0),
    ("Index Stays", "COUNTROWS(fact_readmission)", NUM0),
    ("Readmissions", "SUM(fact_readmission[readmitted_30d])", NUM0),
    ("30-Day Readmission Rate", "DIVIDE([Readmissions], [Index Stays])", PCT1),
    ("Avg Length of Stay", "AVERAGE(fact_readmission[length_of_stay])", NUM1),
    ("Rx Cost", "SUM(fact_rx_month[total_cost])", USD0),
    ("Classified Rx Cost", 'CALCULATE([Rx Cost], KEEPFILTERS(fact_rx_month[drug_class] <> "Other / unclassified"))', USD0),
    ("Rx Fills", "SUM(fact_rx_month[fills])", NUM0),
    ("Cost per Fill", "DIVIDE([Rx Cost], [Rx Fills])", USD2),
    ("Patient Pay Share", "DIVIDE(SUM(fact_rx_month[patient_pay]), [Rx Cost])", PCT1),
    ("Adherence Eligible", "COUNTROWS(fact_adherence)", NUM0),
    ("Mean PDC", "AVERAGE(fact_adherence[pdc])", PCT1),
    ("Percent Adherent", "AVERAGE(fact_adherence[adherent])", PCT1),
    ("Condition Member-Years", "COUNTROWS(fact_condition)", NUM0),
    ("Avg Spend with Condition", "AVERAGE(fact_condition[total_paid])", USD0),
    ("Scored Members", "COUNTROWS(fact_high_cost)", NUM0),
    ("Actual High-Cost Rate", "AVERAGE(fact_high_cost[high_cost_2010])", PCT1),
    ("Avg 2010 Spend", "AVERAGE(fact_high_cost[paid_2010])", USD0),
    ("Feature Importance", "SUM(feature_importance[importance])", "0.0000"),
]


def _dtype(arrow_type) -> str:
    t = str(arrow_type)
    if t.startswith("int"):
        return "int64"
    if t in ("double", "float"):
        return "double"
    if t.startswith("date") or t.startswith("timestamp"):
        return "dateTime"
    if t == "bool":
        return "boolean"
    return "string"


def _q(name: str) -> str:
    return f"'{name}'" if not name.isidentifier() else name


def table_tmdl(table: str, file: str) -> str:
    schema = pq.read_schema(DATA / file)
    lines = [f"table {table}", ""]
    for f in schema:
        dt = _dtype(f.type)
        lines += [f"\tcolumn {_q(f.name)}", f"\t\tdataType: {dt}"]
        if dt == "dateTime":
            lines.append("\t\tformatString: yyyy-mm-dd")
        if (table, f.name) in COLUMN_FORMAT:
            lines.append(f"\t\tformatString: {COLUMN_FORMAT[(table, f.name)]}")
        lines.append("\t\tsummarizeBy: none")
        lines.append(f"\t\tsourceColumn: {f.name}")
        if (table, f.name) in SORT_BY:
            lines.append(f"\t\tsortByColumn: {SORT_BY[(table, f.name)]}")
        if (table, f.name) in HIDDEN:
            lines.append("\t\tisHidden")
        lines.append("")
    lines += [f"\tpartition {table} = m", "\t\tmode: import", "\t\tsource =", "\t\t\t\tlet",
              f'\t\t\t\t    Source = Parquet.Document(File.Contents(DataFolder & "{file}"))',
              "\t\t\t\tin", "\t\t\t\t    Source", ""]
    return "\n".join(lines)


def measures_tmdl() -> str:
    lines = ["table _Measures", ""]
    for name, expr, fmt in MEASURES:
        lines += [f"\tmeasure '{name}' = {expr}", f"\t\tformatString: {fmt}", ""]
    lines += ["\tcolumn Placeholder", "\t\tdataType: string", "\t\tisHidden", "\t\tsummarizeBy: none",
              "\t\tsourceColumn: Placeholder", "",
              "\tpartition _Measures = m", "\t\tmode: import", "\t\tsource =",
              "\t\t\t\tlet", '\t\t\t\t    Source = #table(type table [Placeholder = text], {})', "\t\t\t\tin",
              "\t\t\t\t    Source", ""]
    return "\n".join(lines)


def write_model(out: Path, data_folder: str) -> None:
    d = out / f"{NAME}.SemanticModel" / "definition"
    (d / "tables").mkdir(parents=True, exist_ok=True)
    for table, file in TABLES.items():
        (d / "tables" / f"{table}.tmdl").write_text(table_tmdl(table, file), encoding="utf-8")
    (d / "tables" / "_Measures.tmdl").write_text(measures_tmdl(), encoding="utf-8")
    rel = []
    for i, (ft, fc, tt, tc) in enumerate(RELATIONSHIPS):
        rel += [f"relationship r{i:02d}_{ft}_{fc}", f"\tfromColumn: {ft}.{fc}", f"\ttoColumn: {tt}.{tc}", ""]
    (d / "relationships.tmdl").write_text("\n".join(rel), encoding="utf-8")
    (d / "expressions.tmdl").write_text(
        f'expression DataFolder = "{data_folder}" meta [IsParameterQuery=true, Type="Text", '
        'IsParameterQueryRequired=true]\n\n\tannotation PBI_ResultType = Text\n', encoding="utf-8")
    order = ["_Measures"] + list(TABLES)
    model = (d / "model.tmdl").read_text(encoding="utf-8")
    model = model.replace("annotation __PBI_TimeIntelligenceEnabled = 1", "annotation __PBI_TimeIntelligenceEnabled = 0")
    model = model.split("\nref table")[0].rstrip() + "\n\n" + "\n".join(f"ref table {t}" for t in order) + "\n"
    (d / "model.tmdl").write_text(model, encoding="utf-8")


# ------------------------------------------------------------------ report

def _id(*parts: str) -> str:
    return hashlib.sha1("/".join(parts).encode()).hexdigest()[:20]


def _lit(v) -> dict:
    if isinstance(v, bool):
        return {"expr": {"Literal": {"Value": "true" if v else "false"}}}
    if isinstance(v, (int, float)):
        return {"expr": {"Literal": {"Value": f"{v}D"}}}
    return {"expr": {"Literal": {"Value": f"'{v}'"}}}


def M(name: str) -> tuple:
    return ("m", "_Measures", name, None)


def C(table: str, col: str, label: str | None = None) -> tuple:
    return ("c", table, col, label)


def _field(f: tuple) -> dict:
    kind, table, prop = f[:3]
    key = "Measure" if kind == "m" else "Column"
    return {key: {"Expression": {"SourceRef": {"Entity": table}}, "Property": prop}}


def _proj(f: tuple) -> dict:
    p = {"field": _field(f), "queryRef": f"{f[1]}.{f[2]}", "nativeQueryRef": f[2]}
    if f[3]:
        p["displayName"] = f[3]
    return p


def visual(page: str, key: str, vtype: str, pos: tuple, roles: dict | None = None, title: str | None = None,
           sort: tuple | None = None, objects: dict | None = None, z: int = 0) -> tuple[str, dict]:
    x, y, w, h = pos
    v: dict = {"visualType": vtype}
    if roles:
        v["query"] = {"queryState": {r: {"projections": [_proj(f) for f in fs]} for r, fs in roles.items()}}
        if sort:
            v["query"]["sortDefinition"] = {"sort": [{"field": _field(sort[0]), "direction": sort[1]}],
                                            "isDefaultSort": True}
    if objects:
        v["objects"] = objects
    if title:
        v["visualContainerObjects"] = {"title": [{"properties": {"show": _lit(True), "text": _lit(title)}}],
                                       "subTitle": [{"properties": {"show": _lit(False)}}]}
    v["drillFilterOtherVisuals"] = True
    name = _id(page, key)
    return name, {"$schema": VISUAL_SCHEMA, "name": name,
                  "position": {"x": x, "y": y, "z": z, "height": h, "width": w, "tabOrder": z}, "visual": v}


def textbox(page: str, key: str, pos: tuple, title: str, subtitle: str) -> tuple[str, dict]:
    paras = [{"textRuns": [{"value": title, "textStyle": {"fontSize": "20pt", "fontWeight": "bold"}}]},
             {"textRuns": [{"value": subtitle, "textStyle": {"fontSize": "10pt", "color": "#605E5C"}}]}]
    return visual(page, key, "textbox", pos, objects={"general": [{"properties": {"paragraphs": paras}}]})


def slicer(page: str, key: str, pos: tuple, col: tuple, z: int) -> tuple[str, dict]:
    return visual(page, key, "slicer", pos, {"Values": [col]}, z=z,
                  objects={"data": [{"properties": {"mode": _lit("Dropdown")}}]})


def card(page: str, key: str, pos: tuple, measure: str, z: int) -> tuple[str, dict]:
    return visual(page, key, "card", pos, {"Values": [M(measure)]}, z=z)


LABELS = {"labels": [{"properties": {"show": _lit(True)}}]}


def slicer_row(page: str, cols: list[tuple]) -> list:
    return [slicer(page, f"slicer{i}", (20 + i * 215, 78, 205, 58), c, 10 + i) for i, c in enumerate(cols)]


def card_row(page: str, measures: list[str], y: int = 145) -> list:
    w = (1240 - 10 * (len(measures) - 1)) // len(measures)
    return [card(page, f"card{i}", (20 + i * (w + 10), y, w, 88), m, 20 + i) for i, m in enumerate(measures)]


YEAR, AGE, SEX = C("dim_year", "year_label", "Year"), C("dim_age_band", "age_band", "Age band"), C("dim_sex", "sex", "Sex")
SLICERS = [YEAR, AGE, SEX, C("dim_state", "state", "State")]
CAT_AXIS = {"categoryAxis": [{"properties": {"axisType": _lit("Categorical")}}]}


def pages() -> list[tuple[str, str, list]]:
    out = []

    p = "f987e81268fdeb189f9c"  # keep the page id Power BI Desktop created
    vs = [textbox(p, "title", (20, 8, 1240, 66), "Medicare Claims Analytics: Cost Overview",
                  "CMS DE-SynPUF sample 2 (synthetic Medicare claims, 2008-2010). Medical PMPM uses Part A/B months; "
                  "Rx PMPM uses Part D months.")]
    vs += slicer_row(p, SLICERS)
    vs += card_row(p, ["Members", "Medical PMPM", "Rx PMPM", "Admits per 1,000", "ED Visits per 1,000",
                       "Top 10% Spend Share"])
    vs.append(visual(p, "pmpm", "clusteredColumnChart", (20, 245, 520, 460),
                     {"Category": [C("dim_year", "year_label", "Year")],
                      "Y": [M("Inpatient PMPM"), M("Outpatient PMPM"), M("Professional PMPM"), M("Rx PMPM")]},
                     title="PMPM by service type and year", objects=LABELS, z=40))
    vs.append(visual(p, "chapter", "clusteredBarChart", (550, 245, 400, 460),
                     {"Category": [C("fact_claims_month", "dx_chapter", "Diagnosis chapter")], "Y": [M("Claims Paid")]},
                     title="Medical spend by primary diagnosis chapter",
                     sort=(M("Claims Paid"), "Descending"), z=41))
    vs.append(visual(p, "tiers", "clusteredBarChart", (960, 245, 300, 460),
                     {"Category": [C("dim_spend_tier", "spend_tier", "Member spend tier")], "Y": [M("Share of Spend")]},
                     title="Share of total spend by member spend tier",
                     sort=(C("dim_spend_tier", "spend_tier"), "Ascending"), objects=LABELS, z=42))
    out.append((p, "Cost Overview", vs))

    p = _id("page", "utilization")
    vs = [textbox(p, "title", (20, 8, 1240, 66), "Utilization and Readmissions",
                  "Index stays: discharged alive with 30 days of follow-up. Readmission: new stay 2-30 days after "
                  "discharge (0-1 days treated as a transfer).")]
    vs += slicer_row(p, SLICERS)
    vs += card_row(p, ["Index Stays", "30-Day Readmission Rate", "Avg Length of Stay", "Admits per 1,000",
                       "Claim Count"])
    vs.append(visual(p, "trend", "lineChart", (20, 245, 800, 210),
                     {"Category": [C("dim_date", "year_month", "Month")], "Y": [M("Claims Paid")],
                      "Series": [C("fact_claims_month", "setting", "Setting")]},
                     title="Monthly medical spend by setting", z=40))
    vs.append(visual(p, "conditions", "clusteredBarChart", (20, 465, 800, 240),
                     {"Category": [C("fact_condition", "condition", "Chronic condition")],
                      "Y": [M("Avg Spend with Condition")]},
                     title="Average annual spend per member with each chronic condition",
                     sort=(M("Avg Spend with Condition"), "Descending"), objects=LABELS, z=41))
    vs.append(visual(p, "readmit", "clusteredBarChart", (830, 245, 430, 460),
                     {"Category": [C("fact_readmission", "dx_chapter", "Diagnosis chapter")],
                      "Y": [M("30-Day Readmission Rate")]},
                     title="30-day readmission rate by primary diagnosis chapter",
                     sort=(M("30-Day Readmission Rate"), "Descending"), objects=LABELS, z=42))
    out.append((p, "Utilization", vs))

    p = _id("page", "pharmacy")
    vs = [textbox(p, "title", (20, 8, 1240, 66), "Part D Pharmacy and Adherence",
                  "Drug classes from ATC via NLM RxNav (about half of fills fall in a tracked class). Adherence: "
                  "proportion of days covered (PDC) from first fill to year end, 2+ fills, adherent at PDC >= 80%.")]
    vs += slicer_row(p, [YEAR])
    vs += card_row(p, ["Rx Cost", "Rx Fills", "Cost per Fill", "Patient Pay Share", "Mean PDC", "Percent Adherent"])
    vs.append(visual(p, "adherence", "clusteredColumnChart", (20, 245, 520, 225),
                     {"Category": [C("fact_adherence", "drug_class", "Measure class")],
                      "Y": [M("Mean PDC"), M("Percent Adherent")]},
                     title="Adherence by star-measure class", objects=LABELS, z=40))
    vs.append(visual(p, "rxtrend", "lineChart", (20, 480, 520, 225),
                     {"Category": [C("dim_date", "year_month", "Month")], "Y": [M("Rx Cost")]},
                     title="Monthly Part D cost", z=41))
    vs.append(visual(p, "classes", "clusteredBarChart", (550, 245, 710, 460),
                     {"Category": [C("fact_rx_month", "drug_class", "Drug class")], "Y": [M("Classified Rx Cost")]},
                     title="Part D cost by therapeutic class (classified fills)",
                     sort=(M("Classified Rx Cost"), "Descending"), objects=LABELS, z=42))
    out.append((p, "Pharmacy", vs))

    p = _id("page", "model")
    vs = [textbox(p, "title", (20, 8, 1240, 66), "High-Cost Member Prediction",
                  "Features from 2009 predict membership in the top 10% of 2010 total spend (model trained on "
                  "2008 -> 2009). Risk decile 1 = highest predicted risk.")]
    vs += slicer_row(p, [AGE, SEX])
    vs += card_row(p, ["Scored Members", "Actual High-Cost Rate", "Avg 2010 Spend"])
    vs.append(visual(p, "metrics", "tableEx", (20, 245, 620, 215),
                     {"Values": [C("model_metrics", "model", "Model"), C("model_metrics", "auroc", "AUROC"),
                                 C("model_metrics", "auprc", "AUPRC"),
                                 C("model_metrics", "recall_top10", "Recall in top 10%"),
                                 C("model_metrics", "spend_captured_top10", "Spend captured in top 10%")]},
                     title="Test-year performance (2009 -> 2010)", sort=(C("model_metrics", "model"), "Ascending"),
                     z=40))
    vs.append(visual(p, "deciles", "clusteredColumnChart", (20, 470, 620, 235),
                     {"Category": [C("fact_high_cost", "risk_decile", "Predicted risk decile")],
                      "Y": [M("Actual High-Cost Rate")]},
                     title="Actual 2010 high-cost rate by predicted risk decile",
                     sort=(C("fact_high_cost", "risk_decile"), "Ascending"), objects={**LABELS, **CAT_AXIS}, z=41))
    vs.append(visual(p, "importance", "clusteredBarChart", (650, 245, 610, 460),
                     {"Category": [C("feature_importance", "feature_label", "Feature")], "Y": [M("Feature Importance")]},
                     title="Permutation importance (drop in average precision)",
                     sort=(M("Feature Importance"), "Descending"), z=42))
    out.append((p, "High-Cost Model", vs))
    return out


def write_report(out: Path) -> None:
    d = out / f"{NAME}.Report" / "definition" / "pages"
    d.mkdir(parents=True, exist_ok=True)
    ps = pages()
    for pid, display, vs in ps:
        pdir = d / pid
        (pdir / "visuals").mkdir(parents=True, exist_ok=True)
        page = {"$schema": PAGE_SCHEMA, "name": pid, "displayName": display, "displayOption": "FitToPage",
                "height": 720, "width": 1280}
        (pdir / "page.json").write_text(json.dumps(page, indent=2), encoding="utf-8")
        for name, body in vs:
            (pdir / "visuals" / name).mkdir(exist_ok=True)
            (pdir / "visuals" / name / "visual.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
    meta = {"$schema": PAGES_SCHEMA, "pageOrder": [p[0] for p in ps], "activePageName": ps[0][0]}
    (d / "pages.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")


BASE_FILES = [
    f"{NAME}.pbip", ".gitignore", f"{NAME}.Report/.platform", f"{NAME}.Report/definition.pbir",
    f"{NAME}.Report/definition/report.json", f"{NAME}.Report/definition/version.json",
    f"{NAME}.Report/StaticResources/SharedResources/BaseThemes/Fluent2-CY26SU11.json",
    f"{NAME}.SemanticModel/.platform", f"{NAME}.SemanticModel/definition.pbism",
    f"{NAME}.SemanticModel/definition/model.tmdl", f"{NAME}.SemanticModel/definition/database.tmdl",
    f"{NAME}.SemanticModel/definition/cultures/en-US.tmdl",
]


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate the Power BI project")
    ap.add_argument("--out", type=Path, default=HERE)
    ap.add_argument("--data-folder", default=DEFAULT_DATA_FOLDER, help="folder holding the parquet exports, ending in \\")
    args = ap.parse_args()
    if args.out.resolve() != HERE:
        for f in BASE_FILES:
            (args.out / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(HERE / f, args.out / f)
    write_model(args.out, args.data_folder)
    write_report(args.out)
    print(f"wrote {NAME}.pbip project to {args.out}")


if __name__ == "__main__":
    main()
