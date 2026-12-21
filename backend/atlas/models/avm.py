"""
A.T.L.A.S. — The valuation model.

Structure
---------
Three base learners, deliberately chosen to fail differently, combined by a
non-negative least-squares stack:

  LightGBM   leaf-wise histogram boosting. Strongest single learner on this
             data and the one SHAP explains exactly.
  CatBoost   ordered boosting with ordered target statistics. Its whole design
             addresses the target-leakage problem that high-cardinality
             categoricals create, which is precisely our situation with 3,346
             localities.
  Embedding  entity embeddings plus an MLP. Shares nothing with the trees: it
  network    generalises by placing similar localities near each other in a
             learned space rather than by partitioning, so its errors are
             genuinely decorrelated from theirs.

Stacking uses NON-NEGATIVE least squares on out-of-fold predictions. Negative
weights would let the stack extrapolate past every base model and are a
standard route to a stack that validates well and behaves bizarrely in
production. Constraining to w >= 0 keeps the blend inside the convex hull of
its members, and a member that earns weight 0 is reported as such rather than
quietly carried.

Uncertainty
-----------
Quantile heads (LightGBM at alpha 0.05/0.50/0.95, plus the network's three)
give a conditional interval that responds to what the model knows. That
interval is then conformalised (models/conformal.py) so its stated coverage is
an actual guarantee rather than an aspiration.

Honesty about leakage
---------------------
Everything here is validated under GroupKFold on locality, so a locality seen
in training never appears in validation. This is strictly harder than random
K-fold and it is the regime the deployed engine faces. `train.py` reports both
so the gap between them is visible: that gap is the size of the lie a
randomly-split housing model tells you.
"""

from __future__ import annotations

import json
import warnings
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from scipy.optimize import nnls
from sklearn.model_selection import GroupKFold

try:
    import lightgbm as lgb
    LGB_AVAILABLE = True
except Exception:                                       # noqa: BLE001
    LGB_AVAILABLE = False

try:
    from catboost import CatBoostRegressor, Pool
    CATBOOST_AVAILABLE = True
except Exception:                                       # noqa: BLE001
    CATBOOST_AVAILABLE = False

from .embedding_net import (
    EmbeddingNetConfig,
    EmbeddingNetRegressor,
    TORCH_AVAILABLE,
)

QUANTILES: tuple[float, float, float] = (0.05, 0.50, 0.95)

#: Plausible bounds on log(price per sqft). exp(6.2) is about Rs 500/sqft
#: and exp(12.2) about Rs 2 lakh/sqft, which brackets every real Indian
#: residential rate with room to spare. Used only to detect a broken
#: ensemble member, never to clip a legitimate prediction.
LOG_RATE_BOUNDS: tuple[float, float] = (6.2, 12.2)


# --------------------------------------------------------------------------
# Hyperparameters
# --------------------------------------------------------------------------

LGB_PARAMS: dict[str, Any] = {
    "objective": "regression",
    "metric": "l2",
    "learning_rate": 0.045,
    "num_leaves": 96,
    "max_depth": -1,
    # High for a 40k-row set, on purpose: the long tail of rare localities
    # invites leaves built on a handful of rows, and this is the main brake.
    "min_data_in_leaf": 40,
    "feature_fraction": 0.80,
    "bagging_fraction": 0.85,
    "bagging_freq": 1,
    "lambda_l1": 0.10,
    "lambda_l2": 1.00,
    "max_cat_threshold": 64,
    "cat_smooth": 20.0,
    "cat_l2": 12.0,
    "verbosity": -1,
    "seed": 42,
    "num_threads": 0,
}

CATBOOST_PARAMS: dict[str, Any] = {
    "loss_function": "RMSE",
    "iterations": 1800,
    "learning_rate": 0.05,
    "depth": 8,
    "l2_leaf_reg": 4.0,
    "random_seed": 42,
    "od_type": "Iter",
    "od_wait": 120,
    "verbose": False,
    "allow_writing_files": False,
}


