"""
A.T.L.A.S. — Valuation accuracy metrics.

R-squared is close to useless for an AVM and is the number most housing-ML
projects lead with. It is computed on absolute price, so it is dominated by the
trivial fact that big flats cost more than small ones; a model that only knew
floor area would post a respectable R-squared and be worthless for appraisal.

The appraisal profession measures ratio statistics instead, on the sales ratio

    ratio = predicted value / observed price

The metrics below follow the International Association of Assessing Officers
(IAAO) *Standard on Ratio Studies* and *Standard on Automated Valuation
Models*, which are what a lender's model-risk team would actually apply.

Reference ranges for single-family residential (IAAO Standard on Ratio Studies):
    median ratio  0.90 - 1.10   (level: no systematic over/under-valuation)
    COD           5.0 - 15.0    (uniformity; <=15 is acceptable for newer,
                                 homogeneous residential, <=20 for older or
                                 heterogeneous stock)
    PRD           0.98 - 1.03   (vertical equity: cheap and expensive
                                 properties valued with equal relative accuracy)
    PRB          -0.05 - +0.05  (regression-based vertical equity)

Industry AVM practice additionally reports:
    MdAPE        median absolute percentage error
    PE10 / PE20  share of predictions within 10% / 20% of price (hit rate)
    FSD          forecast standard deviation (dispersion of the ratio)
"""

from __future__ import annotations

from typing import Any

import numpy as np


