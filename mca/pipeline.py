"""Run the whole analysis: load -> drug classes and adherence -> metrics -> model -> exports.

    python -m mca.pipeline             # everything (expects raw files from mca.download)
    python -m mca.pipeline --skip-load # reuse an existing claims.duckdb
"""
from __future__ import annotations

import argparse
import time

from mca import config, export, load, metrics, model, pharmacy


def main() -> None:
    ap = argparse.ArgumentParser(description="Medicare claims analytics pipeline")
    ap.add_argument("--sample", type=int, default=config.SAMPLE)
    ap.add_argument("--skip-load", action="store_true", help="reuse data/claims.duckdb")
    ap.add_argument("--skip-rxnav", action="store_true", help="reuse the ndc_class table already in the database")
    args = ap.parse_args()
    t0 = time.time()

    if not args.skip_load:
        print("[1/5] loading claims")
        load.build(args.sample)
    con = load.connect()

    print("[2/5] drug classes, adherence, polypharmacy")
    if args.skip_rxnav:
        pharmacy.build_adherence(con)
        pharmacy.build_polypharmacy(con)
    else:
        pharmacy.build(con)

    print("[3/5] cost and utilization measures")
    metrics.build(con)
    config.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    tables = {"pmpm": metrics.pmpm(con), "cost_concentration": metrics.concentration(con),
              "utilization": metrics.utilization(con), "adherence": metrics.adherence_summary(con)}
    for name, df in tables.items():
        df.to_csv(config.RESULTS_DIR / f"{name}.csv", index=False)
        print(f"\n{name}\n{df.round(3).to_string(index=False)}")

    print("\n[4/5] high-cost member model")
    res = model.run(con)
    model.save(res)
    print(res["metrics"].round(3).to_string(index=False))

    print("\n[5/5] BI exports")
    for name, n in export.run(con).items():
        print(f"  {name:<20} {n:>10,} rows")
    con.close()
    print(f"\ndone in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
