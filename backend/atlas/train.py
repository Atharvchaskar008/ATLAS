"""
A.T.L.A.S. — Training pipeline.

Produces the deployable artifact and, just as importantly, the evidence that
it works: artifacts/model_card.json carries every number this project claims.

Validation design
-----------------
The corpus is split THREE ways, grouped by locality throughout:

    train (70%)  fit base learners and the stack
    calib (15%)  conformal calibration — never seen in fitting
    test  (15%)  reported metrics — never seen in fitting or calibration

Grouped by locality means a locality appears in exactly one split. This is the
honest regime: the deployed engine is routinely asked about neighbourhoods
thinly represented in training, and a random row-wise split lets the model
memorise locality price levels and then congratulate itself for recalling them.

The pipeline reports BOTH grouped and random splits. The gap between them is
the single most informative diagnostic in the whole report: it quantifies how
much of a randomly-validated housing model's accuracy is memorisation. Most
competing submissions report only the random number.

Baselines
---------
A model is only as good as what it beats. Three baselines, in increasing
difficulty:

    global median rate       what you get with no model at all
    city median rate         what a lookup table gets
    locality median rate     what a good lookup table gets

An ML model that cannot clearly beat the locality median is not earning its
complexity, and the report says so either way.
"""

from __future__ import annotations

import argparse
import json
import time
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .data.ingest import load_corpus, PROCESSED_DIR
from .data.schema import GeoPrecision, PropertyClass, as_key, join_keys
from .data.sources import manifest_summary, verify_manifest
from .features.build import FeaturePipeline
from .models.avm import QUANTILES, ATLASValuationModel
from .models.conformal import (
    MondrianConformalizer,
    coverage_by_group,
)
from .learning.continual import ModelRegistry, corpus_fingerprint
from .models.metrics import by_slice, interval_report, valuation_report

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=UserWarning)

ARTIFACT_DIR = Path(__file__).resolve().parent / "artifacts"
ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------
# Splitting
# --------------------------------------------------------------------------

