"""
A.T.L.A.S. — Continual learning.

A valuation model is a perishable good. The market moves, the corpus ages, and
a model trained once and deployed forever gets quietly worse at a rate nobody
measures. Most projects ship the training script and stop there; the honest
version of "the model improves with more data" needs four things that do not
come for free:

  1. DRIFT DETECTION — notice that the world changed, without being told.
  2. ACTIVE LEARNING — decide which new data is worth acquiring, since
     acquisition is expensive and most new rows teach nothing.
  3. SAFE PROMOTION — never replace a working model with a worse one.
  4. AUDITABILITY — every version traceable to the data and code that made it.

This module implements all four. The design principle throughout is that the
system must be able to say "I have got worse" and act on it, because a
self-improving system that cannot detect its own regression is just a system
that changes.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np
import pandas as pd

ARTIFACT_DIR = Path(__file__).resolve().parents[1] / "artifacts"
REGISTRY_DIR = ARTIFACT_DIR / "registry"
FEEDBACK_PATH = ARTIFACT_DIR / "feedback.jsonl"
REGISTRY_DIR.mkdir(parents=True, exist_ok=True)


# ==========================================================================
# 1. Drift detection
# ==========================================================================

@dataclass
class PageHinkley:
    """
    Page-Hinkley change detector on a stream of prediction errors.

    Chosen over a fixed-window mean because the question is not "is today's
    error high" — noise makes that fire constantly — but "has the error
    accumulated a persistent upward shift". Page-Hinkley tracks the running
    sum of deviations above the historical mean and alarms when the gap
    between that sum and its own minimum exceeds a threshold. It needs O(1)
    memory, which matters for something that runs on every prediction.

    Operating on STANDARDISED errors, deliberately
    ----------------------------------------------
    The first implementation compared a raw cumulative sum against an absolute
    threshold of 0.35. That is unsound, and it failed exactly as the algebra
    predicts: with errors around 25% and a standard deviation of 5%, the
    cumulative sum is a random walk whose spread after n steps grows like
    0.05 * sqrt(n), which is about 0.87 over 300 observations. Crossing a
    fixed 0.35 was then near-certain by chance alone, and the detector raised
    five false alarms on perfectly stable data before the injected shift ever
    arrived.

    The fix is to make the statistic scale-free: standardise each error by the
    running mean and standard deviation, so `delta` and `threshold` are
    expressed in standard deviations rather than in percentage points. The
    detector then behaves identically whether errors sit around 5% or 50%,
    and the threshold has a stable meaning: accumulated evidence, in sigma,
    that the mean has moved up by at least `delta` sigma.

    A warm-up period is also required. Before the running statistics settle,
    the standardisation is meaningless and any alarm is noise.
    """

    #: Shift size, in standard deviations, considered unimportant.
    delta: float = 0.5
    #: Accumulated evidence (in sigma) required before alarming.
    threshold: float = 12.0
    #: Observations required before the detector is allowed to alarm.
    warmup: int = 60

    n: int = 0
    mean: float = 0.0
    m2: float = 0.0               # Welford running sum of squares
    cumulative: float = 0.0
    minimum: float = 0.0
    alarms: int = 0
    last_alarm_at: int | None = None
    total_seen: int = 0

    @property
    def std(self) -> float:
        if self.n < 2:
            return 0.0
        return math.sqrt(max(self.m2 / (self.n - 1), 0.0))

    def update(self, error: float) -> bool:
        """Feed one absolute percentage error. Returns True on an alarm."""
        if not math.isfinite(error):
            return False
        self.total_seen += 1

        # Welford: update running mean and variance in one pass.
        self.n += 1
        delta_x = error - self.mean
        self.mean += delta_x / self.n
        self.m2 += delta_x * (error - self.mean)

        sd = self.std
        if self.n < self.warmup or sd <= 1e-9:
            # Still calibrating. Accumulating during warm-up would bake the
            # unstable early estimates into the statistic.
            return False

        z = (error - self.mean) / sd
        self.cumulative += z - self.delta
        self.minimum = min(self.minimum, self.cumulative)

        if self.cumulative - self.minimum > self.threshold:
            self.alarms += 1
            self.last_alarm_at = self.total_seen
            self._reset_statistics()
            return True
        return False

    def _reset_statistics(self) -> None:
        """After an alarm, restart so the detector tracks the NEW regime."""
        self.cumulative = 0.0
        self.minimum = 0.0
        self.n = 0
        self.mean = 0.0
        self.m2 = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "detector": "Page-Hinkley on standardised errors",
            "observations_total": self.total_seen,
            "observations_since_reset": self.n,
            "running_mean_error": round(self.mean, 5),
            "running_std_error": round(self.std, 5),
            "test_statistic_sigma": round(self.cumulative - self.minimum, 4),
            "threshold_sigma": self.threshold,
            "warmup": self.warmup,
            "in_warmup": self.n < self.warmup,
            "alarms_raised": self.alarms,
            "last_alarm_at_observation": self.last_alarm_at,
        }


def population_stability_index(
    reference: np.ndarray, current: np.ndarray, bins: int = 10
) -> float:
    """
    PSI between a reference and a current distribution.

    The standard credit-risk measure for covariate shift. Conventional
    reading: below 0.10 no material change, 0.10-0.25 moderate, above 0.25
    significant. Used here on input features to catch the case where the
    incoming population changes even while accuracy still looks acceptable —
    which is the early warning, because accuracy degrades afterwards.
    """
    reference = np.asarray(reference, dtype=float)
    current = np.asarray(current, dtype=float)
    reference = reference[np.isfinite(reference)]
    current = current[np.isfinite(current)]
    if reference.size < 20 or current.size < 20:
        return float("nan")

    edges = np.unique(np.quantile(reference, np.linspace(0, 1, bins + 1)))
    if edges.size < 3:
        return 0.0

    ref_counts, _ = np.histogram(reference, bins=edges)
    cur_counts, _ = np.histogram(current, bins=edges)

    # Laplace smoothing so an empty bucket does not produce an infinite PSI.
    ref_pct = (ref_counts + 0.5) / (ref_counts.sum() + 0.5 * len(ref_counts))
    cur_pct = (cur_counts + 0.5) / (cur_counts.sum() + 0.5 * len(cur_counts))

    return float(np.sum((cur_pct - ref_pct) * np.log(cur_pct / ref_pct)))


class DriftMonitor:
    """
    Watches both halves of the drift problem.

    CONCEPT drift is the relationship between features and price changing —
    detected from realised errors, which requires ground truth and therefore
    arrives late. COVARIATE drift is the input distribution changing — needs
    no ground truth and therefore arrives early. A monitor that only watches
    one of them is either slow or blind.
    """

    def __init__(self, reference: pd.DataFrame | None = None,
                 watch_features: Sequence[str] = ()) -> None:
        self.error_detector = PageHinkley()
        self.reference = reference
        self.watch_features = list(watch_features) or [
            "area_reported", "bedrooms", "price_per_reported_sqft",
        ]
        self.history: list[dict[str, Any]] = []

    def observe_error(self, predicted: float, actual: float) -> dict[str, Any]:
        """Record one realised outcome."""
        if actual <= 0:
            return {"recorded": False, "reason": "non-positive actual"}
        ape = abs(predicted - actual) / actual
        alarm = self.error_detector.update(ape)
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "ape": round(ape, 5),
            "alarm": alarm,
        }
        self.history.append(rec)
        return rec

    def covariate_report(self, current: pd.DataFrame) -> dict[str, Any]:
        if self.reference is None or current is None or current.empty:
            return {"available": False, "reason": "no reference population"}
        out: dict[str, Any] = {}
        for col in self.watch_features:
            if col in self.reference.columns and col in current.columns:
                psi = population_stability_index(
                    pd.to_numeric(self.reference[col], errors="coerce").to_numpy(),
                    pd.to_numeric(current[col], errors="coerce").to_numpy(),
                )
                out[col] = {
                    "psi": None if math.isnan(psi) else round(psi, 4),
                    "severity": _psi_severity(psi),
                }
        worst = max(
            (v["psi"] for v in out.values() if v["psi"] is not None), default=None
        )
        return {
            "available": True,
            "metric": "Population Stability Index",
            "thresholds": {"stable": 0.10, "moderate": 0.25},
            "per_feature": out,
            "worst_psi": worst,
            "verdict": _psi_severity(worst if worst is not None else float("nan")),
        }

    def status(self) -> dict[str, Any]:
        recent = self.history[-200:]
        apes = [h["ape"] for h in recent]
        return {
            "concept_drift": self.error_detector.to_dict(),
            "recent_observations": len(recent),
            "recent_mdape_pct": (
                round(float(np.median(apes)) * 100, 2) if apes else None
            ),
            "retrain_recommended": self.error_detector.alarms > 0,
            "note": (
                "Concept drift needs realised prices and so arrives late; "
                "covariate drift needs none and arrives early. Both are "
                "watched because either alone is slow or blind."
            ),
        }


def _psi_severity(psi: float) -> str:
    if psi is None or (isinstance(psi, float) and math.isnan(psi)):
        return "unknown"
    if psi < 0.10:
        return "stable"
    if psi < 0.25:
        return "moderate shift"
    return "significant shift — retrain"


# ==========================================================================
# 2. Active learning
# ==========================================================================

@dataclass
class AcquisitionTarget:
    """One segment the engine wants more data about, and why."""

    segment: str
    city: str
    locality: str | None
    priority: float
    n_current: int
    reason: str
    expected_gain: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ActiveLearner:
    """
    Decides where new data is worth acquiring.

    This is the part that makes "more data makes it better" true rather than
    aspirational. Most new rows teach nothing: another 2BHK in a locality that
    already has four hundred barely moves the model. Value concentrates where
    the engine is uncertain AND gets asked.

    Priority combines three signals:

      UNCERTAINTY   how wide the model's interval is in that segment.
      SPARSITY      how little evidence supports it.
      DEMAND        how often users actually ask about it.

    The demand term is what separates this from a textbook uncertainty-
    sampling loop. An engine can be hopeless about a village nobody queries
    and it does not matter; being hopeless about Powai does. Weighting by
    realised query traffic directs a finite acquisition budget at the error
    that is actually being served to people.
    """

    def __init__(self, min_rows_per_locality: int = 30) -> None:
        self.min_rows = min_rows_per_locality
        self.query_counts: dict[str, int] = {}

    def record_query(self, city: str, locality: str) -> None:
        """
        Record that a locality was asked about.

        The locality is normalised to the same key the corpus uses. Storing
        the raw string instead made every query look like an unseen locality:
        a request for "Powai" was keyed "Mumbai|Powai" while the corpus held
        "Mumbai|powai", so a neighbourhood with 145 records was reported as
        the single highest acquisition priority with zero coverage.
        """
        from ..data.schema import normalise_locality
        key = f"{city}|{normalise_locality(locality)}"
        self.query_counts[key] = self.query_counts.get(key, 0) + 1

    def rank_targets(
        self,
        corpus: pd.DataFrame,
        *,
        interval_widths: dict[str, float] | None = None,
        top_n: int = 25,
    ) -> list[AcquisitionTarget]:
        from ..data.schema import join_keys

        keys = join_keys(corpus, "city", "locality_norm")
        counts = keys.value_counts()
        widths = interval_widths or {}

        max_queries = max(self.query_counts.values(), default=1)
        targets: list[AcquisitionTarget] = []

        # Segments we already know about but hold thin evidence on.
        for key, n in counts.items():
            if n >= self.min_rows:
                continue
            city, _, locality = str(key).partition("|")
            sparsity = 1.0 - (n / self.min_rows)
            demand = self.query_counts.get(str(key), 0) / max_queries
            uncertainty = min(1.0, widths.get(str(key), 0.0) / 2.0)

            priority = 0.45 * sparsity + 0.35 * demand + 0.20 * uncertainty
            if priority < 0.15:
                continue
            targets.append(AcquisitionTarget(
                segment="thin_locality",
                city=city, locality=locality,
                priority=round(priority, 4),
                n_current=int(n),
                reason=(
                    f"{n} records against a target of {self.min_rows}"
                    + (f"; queried {self.query_counts[str(key)]} times"
                       if str(key) in self.query_counts else "")
                ),
                expected_gain=(
                    "moves this locality from city-level fallback to its own "
                    "learned price level"
                ),
            ))

        # Segments users ask about that the corpus does not cover at all.
        known = set(counts.index.astype(str))
        for key, q in self.query_counts.items():
            if key in known:
                continue
            city, _, locality = key.partition("|")
            targets.append(AcquisitionTarget(
                segment="unseen_locality",
                city=city, locality=locality,
                priority=round(min(1.0, 0.6 + q / max_queries * 0.4), 4),
                n_current=0,
                reason=f"queried {q} times, zero records in corpus",
                expected_gain=(
                    "eliminates a complete cold-start; currently priced from "
                    "city-level patterns alone"
                ),
            ))

        targets.sort(key=lambda t: -t.priority)
        return targets[:top_n]

    def report(self, corpus: pd.DataFrame, **kw: Any) -> dict[str, Any]:
        targets = self.rank_targets(corpus, **kw)
        return {
            "method": (
                "priority = 0.45 x sparsity + 0.35 x realised query demand "
                "+ 0.20 x model uncertainty"
            ),
            "why_demand_is_weighted": (
                "Textbook uncertainty sampling chases error wherever it is "
                "largest. Being hopeless about a village nobody queries costs "
                "nothing; being hopeless about a locality users ask for daily "
                "costs a great deal. Weighting by realised traffic points a "
                "finite acquisition budget at the error actually being served."
            ),
            "queries_observed": sum(self.query_counts.values()),
            "distinct_localities_queried": len(self.query_counts),
            "targets": [t.to_dict() for t in targets],
        }


# ==========================================================================
# 3. Model registry and safe promotion
# ==========================================================================

@dataclass
class ModelVersion:
    version_id: str
    created_at: str
    corpus_rows: int
    corpus_hash: str
    metrics: dict[str, Any]
    is_champion: bool = False
    promoted_at: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ModelRegistry:
    """
    Versioned models with champion/challenger promotion.

    A new model is never promoted because it is new. It is promoted only if it
    beats the incumbent on a held-out set by a margin that exceeds plausible
    noise, AND regresses no monitored slice beyond tolerance. The second
    condition is the one that is usually skipped and usually matters: an
    aggregate improvement routinely hides a city or a price band getting
    materially worse, and shipping that is how a model quietly stops working
    for a segment nobody was watching.
    """

    #: Required improvement in MdAPE (percentage points) to promote.
    MIN_IMPROVEMENT_PP = 0.30

    #: A slice may not degrade by more than this, whatever the aggregate says.
    MAX_SLICE_REGRESSION_PP = 2.0

    def __init__(self, directory: Path | None = None) -> None:
        self.dir = directory or REGISTRY_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.dir / "index.json"

    def _load(self) -> list[dict[str, Any]]:
        if self.index_path.exists():
            return json.loads(self.index_path.read_text(encoding="utf-8"))
        return []

    def _save(self, rows: list[dict[str, Any]]) -> None:
        self.index_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")

    def champion(self) -> dict[str, Any] | None:
        for r in self._load():
            if r.get("is_champion"):
                return r
        return None

    def register(
        self,
        metrics: dict[str, Any],
        *,
        corpus_rows: int,
        corpus_hash: str,
        notes: str = "",
    ) -> ModelVersion:
        rows = self._load()
        version = ModelVersion(
            version_id=f"v{len(rows) + 1:04d}-{int(time.time())}",
            created_at=datetime.now(timezone.utc).isoformat(),
            corpus_rows=corpus_rows,
            corpus_hash=corpus_hash,
            metrics=metrics,
            notes=notes,
        )
        rows.append(version.to_dict())
        self._save(rows)
        return version

    def evaluate_promotion(
        self,
        challenger: dict[str, Any],
        champion: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Decide whether a challenger should replace the champion."""
        champion = champion or self.champion()
        if champion is None:
            return {
                "promote": True,
                "reason": "no incumbent; challenger becomes the first champion",
                "checks": [],
            }

        c_m = challenger.get("metrics", challenger)
        p_m = champion.get("metrics", champion)
        checks: list[dict[str, Any]] = []

        c_mdape = float(c_m.get("mdape", float("inf")))
        p_mdape = float(p_m.get("mdape", float("inf")))
        improvement = p_mdape - c_mdape
        aggregate_ok = improvement >= self.MIN_IMPROVEMENT_PP
        checks.append({
            "check": "aggregate_mdape",
            "champion": p_mdape, "challenger": c_mdape,
            "improvement_pp": round(improvement, 3),
            "required_pp": self.MIN_IMPROVEMENT_PP,
            "pass": aggregate_ok,
        })

        # Per-slice regression guard.
        regressions: list[dict[str, Any]] = []
        c_slices = (c_m.get("slices") or {}).get("city", {})
        p_slices = (p_m.get("slices") or {}).get("city", {})
        for city, p_v in p_slices.items():
            c_v = c_slices.get(city)
            if not isinstance(p_v, dict) or not isinstance(c_v, dict):
                continue
            if "mdape" not in p_v or "mdape" not in c_v:
                continue
            delta = float(c_v["mdape"]) - float(p_v["mdape"])
            if delta > self.MAX_SLICE_REGRESSION_PP:
                regressions.append({
                    "slice": city,
                    "champion": p_v["mdape"],
                    "challenger": c_v["mdape"],
                    "regression_pp": round(delta, 2),
                })
        slices_ok = not regressions
        checks.append({
            "check": "no_slice_regression",
            "max_allowed_pp": self.MAX_SLICE_REGRESSION_PP,
            "regressions": regressions,
            "pass": slices_ok,
        })

        # Interval calibration must not break.
        c_cov = float(
            ((c_m.get("intervals") or {}).get("conformalised") or {})
            .get("empirical_coverage", 0.9)
        )
        cov_ok = abs(c_cov - 0.90) <= 0.04
        checks.append({
            "check": "interval_calibration",
            "coverage": c_cov, "target": 0.90, "tolerance": 0.04,
            "pass": cov_ok,
        })

        promote = aggregate_ok and slices_ok and cov_ok
        return {
            "promote": promote,
            "reason": (
                "challenger improves aggregate accuracy without regressing "
                "any monitored slice or breaking interval calibration"
                if promote else
                "; ".join(
                    c["check"] for c in checks if not c["pass"]
                ) + " failed"
            ),
            "checks": checks,
            "policy": (
                "A model is never promoted for being new. Aggregate gains "
                "routinely hide a city or price band getting materially "
                "worse, so a slice regression blocks promotion regardless of "
                "the headline number."
            ),
        }

    def promote(self, version_id: str) -> dict[str, Any]:
        rows = self._load()
        found = False
        for r in rows:
            if r["version_id"] == version_id:
                r["is_champion"] = True
                r["promoted_at"] = datetime.now(timezone.utc).isoformat()
                found = True
            else:
                r["is_champion"] = False
        if not found:
            raise KeyError(f"unknown version {version_id}")
        self._save(rows)
        return {"promoted": version_id}

    def history(self) -> list[dict[str, Any]]:
        return self._load()


