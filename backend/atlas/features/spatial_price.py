"""
A.T.L.A.S. — Spatial price field.

The problem this solves
-----------------------
Under a locality-grouped holdout the model scored MdAPE 27.6% with PRB -0.235,
meaning it lost 23.5% of its ratio per doubling of value: heavy regressivity,
over-valuing cheap stock and under-valuing expensive stock.

The cause is structural, not a tuning issue. With the split grouped by
locality, every test locality is unseen, so the hierarchical encoder falls back
to the city mean for every single test row. Within a city the model therefore
has almost no way to tell an expensive micro-market from a cheap one, so it
predicts near the city mean for everything and gets dragged toward the middle
from both ends. Exactly the pattern PRB reports.

A human valuer faced with an unfamiliar neighbourhood does not shrug and quote
the city average. They look at what nearby property costs. That is the sales
comparison approach, and this module formalises it as a feature.

Method
------
Build a KD-tree over training localities, each carrying its median log price
per sqft and its observation count. For a query point take the K nearest
training localities and form an inverse-distance weighted average, with weights

    w_i = n_i / (d_i + eps)^p

combining two intuitions a valuer applies without thinking: closer evidence
counts for more (the distance term), and better-supported evidence counts for
more (the count term). This is Shepard's inverse-distance weighting with a
reliability weight — ordinary kriging without the variogram fitting, which
there is neither time nor data density to justify.

Leakage control
---------------
Identical discipline to the locality encoder, and for the same reason. The
field is fitted OUT OF FOLD, and a query point never draws on its own locality:
`exclude_self_locality` drops the matching locality from the neighbour set.
Without that, the feature would hand a row its own locality's median price and
the model would read the answer off the input.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree
from sklearn.model_selection import GroupKFold

from ..data.schema import join_keys

EARTH_R_KM = 6371.0088


def _to_xyz(lat: np.ndarray, lng: np.ndarray) -> np.ndarray:
    """Unit-sphere projection: Euclidean neighbours here are exact
    great-circle neighbours, with no cos(lat) distortion or wraparound bug."""
    la = np.radians(np.asarray(lat, dtype=float))
    lo = np.radians(np.asarray(lng, dtype=float))
    return np.column_stack([
        np.cos(la) * np.cos(lo),
        np.cos(la) * np.sin(lo),
        np.sin(la),
    ])


def _chord_to_km(chord: np.ndarray) -> np.ndarray:
    c = np.clip(np.asarray(chord, dtype=float) / 2.0, 0.0, 1.0)
    return 2.0 * EARTH_R_KM * np.arcsin(c)


@dataclass
class SpatialPriceField:
    """
    Distance-weighted price surface over locality centroids.

    Operates on locality centroids rather than individual listings on purpose.
    Listing-level IDW would let one densely-listed project dominate its
    surroundings, and it is far slower to query. Locality medians are the
    natural unit of a price surface and are robust to a single odd listing.
    """

    k: int = 12
    power: float = 1.5
    eps_km: float = 0.25
    max_radius_km: float = 25.0
    min_support: int = 2

    tree_: cKDTree | None = None
    loc_keys_: np.ndarray | None = None
    loc_values_: np.ndarray | None = None
    loc_counts_: np.ndarray | None = None
    global_mean_: float = 0.0
    fitted_: bool = False

    # ------------------------------------------------------------------

    def fit(self, df: pd.DataFrame, y: np.ndarray) -> "SpatialPriceField":
        """
        Build the field from locality centroids.

        Localities with fewer than `min_support` observations are excluded: a
        median over one listing is not a price level, it is one listing, and
        admitting it would inject noise into every neighbour's estimate.
        """
        y = np.asarray(y, dtype=float)
        work = pd.DataFrame({
            "key": join_keys(df, "city", "locality_norm").to_numpy(),
            "lat": pd.to_numeric(df["lat"], errors="coerce").to_numpy(),
            "lng": pd.to_numeric(df["lng"], errors="coerce").to_numpy(),
            "y": y,
        })
        work = work[np.isfinite(work["lat"]) & np.isfinite(work["lng"])
                    & np.isfinite(work["y"])]

        self.global_mean_ = float(np.mean(y[np.isfinite(y)])) if y.size else 0.0

        if work.empty:
            self.fitted_ = True
            return self

        agg = work.groupby("key").agg(
            lat=("lat", "median"),
            lng=("lng", "median"),
            value=("y", "median"),
            count=("y", "size"),
        )
        agg = agg[agg["count"] >= self.min_support]
        if agg.empty:
            self.fitted_ = True
            return self

        self.loc_keys_ = agg.index.to_numpy()
        self.loc_values_ = agg["value"].to_numpy(dtype=float)
        self.loc_counts_ = agg["count"].to_numpy(dtype=float)
        self.tree_ = cKDTree(
            _to_xyz(agg["lat"].to_numpy(), agg["lng"].to_numpy())
        )
        self.fitted_ = True
        return self

    # ------------------------------------------------------------------

    def transform(self, df: pd.DataFrame, *,
                  exclude_self_locality: bool = True) -> pd.DataFrame:
        """
        Emit the spatial price estimate and its supporting evidence.

        Columns:
            spatial_price_idw     distance-weighted neighbour price level
            spatial_price_knn     plain mean of neighbours (unweighted contrast)
            spatial_nn_dist_km    distance to the nearest evidenced locality
            spatial_nn_count      neighbours actually used
            spatial_support       total observations behind them
            spatial_dispersion    spread of neighbour price levels
        """
        if not self.fitted_:
            raise RuntimeError("field not fitted")

        n = len(df)
        out = pd.DataFrame(index=df.index)
        cols = ["spatial_price_idw", "spatial_price_knn", "spatial_nn_dist_km",
                "spatial_nn_count", "spatial_support", "spatial_dispersion"]

        if self.tree_ is None or self.loc_values_ is None:
            for c in cols:
                out[c] = np.nan
            return out

        lat = pd.to_numeric(df["lat"], errors="coerce").to_numpy(dtype=float)
        lng = pd.to_numeric(df["lng"], errors="coerce").to_numpy(dtype=float)
        keys = join_keys(df, "city", "locality_norm").to_numpy()
        ok = np.isfinite(lat) & np.isfinite(lng)

        idw = np.full(n, np.nan)
        knn = np.full(n, np.nan)
        nn_d = np.full(n, np.nan)
        nn_c = np.full(n, np.nan)
        supp = np.full(n, np.nan)
        disp = np.full(n, np.nan)

        if ok.any():
            # Over-fetch so that dropping the self-locality still leaves k.
            k_query = min(self.k + 5, len(self.loc_values_))
            pts = _to_xyz(np.where(ok, lat, 0.0), np.where(ok, lng, 0.0))
            dists, idxs = self.tree_.query(pts, k=k_query)
            if k_query == 1:
                dists = dists[:, None]
                idxs = idxs[:, None]
            dist_km = _chord_to_km(dists)

            for i in np.flatnonzero(ok):
                d = dist_km[i]
                j = idxs[i]
                valid = np.isfinite(d) & (d <= self.max_radius_km)
                if exclude_self_locality:
                    valid &= self.loc_keys_[j] != keys[i]
                if not valid.any():
                    continue

                d, j = d[valid][: self.k], j[valid][: self.k]
                vals = self.loc_values_[j]
                counts = self.loc_counts_[j]

                # Inverse distance x evidence weight.
                w = counts / np.power(d + self.eps_km, self.power)
                wsum = float(w.sum())
                if wsum <= 0:
                    continue

                idw[i] = float(np.dot(w, vals) / wsum)
                knn[i] = float(vals.mean())
                nn_d[i] = float(d.min())
                nn_c[i] = float(len(vals))
                supp[i] = float(counts.sum())
                disp[i] = float(vals.std(ddof=0)) if len(vals) > 1 else 0.0

        out["spatial_price_idw"] = idw
        out["spatial_price_knn"] = knn
        out["spatial_nn_dist_km"] = nn_d
        out["spatial_nn_count"] = nn_c
        out["spatial_support"] = supp
        out["spatial_dispersion"] = disp
        return out

    # ------------------------------------------------------------------

    def fit_transform_oof(
        self,
        df: pd.DataFrame,
        y: np.ndarray,
        *,
        groups: np.ndarray,
        n_splits: int = 5,
    ) -> pd.DataFrame:
        """
        Out-of-fold spatial features.

        Each fold's field is built only from the other folds' localities, so a
        row's estimate never draws on data from its own fold. Combined with
        `exclude_self_locality`, this is the same guarantee the locality
        encoder gives: no row contributes to its own feature.
        """
        y = np.asarray(y, dtype=float)
        uniq = pd.Series(groups).nunique()
        splitter = GroupKFold(n_splits=min(n_splits, max(2, uniq)))

        pieces: list[pd.DataFrame] = []
        for train_idx, test_idx in splitter.split(df, y, groups=groups):
            fld = SpatialPriceField(
                k=self.k, power=self.power, eps_km=self.eps_km,
                max_radius_km=self.max_radius_km, min_support=self.min_support,
            )
            fld.fit(df.iloc[train_idx], y[train_idx])
            pieces.append(fld.transform(df.iloc[test_idx]))

        oof = pd.concat(pieces).reindex(df.index)
        self.fit(df, y)          # refit on everything for inference
        return oof

    # ------------------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        return {
            "method": (
                "Shepard inverse-distance weighting over locality centroids, "
                "with an evidence-count reliability weight"
            ),
            "formula": "w_i = n_i / (d_i + eps)^p",
            "k_neighbours": self.k,
            "power": self.power,
            "eps_km": self.eps_km,
            "max_radius_km": self.max_radius_km,
            "min_support_per_locality": self.min_support,
            "localities_in_field": (
                int(len(self.loc_values_)) if self.loc_values_ is not None else 0
            ),
            "leakage_control": (
                "fitted out of fold, and a query never uses its own locality"
            ),
            "rationale": (
                "Formalises the sales-comparison approach so the model has a "
                "locality-specific signal even when the locality itself was "
                "never seen in training — the case where the hierarchical "
                "encoder can only offer a city mean."
            ),
        }