def grouped_split(
    groups: np.ndarray,
    *,
    fractions: tuple[float, float, float] = (0.70, 0.15, 0.15),
    seed: int = 42,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Split by WHOLE GROUPS, assigning the largest groups first.

    Greedy largest-first keeps the split sizes close to target despite a very
    skewed group-size distribution (our largest locality holds hundreds of rows
    while 1,275 hold one). Random group assignment routinely lands 5-10% off
    target on data shaped like this.
    """
    g = pd.Series(groups).astype(str)
    sizes = g.value_counts()
    rng = np.random.default_rng(seed)

    targets = np.array(fractions, dtype=float) * len(g)
    current = np.zeros(3, dtype=float)
    assign: dict[str, int] = {}

    # Shuffle within equal sizes so the split is not alphabetical.
    order = sizes.sample(frac=1.0, random_state=seed).sort_values(
        ascending=False, kind="stable"
    )
    for name, n in order.items():
        deficit = targets - current
        # Tiny jitter breaks ties without biasing toward the first bucket.
        bucket = int(np.argmax(deficit + rng.normal(0, 1e-6, 3)))
        assign[str(name)] = bucket
        current[bucket] += n

    bucket_of = g.map(assign).to_numpy()
    return (
        np.where(bucket_of == 0)[0],
        np.where(bucket_of == 1)[0],
        np.where(bucket_of == 2)[0],
    )


# --------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------

def baseline_predictions(
    train: pd.DataFrame, test: pd.DataFrame
) -> dict[str, np.ndarray]:
    """Median-rate baselines, computed on train and applied to test."""
    y_tr = np.log(
        pd.to_numeric(train["price_per_reported_sqft"], errors="coerce")
        .clip(lower=1.0)
    )
    global_med = float(y_tr.median())

    city_med = y_tr.groupby(train["city"].astype(str).to_numpy()).median()
    loc_key_tr = join_keys(train, "city", "locality_norm")
    loc_med = y_tr.groupby(loc_key_tr.to_numpy()).median()

    test_city = test["city"].astype(str)
    loc_key_te = join_keys(test, "city", "locality_norm")

    out = {
        "baseline_global_median": np.full(len(test), global_med),
        "baseline_city_median": test_city.map(city_med)
                                .fillna(global_med).to_numpy(dtype=float),
    }
    loc_pred = loc_key_te.map(loc_med)
    # Unseen locality -> city median -> global. Under a grouped split EVERY
    # test locality is unseen, so this baseline collapses to the city median;
    # that is the point, and it is why the grouped number is the honest one.
    loc_pred = loc_pred.fillna(test_city.map(city_med)).fillna(global_med)
    out["baseline_locality_median"] = loc_pred.to_numpy(dtype=float)
    return out


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def run(
    *,
    use_geo: bool = True,
    n_splits: int = 5,
    seed: int = 42,
    quick: bool = False,
    also_random_split: bool = True,
) -> dict[str, Any]:
    t0 = time.time()
    verify_manifest()

    # ---- load ----
    geo_path = PROCESSED_DIR / "corpus_geo.csv"
    if geo_path.exists():
        corpus = pd.read_csv(geo_path, low_memory=False)
        print(f"Corpus (with geography): {len(corpus):,} rows")
    else:
        corpus = load_corpus()
        print(f"Corpus (no geography yet): {len(corpus):,} rows")

    corpus = corpus[
        pd.to_numeric(corpus["price_per_reported_sqft"], errors="coerce").notna()
    ].reset_index(drop=True)

    if quick:
        corpus = corpus.sample(n=min(8000, len(corpus)),
                               random_state=seed).reset_index(drop=True)
        print(f"  QUICK MODE: subsampled to {len(corpus):,} rows")

    groups = join_keys(corpus, "city", "locality_norm").to_numpy()

    tr_idx, cal_idx, te_idx = grouped_split(groups, seed=seed)
    print(f"  grouped split -> train {len(tr_idx):,} | "
          f"calib {len(cal_idx):,} | test {len(te_idx):,}")
    print(f"  localities    -> train {pd.Series(groups[tr_idx]).nunique():,} | "
          f"calib {pd.Series(groups[cal_idx]).nunique():,} | "
          f"test {pd.Series(groups[te_idx]).nunique():,}")

    train_df = corpus.iloc[tr_idx].reset_index(drop=True)
    calib_df = corpus.iloc[cal_idx].reset_index(drop=True)
    test_df = corpus.iloc[te_idx].reset_index(drop=True)

    # ---- features ----
    print("\nBuilding features...")
    pipe = FeaturePipeline(use_geo=use_geo)
    y_train = pipe.target(train_df)
    X_train = pipe.fit_transform(
        train_df, y_train,
        oof_groups=groups[tr_idx], n_splits=n_splits,
    )
    X_calib, y_calib = pipe.transform(calib_df), pipe.target(calib_df)
    X_test, y_test = pipe.transform(test_df), pipe.target(test_df)
    print(f"  {X_train.shape[1]} features "
          f"({pipe.spec.n_geo_features} geospatial)")

    # ---- fit ----
    print("\nFitting ensemble...")
    model = ATLASValuationModel(n_splits=n_splits, random_state=seed)
    model.fit(X_train, y_train, groups[tr_idx])

    # ---- predict ----
    print("\nScoring...")
    pred_test_log = model.predict(X_test)
    pred_calib_log = model.predict(X_calib)

    area_test = pd.to_numeric(test_df["area_reported"],
                              errors="coerce").to_numpy(dtype=float)
    price_test = pd.to_numeric(test_df["price_inr"],
                               errors="coerce").to_numpy(dtype=float)
    pred_test_price = np.exp(pred_test_log) * area_test

    # ---- conformal ----
    q_cal = model.predict_quantiles(X_calib)
    q_test = model.predict_quantiles(X_test)

    # Stratify on city x price tercile. Coverage that holds on average but
    # fails on expensive stock is the failure mode that matters to a lender.
    def strata_of(df: pd.DataFrame, pred_log: np.ndarray) -> np.ndarray:
        band = pd.qcut(pred_log, q=3, labels=["low", "mid", "high"],
                       duplicates="drop").astype(str)
        return (as_key(df["city"]) + "|" + band).to_numpy()

    strat_cal = strata_of(calib_df, pred_calib_log)
    strat_test = strata_of(test_df, pred_test_log)

    alpha = 0.10
    conf = MondrianConformalizer(alpha=alpha)
    conf.calibrate(y_calib, q_cal[0.05], q_cal[0.95], strat_cal)
    lo_log, hi_log = conf.interval(q_test[0.05], q_test[0.95], strat_test)

    lo_price = np.exp(lo_log) * area_test
    hi_price = np.exp(hi_log) * area_test

    # Nominal (un-conformalised) interval, for the before/after comparison.
    nom_lo = np.exp(q_test[0.05]) * area_test
    nom_hi = np.exp(q_test[0.95]) * area_test

    # ---- metrics ----
    main = valuation_report(price_test, pred_test_price, label="grouped_holdout")
    baselines = {
        name: valuation_report(price_test, np.exp(p) * area_test, label=name)
        for name, p in baseline_predictions(train_df, test_df).items()
    }

    iv_conformal = interval_report(price_test, lo_price, hi_price,
                                   target_coverage=1 - alpha,
                                   label="conformalised")
    iv_nominal = interval_report(price_test, nom_lo, nom_hi,
                                 target_coverage=1 - alpha,
                                 label="nominal_quantile_only")

    cov_by_city = coverage_by_group(
        price_test, lo_price, hi_price,
        test_df["city"].astype(str).to_numpy(), target=1 - alpha,
    )

    price_band = pd.qcut(price_test, q=4,
                         labels=["q1_cheapest", "q2", "q3", "q4_dearest"],
                         duplicates="drop").astype(str).to_numpy()
    slices = by_slice(
        price_test, pred_test_price,
        {
            "city": test_df["city"].astype(str).to_numpy(),
            "price_quartile": price_band,
            "bedrooms": test_df["bedrooms"].astype("Int64").astype(str).to_numpy(),
            "geo_precision": test_df.get(
                "geo_precision", pd.Series(["unknown"] * len(test_df))
            ).astype(str).to_numpy(),
        },
    )

    print(f"\n  MdAPE {main['mdape']}%   PE10 {main['pe10']}%   "
          f"PE20 {main['pe20']}%   COD {main['cod']}")
    print(f"  conformal coverage {iv_conformal['empirical_coverage']:.1%} "
          f"(target {1 - alpha:.0%})  |  nominal "
          f"{iv_nominal['empirical_coverage']:.1%}")

    # ---- random-split contrast ----
    random_split_report: dict[str, Any] | None = None
    if also_random_split and not quick:
        print("\nRandom-split contrast (the optimistic number)...")
        random_split_report = _random_split_contrast(corpus, seed, n_splits,
                                                     use_geo)
        if random_split_report:
            print(f"  random MdAPE {random_split_report['mdape']}%  vs  "
                  f"grouped {main['mdape']}%  -> leakage gap "
                  f"{main['mdape'] - random_split_report['mdape']:.2f} pp")

    # ---- model card ----
    card: dict[str, Any] = {
        "generated_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "train_seconds": round(time.time() - t0, 1),
        "corpus": {
            "rows_total": int(len(corpus)),
            "rows_train": int(len(tr_idx)),
            "rows_calibration": int(len(cal_idx)),
            "rows_test": int(len(te_idx)),
            "localities_total": int(pd.Series(groups).nunique()),
            "cities": int(corpus["city"].nunique()),
            "states": int(corpus["state"].nunique()),
        },
        "validation_design": {
            "split": "GroupKFold / grouped holdout on (city|locality)",
            "why": (
                "A locality appears in exactly one split, so the model cannot "
                "recall a locality's price level from training. This is the "
                "regime the deployed engine faces and it is strictly harder "
                "than a random row split."
            ),
            "fractions": {"train": 0.70, "calibration": 0.15, "test": 0.15},
        },
        "headline_metrics": main,
        "baselines": baselines,
        "uplift_vs_best_baseline": _uplift(main, baselines),
        "random_split_contrast": random_split_report,
        "leakage_gap_note": (
            "Difference between random-split and grouped-split MdAPE. This is "
            "how much accuracy a randomly-validated housing model borrows from "
            "memorising locality price levels. Reported because most "
            "published housing-ML results quote only the random number."
        ),
        "intervals": {
            "conformalised": iv_conformal,
            "nominal_quantile_only": iv_nominal,
            "method": (
                "Conformalised Quantile Regression, Mondrian-stratified on "
                "city x predicted price tercile"
            ),
            "guarantee": (
                f"Under exchangeability, marginal coverage >= {1 - alpha:.0%}, "
                "finite-sample and distribution-free."
            ),
            "coverage_by_city": cov_by_city,
            "calibration": conf.calibration_.to_dict() if conf.calibration_ else {},
        },
        "slices": slices,
        "model": model.describe(),
        "features": pipe.spec.to_dict(),
        "feature_importance_top30": model.feature_importance(30),
        "locality_encoder": pipe.encoder.describe(),
        "data_provenance": manifest_summary(),
    }

    (ARTIFACT_DIR / "model_card.json").write_text(
        json.dumps(card, indent=2, default=str), encoding="utf-8"
    )

    # ---- persist ----
    import joblib
    joblib.dump(
        {
            "pipeline": pipe,
            "model": model,
            "conformal": conf,
            "alpha": alpha,
            "trained_at": card["generated_at"],
        },
        ARTIFACT_DIR / "avm.joblib",
        compress=3,
    )

    # ---- register this run, and gate promotion on it ----
    #
    # The registry existed and was tested but nothing ever wrote to it, so
    # /api/learning/registry returned an empty shelf: the champion/challenger
    # policy was real and had no candidates to apply it to.
    registry = ModelRegistry()
    incumbent = registry.champion()
    version = registry.register(
        metrics={
            "mdape": main["mdape"],
            "pe10": main["pe10"],
            "cod": main["cod"],
            "slices": slices,
            "intervals": {"conformalised": iv_conformal},
        },
        corpus_rows=int(len(corpus)),
        corpus_hash=corpus_fingerprint(corpus),
        notes=(
            f"grouped-split MdAPE {main['mdape']}%, "
            f"conformal coverage {iv_conformal.get('empirical_coverage')}"
        ),
    )
    decision = registry.evaluate_promotion(
        {"metrics": version.metrics}, incumbent
    )
    if decision["promote"]:
        registry.promote(version.version_id)
        print(f"\nPROMOTED {version.version_id}: {decision['reason']}")
    else:
        print(f"\nNOT promoted ({version.version_id}): {decision['reason']}")
    card["registry"] = {
        "version_id": version.version_id,
        "promotion_decision": decision,
        "previous_champion": (
            incumbent.get("version_id") if incumbent else None
        ),
    }
    (ARTIFACT_DIR / "model_card.json").write_text(
        json.dumps(card, indent=2, default=str), encoding="utf-8"
    )

    print(f"\nModel card : {ARTIFACT_DIR / 'model_card.json'}")
    print(f"Artifact   : {ARTIFACT_DIR / 'avm.joblib'}")
    print(f"Total time : {card['train_seconds']}s")
    return card


def _uplift(main: dict[str, Any],
            baselines: dict[str, dict[str, Any]]) -> dict[str, Any]:
    best_name, best = None, None
    for name, rep in baselines.items():
        if rep.get("n") and (best is None or rep["mdape"] < best["mdape"]):
            best_name, best = name, rep
    if best is None:
        return {}
    return {
        "best_baseline": best_name,
        "baseline_mdape": best["mdape"],
        "model_mdape": main["mdape"],
        "absolute_improvement_pp": round(best["mdape"] - main["mdape"], 3),
        "relative_improvement_pct": round(
            (best["mdape"] - main["mdape"]) / best["mdape"] * 100, 2
        ) if best["mdape"] else None,
        "verdict": (
            "model earns its complexity"
            if main["mdape"] < best["mdape"] - 0.5
            else "model does NOT clearly beat a median lookup — investigate"
        ),
    }


def _random_split_contrast(corpus: pd.DataFrame, seed: int,
                           n_splits: int, use_geo: bool) -> dict[str, Any] | None:
    """Same pipeline, random row split, to expose the leakage gap."""
    try:
        rng = np.random.default_rng(seed)
        idx = rng.permutation(len(corpus))
        cut = int(len(corpus) * 0.80)
        tr, te = idx[:cut], idx[cut:]
        tr_df = corpus.iloc[tr].reset_index(drop=True)
        te_df = corpus.iloc[te].reset_index(drop=True)

        pipe = FeaturePipeline(use_geo=use_geo)
        y_tr = pipe.target(tr_df)
        X_tr = pipe.fit_transform(tr_df, y_tr, oof_groups=None,
                                  n_splits=n_splits)
        X_te, _ = pipe.transform(te_df), pipe.target(te_df)

        groups_tr = join_keys(tr_df, "city", "locality_norm").to_numpy()
        m = ATLASValuationModel(n_splits=n_splits, random_state=seed,
                                use_embedding_net=False, verbose=False)
        m.fit(X_tr, y_tr, groups_tr)

        area = pd.to_numeric(te_df["area_reported"],
                             errors="coerce").to_numpy(dtype=float)
        price = pd.to_numeric(te_df["price_inr"],
                              errors="coerce").to_numpy(dtype=float)
        pred = np.exp(m.predict(X_te)) * area
        return valuation_report(price, pred, label="random_split")
    except Exception as exc:                            # noqa: BLE001
        warnings.warn(f"random-split contrast failed: {exc}")
        return None


def main() -> None:
    ap = argparse.ArgumentParser(description="Train the A.T.L.A.S. AVM")
    ap.add_argument("--quick", action="store_true",
                    help="subsample for a fast smoke run")
    ap.add_argument("--no-geo", action="store_true")
    ap.add_argument("--no-random-contrast", action="store_true")
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    run(
        use_geo=not args.no_geo,
        n_splits=args.folds,
        seed=args.seed,
        quick=args.quick,
        also_random_split=not args.no_random_contrast,
    )


if __name__ == "__main__":
    main()