def corpus_fingerprint(df: pd.DataFrame) -> str:
    """Stable hash of a corpus, so a model traces to the exact data behind it."""
    h = hashlib.sha256()
    h.update(str(len(df)).encode())
    for col in sorted(df.columns):
        h.update(col.encode())
    if "record_id" in df.columns:
        ids = df["record_id"].astype(str).sort_values()
        h.update(hashlib.sha256("".join(ids).encode()).digest())
    return h.hexdigest()[:16]


# ==========================================================================
# 4. Feedback intake
# ==========================================================================

class FeedbackStore:
    """
    Append-only log of realised outcomes.

    This is the mechanism by which the engine actually learns from the world:
    a user reports what a property sold for, it is checked, and it becomes
    both a drift observation and a future training row. Append-only because a
    valuation audit trail that can be edited is not an audit trail.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or FEEDBACK_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        *,
        trace_id: str,
        predicted_inr: float,
        actual_inr: float | None,
        outcome: str,
        city: str = "",
        locality: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        """
        `outcome` is one of: transacted, listed, withdrawn, disputed.

        Only `transacted` counts as ground truth for drift. A listing price is
        another ask, and treating it as a realised outcome would train the
        model on its own input distribution.
        """
        if outcome not in {"transacted", "listed", "withdrawn", "disputed"}:
            raise ValueError(f"unknown outcome '{outcome}'")

        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "trace_id": trace_id,
            "predicted_inr": float(predicted_inr),
            "actual_inr": None if actual_inr is None else float(actual_inr),
            "outcome": outcome,
            "city": city,
            "locality": locality,
            "notes": notes[:500],
            "counts_as_ground_truth": outcome == "transacted",
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        return rec

    def load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    def summary(self) -> dict[str, Any]:
        rows = self.load()
        truth = [r for r in rows if r.get("counts_as_ground_truth")
                 and r.get("actual_inr")]
        out: dict[str, Any] = {
            "total_feedback": len(rows),
            "ground_truth_outcomes": len(truth),
            "by_outcome": {},
            "note": (
                "Only 'transacted' counts as ground truth. A listing price is "
                "another ask; treating it as a realised outcome would train "
                "the model on its own input distribution."
            ),
        }
        for r in rows:
            k = r.get("outcome", "unknown")
            out["by_outcome"][k] = out["by_outcome"].get(k, 0) + 1
        if truth:
            apes = [
                abs(r["predicted_inr"] - r["actual_inr"]) / r["actual_inr"]
                for r in truth if r["actual_inr"] > 0
            ]
            if apes:
                out["realised_mdape_pct"] = round(float(np.median(apes)) * 100, 2)
                out["realised_pe10_pct"] = round(
                    float(np.mean(np.asarray(apes) <= 0.10)) * 100, 2
                )
        return out
