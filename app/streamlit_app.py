"""Streamlit dashboard for the Medicare claims analytics exports.

    streamlit run app/streamlit_app.py

Reads the Parquet star schema written by `python -m mca.pipeline` (powerbi/data/).
"""
from __future__ import annotations

from pathlib import Path

import duckdb
import pandas as pd
import plotly.express as px
import streamlit as st

DATA = Path(__file__).resolve().parents[1] / "powerbi" / "data"
TIER_ORDER = ["Top 1%", "Top 2-5%", "Top 6-10%", "Top 11-50%", "Bottom 50%"]
AGE_ORDER = ["Under 65", "65-74", "75-84", "85+"]

st.set_page_config(page_title="Medicare Claims Analytics", layout="wide")


@st.cache_resource
def db() -> duckdb.DuckDBPyConnection:
    if not (DATA / "fact_member_year.parquet").exists():
        st.error(f"No exports in {DATA}. Run `python -m mca.pipeline` first.")
        st.stop()
    con = duckdb.connect()
    for f in DATA.glob("*.parquet"):
        con.execute(f"CREATE VIEW {f.stem} AS SELECT * FROM read_parquet('{f.as_posix()}')")
    return con


@st.cache_data
def q(sql: str, params: tuple = ()) -> pd.DataFrame:
    return db().execute(sql, list(params)).df()


def where(years, ages, sexes, states, year_col="year", has_demo=True, has_state=True) -> tuple[str, tuple]:
    clauses, params = [f"{year_col} IN (SELECT unnest(?))"], [list(years)]
    if has_demo:
        clauses += ["age_band IN (SELECT unnest(?))", "sex IN (SELECT unnest(?))"]
        params += [list(ages), list(sexes)]
    if has_state and states:
        clauses.append("state_code IN (SELECT unnest(?))")
        params.append(list(states))
    return " AND ".join(clauses), tuple(params)


# ---------------------------------------------------------------- sidebar filters
st.sidebar.header("Filters")
years = st.sidebar.multiselect("Year", [2008, 2009, 2010], default=[2008, 2009, 2010])
ages = st.sidebar.multiselect("Age band", AGE_ORDER, default=AGE_ORDER)
sexes = st.sidebar.multiselect("Sex", ["Female", "Male"], default=["Female", "Male"])
states_df = q("SELECT state_code, state FROM dim_state ORDER BY state")
state_names = st.sidebar.multiselect("State (blank = all)", states_df["state"].tolist())
states = states_df.loc[states_df["state"].isin(state_names), "state_code"].tolist()
if not (years and ages and sexes):
    st.warning("Pick at least one year, age band and sex.")
    st.stop()
st.sidebar.caption("CMS DE-SynPUF sample 2: synthetic Medicare claims, 2008-2010. Methods demo, not findings.")

st.title("Medicare Claims Analytics")
tab_cost, tab_util, tab_rx, tab_model = st.tabs(["Cost", "Utilization", "Pharmacy", "High-cost model"])

w_my, p_my = where(years, ages, sexes, states)

