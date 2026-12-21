"""
A.T.L.A.S. — Hierarchical empirical-Bayes locality encoder.

In Indian residential real estate, location dominates. Two physically identical
2BHKs priced 12 km apart differ by 4x. Any model that cannot represent
"where" accurately is finished before it starts.

The difficulty is cardinality and sparsity. Our corpus holds 3,346 localities;
1,275 of them appear exactly once. The obvious moves all fail:

  * One-hot encoding: 3,346 columns, most with a single observation. Trees
    cannot split usefully and the model memorises noise.
  * Plain target encoding (locality mean price): catastrophic. A locality with
    one listing gets that listing's own price as its feature, so the model
    reads the answer off the input. Validation looks perfect and production is
    worthless.
  * Dropping rare localities: throws away a quarter of the corpus and, worse,
    makes the model useless exactly where a user is most likely to ask.

The correct tool is hierarchical shrinkage (empirical Bayes / James-Stein).
Each locality's price level is estimated as a precision-weighted blend of its
own noisy mean and the mean of its parent geography:

    mu_hat(l) = (n_l * ybar_l + k * mu_hat(parent)) / (n_l + k)

with the shrinkage constant k derived from the variance decomposition

    k = sigma^2_within / sigma^2_between

which is the value that minimises expected squared error. The behaviour falls
out naturally and is exactly what a valuer would do by hand:

  * 400 observations in Powai  -> trust Powai's own mean, barely shrink.
  * 1 observation in a village -> trust the district mean, shrink hard.

The hierarchy is locality -> city -> state -> national, so every locality
inherits from the tightest geography that actually has data.

Leakage control
---------------
The encoding is fitted OUT OF FOLD. A row's own target never contributes to the
encoding it receives. This is non-negotiable: in-fold target encoding is the
single most common way a housing model reports a fraudulent R-squared, and it is
very likely what inflates the accuracy claims of competing submissions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

import numpy as np
import pandas as pd
from sklearn.model_selection import GroupKFold, KFold


@dataclass
class HierarchyLevel:
    """One geographic level: its group means, counts, and fitted shrinkage."""

    name: str
    keys: tuple[str, ...]              # columns identifying a group
    means: dict[tuple, float] = field(default_factory=dict)
    counts: dict[tuple, int] = field(default_factory=dict)
    k: float = 10.0                    # shrinkage constant
    sigma_within: float = 0.0
    sigma_between: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "keys": list(self.keys),
            "groups": len(self.means),
            "shrinkage_k": round(self.k, 4),
            "sigma_within": round(self.sigma_within, 5),
            "sigma_between": round(self.sigma_between, 5),
        }


class HierarchicalTargetEncoder:
    """
    Empirical-Bayes target encoder over a geographic hierarchy.

    Fitted on log price per square foot, which is the right scale: price ratios
    between localities are roughly stable across unit sizes, so differences in
    log space are additive and the Gaussian shrinkage algebra is appropriate.
    """

    #: Coarse to fine. Each level shrinks toward the level above it.
    DEFAULT_HIERARCHY: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("state", ("state",)),
        ("city", ("state", "city")),
        ("locality", ("state", "city", "locality_norm")),
    )

    def __init__(
        self,
        hierarchy: Iterable[tuple[str, tuple[str, ...]]] | None = None,
        *,
        min_k: float = 1.0,
        max_k: float = 200.0,
    ) -> None:
        self.hierarchy = tuple(hierarchy or self.DEFAULT_HIERARCHY)
        self.min_k = min_k
        self.max_k = max_k
        self.levels: dict[str, HierarchyLevel] = {}
        self.global_mean: float = 0.0
        self.fitted_: bool = False

    # ------------------------------------------------------------------
    # Fitting
    # ------------------------------------------------------------------

    @staticmethod
    def _estimate_k(y: np.ndarray, group_ids: np.ndarray) -> tuple[float, float, float]:
        """
        Estimate the shrinkage constant from a one-way variance decomposition.

        k = sigma^2_within / sigma^2_between is the classic empirical-Bayes
        result: it is the number of observations at which a group's own mean
        earns equal weight with its parent's.

        sigma^2_between is estimated by subtracting the sampling variance of the
        group means from their observed variance, which is the unbiased
        (method-of-moments) estimator. If that comes out non-positive, the data
        shows no real between-group signal, and we shrink maximally.
        """
        df = pd.DataFrame({"y": y, "g": group_ids})
        grp = df.groupby("g")["y"]
        counts = grp.size().to_numpy()
        means = grp.mean().to_numpy()

        valid = counts >= 2
        if valid.sum() < 2:
            return 50.0, float(np.var(y, ddof=1) if y.size > 1 else 0.0), 0.0

        # Pooled within-group variance.
        ss_within = float(
            ((df["y"] - df["g"].map(grp.mean())) ** 2).sum()
        )
        dof_within = max(1, len(df) - len(means))
        sigma_within = ss_within / dof_within

        # Observed variance of group means, less expected sampling noise.
        obs_var_of_means = float(np.var(means[valid], ddof=1))
        expected_noise = sigma_within * float(np.mean(1.0 / counts[valid]))
        sigma_between = max(obs_var_of_means - expected_noise, 1e-9)

        k = sigma_within / sigma_between
        return float(k), float(sigma_within), float(sigma_between)

    def fit(self, df: pd.DataFrame, y: np.ndarray) -> "HierarchicalTargetEncoder":
        y = np.asarray(y, dtype=float)
        self.global_mean = float(np.mean(y))
        self.levels = {}

        parent_lookup: dict[tuple, float] | None = None
        parent_keys: tuple[str, ...] | None = None

        for name, keys in self.hierarchy:
            missing = [k for k in keys if k not in df.columns]
            if missing:
                raise KeyError(f"hierarchy level '{name}' needs columns {missing}")

            key_frame = df[list(keys)].astype(str)
            group_ids = key_frame.agg("\x1f".join, axis=1).to_numpy()

            k, s_w, s_b = self._estimate_k(y, group_ids)
            k = float(np.clip(k, self.min_k, self.max_k))

            tmp = pd.DataFrame({"y": y})
            for col in keys:
                tmp[col] = key_frame[col].to_numpy()
            agg = tmp.groupby(list(keys))["y"].agg(["mean", "size"])

            means: dict[tuple, float] = {}
            counts: dict[tuple, int] = {}
            for idx, row in agg.iterrows():
                tup = idx if isinstance(idx, tuple) else (idx,)
                n = float(row["size"])
                raw_mean = float(row["mean"])

                # Shrink toward the parent level's (already shrunk) estimate.
                if parent_lookup is not None and parent_keys is not None:
                    p_tup = tup[: len(parent_keys)]
                    prior = parent_lookup.get(p_tup, self.global_mean)
                else:
                    prior = self.global_mean

                means[tup] = (n * raw_mean + k * prior) / (n + k)
                counts[tup] = int(n)

            self.levels[name] = HierarchyLevel(
                name=name, keys=tuple(keys), means=means, counts=counts,
                k=k, sigma_within=s_w, sigma_between=s_b,
            )
            parent_lookup = means
            parent_keys = tuple(keys)

        self.fitted_ = True
        return self

    # ------------------------------------------------------------------
    # Transform
    # ------------------------------------------------------------------

    def transform(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Emit one encoded column per hierarchy level, plus the support counts.

        Support counts are features in their own right: they tell the
        downstream model how much to trust the encoding, letting it learn to
        lean on attributes where locality evidence is thin. Exposing the
        model's own uncertainty to the model is cheap and works well.
        """
        if not self.fitted_:
            raise RuntimeError("encoder not fitted")

        out = pd.DataFrame(index=df.index)
        for name, keys in self.hierarchy:
            level = self.levels[name]
            key_frame = df[list(keys)].astype(str)
            tuples = list(map(tuple, key_frame.to_numpy()))

            enc = np.empty(len(df), dtype=float)
            sup = np.empty(len(df), dtype=float)
            fallback_depth = np.zeros(len(df), dtype=float)

            for i, tup in enumerate(tuples):
                if tup in level.means:
                    enc[i] = level.means[tup]
                    sup[i] = level.counts[tup]
                    continue
                # Unseen at this level: walk up the hierarchy until something
                # is known. Record HOW FAR we had to walk, so the model and the
                # user both learn that this estimate rests on coarser evidence.
                enc[i] = self.global_mean
                sup[i] = 0.0
                depth = 0.0
                for up_name, up_keys in reversed(self.hierarchy[:-1]):
                    depth += 1.0
                    up_level = self.levels[up_name]
                    up_tup = tup[: len(up_keys)]
                    if up_tup in up_level.means:
                        enc[i] = up_level.means[up_tup]
                        sup[i] = up_level.counts[up_tup]
                        break
                fallback_depth[i] = depth

            out[f"geo_enc_{name}"] = enc
            out[f"geo_support_{name}"] = sup
            out[f"geo_log_support_{name}"] = np.log1p(sup)
            if name == self.hierarchy[-1][0]:
                out["geo_fallback_depth"] = fallback_depth
        return out

    # ------------------------------------------------------------------
    # Out-of-fold fitting — the leakage guard
    # ------------------------------------------------------------------

    def fit_transform_oof(
        self,
        df: pd.DataFrame,
        y: np.ndarray,
        *,
        n_splits: int = 5,
        groups: np.ndarray | None = None,
        random_state: int = 42,
    ) -> pd.DataFrame:
        """
        Produce encodings where no row contributed to its own encoding.

        When `groups` is supplied (we pass locality), GroupKFold holds out whole
        localities at a time. That is strictly harder than row-wise K-fold and
        is the honest test: it asks "can you price a neighbourhood you have
        never seen?", which is precisely what the deployed engine faces.
        """
        y = np.asarray(y, dtype=float)
        n = len(df)

        if groups is not None:
            uniq = pd.Series(groups).nunique()
            splitter = GroupKFold(n_splits=min(n_splits, max(2, uniq)))
            split_iter = splitter.split(df, y, groups=groups)
        else:
            splitter = KFold(n_splits=n_splits, shuffle=True,
                             random_state=random_state)
            split_iter = splitter.split(df)

        pieces: list[pd.DataFrame] = []
        for train_idx, test_idx in split_iter:
            enc = HierarchicalTargetEncoder(
                self.hierarchy, min_k=self.min_k, max_k=self.max_k
            )
            enc.fit(df.iloc[train_idx], y[train_idx])
            pieces.append(enc.transform(df.iloc[test_idx]))

        oof = pd.concat(pieces).reindex(df.index)

        # Refit on everything so `transform` is ready for inference.
        self.fit(df, y)
        return oof

    # ------------------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        return {
            "global_mean_log_pps": round(self.global_mean, 5),
            "levels": [lv.to_dict() for lv in self.levels.values()],
            "interpretation": {
                "shrinkage_k": (
                    "observations at which a group's own mean earns equal "
                    "weight with its parent's. Low k = localities differ "
                    "sharply and are trusted quickly; high k = little real "
                    "between-locality signal, shrink hard."
                ),
                "geo_fallback_depth": (
                    "0 = locality seen in training; 1 = fell back to city; "
                    "2 = fell back to state. Surfaced to the user as a "
                    "confidence caveat."
                ),
            },
        }
