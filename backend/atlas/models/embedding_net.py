"""
A.T.L.A.S. — Entity-embedding neural network.

Why a neural network at all, when gradient boosting usually wins on tabular
data? Because of one specific weakness that boosting has here and a network
does not.

A tree splits a categorical variable into subsets. With 3,346 localities and a
long tail of single-observation names, most localities never get their own
split, so the tree effectively treats them as "other". The hierarchical encoder
mitigates this by giving each locality a scalar price level, but a scalar is
all it can give: it cannot express that Powai and Hiranandani behave alike in
ways beyond their mean price, or that two localities share a demand profile
while differing in level.

An embedding layer learns a dense vector per locality (Guo & Berkhahn 2016,
"Entity Embeddings of Categorical Variables"). Localities that behave similarly
end up near each other in that space *because the training signal pushes them
there*, and a locality with few observations still benefits, since its vector
is updated by gradients shared through the rest of the network.

Two further properties we actually use:

  * The learned embedding space is inspectable. Nearest neighbours in it are a
    genuinely useful "similar localities" feature for the comparables engine,
    and unlike a hand-written similarity rule it is derived from price
    behaviour.
  * The network is trained with PINBALL LOSS at three quantiles simultaneously,
    so it emits a distribution rather than a point. That feeds the conformal
    layer directly and gives the ensemble a second, architecturally different
    opinion about uncertainty.

This is a genuine ensemble member, not decoration: it is kept only if it earns
weight in the stacking meta-learner on out-of-fold predictions, and the model
card reports the weight it actually got.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

try:
    import torch
    import torch.nn as nn
    from torch.utils.data import DataLoader, TensorDataset
    TORCH_AVAILABLE = True
except Exception:                                       # noqa: BLE001
    TORCH_AVAILABLE = False
    torch = None                                        # type: ignore
    nn = object                                         # type: ignore


QUANTILES: tuple[float, ...] = (0.05, 0.50, 0.95)

#: Standardised inputs are clipped to +/- this many sigma before they
#: reach the network. See `_encode` for why this is not optional.
CLAMP_SIGMA: float = 5.0


def embedding_dim(cardinality: int) -> int:
    """
    Fast.ai's rule: min(600, round(1.6 * n^0.56)).

    Empirically good across a wide range of cardinalities. A 6-city variable
    gets ~4 dimensions, a 3,000-locality variable ~90, which is the right
    shape: capacity should scale sublinearly with cardinality or the embedding
    table simply memorises.
    """
    return int(min(600, max(2, round(1.6 * cardinality ** 0.56))))


if TORCH_AVAILABLE:

    class _PropertyNet(nn.Module):
        """Embeddings for categoricals, MLP trunk, three quantile heads."""

        def __init__(
            self,
            cardinalities: list[int],
            n_numeric: int,
            hidden: tuple[int, ...] = (256, 128, 64),
            dropout: float = 0.15,
            n_quantiles: int = 3,
        ) -> None:
            super().__init__()
            self.embeddings = nn.ModuleList([
                nn.Embedding(card, embedding_dim(card)) for card in cardinalities
            ])
            emb_total = sum(embedding_dim(c) for c in cardinalities)

            # BatchNorm on the numeric block only. Embeddings are already
            # learned at an appropriate scale and normalising them fights the
            # thing we want the layer to learn.
            self.numeric_norm = nn.BatchNorm1d(n_numeric) if n_numeric else None

            layers: list[nn.Module] = []
            prev = emb_total + n_numeric
            for h in hidden:
                layers += [
                    nn.Linear(prev, h),
                    nn.BatchNorm1d(h),
                    nn.SiLU(),
                    nn.Dropout(dropout),
                ]
                prev = h
            self.trunk = nn.Sequential(*layers)

            # One head per quantile. Sharing the trunk lets the quantiles agree
            # about the signal and differ only about spread, which is both more
            # sample-efficient and less prone to quantile crossing than three
            # independent networks.
            self.heads = nn.Linear(prev, n_quantiles)

        def forward(self, x_cat: "torch.Tensor",
                    x_num: "torch.Tensor") -> "torch.Tensor":
            parts = [emb(x_cat[:, i]) for i, emb in enumerate(self.embeddings)]
            if x_num.shape[1]:
                num = (self.numeric_norm(x_num)
                       if self.numeric_norm is not None else x_num)
                parts.append(num)
            z = torch.cat(parts, dim=1)
            return self.heads(self.trunk(z))


def pinball_loss(
    pred: "torch.Tensor", target: "torch.Tensor",
    quantiles: tuple[float, ...] = QUANTILES,
) -> "torch.Tensor":
    """
    Multi-quantile pinball (check) loss.

    For quantile q the loss is max(q*e, (q-1)*e) with e = y - yhat. Minimising
    it drives the prediction to the conditional q-th quantile. Summing over
    three quantiles trains a crude conditional distribution in one pass.
    """
    target = target.view(-1, 1)
    errors = target - pred
    qs = torch.tensor(quantiles, device=pred.device, dtype=pred.dtype).view(1, -1)
    return torch.mean(torch.maximum(qs * errors, (qs - 1.0) * errors))


@dataclass
class EmbeddingNetConfig:
    hidden: tuple[int, ...] = (256, 128, 64)
    dropout: float = 0.15
    lr: float = 2e-3
    weight_decay: float = 1e-5
    batch_size: int = 512
    max_epochs: int = 60
    patience: int = 8
    seed: int = 42
    device: str = "cpu"


class EmbeddingNetRegressor:
    """
    sklearn-shaped wrapper so the net slots into the ensemble like any other
    estimator.

    Categorical handling is deliberately strict: levels unseen at fit time map
    to a reserved index 0 ("unknown") rather than to an arbitrary existing
    level. Mapping an unseen Pune locality onto, say, Bandra's embedding would
    be a silent and severe error.
    """

    def __init__(self, config: EmbeddingNetConfig | None = None) -> None:
        self.cfg = config or EmbeddingNetConfig()
        self.model_: Any = None
        self.cat_cols_: list[str] = []
        self.num_cols_: list[str] = []
        self.cat_maps_: dict[str, dict[str, int]] = {}
        self.dead_cols_: list[str] = []
        self.num_median_: dict[str, float] = {}
        self.num_scale_: dict[str, tuple[float, float]] = {}
        self.history_: list[dict[str, float]] = []
        self.available = TORCH_AVAILABLE

    # -- encoding --------------------------------------------------------

    def _fit_encoders(self, X: pd.DataFrame) -> None:
        self.cat_cols_ = [
            c for c in X.columns
            if str(X[c].dtype) in ("category", "object")
        ]
        self.num_cols_ = [c for c in X.columns if c not in self.cat_cols_]

        self.cat_maps_ = {}
        for c in self.cat_cols_:
            levels = sorted({str(v) for v in X[c].dropna().unique()})
            # index 0 reserved for unknown / missing
            self.cat_maps_[c] = {lv: i + 1 for i, lv in enumerate(levels)}

        self.num_median_ = {}
        self.num_scale_ = {}
        self.dead_cols_ = []
        for c in list(self.num_cols_):
            s = pd.to_numeric(X[c], errors="coerce")
            if not s.notna().any() or float(s.std(ddof=0) or 0.0) <= 1e-12:
                # Constant or entirely-missing in training. Such a column
                # carries no information and is a pure extrapolation hazard:
                # the network only ever saw one value, so any other value at
                # inference is unbounded distance from anything it learned.
                # `age_years` was exactly this — absent from every source in
                # the corpus — and a request supplying age_years=12 drove the
                # network's output to a log-rate of 47, i.e. Rs 10 trillion
                # per sqft, which the stack then blended in.
                self.dead_cols_.append(c)
                self.num_cols_.remove(c)
                continue
            med = float(s.median())
            self.num_median_[c] = med
            filled = s.fillna(med)
            mu = float(filled.mean())
            sd = float(filled.std(ddof=0))
            self.num_scale_[c] = (mu, sd if sd > 1e-9 else 1.0)

    def _encode(self, X: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        n = len(X)
        x_cat = np.zeros((n, len(self.cat_cols_)), dtype=np.int64)
        for j, c in enumerate(self.cat_cols_):
            mapping = self.cat_maps_[c]
            col = X[c].astype(str) if c in X.columns else pd.Series([""] * n)
            x_cat[:, j] = col.map(mapping).fillna(0).to_numpy(dtype=np.int64)

        x_num = np.zeros((n, len(self.num_cols_)), dtype=np.float32)
        for j, c in enumerate(self.num_cols_):
            s = (pd.to_numeric(X[c], errors="coerce") if c in X.columns
                 else pd.Series([np.nan] * n))
            s = s.fillna(self.num_median_[c])
            mu, sd = self.num_scale_[c]
            x_num[:, j] = ((s - mu) / sd).to_numpy(dtype=np.float32)
        # Guard against inf leaking in from a ratio feature with a zero
        # denominator that survived upstream cleaning.
        x_num = np.nan_to_num(x_num, nan=0.0, posinf=0.0, neginf=0.0)
        # Clamp to the standardised range the network actually trained on.
        # Trees tolerate out-of-range inputs because a split simply sends the
        # value one way; a network with unbounded activations does not, and
        # extrapolates without limit. Clipping converts a catastrophic
        # extrapolation into a merely saturated one.
        x_num = np.clip(x_num, -CLAMP_SIGMA, CLAMP_SIGMA)
        return x_cat, x_num

    # -- fit -------------------------------------------------------------

    def fit(
        self,
        X: pd.DataFrame,
        y: np.ndarray,
        *,
        X_val: pd.DataFrame | None = None,
        y_val: np.ndarray | None = None,
        verbose: bool = False,
    ) -> "EmbeddingNetRegressor":
        if not TORCH_AVAILABLE:
            raise RuntimeError("PyTorch unavailable")

        torch.manual_seed(self.cfg.seed)
        np.random.seed(self.cfg.seed)

        self._fit_encoders(X)
        xc, xn = self._encode(X)
        yt = np.asarray(y, dtype=np.float32)

        cards = [len(self.cat_maps_[c]) + 1 for c in self.cat_cols_]
        device = torch.device(self.cfg.device)
        self.model_ = _PropertyNet(
            cards, len(self.num_cols_),
            hidden=self.cfg.hidden, dropout=self.cfg.dropout,
            n_quantiles=len(QUANTILES),
        ).to(device)

        ds = TensorDataset(
            torch.from_numpy(xc), torch.from_numpy(xn), torch.from_numpy(yt)
        )
        # drop_last avoids a final batch of size 1, which makes BatchNorm throw.
        loader = DataLoader(
            ds, batch_size=self.cfg.batch_size, shuffle=True, drop_last=len(ds) > self.cfg.batch_size
        )

        val_tensors = None
        if X_val is not None and y_val is not None and len(X_val):
            vc, vn = self._encode(X_val)
            val_tensors = (
                torch.from_numpy(vc).to(device),
                torch.from_numpy(vn).to(device),
                torch.from_numpy(np.asarray(y_val, dtype=np.float32)).to(device),
            )

        opt = torch.optim.AdamW(
            self.model_.parameters(), lr=self.cfg.lr,
            weight_decay=self.cfg.weight_decay,
        )
        sched = torch.optim.lr_scheduler.OneCycleLR(
            opt, max_lr=self.cfg.lr,
            total_steps=max(1, self.cfg.max_epochs * max(1, len(loader))),
        )

        best = math.inf
        best_state: dict[str, Any] | None = None
        bad_epochs = 0
        self.history_ = []

        for epoch in range(self.cfg.max_epochs):
            self.model_.train()
            total = 0.0
            seen = 0
            for bc, bn, by in loader:
                bc, bn, by = bc.to(device), bn.to(device), by.to(device)
                opt.zero_grad()
                out = self.model_(bc, bn)
                loss = pinball_loss(out, by)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(self.model_.parameters(), 5.0)
                opt.step()
                sched.step()
                total += float(loss.item()) * by.shape[0]
                seen += by.shape[0]
            train_loss = total / max(1, seen)

            if val_tensors is not None:
                self.model_.eval()
                with torch.no_grad():
                    vout = self.model_(val_tensors[0], val_tensors[1])
                    monitor = float(pinball_loss(vout, val_tensors[2]).item())
            else:
                monitor = train_loss

            self.history_.append({"epoch": epoch, "train": round(train_loss, 6),
                                  "monitor": round(monitor, 6)})
            if verbose and epoch % 10 == 0:
                print(f"    epoch {epoch:3d}  train={train_loss:.5f}  "
                      f"val={monitor:.5f}", flush=True)

            if monitor < best - 1e-5:
                best = monitor
                best_state = {
                    k: v.detach().clone()
                    for k, v in self.model_.state_dict().items()
                }
                bad_epochs = 0
            else:
                bad_epochs += 1
                if bad_epochs >= self.cfg.patience:
                    break

        if best_state is not None:
            self.model_.load_state_dict(best_state)
        return self

    # -- predict ---------------------------------------------------------

    def _raw(self, X: pd.DataFrame) -> np.ndarray:
        xc, xn = self._encode(X)
        device = torch.device(self.cfg.device)
        self.model_.eval()
        outs: list[np.ndarray] = []
        with torch.no_grad():
            for i in range(0, len(X), 4096):
                bc = torch.from_numpy(xc[i:i + 4096]).to(device)
                bn = torch.from_numpy(xn[i:i + 4096]).to(device)
                outs.append(self.model_(bc, bn).cpu().numpy())
        return np.vstack(outs) if outs else np.zeros((0, len(QUANTILES)))

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        """Median head."""
        out = self._raw(X)
        return out[:, QUANTILES.index(0.50)]

    def predict_quantiles(self, X: pd.DataFrame) -> dict[float, np.ndarray]:
        out = self._raw(X)
        # Enforce monotonicity across quantile heads. Nothing in the loss
        # forbids crossing, and a crossed interval is nonsense downstream.
        out = np.sort(out, axis=1)
        return {q: out[:, i] for i, q in enumerate(QUANTILES)}

    # -- introspection ---------------------------------------------------

    def locality_embedding(self, column: str = "city") -> dict[str, np.ndarray]:
        """
        Expose a learned embedding table.

        Used by the comparables engine for "behaves like" neighbours, and it is
        the part of this model a human can actually audit.
        """
        if self.model_ is None or column not in self.cat_cols_:
            return {}
        idx = self.cat_cols_.index(column)
        weights = self.model_.embeddings[idx].weight.detach().cpu().numpy()
        return {lv: weights[i] for lv, i in self.cat_maps_[column].items()}

    def describe(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "architecture": "entity embeddings -> MLP trunk -> 3 quantile heads",
            "quantiles": list(QUANTILES),
            "loss": "pinball (check) loss, summed over quantiles",
            "categorical_columns": self.cat_cols_,
            "embedding_dims": {
                c: embedding_dim(len(self.cat_maps_[c]) + 1)
                for c in self.cat_cols_
            },
            "n_numeric": len(self.num_cols_),
            "dropped_constant_features": list(self.dead_cols_),
            "input_clamp_sigma": CLAMP_SIGMA,
            "hidden": list(self.cfg.hidden),
            "epochs_run": len(self.history_),
            "best_monitor": (
                min((h["monitor"] for h in self.history_), default=None)
            ),
        }