# ---------------------------------------------------------------- cost
with tab_cost:
    k = q(f"""
        SELECT count(DISTINCT member_id) AS members,
               sum(medical_paid) / nullif(sum(medical_months), 0) AS med_pmpm,
               sum(rx_paid) / nullif(sum(rx_months), 0) AS rx_pmpm,
               12000.0 * sum(ip_stays) / nullif(sum(medical_months), 0) AS admits_k,
               12000.0 * sum(ed_visits) / nullif(sum(medical_months), 0) AS ed_k,
               sum(total_paid) FILTER (WHERE spend_tier IN ('Top 1%', 'Top 2-5%', 'Top 6-10%'))
                 / nullif(sum(total_paid), 0) AS top10
        FROM fact_member_year WHERE {w_my}""", p_my).iloc[0]
    c = st.columns(6)
    c[0].metric("Members", f"{k.members:,.0f}")
    c[1].metric("Medical PMPM", f"${k.med_pmpm:,.2f}")
    c[2].metric("Rx PMPM", f"${k.rx_pmpm:,.2f}")
    c[3].metric("Admits per 1,000", f"{k.admits_k:,.1f}")
    c[4].metric("ED visits per 1,000", f"{k.ed_k:,.1f}")
    c[5].metric("Top 10% share of spend", f"{k.top10:.1%}")

    left, mid, right = st.columns([5, 4, 3])
    pm = q(f"""
        SELECT 'CY ' || year AS year,
               sum(ip_paid) / sum(medical_months) AS "Inpatient", sum(op_paid) / sum(medical_months) AS "Outpatient",
               sum(prof_paid) / sum(medical_months) AS "Professional", sum(rx_paid) / nullif(sum(rx_months), 0) AS "Part D"
        FROM fact_member_year WHERE {w_my} GROUP BY year ORDER BY year""", p_my)
    pm = pm.melt("year", var_name="service", value_name="pmpm")
    left.plotly_chart(px.bar(pm, x="year", y="pmpm", color="service", barmode="group", text_auto="$.0f",
                             title="PMPM by service type", labels={"pmpm": "PMPM ($)", "year": ""}),
                      width="stretch")

    w_cm, p_cm = where(years, ages, sexes, states, year_col="year(month)")
    ch = q(f"""SELECT dx_chapter, sum(paid) AS paid FROM fact_claims_month WHERE {w_cm}
               GROUP BY 1 ORDER BY 2""", p_cm)
    mid.plotly_chart(px.bar(ch, x="paid", y="dx_chapter", orientation="h", height=520,
                            title="Medical spend by primary diagnosis chapter",
                            labels={"paid": "Paid ($)", "dx_chapter": ""}), width="stretch")

    tiers = q(f"""SELECT spend_tier, sum(total_paid) AS paid FROM fact_member_year WHERE {w_my} GROUP BY 1""", p_my)
    tiers["share"] = tiers["paid"] / tiers["paid"].sum()
    right.plotly_chart(px.bar(tiers, x="share", y="spend_tier", orientation="h", text_auto=".1%",
                              category_orders={"spend_tier": TIER_ORDER}, title="Share of spend by member tier",
                              labels={"share": "", "spend_tier": ""}).update_xaxes(tickformat=".0%"),
                       width="stretch")

# ---------------------------------------------------------------- utilization
with tab_util:
    w_r = "year IN (SELECT unnest(?))"
    r = q(f"""SELECT count(*) AS stays, avg(readmitted_30d) AS rate, avg(length_of_stay) AS los
              FROM fact_readmission WHERE {w_r}""", (list(years),)).iloc[0]
    c = st.columns(3)
    c[0].metric("Index stays", f"{r.stays:,.0f}")
    c[1].metric("30-day readmission rate", f"{r.rate:.1%}")
    c[2].metric("Avg length of stay", f"{r.los:.1f} days")
    st.caption("Index stays exclude in-hospital deaths and discharges after 2010-12-01. A new stay 2-30 days after "
               "discharge is a readmission; 0-1 days is treated as a transfer. Readmission and condition views "
               "follow the year filter only.")

    trend = q(f"""SELECT month, setting, sum(paid) AS paid FROM fact_claims_month WHERE {w_cm}
                  GROUP BY 1, 2 ORDER BY 1""", p_cm)
    st.plotly_chart(px.line(trend, x="month", y="paid", color="setting", title="Monthly medical spend by setting",
                            labels={"paid": "Paid ($)", "month": ""}), width="stretch")
    left, right = st.columns(2)
    rc = q(f"""SELECT dx_chapter, avg(readmitted_30d) AS rate, count(*) AS stays FROM fact_readmission
               WHERE {w_r} GROUP BY 1 HAVING count(*) >= 50 ORDER BY rate""", (list(years),))
    left.plotly_chart(px.bar(rc, x="rate", y="dx_chapter", orientation="h", height=560, text_auto=".1%",
                             hover_data=["stays"], title="30-day readmission rate by diagnosis chapter (50+ stays)",
                             labels={"rate": "", "dx_chapter": ""}).update_xaxes(tickformat=".0%"),
                      width="stretch")
    cond = q(f"""SELECT condition, avg(total_paid) AS avg_spend, count(*) AS member_years FROM fact_condition
                 WHERE {w_r} GROUP BY 1 ORDER BY 2""", (list(years),))
    right.plotly_chart(px.bar(cond, x="avg_spend", y="condition", orientation="h", height=560, text_auto="$,.0f",
                              hover_data=["member_years"], title="Average annual spend per member with each condition",
                              labels={"avg_spend": "Spend ($)", "condition": ""}), width="stretch")

