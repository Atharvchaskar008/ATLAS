"""
A.T.L.A.S. — Local robust outlier detection.

What this is for
----------------
A probe on near-identical listings (same locality, same bedroom count, area
within 5%) found a MEDIAN price disagreement of 70.9% and a p90 of 621%. A
six-fold price gap between two listings of the same thing in the same
neighbourhood is not market dispersion, it is bad data. Concrete examples from
the corpus:

    Kolkata, Parnashree   2BHK  850 sqft  Rs 8.5 crore  -> Rs 100,000/sqft
                                          locality median: Rs 4,417/sqft
    Kolkata, New Town     3BHK 1825 sqft  Rs 18 crore   -> Rs  98,630/sqft
                                          locality median: Rs 4,247/sqft

These are almost certainly digit or unit errors by the lister. Training on them
teaches the model that such prices occur; evaluating against them measures the
model's ability to reproduce typos. Both are worse than useless.

The noise is not spread evenly. Within-locality log sd by source:

    magicbricks_geo    0.182
    bengaluru_detail   0.361
    metro_6city        0.643     <- 3.5x noisier than the cleanest source

Method
------
Compare each listing's log price-per-sqft against its LOCAL peer group, using
median and MAD rather than mean and standard deviation. That choice is the
whole point: the mean and standard deviation are themselves dragged by the
outliers we are hunting, so a 22x error inflates the threshold meant to catch
it. The median and MAD have a 50% breakdown point — half the group would have
to be corrupt before they move.

Peer groups cascade from specific to general, so a listing is judged against
the tightest comparison that has enough evidence:

    (city, locality, bedrooms)  ->  (city, locality)  ->  (city, bedrooms)
                                ->  (city)            ->  global

Two guards against over-trimming, which would be its own kind of damage:

  * An ABSOLUTE FLOOR on the threshold. In a locality where every listing is
    nearly the same price, the MAD approaches zero and a pure MAD rule would
    start deleting ordinary properties for being slightly unusual. The floor
    means we never flag anything within `min_log_deviation` of its peers,
    whatever the local spread.

  * A CAP on how much of any group can be removed. If a rule wants to delete
    40% of a locality, the rule is wrong about that locality, not the
    locality. Groups hitting the cap keep their most extreme rows and are
    reported.

Nothing is clipped or winsorised. A clipped outlier becomes a fabricated
observation sitting at the boundary, which is a quiet way of inventing data.
Flagged rows are removed and counted, with worked examples retained so the
decision can be audited.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from .schema import join_keys

#: Scale factor making MAD a consistent estimator of sigma under normality.
MAD_TO_SIGMA = 1.4826


@dataclass
class OutlierPolicy:
    """Tunable thresholds, all stated rather than buried in the code."""

    #: Deviations beyond this many robust sigmas are candidates.
    n_sigma: float = 4.0

    #: Never flag a row closer than this in log space, regardless of MAD.
    #: 0.55 in log terms is about a 73% price difference — comfortably outside
    #: honest variation in specification, floor, view or condition.
    min_log_deviation: float = 0.55

    #: Never let the threshold exceed this, however noisy the peer group.
    #:
    #: This guard matters more than it looks. Robust statistics defend against
    #: a FEW bad rows, not against a group that is mostly bad: where noise is
    #: pervasive the MAD itself is large, the threshold inflates with it, and
    #: nothing is flagged. The first version of this filter caught only 2.8%
    #: of rows for exactly that reason, while 8.4% sat more than 2.7x off
    #: their local median. 1.10 in log terms is a 3.0x price ratio, and no
    #: honest listing is three times its locality's median rate for the same
    #: bedroom count.
    max_log_deviation: float = 1.10

    #: Minimum peer-group size for a level of the cascade to be used.
    min_group_size: int = 8

    #: Never remove more than this share of any one peer group.
    max_removal_share: float = 0.25

    #: Absolute sanity band on price per sqft, independent of peers. Catches
    #: errors in localities too sparse for any peer comparison.
    abs_min_pps: float = 900.0
    abs_max_pps: float = 120_000.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_sigma": self.n_sigma,
            "min_log_deviation": self.min_log_deviation,
            "min_log_deviation_as_price_ratio": round(
                float(np.exp(self.min_log_deviation)), 3
            ),
            "max_log_deviation": self.max_log_deviation,
            "max_log_deviation_as_price_ratio": round(
                float(np.exp(self.max_log_deviation)), 3
            ),
            "min_group_size": self.min_group_size,
            "max_removal_share": self.max_removal_share,
            "absolute_pps_band": [self.abs_min_pps, self.abs_max_pps],
        }


def _robust_stats(values: pd.Series) -> tuple[float, float]:
    med = float(values.median())
    mad = float((values - med).abs().median())
    return med, mad * MAD_TO_SIGMA


def detect_local_outliers(
    df: pd.DataFrame,
    *,
    policy: OutlierPolicy | None = None,
) -> tuple[pd.Series, dict[str, Any]]:
    """
    Flag listings whose price is inconsistent with their local peers.

    Returns (flag_series, report). The flag is True for rows to remove.
    """
    policy = policy or OutlierPolicy()

    pps = pd.to_numeric(df["price_per_reported_sqft"], errors="coerce")
    y = np.log(pps.clip(lower=1.0))
    valid = np.isfinite(y) & pps.notna()

    work = pd.DataFrame({
        "y": y,
        "city": df["city"].astype("string").fillna("unknown"),
        "locality": join_keys(df, "city", "locality_norm"),
        "beds": pd.to_numeric(df["bedrooms"], errors="coerce")
                  .round(0).astype("Int64").astype("string").fillna("na"),
    })
    work["loc_bed"] = work["locality"] + "|" + work["beds"]
    work["city_bed"] = work["city"] + "|" + work["beds"]

    # --- cascade: most specific peer group with enough evidence wins ---
    levels = ("loc_bed", "locality", "city_bed", "city")
    chosen_level = pd.Series("global", index=df.index, dtype="object")
    centre = pd.Series(float(y[valid].median()), index=df.index, dtype=float)
    spread = pd.Series(
        float((y[valid] - y[valid].median()).abs().median() * MAD_TO_SIGMA),
        index=df.index, dtype=float,
    )
    resolved = ~valid        # invalid rows need no peer group

    for level in levels:
        pending = (~resolved)
        if not pending.any():
            break
        grp = work.loc[valid, "y"].groupby(work.loc[valid, level])
        sizes = grp.size()
        big = sizes[sizes >= policy.min_group_size].index
        if len(big) == 0:
            continue
        med = grp.median()
        mad = grp.apply(lambda s: float((s - s.median()).abs().median()))
        sig = mad * MAD_TO_SIGMA

        keys = work[level]
        eligible = pending & keys.isin(big) & valid
        if not eligible.any():
            continue
        centre[eligible] = keys[eligible].map(med).to_numpy(dtype=float)
        spread[eligible] = keys[eligible].map(sig).to_numpy(dtype=float)
        chosen_level[eligible] = level
        resolved = resolved | eligible

    deviation = (work["y"] - centre).abs()
    threshold = np.clip(
        policy.n_sigma * spread.to_numpy(dtype=float),
        policy.min_log_deviation,
        policy.max_log_deviation,
    )

    flag = valid & (deviation.to_numpy(dtype=float) > threshold)

    # --- absolute band, for rows no peer group could judge ---
    abs_bad = valid & (
        (pps < policy.abs_min_pps) | (pps > policy.abs_max_pps)
    ).to_numpy()
    flag = flag | abs_bad

    flag = pd.Series(flag, index=df.index)

    # --- cap removal per peer group ---
    capped_groups: list[dict[str, Any]] = []
    for key, idx in work.groupby("locality").groups.items():
        idx = pd.Index(idx)
        n = len(idx)
        if n < policy.min_group_size:
            continue
        flagged = flag.loc[idx]
        n_flag = int(flagged.sum())
        max_allowed = int(np.floor(n * policy.max_removal_share))
        if n_flag > max_allowed:
            # Keep only the most extreme `max_allowed`; a rule that wants 40%
            # of a locality is wrong about the locality.
            dev_here = deviation.loc[idx][flagged]
            keep_flag = dev_here.nlargest(max_allowed).index
            flag.loc[idx[flagged.to_numpy()]] = False
            flag.loc[keep_flag] = True
            capped_groups.append({
                "group": str(key),
                "n": n,
                "wanted_to_remove": n_flag,
                "actually_removed": max_allowed,
            })

    # --- report ---
    flagged_df = df[flag]
    examples: list[dict[str, Any]] = []
    if len(flagged_df):
        worst = deviation[flag].nlargest(8).index
        for i in worst:
            examples.append({
                "city": str(df.at[i, "city"]),
                "locality": str(df.at[i, "locality"])[:40],
                "bedrooms": _num(df.at[i, "bedrooms"]),
                "area_reported": _num(df.at[i, "area_reported"]),
                "price_inr": _num(df.at[i, "price_inr"]),
                "price_per_sqft": _num(df.at[i, "price_per_reported_sqft"]),
                "peer_median_pps": round(float(np.exp(centre[i])), 0),
                "times_off": round(
                    float(np.exp(abs(work.at[i, "y"] - centre[i]))), 1
                ),
                "peer_group_level": chosen_level[i],
            })

    report: dict[str, Any] = {
        "policy": policy.to_dict(),
        "method": (
            "median/MAD robust z-score against the tightest sufficiently "
            "evidenced peer group, with an absolute deviation floor and a cap "
            "on per-group removal"
        ),
        "why_median_mad": (
            "mean and standard deviation are themselves inflated by the "
            "outliers being hunted, so a 22x error would raise the very "
            "threshold meant to catch it; median and MAD have a 50% "
            "breakdown point"
        ),
        "rows_in": int(len(df)),
        "rows_flagged": int(flag.sum()),
        "share_flagged": round(float(flag.mean()), 5),
        "flagged_by_source": (
            flagged_df["source_key"].value_counts().to_dict()
            if len(flagged_df) else {}
        ),
        "flagged_by_city": (
            flagged_df["city"].value_counts().head(10).to_dict()
            if len(flagged_df) else {}
        ),
        "peer_group_level_used": chosen_level.value_counts().to_dict(),
        "groups_hitting_removal_cap": capped_groups[:20],
        "n_groups_hitting_cap": len(capped_groups),
        "worst_examples": examples,
        "note": (
            "Flagged rows are REMOVED, never clipped. A clipped outlier is a "
            "fabricated observation sitting at the boundary."
        ),
    }
    return flag, report


def _num(v: Any) -> float | None:
    try:
        f = float(v)
        return None if not np.isfinite(f) else round(f, 2)
    except Exception:                                   # noqa: BLE001
        return None


def noise_probe(df: pd.DataFrame, *, area_tol: float = 0.05) -> dict[str, Any]:
    """
    Estimate irreducible noise from near-identical listings.

    Groups listings by (locality, bedrooms, log-area bucket) and measures how
    much price still varies inside a group. Those listings are the same
    product by every attribute we hold, so whatever price spread remains is a
    ceiling on any model's achievable accuracy.

    Run before and after filtering, which is how we show the filter is
    removing noise rather than signal.
    """
    pps = pd.to_numeric(df["price_per_reported_sqft"], errors="coerce")
    y = np.log(pps.clip(lower=1.0))
    area = pd.to_numeric(df["area_reported"], errors="coerce")

    work = pd.DataFrame({
        "y": y,
        "g": join_keys(df, "city", "locality_norm"),
        "b": pd.to_numeric(df["bedrooms"], errors="coerce").round(0),
        "a": (np.log(area.clip(lower=1.0)) / area_tol).round(0),
    })
    work = work[np.isfinite(work["y"]) & work["b"].notna() & work["a"].notna()]

    sizes = work.groupby(["g", "b", "a"])["y"].transform("size")
    twins = work[sizes >= 2]
    if twins.empty:
        return {"clusters": 0}

    dev = twins["y"] - twins.groupby(["g", "b", "a"])["y"].transform("mean")
    sd = float(dev.std(ddof=1))

    pair = twins.groupby(["g", "b", "a"])["y"].agg(["min", "max"])
    pct = (np.exp(pair["max"] - pair["min"]) - 1) * 100

    return {
        "description": (
            "price spread among listings identical on locality, bedrooms and "
            "area to within 5% — a ceiling on achievable accuracy"
        ),
        "clusters": int(len(pair)),
        "rows_covered": int(len(twins)),
        "within_cluster_log_sd": round(sd, 4),
        "implied_mdape_floor_pct": round(float((np.exp(0.674 * sd) - 1) * 100), 2),
        "pairwise_disagreement_pct": {
            "p25": round(float(np.percentile(pct, 25)), 1),
            "p50": round(float(np.percentile(pct, 50)), 1),
            "p75": round(float(np.percentile(pct, 75)), 1),
            "p90": round(float(np.percentile(pct, 90)), 1),
        },
    }
