"""
A.T.L.A.S. — Conformalized Quantile Regression (CQR).

Why this module exists
----------------------
The previous engine reported a "85% Empirical Interval" computed as
`value * (1 +/- 0.045)`. That is a hardcoded constant. It is the same +/-4.5%
for a 40 lakh flat in Kolkata with 600 comparable sales and a 12 crore
penthouse in a locality with none. It is not an interval, it is decoration, and
in a lending context a decorative confidence interval is worse than none at
all, because it invites reliance.

A real interval must do two things:
  1. Widen where the model genuinely knows less (thin locality data, unusual
     size, extreme price band).
  2. Actually contain the truth as often as it claims to.

Quantile regression delivers (1) but not (2): a model fitted to the 5th and
95th conditional quantiles is itself an estimate, and its nominal 90% band
typically covers 80-85% in practice.

Conformal prediction delivers (2) with a theorem attached.

The guarantee
-------------
Split conformal prediction (Vovk et al.; CQR from Romano, Patterson & Candes,
NeurIPS 2019) gives, for exchangeable data and ANY underlying model:

    P( Y_new in C(X_new) ) >= 1 - alpha

Finite-sample. Distribution-free. No assumption that residuals are Gaussian, no
assumption that the model is correctly specified, no asymptotics. If the
quantile models are good the interval is tight; if they are terrible the
interval becomes wide but the coverage promise still holds.

Method
------
1. Fit conditional quantile models q_lo, q_hi on the TRAINING split.
2. On a held-out CALIBRATION split, score each row by how badly the interval
   missed it:

       E_i = max( q_lo(x_i) - y_i ,  y_i - q_hi(x_i) )

   Positive when y falls outside, negative (by the margin to spare) when
   inside. This single score handles both tails.
3. Take Q = the ceil((n+1)(1-alpha))/n empirical quantile of {E_i}. The finite-
   sample correction on (n+1) is what converts an empirical quantile into a
   guarantee rather than an approximation.
4. Predict C(x) = [ q_lo(x) - Q , q_hi(x) + Q ].

Conditional coverage
--------------------
The theorem above promises MARGINAL coverage: 90% across all properties. That
can hide systematic failure — 97% coverage on 2BHKs and 61% on anything above
5 crore averages out to 90% and is useless to a lender underwriting the top of
the market.

`MondrianConformalizer` therefore calibrates within strata (city, price band)
so coverage holds *per group*, which is the property that actually matters
operationally. Strata too thin to calibrate honestly fall back to the pooled
quantile, and say so.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np


# --------------------------------------------------------------------------
# Core
# --------------------------------------------------------------------------

def conformity_scores(
    y: np.ndarray, q_lo: np.ndarray, q_hi: np.ndarray
) -> np.ndarray:
    """
    CQR nonconformity score: E_i = max(q_lo - y, y - q_hi).

    Sign convention is the whole trick. E > 0 means the nominal interval missed
    by that much; E < 0 means it contained y with |E| to spare. Taking an upper
    quantile of E therefore buys back exactly the slack needed for the promised
    coverage, and shrinks the interval when the quantile models were
    over-conservative.
    """
    y = np.asarray(y, dtype=float).ravel()
    q_lo = np.asarray(q_lo, dtype=float).ravel()
    q_hi = np.asarray(q_hi, dtype=float).ravel()
    return np.maximum(q_lo - y, y - q_hi)


def conformal_quantile(scores: np.ndarray, alpha: float) -> float:
    """
    The finite-sample corrected empirical quantile.

    Level is ceil((n+1)(1-alpha))/n, NOT (1-alpha). The (n+1) is what makes the
    coverage statement an inequality that holds exactly rather than an
    asymptotic hope. With n below ~1/alpha the required level exceeds 1 and no
    finite quantile can guarantee coverage; we return +inf, which correctly
    reports "this stratum cannot support a 90% claim" instead of quietly
    returning a number.
    """
    scores = np.asarray(scores, dtype=float).ravel()
    scores = scores[np.isfinite(scores)]
    n = scores.size
    if n == 0:
        return float("inf")
    level = math.ceil((n + 1) * (1.0 - alpha)) / n
    if level > 1.0:
        return float("inf")
    return float(np.quantile(scores, level, method="higher"))


@dataclass
class ConformalCalibration:
    """A fitted conformal adjustment, with the evidence behind it."""

    alpha: float
    q_adjust: float
    n_calibration: int
    scores_summary: dict[str, float] = field(default_factory=dict)
    strata: dict[str, dict[str, Any]] = field(default_factory=dict)
    stratum_keys: list[str] = field(default_factory=list)

    @property
    def target_coverage(self) -> float:
        return 1.0 - self.alpha

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": self.alpha,
            "target_coverage": self.target_coverage,
            "pooled_q_adjust": (
                None if not np.isfinite(self.q_adjust) else round(self.q_adjust, 6)
            ),
            "n_calibration": self.n_calibration,
            "scores_summary": self.scores_summary,
            "n_strata": len(self.strata),
            "strata": self.strata,
        }


class ConformalizedQuantileRegressor:
    """
    Wraps a pair of fitted quantile predictors with a conformal adjustment.

    Deliberately model-agnostic: it takes *predictions*, not estimators, so the
    same calibration logic serves the LightGBM quantile heads, the neural
    network's quantile outputs, or any future model, without change.
    """

    def __init__(self, alpha: float = 0.10) -> None:
        if not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be in (0, 1)")
        self.alpha = alpha
        self.calibration_: ConformalCalibration | None = None

    # -- fit -------------------------------------------------------------

    def calibrate(
        self,
        y_cal: np.ndarray,
        q_lo_cal: np.ndarray,
        q_hi_cal: np.ndarray,
    ) -> ConformalCalibration:
        scores = conformity_scores(y_cal, q_lo_cal, q_hi_cal)
        q = conformal_quantile(scores, self.alpha)
        finite = scores[np.isfinite(scores)]
        self.calibration_ = ConformalCalibration(
            alpha=self.alpha,
            q_adjust=q,
            n_calibration=int(finite.size),
            scores_summary={
                "median": round(float(np.median(finite)), 6) if finite.size else None,
                "p75": round(float(np.percentile(finite, 75)), 6) if finite.size else None,
                "p90": round(float(np.percentile(finite, 90)), 6) if finite.size else None,
                "max": round(float(finite.max()), 6) if finite.size else None,
                "share_outside_nominal": (
                    round(float((finite > 0).mean()), 4) if finite.size else None
                ),
            },
        )
        return self.calibration_

    # -- predict ---------------------------------------------------------

    def interval(
        self, q_lo: np.ndarray, q_hi: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        if self.calibration_ is None:
            raise RuntimeError("calibrate() must be called first")
        q = self.calibration_.q_adjust
        lo = np.asarray(q_lo, dtype=float).ravel() - q
        hi = np.asarray(q_hi, dtype=float).ravel() + q
        # Degenerate crossings can occur when the quantile heads are poorly
        # ordered on an outlying row; enforce lo <= hi rather than emit a
        # nonsensical interval.
        return np.minimum(lo, hi), np.maximum(lo, hi)


# --------------------------------------------------------------------------
# Mondrian (group-conditional) conformal
# --------------------------------------------------------------------------

class MondrianConformalizer:
    """
    Group-conditional conformal prediction.

    Calibrates a separate adjustment within each stratum, so the coverage
    promise holds *within* city and price band rather than only on average.
    This is the difference between an interval a credit committee can set
    policy against and one that merely looks good in aggregate.

    Strata with too few calibration rows to support the requested level fall
    back to the pooled adjustment and are flagged `fallback: True`, so the
    model card can state exactly where the conditional guarantee degrades to a
    marginal one.
    """

    def __init__(self, alpha: float = 0.10, min_per_stratum: int | None = None) -> None:
        self.alpha = alpha
        # Below ~1/alpha rows, ceil((n+1)(1-alpha))/n exceeds 1 and no finite
        # quantile guarantees coverage. Require a healthy multiple of that.
        self.min_per_stratum = min_per_stratum or int(math.ceil(3.0 / alpha))
        self.calibration_: ConformalCalibration | None = None

    def calibrate(
        self,
        y_cal: np.ndarray,
        q_lo_cal: np.ndarray,
        q_hi_cal: np.ndarray,
        strata: Sequence[Any],
    ) -> ConformalCalibration:
        scores = conformity_scores(y_cal, q_lo_cal, q_hi_cal)
        strata_arr = np.asarray([str(s) for s in strata])

        pooled_q = conformal_quantile(scores, self.alpha)
        per_stratum: dict[str, dict[str, Any]] = {}

        for key in np.unique(strata_arr):
            mask = strata_arr == key
            s = scores[mask]
            s = s[np.isfinite(s)]
            if s.size < self.min_per_stratum:
                per_stratum[key] = {
                    "n": int(s.size),
                    "q_adjust": None if not np.isfinite(pooled_q) else round(pooled_q, 6),
                    "fallback": True,
                    "reason": (
                        f"n={s.size} < {self.min_per_stratum} required for a "
                        f"{(1 - self.alpha):.0%} conditional guarantee; "
                        "using pooled adjustment (marginal coverage only)"
                    ),
                }
                continue
            q = conformal_quantile(s, self.alpha)
            per_stratum[key] = {
                "n": int(s.size),
                "q_adjust": None if not np.isfinite(q) else round(q, 6),
                "fallback": False,
                "share_outside_nominal": round(float((s > 0).mean()), 4),
            }

        finite = scores[np.isfinite(scores)]
        self.calibration_ = ConformalCalibration(
            alpha=self.alpha,
            q_adjust=pooled_q,
            n_calibration=int(finite.size),
            scores_summary={
                "median": round(float(np.median(finite)), 6) if finite.size else None,
                "share_outside_nominal": (
                    round(float((finite > 0).mean()), 4) if finite.size else None
                ),
            },
            strata=per_stratum,
            stratum_keys=sorted(per_stratum),
        )
        return self.calibration_

    def interval(
        self,
        q_lo: np.ndarray,
        q_hi: np.ndarray,
        strata: Sequence[Any],
    ) -> tuple[np.ndarray, np.ndarray]:
        if self.calibration_ is None:
            raise RuntimeError("calibrate() must be called first")
        cal = self.calibration_
        q_lo = np.asarray(q_lo, dtype=float).ravel()
        q_hi = np.asarray(q_hi, dtype=float).ravel()

        adj = np.empty(q_lo.shape[0], dtype=float)
        for i, s in enumerate(strata):
            info = cal.strata.get(str(s))
            if info is None or info["q_adjust"] is None:
                adj[i] = cal.q_adjust if np.isfinite(cal.q_adjust) else 0.0
            else:
                adj[i] = info["q_adjust"]

        lo, hi = q_lo - adj, q_hi + adj
        return np.minimum(lo, hi), np.maximum(lo, hi)

    def stratum_of(self, key: Any) -> dict[str, Any] | None:
        """Expose a stratum's calibration so the API can explain an interval."""
        if self.calibration_ is None:
            return None
        return self.calibration_.strata.get(str(key))


