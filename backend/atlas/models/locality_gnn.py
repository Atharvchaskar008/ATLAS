"""
A.T.L.A.S. — Graph neural network over the locality adjacency graph.

The problem it targets
----------------------
Validation is grouped by locality, so every test locality is unseen. In that
regime the hierarchical encoder can only offer a city mean, and the model
predicts near that mean for everything — which is exactly what the measured
PRB of -0.195 says: it sheds about 20% of its ratio per doubling of value,
over-valuing cheap stock and under-valuing expensive. MdAPE sits at 28.14% on
unseen localities against 22.90% when the locality is known.

The information needed to fix that exists and is not being used. An unseen
locality has no rows of its own, but it has NEIGHBOURS, and property prices
diffuse spatially: a neighbourhood wedged between two expensive ones is rarely
cheap. The spatial price field already added earlier exploits a flat version of
this with inverse-distance weighting, and it became the single largest feature
by gain — which is the evidence that the signal is real and worth modelling
properly.

Inverse-distance weighting is only one hop, though. It averages immediate
neighbours and stops. A graph network propagates across multiple hops, so a
locality with no evidenced neighbour can still inherit from its neighbours'
neighbours, and — unlike IDW — it LEARNS how much to trust a neighbour rather
than assuming the weight falls off as a fixed power of distance.

Why implement GraphSAGE by hand
-------------------------------
torch_geometric is the obvious library and is a heavy dependency with its own
compiled extensions. The graph here is small — a few thousand locality nodes —
and GraphSAGE's mean-aggregation update is about fifteen lines of tensor code:

    h_v^(k) = sigma( W . [ h_v^(k-1) || mean_{u in N(v)} h_u^(k-1) ] )

Implementing it directly keeps the dependency surface small and keeps the
mechanism legible, which matters more than saving the fifteen lines.

Inductive by construction
-------------------------
GraphSAGE is chosen over a transductive method (a graph convolution over a
fixed adjacency, say) precisely because it generalises to nodes absent at
training time. It learns an aggregator function rather than a per-node
embedding, so a locality that did not exist when the model was fitted can be
attached to the graph and embedded immediately. That is the deployment case:
a user asks about somewhere the corpus has never seen.

Leakage control
---------------
A node never aggregates its own label, and training uses only nodes from the
training split. Without that the network would read each locality's price off
its own node features and report an accuracy it has not earned — the same
trap that in-fold target encoding sets.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree

try:
    import torch
    import torch.nn as nn
    import torch.nn.functional as F
    TORCH_AVAILABLE = True
except Exception:                                       # noqa: BLE001
    TORCH_AVAILABLE = False
    torch = None                                        # type: ignore
    nn = object                                         # type: ignore

from ..data.schema import join_keys
from ..features.spatial_price import _chord_to_km, _to_xyz

EARTH_R_KM = 6371.0088


# --------------------------------------------------------------------------
# Graph construction
# --------------------------------------------------------------------------

@dataclass
class LocalityGraph:
    """
    Localities as nodes, spatial proximity as edges.

    Built with symmetric k-nearest-neighbours capped by a distance limit. The
    cap matters: without it, a remote locality links to whatever happens to be
    nearest even if that is 80 km away, and message passing then carries price
    signal between unrelated markets.
    """

    keys: np.ndarray                     # node id -> "city|locality_norm"
    coords: np.ndarray                   # (n, 2) lat/lng
    features: np.ndarray                 # (n, f) node features
    labels: np.ndarray                   # (n,) median log price per sqft
    has_label: np.ndarray                # (n,) bool
    support: np.ndarray                  # (n,) row count behind each node
    adjacency: list[np.ndarray]          # node id -> neighbour ids
    edge_weights: list[np.ndarray]       # matching distance-decay weights
    feature_names: list[str] = field(default_factory=list)

    @property
    def n_nodes(self) -> int:
        return len(self.keys)

    def summary(self) -> dict[str, Any]:
        degrees = np.array([len(a) for a in self.adjacency])
        return {
            "nodes": int(self.n_nodes),
            "labelled_nodes": int(self.has_label.sum()),
            "edges": int(degrees.sum() // 2),
            "mean_degree": round(float(degrees.mean()), 2),
            "isolated_nodes": int((degrees == 0).sum()),
            "node_features": self.feature_names,
        }


def build_locality_graph(
    corpus: pd.DataFrame,
    *,
    k_neighbours: int = 8,
    max_edge_km: float = 12.0,
    min_rows_for_label: int = 3,
) -> LocalityGraph:
    """Aggregate the corpus to locality nodes and connect them spatially."""
    df = corpus.copy()
    df["gnn_key"] = join_keys(df, "city", "locality_norm")
    df["gnn_rate"] = pd.to_numeric(df.get("price_per_reported_sqft"),
                                   errors="coerce")
    df["gnn_lat"] = pd.to_numeric(df.get("lat"), errors="coerce")
    df["gnn_lng"] = pd.to_numeric(df.get("lng"), errors="coerce")
    df = df[df["gnn_lat"].notna() & df["gnn_lng"].notna()]

    agg = df.groupby("gnn_key").agg(
        lat=("gnn_lat", "median"),
        lng=("gnn_lng", "median"),
        rate=("gnn_rate", "median"),
        n=("gnn_rate", "size"),
        area=("area_reported", "median"),
        beds=("bedrooms", "median"),
        rail=("dist_rail_km", "median"),
        centre=("dist_city_centre_km", "median"),
    )
    agg = agg[agg["lat"].notna() & agg["lng"].notna()]

    keys = agg.index.to_numpy()
    coords = agg[["lat", "lng"]].to_numpy(dtype=float)
    support = agg["n"].to_numpy(dtype=float)

    labels = np.log(np.clip(agg["rate"].to_numpy(dtype=float), 1.0, None))
    has_label = (agg["n"].to_numpy() >= min_rows_for_label) & np.isfinite(labels)

    # Node features deliberately EXCLUDE the node's own price. The network
    # must infer price from structure and neighbours, not read it off itself.
    feature_names = [
        "log_support", "median_area", "median_beds",
        "dist_rail_km", "dist_city_centre_km", "lat_scaled", "lng_scaled",
    ]
    feats = np.column_stack([
        np.log1p(support),
        _fill(agg["area"].to_numpy(dtype=float)),
        _fill(agg["beds"].to_numpy(dtype=float)),
        _fill(agg["rail"].to_numpy(dtype=float)),
        _fill(agg["centre"].to_numpy(dtype=float)),
        (coords[:, 0] - coords[:, 0].mean()) / max(coords[:, 0].std(), 1e-6),
        (coords[:, 1] - coords[:, 1].mean()) / max(coords[:, 1].std(), 1e-6),
    ])
    feats = np.nan_to_num(feats, nan=0.0, posinf=0.0, neginf=0.0)

    adjacency, edge_weights = _build_edges(coords, k_neighbours, max_edge_km)

    return LocalityGraph(
        keys=keys, coords=coords, features=feats, labels=labels,
        has_label=has_label, support=support,
        adjacency=adjacency, edge_weights=edge_weights,
        feature_names=feature_names,
    )


def _fill(a: np.ndarray) -> np.ndarray:
    a = np.asarray(a, dtype=float)
    med = np.nanmedian(a) if np.isfinite(a).any() else 0.0
    return np.where(np.isfinite(a), a, med)


def _build_edges(coords: np.ndarray, k: int, max_km: float
                 ) -> tuple[list[np.ndarray], list[np.ndarray]]:
    n = coords.shape[0]
    tree = cKDTree(_to_xyz(coords[:, 0], coords[:, 1]))
    kq = min(k + 1, n)
    dists, idxs = tree.query(_to_xyz(coords[:, 0], coords[:, 1]), k=kq)
    if kq == 1:
        dists, idxs = dists[:, None], idxs[:, None]
    dist_km = _chord_to_km(dists)

    neighbours: list[set[int]] = [set() for _ in range(n)]
    for i in range(n):
        for d, j in zip(dist_km[i], idxs[i]):
            if j == i or not np.isfinite(d) or d > max_km:
                continue
            # Symmetric: price information flows both ways.
            neighbours[i].add(int(j))
            neighbours[int(j)].add(i)

    adjacency: list[np.ndarray] = []
    weights: list[np.ndarray] = []
    for i in range(n):
        nb = np.array(sorted(neighbours[i]), dtype=np.int64)
        adjacency.append(nb)
        if nb.size:
            d = np.array([
                _haversine_km(coords[i, 0], coords[i, 1],
                              coords[j, 0], coords[j, 1]) for j in nb
            ])
            weights.append(np.exp(-d / 3.0))
        else:
            weights.append(np.zeros(0, dtype=float))
    return adjacency, weights


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R_KM * math.asin(math.sqrt(min(1.0, a)))


# --------------------------------------------------------------------------
# Dense neighbour matrix
# --------------------------------------------------------------------------

def _neighbour_tensors(graph: LocalityGraph, max_degree: int = 12):
    """
    Pack ragged adjacency into fixed-width index and mask matrices.

    A dense (n, max_degree) layout lets the whole graph be aggregated with one
    batched gather instead of a Python loop over nodes, which is the
    difference between a model that trains in seconds and one that does not.
    Nodes with fewer neighbours are padded and masked out.
    """
    n = graph.n_nodes
    idx = np.zeros((n, max_degree), dtype=np.int64)
    msk = np.zeros((n, max_degree), dtype=np.float32)
    for i, (nb, w) in enumerate(zip(graph.adjacency, graph.edge_weights)):
        if nb.size == 0:
            continue
        take = min(max_degree, nb.size)
        # Keep the closest neighbours when the degree exceeds the cap.
        order = np.argsort(-w)[:take]
        idx[i, :take] = nb[order]
        msk[i, :take] = w[order]
    return torch.from_numpy(idx), torch.from_numpy(msk)


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------

if TORCH_AVAILABLE:

    class SAGELayer(nn.Module):
        """
        One GraphSAGE layer with weighted mean aggregation.

            h_v' = sigma( W [ h_v || sum_u w_vu h_u / sum_u w_vu ] )

        The self representation is CONCATENATED rather than summed with the
        neighbour aggregate, which is what lets the layer keep a node's own
        character distinct from its surroundings. Summing them, as a plain
        graph convolution does, blurs the two and is why GCNs over-smooth.
        """

        def __init__(self, in_dim: int, out_dim: int, dropout: float = 0.1):
            super().__init__()
            self.lin = nn.Linear(in_dim * 2, out_dim)
            self.norm = nn.LayerNorm(out_dim)
            self.drop = nn.Dropout(dropout)

        def forward(self, h, nb_idx, nb_mask):
            # (n, d) -> (n, degree, d)
            gathered = h[nb_idx]
            w = nb_mask.unsqueeze(-1)
            denom = w.sum(dim=1).clamp(min=1e-6)
            agg = (gathered * w).sum(dim=1) / denom
            out = self.lin(torch.cat([h, agg], dim=1))
            return self.drop(F.silu(self.norm(out)))


    class LocalitySAGE(nn.Module):
        """Two-hop GraphSAGE with a price head and an exposed embedding."""

        def __init__(self, in_dim: int, hidden: int = 64,
                     embed_dim: int = 32, dropout: float = 0.1):
            super().__init__()
            self.l1 = SAGELayer(in_dim, hidden, dropout)
            self.l2 = SAGELayer(hidden, embed_dim, dropout)
            self.head = nn.Sequential(
                nn.Linear(embed_dim, 32), nn.SiLU(), nn.Linear(32, 1)
            )

        def embed(self, x, nb_idx, nb_mask):
            h = self.l1(x, nb_idx, nb_mask)
            return self.l2(h, nb_idx, nb_mask)

        def forward(self, x, nb_idx, nb_mask):
            z = self.embed(x, nb_idx, nb_mask)
            return self.head(z).squeeze(-1), z


class LocalityGNN:
    """
    Fit a GraphSAGE price surface over localities.

    Produces two artifacts the main model consumes as features: a predicted
    price level for every locality including unlabelled ones, and a learned
    embedding whose neighbours are localities that BEHAVE alike rather than
    merely sit close together.
    """

    def __init__(
        self,
        *,
        hidden: int = 64,
        embed_dim: int = 32,
        max_degree: int = 12,
        lr: float = 5e-3,
        weight_decay: float = 1e-4,
        epochs: int = 400,
        patience: int = 40,
        seed: int = 42,
    ) -> None:
        self.cfg = dict(hidden=hidden, embed_dim=embed_dim,
                        max_degree=max_degree, lr=lr,
                        weight_decay=weight_decay, epochs=epochs,
                        patience=patience, seed=seed)
        self.graph: LocalityGraph | None = None
        self.model: Any = None
        self.feat_mean_: np.ndarray | None = None
        self.feat_std_: np.ndarray | None = None
        self.history: list[dict[str, float]] = []
        self.available = TORCH_AVAILABLE

    def fit(
        self,
        graph: LocalityGraph,
        *,
        train_mask: np.ndarray | None = None,
        verbose: bool = False,
    ) -> "LocalityGNN":
        if not TORCH_AVAILABLE:
            raise RuntimeError("PyTorch unavailable")

        torch.manual_seed(self.cfg["seed"])
        self.graph = graph

        X = graph.features.astype(np.float32)
        self.feat_mean_ = X.mean(axis=0)
        self.feat_std_ = np.where(X.std(axis=0) > 1e-6, X.std(axis=0), 1.0)
        Xs = (X - self.feat_mean_) / self.feat_std_
        Xs = np.clip(Xs, -5.0, 5.0)              # same extrapolation guard

        x = torch.from_numpy(Xs.astype(np.float32))
        y = torch.from_numpy(graph.labels.astype(np.float32))
        nb_idx, nb_mask = _neighbour_tensors(graph, self.cfg["max_degree"])

        labelled = graph.has_label
        if train_mask is None:
            rng = np.random.default_rng(self.cfg["seed"])
            perm = rng.permutation(np.flatnonzero(labelled))
            cut = int(len(perm) * 0.85)
            tr_nodes, va_nodes = perm[:cut], perm[cut:]
        else:
            tr_nodes = np.flatnonzero(labelled & train_mask)
            va_nodes = np.flatnonzero(labelled & ~train_mask)
        if len(va_nodes) < 5:
            va_nodes = tr_nodes[: max(5, len(tr_nodes) // 10)]

        tr = torch.from_numpy(tr_nodes.astype(np.int64))
        va = torch.from_numpy(va_nodes.astype(np.int64))

        self.model = LocalitySAGE(
            in_dim=x.shape[1], hidden=self.cfg["hidden"],
            embed_dim=self.cfg["embed_dim"],
        )
        opt = torch.optim.AdamW(
            self.model.parameters(), lr=self.cfg["lr"],
            weight_decay=self.cfg["weight_decay"],
        )

        best, best_state, bad = math.inf, None, 0
        self.history = []
        for epoch in range(self.cfg["epochs"]):
            self.model.train()
            opt.zero_grad()
            pred, _ = self.model(x, nb_idx, nb_mask)
            loss = F.smooth_l1_loss(pred[tr], y[tr])
            loss.backward()
            torch.nn.utils.clip_grad_norm_(self.model.parameters(), 5.0)
            opt.step()

            self.model.eval()
            with torch.no_grad():
                pv, _ = self.model(x, nb_idx, nb_mask)
                vloss = float(F.smooth_l1_loss(pv[va], y[va]).item())
            self.history.append({"epoch": epoch, "train": float(loss.item()),
                                 "val": vloss})
            if verbose and epoch % 50 == 0:
                print(f"    epoch {epoch:3d} train={loss.item():.4f} "
                      f"val={vloss:.4f}", flush=True)

            if vloss < best - 1e-5:
                best, bad = vloss, 0
                best_state = {k: v.detach().clone()
                              for k, v in self.model.state_dict().items()}
            else:
                bad += 1
                if bad >= self.cfg["patience"]:
                    break

        if best_state is not None:
            self.model.load_state_dict(best_state)
        self._best_val = best
        return self

    # -- inference -------------------------------------------------------

    def predict_all(self) -> tuple[np.ndarray, np.ndarray]:
        """Predicted log-rate and embedding for every node in the graph."""
        if self.model is None or self.graph is None:
            raise RuntimeError("not fitted")
        Xs = (self.graph.features.astype(np.float32) - self.feat_mean_) / self.feat_std_
        Xs = np.clip(Xs, -5.0, 5.0)
        x = torch.from_numpy(Xs.astype(np.float32))
        nb_idx, nb_mask = _neighbour_tensors(self.graph, self.cfg["max_degree"])
        self.model.eval()
        with torch.no_grad():
            pred, emb = self.model(x, nb_idx, nb_mask)
        return pred.numpy(), emb.numpy()

    def as_features(self) -> pd.DataFrame:
        """Per-locality frame joinable onto the corpus by key."""
        pred, emb = self.predict_all()
        out = pd.DataFrame({
            "gnn_key": self.graph.keys,
            "gnn_price_level": pred,
            "gnn_support": self.graph.support,
            "gnn_degree": [len(a) for a in self.graph.adjacency],
        })
        for d in range(min(8, emb.shape[1])):
            out[f"gnn_emb_{d}"] = emb[:, d]
        return out

    def similar_localities(self, key: str, top_n: int = 8) -> list[dict[str, Any]]:
        """
        Nearest neighbours in the LEARNED space.

        Different from geographic neighbours, and more useful: these are
        localities the network found to behave alike, which is what a valuer
        means by a comparable neighbourhood.
        """
        if self.graph is None:
            return []
        _, emb = self.predict_all()
        try:
            i = int(np.flatnonzero(self.graph.keys == key)[0])
        except IndexError:
            return []
        d = np.linalg.norm(emb - emb[i], axis=1)
        order = np.argsort(d)[1: top_n + 1]
        return [
            {
                "key": str(self.graph.keys[j]),
                "embedding_distance": round(float(d[j]), 4),
                "km_away": round(_haversine_km(
                    self.graph.coords[i, 0], self.graph.coords[i, 1],
                    self.graph.coords[j, 0], self.graph.coords[j, 1]), 2),
                "support": int(self.graph.support[j]),
            }
            for j in order
        ]

    def describe(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "architecture": (
                "2-layer GraphSAGE with weighted mean aggregation, "
                "concatenated self representation, price head plus "
                "exposed embedding"
            ),
            "why_graphsage": (
                "inductive — it learns an aggregator rather than a per-node "
                "embedding, so a locality absent at training time can be "
                "attached to the graph and embedded immediately. That is the "
                "deployment case."
            ),
            "config": self.cfg,
            "graph": self.graph.summary() if self.graph else None,
            "epochs_run": len(self.history),
            "best_val_loss": round(getattr(self, "_best_val", float("nan")), 5),
            "leakage_control": (
                "node features exclude the node's own price; only training-"
                "split nodes carry labels during fitting"
            ),
        }