@dataclass
class BaseModelResult:
    name: str
    oof_pred: np.ndarray
    weight: float = 0.0
    best_iteration: int | None = None
    notes: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------
# The model
# --------------------------------------------------------------------------

class ATLASValuationModel:
    """
    Stacked ensemble over log(price per reported sqft).

    Call `fit` with a locality grouping; everything internal is grouped by it,
    including the out-of-fold predictions the stack is fitted on. Without that,
    the meta-learner sees base predictions that already saw the locality and
    the stack weights are fitted to a leak.
    """

    def __init__(
        self,
        *,
        n_splits: int = 5,
        use_lightgbm: bool = True,
        use_catboost: bool = True,
        use_embedding_net: bool = True,
        lgb_rounds: int = 2500,
        early_stopping: int = 150,
        random_state: int = 42,
        verbose: bool = True,
    ) -> None:
        self.n_splits = n_splits
        self.use_lightgbm = use_lightgbm and LGB_AVAILABLE
        self.use_catboost = use_catboost and CATBOOST_AVAILABLE
        self.use_embedding_net = use_embedding_net and TORCH_AVAILABLE
        self.lgb_rounds = lgb_rounds
        self.early_stopping = early_stopping
        self.random_state = random_state
        self.verbose = verbose

        self.models_: dict[str, Any] = {}
        self.quantile_models_: dict[float, Any] = {}
        self.weights_: dict[str, float] = {}
        self.base_results_: list[BaseModelResult] = []
        self.feature_names_: list[str] = []
        self.categorical_: list[str] = []
        self.fit_report_: dict[str, Any] = {}

    # ------------------------------------------------------------------

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(msg, flush=True)

    @staticmethod
    def _as_lgb_frame(X: pd.DataFrame) -> pd.DataFrame:
        """LightGBM wants category dtype preserved; everything else numeric."""
        out = X.copy()
        for c in out.columns:
            if str(out[c].dtype) == "category":
                continue
            out[c] = pd.to_numeric(out[c], errors="coerce")
        return out

    @staticmethod
    def _as_catboost_frame(X: pd.DataFrame,
                           cat_cols: list[str]) -> pd.DataFrame:
        """CatBoost needs categoricals as strings with no missing values."""
        out = X.copy()
        for c in out.columns:
            if c in cat_cols:
                out[c] = out[c].astype(str).fillna("unknown")
            else:
                out[c] = pd.to_numeric(out[c], errors="coerce").astype(float)
        return out

    # ------------------------------------------------------------------
    # Fit
    # ------------------------------------------------------------------

    def fit(
        self,
        X: pd.DataFrame,
        y: np.ndarray,
        groups: np.ndarray,
    ) -> "ATLASValuationModel":
        y = np.asarray(y, dtype=float)
        self.feature_names_ = list(X.columns)
        self.categorical_ = [
            c for c in X.columns if str(X[c].dtype) == "category"
        ]

        n_groups = pd.Series(groups).nunique()
        n_splits = int(min(self.n_splits, max(2, n_groups)))
        splitter = GroupKFold(n_splits=n_splits)
        folds = list(splitter.split(X, y, groups=groups))

        self._log(f"  ensemble fit: {len(X):,} rows, {len(X.columns)} features, "
                  f"{n_groups:,} locality groups, {n_splits} folds")

        results: list[BaseModelResult] = []
        if self.use_lightgbm:
            results.append(self._fit_lightgbm(X, y, folds))
        if self.use_catboost:
            results.append(self._fit_catboost(X, y, folds))
        if self.use_embedding_net:
            r = self._fit_embedding_net(X, y, folds)
            if r is not None:
                results.append(r)

        if not results:
            raise RuntimeError("no base learner available")

        self._fit_stack(results, y)
        self.base_results_ = results

        self._fit_quantile_heads(X, y, folds)
        return self

    # -- base learners ---------------------------------------------------

    def _fit_lightgbm(self, X: pd.DataFrame, y: np.ndarray,
                      folds: list) -> BaseModelResult:
        self._log("  [1/3] LightGBM")
        Xl = self._as_lgb_frame(X)
        oof = np.full(len(X), np.nan)
        iters: list[int] = []

        for k, (tr, va) in enumerate(folds):
            dtr = lgb.Dataset(Xl.iloc[tr], label=y[tr],
                              categorical_feature=self.categorical_ or "auto")
            dva = lgb.Dataset(Xl.iloc[va], label=y[va], reference=dtr)
            booster = lgb.train(
                LGB_PARAMS, dtr,
                num_boost_round=self.lgb_rounds,
                valid_sets=[dva],
                callbacks=[
                    lgb.early_stopping(self.early_stopping, verbose=False),
                    lgb.log_evaluation(0),
                ],
            )
            oof[va] = booster.predict(Xl.iloc[va],
                                      num_iteration=booster.best_iteration)
            iters.append(int(booster.best_iteration or self.lgb_rounds))
            self._log(f"        fold {k + 1}/{len(folds)}  "
                      f"best_iter={booster.best_iteration}")

        # Refit on everything at the mean best iteration found in CV.
        final_rounds = max(50, int(np.mean(iters)))
        dall = lgb.Dataset(Xl, label=y,
                           categorical_feature=self.categorical_ or "auto")
        self.models_["lightgbm"] = lgb.train(
            LGB_PARAMS, dall, num_boost_round=final_rounds,
            callbacks=[lgb.log_evaluation(0)],
        )
        return BaseModelResult("lightgbm", oof,
                               best_iteration=final_rounds,
                               notes={"cv_best_iters": iters})

    def _fit_catboost(self, X: pd.DataFrame, y: np.ndarray,
                      folds: list) -> BaseModelResult:
        self._log("  [2/3] CatBoost")
        Xc = self._as_catboost_frame(X, self.categorical_)
        cat_idx = [Xc.columns.get_loc(c) for c in self.categorical_]
        oof = np.full(len(X), np.nan)
        iters: list[int] = []

        for k, (tr, va) in enumerate(folds):
            m = CatBoostRegressor(**CATBOOST_PARAMS)
            m.fit(
                Pool(Xc.iloc[tr], y[tr], cat_features=cat_idx),
                eval_set=Pool(Xc.iloc[va], y[va], cat_features=cat_idx),
                use_best_model=True,
            )
            oof[va] = m.predict(Xc.iloc[va])
            iters.append(int(m.get_best_iteration() or CATBOOST_PARAMS["iterations"]))
            self._log(f"        fold {k + 1}/{len(folds)}  "
                      f"best_iter={m.get_best_iteration()}")

        params = dict(CATBOOST_PARAMS)
        params["iterations"] = max(50, int(np.mean(iters)))
        params.pop("od_type", None)
        params.pop("od_wait", None)
        final = CatBoostRegressor(**params)
        final.fit(Pool(Xc, y, cat_features=cat_idx))
        self.models_["catboost"] = final
        return BaseModelResult("catboost", oof,
                               best_iteration=params["iterations"],
                               notes={"cv_best_iters": iters})

    def _fit_embedding_net(self, X: pd.DataFrame, y: np.ndarray,
                           folds: list) -> BaseModelResult | None:
        self._log("  [3/3] Entity-embedding network")
        oof = np.full(len(X), np.nan)
        try:
            for k, (tr, va) in enumerate(folds):
                net = EmbeddingNetRegressor(
                    EmbeddingNetConfig(seed=self.random_state + k)
                )
                net.fit(X.iloc[tr], y[tr], X_val=X.iloc[va], y_val=y[va])
                oof[va] = net.predict(X.iloc[va])
                self._log(f"        fold {k + 1}/{len(folds)}  "
                          f"epochs={len(net.history_)}")

            final = EmbeddingNetRegressor(
                EmbeddingNetConfig(seed=self.random_state)
            )
            # Hold out a slice for early stopping on the full refit, otherwise
            # max_epochs runs unchecked and the net overfits.
            rng = np.random.default_rng(self.random_state)
            idx = rng.permutation(len(X))
            cut = int(len(X) * 0.90)
            tr_i, va_i = idx[:cut], idx[cut:]
            final.fit(X.iloc[tr_i], y[tr_i],
                      X_val=X.iloc[va_i], y_val=y[va_i])
            self.models_["embedding_net"] = final
            return BaseModelResult("embedding_net", oof,
                                   notes=final.describe())
        except Exception as exc:                        # noqa: BLE001
            warnings.warn(f"embedding net failed, excluded: {exc}")
            self._log(f"        FAILED, excluded from ensemble: {exc}")
            return None

    # -- stacking --------------------------------------------------------

    def _fit_stack(self, results: list[BaseModelResult],
                   y: np.ndarray) -> None:
        """
        Non-negative least squares on out-of-fold predictions.

        Rows where any base model has no OOF prediction are excluded rather
        than imputed: a stack fitted on imputed base predictions is fitted on
        fiction.
        """
        P = np.column_stack([r.oof_pred for r in results])
        ok = np.isfinite(P).all(axis=1) & np.isfinite(y)
        if ok.sum() < 10:
            # Degenerate; fall back to equal weights.
            w = np.full(len(results), 1.0 / len(results))
        else:
            w, _ = nnls(P[ok], y[ok])
            if w.sum() <= 1e-9:
                w = np.full(len(results), 1.0 / len(results))
            else:
                # Renormalise so the blend is a weighted average. NNLS on an
                # unbiased basis sums to ~1 anyway; forcing it keeps the stack
                # from drifting the overall level.
                w = w / w.sum()

        for r, wi in zip(results, w):
            r.weight = float(wi)
            self.weights_[r.name] = float(wi)

        self._log("  stack weights (NNLS, renormalised): "
                  + ", ".join(f"{r.name}={r.weight:.3f}" for r in results))

    # -- quantile heads --------------------------------------------------

    def _fit_quantile_heads(self, X: pd.DataFrame, y: np.ndarray,
                            folds: list) -> None:
        """
        LightGBM quantile regressors for the interval.

        Separate from the point ensemble on purpose. A conditional mean and a
        conditional quantile are different estimands, and deriving an interval
        from point-model residuals assumes homoscedasticity, which housing data
        emphatically violates.
        """
        if not self.use_lightgbm:
            return
        self._log("  quantile heads (LightGBM pinball)")
        Xl = self._as_lgb_frame(X)

        # One shared early-stopping split, so the three heads are comparable.
        tr, va = folds[0][0], folds[0][1]

        for q in QUANTILES:
            params = dict(LGB_PARAMS)
            params.update({"objective": "quantile", "alpha": q, "metric": "quantile"})
            dtr = lgb.Dataset(Xl.iloc[tr], label=y[tr],
                              categorical_feature=self.categorical_ or "auto")
            dva = lgb.Dataset(Xl.iloc[va], label=y[va], reference=dtr)
            booster = lgb.train(
                params, dtr, num_boost_round=self.lgb_rounds,
                valid_sets=[dva],
                callbacks=[lgb.early_stopping(self.early_stopping, verbose=False),
                           lgb.log_evaluation(0)],
            )
            rounds = max(50, int(booster.best_iteration or 400))
            dall = lgb.Dataset(Xl, label=y,
                               categorical_feature=self.categorical_ or "auto")
            self.quantile_models_[q] = lgb.train(
                params, dall, num_boost_round=rounds,
                callbacks=[lgb.log_evaluation(0)],
            )
            self._log(f"        q={q}  rounds={rounds}")

    # ------------------------------------------------------------------
    # Predict
    # ------------------------------------------------------------------

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        preds: list[np.ndarray] = []
        weights: list[float] = []

        if "lightgbm" in self.models_:
            preds.append(self.models_["lightgbm"].predict(self._as_lgb_frame(X)))
            weights.append(self.weights_.get("lightgbm", 0.0))
        if "catboost" in self.models_:
            Xc = self._as_catboost_frame(X, self.categorical_)
            preds.append(self.models_["catboost"].predict(Xc))
            weights.append(self.weights_.get("catboost", 0.0))
        if "embedding_net" in self.models_:
            preds.append(self.models_["embedding_net"].predict(X))
            weights.append(self.weights_.get("embedding_net", 0.0))

        if not preds:
            raise RuntimeError("model not fitted")

        P = np.column_stack(preds)
        W = np.asarray(weights, dtype=float)

        # Defence in depth: exclude any member whose prediction is outside a
        # plausible log-rate band before blending. A single broken member can
        # otherwise drag the whole stack — an unclamped neural net once
        # returned a log-rate of 47 (Rs 10 trillion per sqft) on an
        # out-of-distribution input, and its 0.29 stack weight was enough to
        # push a Rs 2 crore flat to Rs 971 billion. Members are fixed at train
        # time; this guard exists so that a future one failing the same way
        # degrades the answer instead of destroying it.
        sane = (P >= LOG_RATE_BOUNDS[0]) & (P <= LOG_RATE_BOUNDS[1])
        Wm = np.where(sane, W[None, :], 0.0)
        rowsum = Wm.sum(axis=1, keepdims=True)
        # If every member is implausible, fall back to the median so the
        # caller still gets a number rather than a NaN.
        fallback = np.median(P, axis=1)
        Wm = np.where(rowsum > 1e-9, Wm / np.where(rowsum > 1e-9, rowsum, 1.0),
                      0.0)
        blended = (P * Wm).sum(axis=1)
        return np.where(rowsum.ravel() > 1e-9, blended, fallback)

    def predict_quantiles(self, X: pd.DataFrame) -> dict[float, np.ndarray]:
        if not self.quantile_models_:
            point = self.predict(X)
            return {q: point for q in QUANTILES}
        Xl = self._as_lgb_frame(X)
        out = {q: m.predict(Xl) for q, m in self.quantile_models_.items()}
        # Quantile heads are fitted independently and can cross on unusual
        # rows; sorting restores a valid ordering.
        stacked = np.sort(np.column_stack([out[q] for q in QUANTILES]), axis=1)
        return {q: stacked[:, i] for i, q in enumerate(QUANTILES)}

    # ------------------------------------------------------------------

    def feature_importance(self, top: int = 30) -> list[dict[str, Any]]:
        if "lightgbm" not in self.models_:
            return []
        m = self.models_["lightgbm"]
        gain = m.feature_importance(importance_type="gain")
        split = m.feature_importance(importance_type="split")
        names = m.feature_name()
        total = float(gain.sum()) or 1.0
        rows = [
            {
                "feature": n,
                "gain": round(float(g), 2),
                "gain_share": round(float(g) / total, 5),
                "splits": int(s),
            }
            for n, g, s in zip(names, gain, split)
        ]
        rows.sort(key=lambda r: -r["gain"])
        return rows[:top]

    def describe(self) -> dict[str, Any]:
        return {
            "base_learners": [
                {
                    "name": r.name,
                    "stack_weight": round(r.weight, 4),
                    "best_iteration": r.best_iteration,
                    "excluded_by_stack": r.weight < 1e-6,
                }
                for r in self.base_results_
            ],
            "stacking": {
                "method": "non-negative least squares on out-of-fold predictions",
                "why_nonnegative": (
                    "negative weights let the blend extrapolate beyond every "
                    "base model, which validates well and misbehaves in "
                    "production; w>=0 keeps it inside their convex hull"
                ),
                "weights": self.weights_,
            },
            "quantile_heads": sorted(self.quantile_models_.keys()),
            "n_features": len(self.feature_names_),
            "categorical_features": self.categorical_,
            "availability": {
                "lightgbm": LGB_AVAILABLE,
                "catboost": CATBOOST_AVAILABLE,
                "torch": TORCH_AVAILABLE,
            },
        }
