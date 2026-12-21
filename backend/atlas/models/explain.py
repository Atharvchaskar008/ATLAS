"""
A.T.L.A.S. — Explainability.

The old engine shipped a function called a "TreeSHAP factor waterfall" that was
a sequence of hand-written if/else statements:

    floor_impact = (floor - 4) * 50 * carpet / 100000
    age_impact   = -1.0 * (age * 0.012) * base_expected

Those are assumptions typed into a file. They do not come from the model, they
cannot disagree with it, and they would print the same explanation if the model
were deleted. For a valuation that someone might lend against, that is worse
than no explanation, because it looks like evidence.

This module computes actual Shapley values with `shap.TreeExplainer`, which
evaluates the exact TreeSHAP algorithm against the fitted LightGBM booster. The
numbers it returns are properties of the model, so when the model is wrong the
explanation is wrong in the same direction, which is the only way an
explanation is any use for debugging.

The log-space problem
---------------------
The model predicts log(price per sqft), so SHAP values are additive in LOG
space. They are therefore MULTIPLICATIVE in rupees, and the usual mistake is to
present them as if they were additive rupee amounts, which double-counts
whenever several factors move together.

Handled explicitly here. Each factor reports:

  * `effect_pct` — exp(shap) - 1, the honest statement: "this feature
    multiplies the rate by 1.08, i.e. +8%". Order-independent and exact.
  * `rupee_delta` — the incremental rupees that factor adds along a cumulative
    path from the baseline. These SUM to the final value, which is what a
    waterfall chart needs, but the split between factors depends on the order
    they are applied. The ordering used (largest absolute log effect first) is
    stated in the output so nobody mistakes it for a unique decomposition.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

try:
    import shap
    SHAP_AVAILABLE = True
except Exception:                                       # noqa: BLE001
    SHAP_AVAILABLE = False


# --------------------------------------------------------------------------
# Human-readable grouping
# --------------------------------------------------------------------------
#
# 56 raw features is too many for a person. These groups collapse them into the
# categories a valuer actually reasons about. A feature not listed here falls
# into "other" rather than being dropped, so contributions always sum correctly.

FEATURE_GROUPS: dict[str, tuple[str, ...]] = {
    "Location (learned price level)": (
        "geo_enc_locality", "geo_enc_city", "geo_enc_state",
        "geo_support_locality", "geo_support_city", "geo_support_state",
        "geo_log_support_locality", "geo_log_support_city",
        "geo_log_support_state", "geo_fallback_depth", "city", "state",
    ),
    "Size": (
        "area_reported", "log_area", "area_per_bed", "log_area_per_bed",
        "is_compact", "is_large",
    ),
    "Configuration": (
        "bedrooms", "bathrooms", "bath_per_bed", "property_class",
    ),
    "Floor & building": (
        "floor", "total_floors", "floor_ratio", "is_ground_floor",
        "is_top_floor", "is_highrise",
    ),
    "Age & condition": ("age_years", "is_resale", "is_ready"),
    "Amenities": (
        "amenity_count", "amenity_luxury_score", "amenity_security_score",
        "amenity_lifestyle_score", "amenity_convenience_score",
        "furnishing", "parking_count",
    ),
    "Transit access": (
        "dist_rail_km", "access_rail", "dist_airport_km", "access_airport",
        "n_rail_500m", "n_rail_1500m", "n_rail_3000m",
    ),
    "Urban position": (
        "dist_city_centre_km", "geo_usable",
    ),
    # The spatial price field is usually the single largest driver, so it
    # needs its own heading. Without this it fell into "Other", which then
    # dominated the waterfall at +80% and told the reader nothing.
    "Nearby market evidence": (
        "spatial_price_idw", "spatial_price_knn", "spatial_dispersion",
        "spatial_support", "spatial_nn_dist_km", "spatial_nn_count",
    ),
    "Neighbourhood facilities": (
        "dist_hotel_km", "access_hotel", "dist_temple_km", "access_temple",
        "n_hotel_500m", "n_hotel_1500m", "n_hotel_3000m",
        "n_temple_500m", "n_temple_1500m", "n_temple_3000m",
    ),
}

_FEATURE_TO_GROUP: dict[str, str] = {
    feat: group for group, feats in FEATURE_GROUPS.items() for feat in feats
}


def group_of(feature: str) -> str:
    if feature in _FEATURE_TO_GROUP:
        return _FEATURE_TO_GROUP[feature]
    for prefix, group in (
        ("spatial_", "Nearby market evidence"),
        ("dist_", "Neighbourhood facilities"),
        ("access_", "Neighbourhood facilities"),
        ("n_", "Neighbourhood facilities"),
        ("idx_", "Neighbourhood facilities"),
        ("geo_", "Location (learned price level)"),
        ("amenity_", "Amenities"),
    ):
        if feature.startswith(prefix):
            return group
    return "Other"


# --------------------------------------------------------------------------
# Explainer
# --------------------------------------------------------------------------

@dataclass
class Contribution:
    name: str
    log_effect: float
    effect_pct: float
    rupee_delta: float
    direction: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor": self.name,
            "effect_pct": round(self.effect_pct * 100, 2),
            "rupee_delta": round(self.rupee_delta, 0),
            "direction": self.direction,
            "log_effect": round(self.log_effect, 5),
            "detail": self.detail,
        }


class ValuationExplainer:
    """
    Exact TreeSHAP over the LightGBM member of the ensemble.

    Explaining one member rather than the blend is a real limitation and is
    stated in the output. TreeSHAP is exact for trees but CatBoost and the
    neural network need different machinery, and a blended explanation across
    three incompatible attribution schemes would be a weighted average of
    things that are not the same quantity. LightGBM is explained because its
    attribution is exact and it shares the ensemble's feature space; the
    returned payload carries the booster's stack weight so a reader knows how
    much of the final number this accounts for.
    """

    def __init__(self, model: Any) -> None:
        self.model = model
        self._explainer: Any = None
        self._booster: Any = None
        self.available = SHAP_AVAILABLE and "lightgbm" in getattr(
            model, "models_", {}
        )

    def _ensure(self) -> None:
        if self._explainer is not None or not self.available:
            return
        self._booster = self.model.models_["lightgbm"]
        self._explainer = shap.TreeExplainer(self._booster)

    # ------------------------------------------------------------------

    def explain(
        self,
        X: pd.DataFrame,
        *,
        area_sqft: float,
        top_k: int = 8,
    ) -> dict[str, Any]:
        """
        Attribute a single valuation to its drivers.

        Returns grouped contributions (what a human reads) and the raw
        per-feature values (what an auditor checks).
        """
        if not self.available:
            return {
                "available": False,
                "reason": (
                    "shap not installed, or LightGBM is not in the ensemble"
                ),
            }

        self._ensure()
        Xl = self.model._as_lgb_frame(X.iloc[[0]])

        raw = self._explainer.shap_values(Xl)
        shap_vals = np.asarray(raw)[0] if np.asarray(raw).ndim > 1 else np.asarray(raw)
        base_log = float(np.ravel(self._explainer.expected_value)[0])

        names = list(Xl.columns)
        values = Xl.iloc[0]

        # --- per-feature ---
        per_feature: list[dict[str, Any]] = []
        for name, sv in zip(names, shap_vals):
            sv = float(sv)
            if abs(sv) < 1e-9:
                continue
            per_feature.append({
                "feature": name,
                "group": group_of(name),
                "value": _render(values.get(name)),
                "log_effect": round(sv, 6),
                "effect_pct": round((math.exp(sv) - 1.0) * 100, 3),
            })
        per_feature.sort(key=lambda d: -abs(d["log_effect"]))

        # --- grouped ---
        grouped: dict[str, float] = {}
        for name, sv in zip(names, shap_vals):
            grouped[group_of(name)] = grouped.get(group_of(name), 0.0) + float(sv)
        ordered = sorted(grouped.items(), key=lambda kv: -abs(kv[1]))

        # --- cumulative rupee path ---
        # Walk from the baseline applying each group's multiplicative effect in
        # descending magnitude. The deltas sum exactly to the final value; the
        # split between them is order-dependent, which the payload says.
        baseline_value = math.exp(base_log) * area_sqft
        running_log = base_log
        running_value = baseline_value

        contributions: list[Contribution] = []
        for group, log_effect in ordered:
            if abs(log_effect) < 1e-9:
                continue
            new_log = running_log + log_effect
            new_value = math.exp(new_log) * area_sqft
            contributions.append(Contribution(
                name=group,
                log_effect=log_effect,
                effect_pct=math.exp(log_effect) - 1.0,
                rupee_delta=new_value - running_value,
                direction="increases" if log_effect > 0 else "decreases",
            ))
            running_log, running_value = new_log, new_value

        total_log = base_log + float(np.sum(shap_vals))
        final_value = math.exp(total_log) * area_sqft

        return {
            "available": True,
            "method": "exact TreeSHAP (shap.TreeExplainer) on the LightGBM member",
            "explains_member": "lightgbm",
            "member_stack_weight": round(
                self.model.weights_.get("lightgbm", 0.0), 4
            ),
            "caveat": (
                "Attribution is for the LightGBM member, whose weight in the "
                "stack is given above. CatBoost and the neural network use "
                "different attribution schemes and are not averaged in, "
                "because that would blend quantities that are not comparable."
            ),
            "baseline": {
                "log_rate": round(base_log, 5),
                "rate_per_sqft": round(math.exp(base_log), 0),
                "value_inr": round(baseline_value, 0),
                "meaning": (
                    "the model's average prediction across the training "
                    "corpus — the starting point before this property's own "
                    "characteristics are applied"
                ),
            },
            "final": {
                "log_rate": round(total_log, 5),
                "rate_per_sqft": round(math.exp(total_log), 0),
                "value_inr": round(final_value, 0),
            },
            "waterfall": [c.to_dict() for c in contributions[:top_k]],
            "waterfall_note": (
                "effect_pct is exact and order-independent: it is "
                "exp(shap) - 1, the multiplicative effect on the rate. "
                "rupee_delta sums to the final value but its split between "
                "factors depends on application order (largest absolute "
                "effect first, here), because effects compound rather than add."
            ),
            "per_feature_top20": per_feature[:20],
        }

    # ------------------------------------------------------------------

    def global_importance(self, X: pd.DataFrame, *,
                          sample: int = 2000) -> dict[str, Any]:
        """
        Mean |SHAP| across a sample — which features drive the model overall.

        Preferred to LightGBM's split/gain importance, which is biased toward
        high-cardinality features simply because they offer more split points.
        """
        if not self.available:
            return {"available": False}
        self._ensure()

        n = min(sample, len(X))
        Xs = X.sample(n=n, random_state=42) if n < len(X) else X
        Xl = self.model._as_lgb_frame(Xs)
        vals = np.asarray(self._explainer.shap_values(Xl))
        mean_abs = np.abs(vals).mean(axis=0)

        rows = [
            {
                "feature": name,
                "group": group_of(name),
                "mean_abs_shap": round(float(v), 6),
                "mean_effect_pct": round((math.exp(float(v)) - 1) * 100, 3),
            }
            for name, v in zip(Xl.columns, mean_abs)
        ]
        rows.sort(key=lambda r: -r["mean_abs_shap"])

        by_group: dict[str, float] = {}
        for r in rows:
            by_group[r["group"]] = by_group.get(r["group"], 0.0) + r["mean_abs_shap"]
        total = sum(by_group.values()) or 1.0

        return {
            "available": True,
            "n_sampled": n,
            "method": "mean |TreeSHAP| in log-rate space",
            "why_not_gain": (
                "LightGBM's gain importance favours high-cardinality features "
                "because they offer more split points; mean |SHAP| does not."
            ),
            "top_features": rows[:30],
            "by_group_share": {
                k: round(v / total, 4)
                for k, v in sorted(by_group.items(), key=lambda kv: -kv[1])
            },
        }


def _render(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, (np.floating, float)):
        f = float(v)
        return None if not math.isfinite(f) else round(f, 4)
    if isinstance(v, (np.integer, int)):
        return int(v)
    return str(v)
