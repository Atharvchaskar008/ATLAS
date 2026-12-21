"""
A.T.L.A.S. — Valuation service.

The boundary between the trained artifact and the API. Everything a caller
needs to act on a number lives here: the estimate, a calibrated interval, why
the model said it, how much evidence sits behind it, and what it is NOT
allowed to be used for.

Design rule: a valuation never leaves this module without a confidence tier
and the evidence count behind it. An AVM that returns a bare number invites a
reader to trust it equally everywhere, and the whole point of the conformal
and support machinery is that trust should vary.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..data.gazetteer import Gazetteer, haversine_km, load_gazetteer
from ..data.schema import (
    AreaBasis,
    GeoPrecision,
    PropertyClass,
    normalise_locality,
)

ARTIFACT_DIR = Path(__file__).resolve().parents[1] / "artifacts"
AVM_PATH = ARTIFACT_DIR / "avm.joblib"


# --------------------------------------------------------------------------
# Confidence policy
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ConfidenceTier:
    name: str
    label: str
    guidance: str


TIERS: dict[str, ConfidenceTier] = {
    "high": ConfidenceTier(
        "high", "High confidence",
        "Locality is well represented in the corpus and the coordinate is "
        "precise. Suitable as an indicative valuation input.",
    ),
    "moderate": ConfidenceTier(
        "moderate", "Moderate confidence",
        "Limited local evidence or an approximate coordinate. Treat as a "
        "range, not a point.",
    ),
    "low": ConfidenceTier(
        "low", "Low confidence",
        "Little or no evidence for this locality; the estimate rests on "
        "city-level patterns. Use only as a sanity check against an "
        "independent valuation.",
    ),
    "insufficient": ConfidenceTier(
        "insufficient", "Insufficient evidence",
        "The engine cannot support a valuation here. No number is returned.",
    ),
}


def assign_confidence(
    *,
    locality_support: float,
    fallback_depth: float,
    geo_precision: str,
    relative_width: float,
) -> tuple[str, list[str]]:
    """
    Decide how much weight a caller may place on this valuation.

    Four signals, each of which can independently cap confidence:
      * how many corpus observations back this locality
      * how far up the hierarchy the encoder had to fall back
      * how precisely the property was located
      * how wide the conformal interval came out

    Deliberately conservative. Over-stating confidence on a thin locality is
    the failure that actually costs someone money.
    """
    reasons: list[str] = []
    score = 3     # 3 high, 2 moderate, 1 low, 0 insufficient

    if locality_support >= 30:
        reasons.append(f"{int(locality_support)} comparable records in this locality")
    elif locality_support >= 8:
        score = min(score, 2)
        reasons.append(f"only {int(locality_support)} records in this locality")
    elif locality_support >= 1:
        score = min(score, 1)
        reasons.append(f"just {int(locality_support)} record(s) in this locality")
    else:
        score = min(score, 1)
        reasons.append("no records for this exact locality")

    if fallback_depth >= 2:
        score = min(score, 1)
        reasons.append("locality and city both unseen; priced from state level")
    elif fallback_depth >= 1:
        score = min(score, 2)
        reasons.append("locality unseen; priced from city-level patterns")

    if geo_precision == GeoPrecision.CITY.value:
        score = min(score, 1)
        reasons.append("coordinate resolved only to city centre, so "
                       "location-specific features were withheld")
    elif geo_precision == GeoPrecision.UNKNOWN.value:
        score = min(score, 1)
        reasons.append("location could not be resolved")

    # Thresholds calibrated against the OBSERVED width distribution on the
    # held-out set, where the median interval spans ~160% of the estimate.
    # The first version used 0.45/0.80, numbers chosen before that
    # distribution was known; against reality they graded almost every
    # valuation "low" and the tier stopped carrying information. These cut
    # roughly at the upper quartile and the upper decile instead, so the
    # signal means "unusually uncertain for this engine" rather than
    # "uncertain in the abstract".
    if relative_width > 2.60:
        score = min(score, 1)
        reasons.append(
            f"interval spans {relative_width:.0%} of the estimate — "
            "unusually wide even for this engine"
        )
    elif relative_width > 1.80:
        score = min(score, 2)
        reasons.append(f"interval spans {relative_width:.0%} of the estimate")

    name = {3: "high", 2: "moderate", 1: "low", 0: "insufficient"}[score]
    return name, reasons


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------

def format_inr(amount: float) -> str:
    """Indian numbering: crore above 1e7, lakh above 1e5."""
    if not math.isfinite(amount):
        return "unavailable"
    if amount >= 1e7:
        return f"Rs {amount / 1e7:.2f} Cr"
    if amount >= 1e5:
        return f"Rs {amount / 1e5:.2f} L"
    return f"Rs {amount:,.0f}"


# --------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------

@dataclass
class ValuationRequest:
    locality: str = ""
    city: str = ""
    state: str = ""
    lat: float | None = None
    lng: float | None = None
    bedrooms: float | None = 2
    bathrooms: float | None = None
    area_sqft: float = 650.0
    area_basis: str = AreaBasis.SUPER_BUILT_UP.value
    property_class: str = PropertyClass.RESIDENTIAL_APARTMENT.value
    floor: float | None = None
    total_floors: float | None = None
    age_years: float | None = None
    furnishing: str = "Unfurnished"
    parking_count: float | None = None
    is_resale: bool | None = None
    is_ready: bool | None = True
    amenity_luxury_score: float | None = None
    amenity_security_score: float | None = None
    amenity_lifestyle_score: float | None = None
    amenity_convenience_score: float | None = None
    amenity_count: float | None = None

    def to_row(self) -> dict[str, Any]:
        return {
            "locality": self.locality,
            "locality_norm": normalise_locality(self.locality),
            "city": self.city or "unknown",
            "state": self.state or "unknown",
            "lat": self.lat,
            "lng": self.lng,
            "bedrooms": self.bedrooms,
            "bathrooms": self.bathrooms,
            "area_reported": self.area_sqft,
            "area_basis": self.area_basis,
            "property_class": self.property_class,
            "floor": self.floor,
            "total_floors": self.total_floors,
            "age_years": self.age_years,
            "furnishing": self.furnishing,
            "parking_count": self.parking_count,
            "is_resale": self.is_resale,
            "is_ready": self.is_ready,
            "amenity_luxury_score": self.amenity_luxury_score,
            "amenity_security_score": self.amenity_security_score,
            "amenity_lifestyle_score": self.amenity_lifestyle_score,
            "amenity_convenience_score": self.amenity_convenience_score,
            "amenity_count": self.amenity_count,
        }


class ValuationService:
    """Loads the trained artifact once and answers valuation requests."""

    def __init__(self, artifact_path: Path | None = None) -> None:
        self.path = artifact_path or AVM_PATH
        self._bundle: dict[str, Any] | None = None
        self._gazetteer: Gazetteer | None = None
        self._resolutions: dict[str, Any] = {}
        self._poi_index: Any = None
        self._corpus: pd.DataFrame | None = None
        self._explainer: Any = None
        self._national: Any = None

    # -- lazy loading ----------------------------------------------------

    @property
    def bundle(self) -> dict[str, Any]:
        if self._bundle is None:
            import joblib
            if not self.path.exists():
                raise FileNotFoundError(
                    f"No trained model at {self.path}. "
                    "Run: python -m atlas.train"
                )
            self._bundle = joblib.load(self.path)
        return self._bundle

    @property
    def ready(self) -> bool:
        return self.path.exists()

    def warmup(self) -> dict[str, Any]:
        """
        Force every lazy component to load, before the first user request.

        Without this the first call paid 29 SECONDS while it deserialised the
        model, built the POI index, read the gazetteer and constructed the
        SHAP explainer; later calls ran in ~160 ms. Serverless platforms make
        that cold start user-visible, so the API calls this at startup and
        reports what it cost.
        """
        t0 = time.perf_counter()
        stages: dict[str, float] = {}

        mark = time.perf_counter()
        _ = self.bundle
        stages["model_artifact"] = round((time.perf_counter() - mark) * 1000, 1)

        mark = time.perf_counter()
        self._ensure_geo()
        stages["gazetteer_and_poi"] = round((time.perf_counter() - mark) * 1000, 1)

        mark = time.perf_counter()
        try:
            # Build the TreeExplainer AND run one prediction through it: the
            # first SHAP call does lazy setup of its own.
            probe = ValuationRequest(
                locality="warmup", city="Mumbai", state="Maharashtra",
                bedrooms=2, area_sqft=800,
            )
            self.value(probe, explain=True)
        except Exception as exc:                        # noqa: BLE001
            stages["explainer_error"] = str(exc)[:160]
        stages["explainer_and_first_call"] = round(
            (time.perf_counter() - mark) * 1000, 1
        )

        stages["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return stages

    def _ensure_geo(self) -> None:
        if self._gazetteer is not None:
            return
        try:
            self._resolutions, _ = load_gazetteer()
        except Exception:                               # noqa: BLE001
            self._resolutions = {}
        try:
            from ..features.enrich import build_poi_index
            self._poi_index, _ = build_poi_index()
        except Exception:                               # noqa: BLE001
            self._poi_index = None
        self._gazetteer = True                          # sentinel

    # -- geography -------------------------------------------------------

    def resolve_location(self, req: ValuationRequest) -> dict[str, Any]:
        """Fill coordinates from the gazetteer when the caller gave none."""
        self._ensure_geo()
        if req.lat is not None and req.lng is not None:
            return {
                "lat": float(req.lat), "lng": float(req.lng),
                "precision": GeoPrecision.BUILDING.value,
                "method": "caller_supplied",
            }
        key = f"{req.city}|{normalise_locality(req.locality)}"
        res = self._resolutions.get(key)
        if res is not None and res.lat is not None:
            return {
                "lat": float(res.lat), "lng": float(res.lng),
                "precision": res.precision, "method": res.method,
                "matched_name": res.matched_name,
                "coverage": "corpus_gazetteer",
            }

        # National fallback. The corpus gazetteer only knows localities the
        # corpus contains, which is 60 cities. The GeoNames index covers every
        # populated place in India, so anywhere outside those cities resolves
        # here instead of failing. This is what makes the engine answerable
        # nationally rather than only where it holds price data.
        nat = self._national_resolve(req)
        if nat is not None:
            return nat

        return {
            "lat": None, "lng": None,
            "precision": GeoPrecision.UNKNOWN.value,
            "method": "unresolved",
            "coverage": "none",
        }

    def _national_resolve(self, req: ValuationRequest) -> dict[str, Any] | None:
        try:
            if self._national is None:
                from ..data.national import NationalGazetteer
                self._national = NationalGazetteer()
            m = self._national.resolve(
                req.locality or req.city,
                state=req.state or None,
                city=req.city or None,
            )
        except Exception:                               # noqa: BLE001
            return None
        if m is None:
            return None
        return {
            "lat": m.lat, "lng": m.lng,
            "precision": m.precision,
            "method": f"national:{m.method}",
            "matched_name": m.name,
            "matched_state": m.state,
            "match_score": m.score,
            "alternatives_rejected": m.alternatives,
            "coverage": "national_gazetteer",
        }

    def _geo_features(self, lat: float | None, lng: float | None,
                      precision: str, city: str) -> dict[str, float]:
        """Distance / density features for a single point."""
        from ..features.enrich import USABLE_PRECISION
        from ..data.gazetteer import CITY_CENTRE

        out: dict[str, float] = {}
        usable = (
            lat is not None and lng is not None
            and precision in USABLE_PRECISION
            and self._poi_index is not None
        )
        out["geo_usable"] = 1.0 if usable else 0.0
        if not usable:
            return out

        la = np.asarray([lat], dtype=float)
        ln = np.asarray([lng], dtype=float)

        centre = CITY_CENTRE.get(city)
        out["dist_city_centre_km"] = (
            haversine_km(lat, lng, centre[0], centre[1])
            if centre else float("nan")
        )

        for group, count in self._poi_index.counts.items():
            if count <= 0:
                continue
            d = float(self._poi_index.nearest_km(la, ln, group)[0])
            out[f"dist_{group}_km"] = d
            tau = {"rail": 1.5, "airport": 15.0}.get(group, 2.0)
            out[f"access_{group}"] = math.exp(-d / tau) * 100.0
            if count >= 200:
                for r in (500, 1500, 3000):
                    out[f"n_{group}_{r}m"] = float(
                        self._poi_index.count_within(la, ln, group, r)[0]
                    )
        return out

    # -- the main call ---------------------------------------------------

    @property
    def explainer(self) -> Any:
        if self._explainer is None:
            from ..models.explain import ValuationExplainer
            self._explainer = ValuationExplainer(self.bundle["model"])
        return self._explainer

    def value(self, req: ValuationRequest, *,
              explain: bool = True) -> dict[str, Any]:
        t0 = time.perf_counter()
        bundle = self.bundle
        pipe = bundle["pipeline"]
        model = bundle["model"]
        conf = bundle["conformal"]
        alpha = bundle.get("alpha", 0.10)

        loc = self.resolve_location(req)
        row = req.to_row()
        row["lat"], row["lng"] = loc["lat"], loc["lng"]
        row["geo_precision"] = loc["precision"]
        row.update(self._geo_features(loc["lat"], loc["lng"],
                                      loc["precision"], row["city"]))

        df = pd.DataFrame([row])
        X = pipe.transform(df)

        point_log = float(model.predict(X)[0])
        quantiles = model.predict_quantiles(X)

        band = "mid"
        strata = np.asarray([f"{row['city']}|{band}"])
        lo_log, hi_log = conf.interval(
            quantiles[0.05], quantiles[0.95], strata
        )

        area = float(req.area_sqft)
        rate = math.exp(point_log)
        point = rate * area
        lo = math.exp(float(lo_log[0])) * area
        hi = math.exp(float(hi_log[0])) * area

        support = float(X.get("geo_support_locality", pd.Series([0.0])).iloc[0])
        depth = float(X.get("geo_fallback_depth", pd.Series([0.0])).iloc[0])
        rel_width = (hi - lo) / point if point > 0 else float("inf")

        tier_name, reasons = assign_confidence(
            locality_support=support,
            fallback_depth=depth,
            geo_precision=loc["precision"],
            relative_width=rel_width,
        )
        tier = TIERS[tier_name]

        explanation: dict[str, Any] | None = None
        if explain:
            try:
                explanation = self.explainer.explain(X, area_sqft=area)
            except Exception as exc:                    # noqa: BLE001
                # An explanation failing must never take the valuation with
                # it; the number is still valid and still auditable via the
                # model card.
                explanation = {"available": False, "error": str(exc)[:200]}

        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        return {
            "estimate": {
                "value_inr": round(point, 0),
                "value_display": format_inr(point),
                "rate_per_sqft_reported_basis": round(rate, 0),
                "area_basis": req.area_basis,
                "area_sqft": area,
            },
            "interval": {
                "low_inr": round(lo, 0),
                "high_inr": round(hi, 0),
                "low_display": format_inr(lo),
                "high_display": format_inr(hi),
                "target_coverage": 1 - alpha,
                "relative_width": round(rel_width, 4),
                "method": (
                    "Conformalised Quantile Regression, Mondrian-stratified. "
                    f"Coverage >= {1 - alpha:.0%} is a finite-sample, "
                    "distribution-free guarantee under exchangeability, not a "
                    "Gaussian approximation."
                ),
            },
            "confidence": {
                "tier": tier.name,
                "label": tier.label,
                "guidance": tier.guidance,
                "reasons": reasons,
                "locality_records": int(support),
                "fallback_depth": int(depth),
            },
            "location": loc,
            "price_basis": {
                "basis": "listing_ask",
                "note": (
                    "Trained on public listing asks, which sit above achieved "
                    "transaction prices. This is an indicative asking-price "
                    "estimate, NOT a registered transaction value, and must "
                    "not be used as a statutory or lending valuation."
                ),
            },
            "explanation": explanation,
            "latency_ms": round(elapsed_ms, 2),
        }