# ---------------------------------------------------------------- pharmacy
with tab_rx:
    w_rx = "year(month) IN (SELECT unnest(?))"
    rx = q(f"""SELECT sum(total_cost) AS cost, sum(fills) AS fills, sum(patient_pay) / sum(total_cost) AS pay_share
               FROM fact_rx_month WHERE {w_rx}""", (list(years),)).iloc[0]
    ad = q(f"""SELECT avg(pdc) AS pdc, avg(adherent) AS adherent FROM fact_adherence WHERE {w_r}""",
           (list(years),)).iloc[0]
    c = st.columns(5)
    c[0].metric("Part D cost", f"${rx.cost / 1e6:,.1f}M")
    c[1].metric("Fills", f"{rx.fills:,.0f}")
    c[2].metric("Patient pay share", f"{rx.pay_share:.1%}")
    c[3].metric("Mean PDC", f"{ad.pdc:.1%}")
    c[4].metric("Adherent (PDC >= 80%)", f"{ad.adherent:.1%}")
    st.caption("Drug classes from ATC via NLM RxNav; about half of fills fall in a tracked class. PDC runs low "
               "because the synthetic file scatters fill timing within each member.")

    left, right = st.columns([2, 3])
    adc = q(f"""SELECT drug_class, 'CY ' || year AS year, avg(pdc) AS pdc, avg(adherent) AS adherent,
                       count(*) AS members FROM fact_adherence WHERE {w_r} GROUP BY 1, 2 ORDER BY 2""",
            (list(years),))
    left.plotly_chart(px.bar(adc, x="drug_class", y="adherent", color="year", barmode="group", text_auto=".1%",
                             hover_data=["pdc", "members"], title="Share adherent by star-measure class",
                             labels={"adherent": "", "drug_class": ""}).update_yaxes(tickformat=".0%"),
                      width="stretch")
    cls = q(f"""SELECT drug_class, sum(total_cost) AS cost, sum(fills) AS fills FROM fact_rx_month
                WHERE {w_rx} AND drug_class <> 'Other / unclassified' GROUP BY 1 ORDER BY 2""", (list(years),))
    right.plotly_chart(px.bar(cls, x="cost", y="drug_class", orientation="h", height=520, hover_data=["fills"],
                              title="Part D cost by therapeutic class", labels={"cost": "Cost ($)", "drug_class": ""}),
                       width="stretch")

# ---------------------------------------------------------------- model
with tab_model:
    st.caption("Features from 2009 predict membership in the top 10% of 2010 total spend; trained on 2008 -> 2009. "
               "Filters on this tab: age band and sex.")
    metrics = q("SELECT * EXCLUDE (sort_order) FROM high_cost_model_metrics ORDER BY sort_order")
    st.dataframe(metrics.style.format({"auroc": "{:.3f}", "auprc": "{:.3f}", "recall_top10": "{:.1%}",
                                       "spend_captured_top10": "{:.1%}"}), hide_index=True, width="stretch")
    left, right = st.columns(2)
    dec = q("""SELECT risk_decile, avg(high_cost_2010) AS rate, avg(paid_2010) AS avg_spend, count(*) AS members
               FROM fact_high_cost WHERE age_band IN (SELECT unnest(?)) AND sex IN (SELECT unnest(?))
               GROUP BY 1 ORDER BY 1""", (list(ages), list(sexes)))
    left.plotly_chart(px.bar(dec, x="risk_decile", y="rate", text_auto=".1%", hover_data=["avg_spend", "members"],
                             title="Actual 2010 high-cost rate by predicted risk decile (1 = highest risk)",
                             labels={"rate": "", "risk_decile": "Risk decile"})
                      .update_yaxes(tickformat=".0%").update_xaxes(dtick=1), width="stretch")
    imp = q("SELECT feature_label, importance FROM high_cost_feature_importance ORDER BY importance DESC LIMIT 15")
    right.plotly_chart(px.bar(imp.iloc[::-1], x="importance", y="feature_label", orientation="h", height=480,
                              title="Permutation importance (drop in average precision)",
                              labels={"importance": "", "feature_label": ""}), width="stretch")
