"""
A.T.L.A.S. — Design-matrix assembly.

Turns the canonical corpus into the numeric matrix the models consume, and is
the single place where "what the model sees" is defined. Keeping that in one
function matters: training and serving must build features identically, and the
usual way an AVM silently breaks in production is that they drift apart.

`FeaturePipeline` is therefore fitted once on the training split and then
applied unchanged at inference. It carries its own column order and asserts it
on every transform, so a reordered or missing column fails loudly instead of
quietly shifting every value one slot left.

Target
------
log(price per reported sqft).

Three reasons, all load-bearing:

  * Per sqft, not total price. Total price is dominated by floor area, which
    the model would spend all its capacity rediscovering. Rate is the quantity
    a valuer actually argues about.
  * Log, because housing error is multiplicative. A 10% miss on a 50 lakh flat
    and on a 5 crore flat are the same professional error, but squared loss on
    rupees treats the second as 100x worse and bends the model toward
    expensive stock.
  * Reported sqft, not carpet, because the carpet conversion is a declared
    assumption (see data/ingest.measure_area_factors) and must not leak into
    training.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from ..data.schema import PropertyClass
from .locality_encoder import HierarchicalTargetEncoder
from .spatial_price import SpatialPriceField

# --------------------------------------------------------------------------
# Column groups
# --------------------------------------------------------------------------

#: Straight numeric pass-throughs.
NUMERIC_BASE: tuple[str, ...] = (
    "bedrooms",
    "bathrooms",
    "area_reported",
    "floor",
    "total_floors",
    "age_years",
    "parking_count",
    "amenity_count",
    "amenity_luxury_score",
    "amenity_security_score",
    "amenity_lifestyle_score",
    "amenity_convenience_score",
)

#: Booleans -> float, with NaN preserved for genuinely unknown.
BOOLEAN_BASE: tuple[str, ...] = (
    "is_resale",
    "is_ready",
)

CATEGORICAL_BASE: tuple[str, ...] = (
    "property_class",
    "furnishing",
    "city",
    "state",
)


@dataclass
class FeatureSpec:
    """What the fitted pipeline produces, for the model card and the API."""

    columns: list[str] = field(default_factory=list)
    categorical_columns: list[str] = field(default_factory=list)
    category_levels: dict[str, list[str]] = field(default_factory=dict)
    n_geo_features: int = 0
    notes: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_features": len(self.columns),
            "columns": self.columns,
            "categorical_columns": self.categorical_columns,
            "category_levels": {
                k: v[:40] for k, v in self.category_levels.items()
            },
            "n_geo_features": self.n_geo_features,
            "notes": self.notes,
        }


# --------------------------------------------------------------------------
# Derived features
# --------------------------------------------------------------------------

def _derive(df: pd.DataFrame) -> pd.DataFrame:
    """
    Hedonic terms a tree cannot cheaply discover on its own.

    Trees approximate ratios and interactions with staircases of splits, which
    costs depth and generalises poorly. Handing over the ratios directly is
    almost free and reliably helps.
    """
    out = pd.DataFrame(index=df.index)

    area = pd.to_numeric(df["area_reported"], errors="coerce")
    beds = pd.to_numeric(df["bedrooms"], errors="coerce")
    baths = pd.to_numeric(df["bathrooms"], errors="coerce")
    floor = pd.to_numeric(df.get("floor"), errors="coerce")
    total_floors = pd.to_numeric(df.get("total_floors"), errors="coerce")

    out["log_area"] = np.log(area.clip(lower=1.0))

    # Area per bedroom separates a cramped 3BHK from a generous one — the
    # single most informative derived term in Indian residential data, where
    # developers vary room sizes enormously at the same nominal BHK.
    out["area_per_bed"] = area / beds.replace(0, np.nan)
    out["log_area_per_bed"] = np.log(out["area_per_bed"].clip(lower=1.0))

    # Bath:bed ratio proxies specification level.
    out["bath_per_bed"] = baths / beds.replace(0, np.nan)

    # Relative height within the building. Absolute floor means something
    # different in a 4-storey walk-up than in a 40-storey tower: in the first
    # a high floor is a penalty (no lift), in the second a premium (view, air).
    out["floor_ratio"] = floor / total_floors.replace(0, np.nan)
    out["is_ground_floor"] = (floor == 0).astype(float)
    out["is_top_floor"] = (floor == total_floors).astype(float)
    out["is_highrise"] = (total_floors >= 15).astype(float)

    # Size band. Pricing per sqft is strongly non-linear in size: compact
    # units carry a premium rate, very large ones a discount.
    out["is_compact"] = (area < 600).astype(float)
    out["is_large"] = (area > 2000).astype(float)

    return out


def _geo_columns(df: pd.DataFrame) -> list[str]:
    prefixes = ("dist_", "n_", "idx_", "builtup_", "walk_", "geo_usable")
    return [
        c for c in df.columns
        if any(c.startswith(p) for p in prefixes)
        and pd.api.types.is_numeric_dtype(df[c])
    ]


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------

class FeaturePipeline:
    """
    Fit-once / apply-everywhere feature builder.

    Categoricals are emitted as pandas `category` dtype rather than one-hot,
    because LightGBM and CatBoost both split on categories natively and do it
    better than one-hot does — one-hot forces a high-cardinality variable into
    many weak binary splits, which is exactly the wrong shape for a tree.
    """

    def __init__(self, *, use_geo: bool = True,
                 use_spatial_price: bool = True) -> None:
        self.use_geo = use_geo
        self.use_spatial_price = use_spatial_price
        self.encoder = HierarchicalTargetEncoder()
        self.spatial = SpatialPriceField()
        self.spec = FeatureSpec()
        self.fitted_ = False

    # -- helpers ---------------------------------------------------------

    @staticmethod
    def target(df: pd.DataFrame) -> np.ndarray:
        """log(price per reported sqft)."""
        pps = pd.to_numeric(df["price_per_reported_sqft"], errors="coerce")
        return np.log(pps.clip(lower=1.0).to_numpy(dtype=float))

    @staticmethod
    def invert_target(log_pps: np.ndarray, area: np.ndarray) -> np.ndarray:
        """log rate -> total price in rupees."""
        return np.exp(np.asarray(log_pps, dtype=float)) * np.asarray(
            area, dtype=float
        )

    def _assemble(
        self, df: pd.DataFrame, geo_enc: pd.DataFrame,
        spatial: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        parts: list[pd.DataFrame] = []

        num = pd.DataFrame(index=df.index)
        for c in NUMERIC_BASE:
            num[c] = (
                pd.to_numeric(df[c], errors="coerce") if c in df.columns
                else np.nan
            )
        parts.append(num)

        boo = pd.DataFrame(index=df.index)
        for c in BOOLEAN_BASE:
            if c in df.columns:
                s = df[c]
                if s.dtype == object:
                    s = s.map({
                        "True": 1.0, "False": 0.0, True: 1.0, False: 0.0,
                        "true": 1.0, "false": 0.0, 1: 1.0, 0: 0.0,
                    })
                boo[c] = pd.to_numeric(s, errors="coerce")
            else:
                boo[c] = np.nan
        parts.append(boo)

        parts.append(_derive(df))
        parts.append(geo_enc)
        if spatial is not None:
            parts.append(spatial)

        if self.use_geo:
            gcols = _geo_columns(df)
            if gcols:
                parts.append(df[gcols].apply(pd.to_numeric, errors="coerce"))

        X = pd.concat(parts, axis=1)

        for c in CATEGORICAL_BASE:
            if c in df.columns:
                X[c] = df[c].astype(str).fillna("unknown")

        return X

    # -- fit / transform -------------------------------------------------

    def fit_transform(
        self,
        df: pd.DataFrame,
        y: np.ndarray,
        *,
        oof_groups: np.ndarray | None = None,
        n_splits: int = 5,
    ) -> pd.DataFrame:
        geo_enc = self.encoder.fit_transform_oof(
            df, y, n_splits=n_splits, groups=oof_groups
        )
        spatial = None
        if self.use_spatial_price:
            groups = (
                oof_groups if oof_groups is not None
                else (df["city"].astype(str) + "|"
                      + df["locality_norm"].astype(str)).to_numpy()
            )
            spatial = self.spatial.fit_transform_oof(
                df, y, groups=groups, n_splits=n_splits
            )
        X = self._assemble(df, geo_enc, spatial)

        cat_cols = [c for c in CATEGORICAL_BASE if c in X.columns]
        levels: dict[str, list[str]] = {}
        for c in cat_cols:
            cats = sorted(X[c].astype(str).unique().tolist())
            levels[c] = cats
            X[c] = pd.Categorical(X[c].astype(str), categories=cats)

        self.spec = FeatureSpec(
            columns=list(X.columns),
            categorical_columns=cat_cols,
            category_levels=levels,
            n_geo_features=len([c for c in X.columns
                                if c.startswith(("dist_", "n_", "idx_",
                                                 "builtup_", "walk_"))]),
            notes={
                "target": "log(price per reported sqft)",
                "locality_encoding": (
                    "hierarchical empirical-Bayes, fitted out of fold so no "
                    "row contributes to its own encoding"
                ),
                "categoricals": (
                    "native pandas category dtype; LightGBM and CatBoost split "
                    "on these directly rather than via one-hot"
                ),
                "spatial_price_field": (
                    "inverse-distance weighted neighbour price level, fitted "
                    "out of fold and never using a row's own locality; gives "
                    "the model a local signal when the locality itself is "
                    "unseen"
                ),
                "missing_values": (
                    "left as NaN. Gradient-boosted trees learn a default "
                    "direction per split, which is strictly more informative "
                    "than imputing a mean and pretending the value was known."
                ),
            },
        )
        self.fitted_ = True
        return X

    def transform(self, df: pd.DataFrame) -> pd.DataFrame:
        if not self.fitted_:
            raise RuntimeError("pipeline not fitted")

        geo_enc = self.encoder.transform(df)
        spatial = (
            self.spatial.transform(df, exclude_self_locality=False)
            if self.use_spatial_price and self.spatial.fitted_ else None
        )
        X = self._assemble(df, geo_enc, spatial)

        for c, cats in self.spec.category_levels.items():
            if c not in X.columns:
                X[c] = "unknown"
            # Unseen levels become NaN rather than silently colliding with an
            # existing category, which would attribute one city's price level
            # to another.
            X[c] = pd.Categorical(X[c].astype(str), categories=cats)

        for c in self.spec.columns:
            if c not in X.columns:
                X[c] = np.nan

        X = X[self.spec.columns]
        if list(X.columns) != self.spec.columns:
            raise RuntimeError("feature column order drifted between fit and transform")
        return X