# --------------------------------------------------------------------------
# Diagnostics
# --------------------------------------------------------------------------

def coverage_by_group(
    y: np.ndarray,
    lower: np.ndarray,
    upper: np.ndarray,
    groups: Sequence[Any],
    *,
    target: float,
    min_n: int = 20,
) -> dict[str, Any]:
    """
    Empirical coverage per group — the audit that catches a marginally-correct
    but conditionally-broken interval.
    """
    y = np.asarray(y, dtype=float).ravel()
    lower = np.asarray(lower, dtype=float).ravel()
    upper = np.asarray(upper, dtype=float).ravel()
    g = np.asarray([str(x) for x in groups])

    covered = (y >= lower) & (y <= upper)
    out: dict[str, Any] = {}
    worst: tuple[str, float] | None = None

    for key in np.unique(g):
        mask = g == key
        n = int(mask.sum())
        if n < min_n:
            out[key] = {"n": n, "note": f"below min_n={min_n}"}
            continue
        cov = float(covered[mask].mean())
        rel_w = float(np.median(
            (upper[mask] - lower[mask]) / np.maximum(y[mask], 1e-9)
        ))
        out[key] = {
            "n": n,
            "coverage": round(cov, 4),
            "gap_vs_target": round(cov - target, 4),
            "median_relative_width": round(rel_w, 4),
        }
        if worst is None or cov < worst[1]:
            worst = (key, cov)

    out["_summary"] = {
        "target": target,
        "worst_group": worst[0] if worst else None,
        "worst_coverage": round(worst[1], 4) if worst else None,
        "groups_below_target_minus_5pp": [
            k for k, v in out.items()
            if isinstance(v, dict) and "coverage" in v
            and v["coverage"] < target - 0.05
        ],
    }
    return out
