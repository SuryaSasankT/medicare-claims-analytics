"""Predict next year's high-cost members (top 10% of total spend).

Temporal design: features from year t, label from year t+1.
  train: 2008 features -> 2009 label
  test:  2009 features -> 2010 label
Members must appear in both years and be alive on Jan 1 of the label year.

Compared against two baselines: last year's spend rank alone, and a logistic regression.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.inspection import permutation_importance
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from mca import config

CHRONIC = [c.lower() for c in config.CHRONIC]
COST_COLS = ["ip_paid", "op_paid", "prof_paid", "rx_paid", "total_paid"]
COUNT_COLS = ["ip_stays", "ed_visits", "prof_claims", "rx_fills", "readmissions",
              "chronic_count", "medical_months", "rx_months", "hmo_months"]


def dataset(con, feature_year: int) -> pd.DataFrame:
    df = con.execute(f"""
SELECT f.*, coalesce(p.classes, 0) AS rx_classes, coalesce(p.classified_ingredients, 0) AS rx_ingredients,
       l.total_paid AS next_total_paid,
       l.spend_pct_rank < {config.HIGH_COST_TOP_SHARE} AS label
FROM member_year f
JOIN member_year l ON l.member_id = f.member_id AND l.year = f.year + 1
LEFT JOIN polypharmacy p ON p.member_id = f.member_id AND p.year = f.year
WHERE f.year = {feature_year} AND NOT f.died_in_year
""").df()
    return df


def features(df: pd.DataFrame) -> pd.DataFrame:
    X = pd.DataFrame(index=df.index)
    X["age"] = df["age"]
    X["female"] = (df["sex"] == "Female").astype(int)
    for r in ("Black", "Hispanic", "Other"):
        X[f"race_{r.lower()}"] = (df["race"] == r).astype(int)
    X["esrd"] = df["esrd"].astype(int)
    for c in CHRONIC:
        X[c] = df[c].astype(int)
    for c in COST_COLS:
        X[f"log_{c}"] = np.log1p(df[c].clip(lower=0))
    for c in COUNT_COLS + ["rx_classes", "rx_ingredients"]:
        X[c] = df[c]
    return X.astype(float)


def capture(y: np.ndarray, spend: np.ndarray, score: np.ndarray, share: float = 0.10) -> tuple[float, float]:
    """Of the members flagged (top `share` by score): recall of true high-cost members, share of next-year spend."""
    k = int(round(len(score) * share))
    top = np.argsort(-score)[:k]
    return y[top].sum() / y.sum(), spend[top].sum() / spend.sum()


def run(con, seed: int = 7) -> dict:
    train, test = dataset(con, 2008), dataset(con, 2009)
    Xtr, Xte = features(train), features(test)
    ytr, yte = train["label"].astype(int).values, test["label"].astype(int).values
    spend_te = test["next_total_paid"].values

    models = {
        "Prior-year spend rank": None,
        "Logistic regression": make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000, C=0.5)),
        "Gradient boosting": HistGradientBoostingClassifier(
            max_iter=400, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=100,
            l2_regularization=1.0, early_stopping=True, validation_fraction=0.15, random_state=seed),
    }
    rows, scores = [], {}
    for name, m in models.items():
        if m is None:
            s = Xte["log_total_paid"].values
        else:
            m.fit(Xtr, ytr)
            s = m.predict_proba(Xte)[:, 1]
        scores[name] = s
        rec, spend = capture(yte, spend_te, s)
        rows.append({"model": name, "auroc": roc_auc_score(yte, s), "auprc": average_precision_score(yte, s),
                     "recall_top10": rec, "spend_captured_top10": spend})
    metrics = pd.DataFrame(rows)

    gb = models["Gradient boosting"]
    rng = np.random.default_rng(seed)
    idx = rng.choice(len(Xte), size=min(20000, len(Xte)), replace=False)
    imp = permutation_importance(gb, Xte.iloc[idx], yte[idx], scoring="average_precision",
                                 n_repeats=5, random_state=seed, n_jobs=1)
    importance = (pd.DataFrame({"feature": Xte.columns, "importance": imp.importances_mean,
                                "std": imp.importances_std})
                  .sort_values("importance", ascending=False).reset_index(drop=True))

    scored = test[["member_id", "age_band", "sex", "chronic_count", "total_paid", "next_total_paid", "label"]].copy()
    scored["risk_score"] = scores["Gradient boosting"]
    scored["risk_decile"] = 10 - pd.qcut(scored["risk_score"].rank(method="first"), 10, labels=False)
    scored = scored.rename(columns={"total_paid": "paid_2009", "next_total_paid": "paid_2010",
                                    "label": "high_cost_2010"})
    con.register("scored_df", scored)
    con.execute("CREATE OR REPLACE TABLE high_cost_scores AS SELECT * FROM scored_df")
    con.unregister("scored_df")

    summary = {"train_members": int(len(train)), "test_members": int(len(test)),
               "train_positive_rate": float(ytr.mean()), "test_positive_rate": float(yte.mean())}
    return {"metrics": metrics, "importance": importance, "summary": summary}


def save(result: dict) -> None:
    config.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    result["metrics"].to_csv(config.RESULTS_DIR / "high_cost_model_metrics.csv", index=False)
    result["importance"].to_csv(config.RESULTS_DIR / "high_cost_feature_importance.csv", index=False)
    (config.RESULTS_DIR / "high_cost_model_summary.json").write_text(json.dumps(result["summary"], indent=2))