def _clean(y_true: np.ndarray, y_pred: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    y_true = np.asarray(y_true, dtype=float).ravel()
    y_pred = np.asarray(y_pred, dtype=float).ravel()
    ok = (
        np.isfinite(y_true) & np.isfinite(y_pred) & (y_true > 0) & (y_pred > 0)
    )
    return y_true[ok], y_pred[ok]


# --------------------------------------------------------------------------
# IAAO ratio statistics
# --------------------------------------------------------------------------

def coefficient_of_dispersion(ratios: np.ndarray) -> float:
    """
    COD — average absolute percentage deviation from the MEDIAN ratio.

    The headline uniformity measure. Median-centred (not mean-centred) so a few
    wild comps cannot flatter it.
    """
    if ratios.size == 0:
        return float("nan")
    med = float(np.median(ratios))
    if med == 0:
        return float("nan")
    return float(np.mean(np.abs(ratios - med)) / med * 100.0)


def price_related_differential(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """
    PRD — mean ratio divided by price-weighted mean ratio.

    Detects vertical inequity. PRD > 1.03 means cheap properties are being
    over-valued relative to expensive ones (regressivity), which is the classic
    failure mode of a model trained mostly on mid-market stock. This matters
    commercially: a regressive AVM systematically over-lends at the bottom of
    the market.
    """
    ratios = y_pred / y_true
    mean_ratio = float(np.mean(ratios))
    weighted = float(np.sum(y_pred) / np.sum(y_true))
    if weighted == 0:
        return float("nan")
    return mean_ratio / weighted


def price_related_bias(y_true: np.ndarray, y_pred: np.ndarray) -> dict[str, float]:
    """
    PRB — regression-based vertical equity (IAAO's preferred successor to PRD).

    Regress percentage deviation of the ratio on the log2 of a value proxy. The
    slope reads directly: "for each doubling of property value, the ratio moves
    by PRB." A slope of -0.08 means the model loses 8% of its level per
    doubling, i.e. it meaningfully under-values expensive property.
    """
    ratios = y_pred / y_true
    med = float(np.median(ratios))
    if med == 0 or ratios.size < 10:
        return {"prb": float("nan"), "r_squared": float("nan"), "n": int(ratios.size)}

    # IAAO value proxy: average of the observed price and the median-adjusted
    # prediction, which avoids anchoring the independent variable on either
    # side alone.
    proxy = 0.5 * (y_true + y_pred / med)
    x = np.log2(np.maximum(proxy, 1e-9))
    y = (ratios - med) / med

    x_c = x - x.mean()
    denom = float(np.sum(x_c ** 2))
    if denom <= 0:
        return {"prb": float("nan"), "r_squared": float("nan"), "n": int(ratios.size)}
    slope = float(np.sum(x_c * (y - y.mean())) / denom)
    intercept = float(y.mean() - slope * x.mean())
    resid = y - (slope * x + intercept)
    ss_tot = float(np.sum((y - y.mean()) ** 2))
    r2 = 1.0 - float(np.sum(resid ** 2)) / ss_tot if ss_tot > 0 else float("nan")
    return {"prb": slope, "r_squared": r2, "n": int(ratios.size)}


# --------------------------------------------------------------------------
# Headline report
# --------------------------------------------------------------------------

def valuation_report(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    *,
    label: str = "holdout",
) -> dict[str, Any]:
    """Full accuracy report with IAAO compliance verdicts attached."""
    y_true, y_pred = _clean(y_true, y_pred)
    n = int(y_true.size)
    if n == 0:
        return {"label": label, "n": 0, "error": "no valid pairs"}

    ratios = y_pred / y_true
    ape = np.abs(y_pred - y_true) / y_true
    signed_pe = (y_pred - y_true) / y_true

    median_ratio = float(np.median(ratios))
    cod = coefficient_of_dispersion(ratios)
    prd = price_related_differential(y_true, y_pred)
    prb = price_related_bias(y_true, y_pred)

    # FSD: dispersion of the ratio about its median, normalised. Lenders quote
    # this as the AVM's confidence; it is what drives haircut policy.
    fsd = float(np.std(ratios / median_ratio, ddof=1)) if n > 1 else float("nan")

    report: dict[str, Any] = {
        "label": label,
        "n": n,

        # --- industry AVM metrics ---
        "mdape": round(float(np.median(ape)) * 100, 3),
        "mape": round(float(np.mean(ape)) * 100, 3),
        "pe10": round(float(np.mean(ape <= 0.10)) * 100, 2),
        "pe20": round(float(np.mean(ape <= 0.20)) * 100, 2),
        "pe05": round(float(np.mean(ape <= 0.05)) * 100, 2),
        "fsd": round(fsd, 4),
        "median_signed_pe": round(float(np.median(signed_pe)) * 100, 3),

        # --- IAAO ratio statistics ---
        "median_ratio": round(median_ratio, 4),
        "mean_ratio": round(float(np.mean(ratios)), 4),
        "cod": round(cod, 3),
        "prd": round(prd, 4),
        "prb": round(prb["prb"], 5),
        "prb_r_squared": round(prb["r_squared"], 4),

        # --- scale-dependent, reported for completeness only ---
        "rmse": round(float(np.sqrt(np.mean((y_pred - y_true) ** 2))), 1),
        "mae": round(float(np.mean(np.abs(y_pred - y_true))), 1),
        "r2_on_price": round(
            1.0 - float(np.sum((y_true - y_pred) ** 2))
            / float(np.sum((y_true - np.mean(y_true)) ** 2)), 4
        ),
        "r2_on_log_price": round(
            1.0 - float(np.sum((np.log(y_true) - np.log(y_pred)) ** 2))
            / float(np.sum((np.log(y_true) - np.mean(np.log(y_true))) ** 2)), 4
        ),
    }

    report["iaao_compliance"] = _compliance(median_ratio, cod, prd, prb["prb"])
    report["metric_notes"] = {
        "r2_on_price": (
            "Reported because it is conventional, not because it is "
            "informative: on absolute price it is dominated by floor area. "
            "Judge this model on MdAPE, PE10 and COD."
        ),
        "fsd": "Forecast standard deviation — dispersion of the sales ratio.",
    }
    return report


def _compliance(median_ratio: float, cod: float, prd: float,
                prb: float) -> dict[str, Any]:
    """Grade against IAAO reference ranges, stating the range beside the verdict."""

    def verdict(ok: bool, value: float, lo: float, hi: float,
                note: str = "") -> dict[str, Any]:
        return {
            "value": None if not np.isfinite(value) else round(float(value), 4),
            "acceptable_range": [lo, hi],
            "pass": bool(ok),
            "note": note,
        }

    checks = {
        "appraisal_level": verdict(
            0.90 <= median_ratio <= 1.10, median_ratio, 0.90, 1.10,
            "Median ratio. Outside this band the model is systematically "
            "over- or under-valuing.",
        ),
        "uniformity_cod": verdict(
            np.isfinite(cod) and cod <= 15.0, cod, 5.0, 15.0,
            "COD <=15 is the IAAO range for newer/homogeneous residential; "
            "<=20 is allowed for older or heterogeneous stock. Note our corpus "
            "is listing asks, which carry negotiation noise a registered-deed "
            "corpus would not.",
        ),
        "vertical_equity_prd": verdict(
            np.isfinite(prd) and 0.98 <= prd <= 1.03, prd, 0.98, 1.03,
            "PRD >1.03 indicates regressivity (cheap stock over-valued).",
        ),
        "vertical_equity_prb": verdict(
            np.isfinite(prb) and -0.05 <= prb <= 0.05, prb, -0.05, 0.05,
            "PRB is the change in ratio per doubling of value.",
        ),
    }
    passed = sum(1 for c in checks.values() if c["pass"])
    checks["summary"] = {
        "passed": passed,
        "total": 4,
        "standard": "IAAO Standard on Ratio Studies / Standard on AVMs",
    }
    return checks


# --------------------------------------------------------------------------
# Interval calibration
# --------------------------------------------------------------------------

def interval_report(
    y_true: np.ndarray,
    lower: np.ndarray,
    upper: np.ndarray,
    *,
    target_coverage: float = 0.90,
    label: str = "holdout",
) -> dict[str, Any]:
    """
    Score a prediction interval on the two things that matter.

    Coverage alone is gameable — predict [0, infinity) for 100% coverage. Width
    alone is gameable the other way. A useful interval is the narrowest one that
    still achieves its promised coverage, so both are reported together, plus
    the interval score (Gneiting & Raftery's proper scoring rule), which
    penalises width and misses jointly and cannot be gamed.
    """
    y_true = np.asarray(y_true, dtype=float).ravel()
    lower = np.asarray(lower, dtype=float).ravel()
    upper = np.asarray(upper, dtype=float).ravel()
    ok = np.isfinite(y_true) & np.isfinite(lower) & np.isfinite(upper)
    y_true, lower, upper = y_true[ok], lower[ok], upper[ok]
    n = int(y_true.size)
    if n == 0:
        return {"label": label, "n": 0}

    covered = (y_true >= lower) & (y_true <= upper)
    width = upper - lower
    rel_width = width / np.maximum(y_true, 1e-9)

    alpha = 1.0 - target_coverage
    score = (
        width
        + (2.0 / alpha) * (lower - y_true) * (y_true < lower)
        + (2.0 / alpha) * (y_true - upper) * (y_true > upper)
    )

    empirical = float(np.mean(covered))
    return {
        "label": label,
        "n": n,
        "target_coverage": target_coverage,
        "empirical_coverage": round(empirical, 4),
        "coverage_gap": round(empirical - target_coverage, 4),
        "mean_width": round(float(np.mean(width)), 1),
        "median_width": round(float(np.median(width)), 1),
        "median_relative_width": round(float(np.median(rel_width)), 4),
        "mean_interval_score": round(float(np.mean(score)), 1),
        "below_lower_share": round(float(np.mean(y_true < lower)), 4),
        "above_upper_share": round(float(np.mean(y_true > upper)), 4),
        "verdict": (
            "calibrated" if abs(empirical - target_coverage) <= 0.02
            else ("over-covered (intervals wider than necessary)"
                  if empirical > target_coverage
                  else "UNDER-COVERED — interval understates true uncertainty")
        ),
    }


# --------------------------------------------------------------------------
# Slice analysis
# --------------------------------------------------------------------------

def by_slice(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    slices: dict[str, np.ndarray],
    *,
    min_n: int = 30,
) -> dict[str, Any]:
    """
    Accuracy broken out by segment (city, price band, locality support).

    An aggregate number hides the failures that matter. A model can post a
    respectable overall MdAPE while being useless in Kolkata or on anything
    above 5 crore. Segments below `min_n` report their count and nothing else,
    because a metric on 12 rows is not a metric.
    """
    out: dict[str, Any] = {}
    for name, keys in slices.items():
        keys = np.asarray(keys).ravel()
        seg: dict[str, Any] = {}
        for val in pd_unique(keys):
            mask = keys == val
            if mask.sum() < min_n:
                seg[str(val)] = {
                    "n": int(mask.sum()),
                    "note": f"below min_n={min_n}; metrics withheld",
                }
                continue
            seg[str(val)] = valuation_report(
                y_true[mask], y_pred[mask], label=f"{name}={val}"
            )
        out[name] = seg
    return out


def pd_unique(arr: np.ndarray) -> list:
    """Stable unique that tolerates mixed/NaN values."""
    seen: list = []
    marker: set = set()
    for v in arr:
        key = str(v)
        if key not in marker:
            marker.add(key)
            seen.append(v)
    return seen
