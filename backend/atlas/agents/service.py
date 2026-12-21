"""
A.T.L.A.S. — Agentic valuation service.

Assembles the shared context once, runs the panel, and returns the
deliberation. Context assembly is where the expensive work happens — the
trained ensemble, the comparable search, the surroundings lookup — and it is
done a single time so the agents themselves stay cheap and deterministic.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..data.schema import normalise_locality
from ..serve.valuation import ValuationRequest, ValuationService
from .base import AgentOrchestrator, Deliberation, ValuationContext
from .evidence import (
    AcquisitionPolicy,
    ComparableIndex,
    CompSearchConfig,
    EvidenceAgent,
    OpenDataProvider,
    acquisition_report,
)
from .stakeholders import (
    BEHAVIOURAL_PARAMS,
    BrokerAgent,
    BuyerAgent,
    ContextAgent,
    LenderAgent,
    ListerAgent,
    ModelAgent,
    TrendAgent,
)

PROCESSED = Path(__file__).resolve().parents[3] / "data" / "processed"


class AgenticValuationService:
    """
    The public entry point for a multi-agent valuation.

    Wraps the statistical `ValuationService` rather than replacing it: the
    trained ensemble remains the neutral anchor of the panel, and the agents
    add the stakeholder perspectives around it.
    """

    def __init__(self, base: ValuationService | None = None) -> None:
        self.base = base or ValuationService()
        self._comps: ComparableIndex | None = None
        self._market = None
        self._orchestrator: AgentOrchestrator | None = None

    # -- lazy components -------------------------------------------------

    @property
    def comps(self) -> ComparableIndex:
        if self._comps is None:
            # Prefer the full corpus locally; fall back to the slim index
            # that ships with the repository. A deployed instance has no
            # data/processed/ because the full corpus is not versioned, and
            # without this the comparable search would silently return
            # nothing and every stakeholder agent would abstain.
            for name in ("corpus_geo.csv", "corpus.csv", "comps_slim.csv"):
                path = PROCESSED / name
                if path.exists():
                    break
            else:
                raise FileNotFoundError(
                    f"no comparable corpus found in {PROCESSED}"
                )
            df = pd.read_csv(path, low_memory=False)
            self._comps = ComparableIndex(df)
        return self._comps

    @property
    def market(self):
        if self._market is None:
            from ..market.index import MarketIndex
            self._market = MarketIndex()
        return self._market

    @property
    def orchestrator(self) -> AgentOrchestrator:
        if self._orchestrator is None:
            from .adjudicator import reconcile      # noqa: F401 (used by base)
            agents = [
                ModelAgent(), EvidenceAgent(), ListerAgent(), BuyerAgent(),
                BrokerAgent(), LenderAgent(), ContextAgent(), TrendAgent(),
            ]
            self._orchestrator = AgentOrchestrator(agents, adjudicator=agents[0])
        return self._orchestrator

    def warmup(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        stages = {"base": self.base.warmup()}
        mark = time.perf_counter()
        _ = self.comps
        stages["comparable_index_ms"] = round((time.perf_counter() - mark) * 1000, 1)
        mark = time.perf_counter()
        _ = self.market
        stages["market_index_ms"] = round((time.perf_counter() - mark) * 1000, 1)
        _ = self.orchestrator
        stages["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return stages

    # -- context assembly ------------------------------------------------

    def build_context(
        self,
        req: ValuationRequest,
        *,
        quoted_price_inr: float | None = None,
        max_comps: int = 25,
    ) -> tuple[ValuationContext, dict[str, Any]]:
        base_result = self.base.value(req, explain=True)

        est = base_result["estimate"]
        iv = base_result["interval"]
        loc = base_result["location"]

        locality_key = f"{req.city}|{normalise_locality(req.locality)}"
        comparables = self.comps.search(
            lat=loc.get("lat"),
            lng=loc.get("lng"),
            locality_key=locality_key,
            bedrooms=req.bedrooms,
            area_sqft=req.area_sqft,
            config=CompSearchConfig(max_comps=max_comps),
        )

        surroundings = self._surroundings(loc, req)
        signals = self.market.signals_for(req.city)
        statutory = self._statutory(req)

        ctx = ValuationContext(
            request={
                "locality": req.locality, "city": req.city, "state": req.state,
                "bedrooms": req.bedrooms, "bathrooms": req.bathrooms,
                "area_sqft": req.area_sqft, "age_years": req.age_years,
                "floor": req.floor, "total_floors": req.total_floors,
                "parking_count": req.parking_count,
                "furnishing": req.furnishing,
                "property_class": req.property_class,
                "amenity_luxury_score": req.amenity_luxury_score,
                "amenity_security_score": req.amenity_security_score,
                "amenity_lifestyle_score": req.amenity_lifestyle_score,
                "amenity_convenience_score": req.amenity_convenience_score,
            },
            model_value_inr=est["value_inr"],
            model_interval=(iv["low_inr"], iv["high_inr"]),
            model_rate_per_sqft=est["rate_per_sqft_reported_basis"],
            model_confidence=base_result["confidence"],
            comparables=comparables,
            surroundings=surroundings,
            market_signals=signals,
            statutory=statutory,
            quoted_price_inr=quoted_price_inr,
        )
        return ctx, base_result

    def _surroundings(self, loc: dict[str, Any],
                      req: ValuationRequest) -> dict[str, Any]:
        lat, lng = loc.get("lat"), loc.get("lng")
        if lat is None or lng is None:
            return {"geo_usable": False}
        feats = self.base._geo_features(
            lat, lng, loc.get("precision", "unknown"), req.city
        )
        return {
            "geo_usable": bool(feats.get("geo_usable")),
            "dist_rail_km": feats.get("dist_rail_km"),
            "dist_airport_km": feats.get("dist_airport_km"),
            "dist_city_centre_km": feats.get("dist_city_centre_km"),
            "lat": lat, "lng": lng,
            "precision": loc.get("precision"),
        }

    def _statutory(self, req: ValuationRequest) -> dict[str, Any]:
        """
        Statutory circle-rate floor, where we actually hold one.

        Maharashtra only. Outside it we return `available: False` so the
        lender agent reports no floor rather than inventing one.
        """
        try:
            from ..market.statutory import circle_rate_for
            return circle_rate_for(
                state=req.state, city=req.city, locality=req.locality,
                area_sqft=req.area_sqft,
            )
        except Exception:                               # noqa: BLE001
            return {"available": False}

    # -- the call --------------------------------------------------------

    def value(
        self,
        req: ValuationRequest,
        *,
        quoted_price_inr: float | None = None,
        max_comps: int = 25,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        ctx, base_result = self.build_context(
            req, quoted_price_inr=quoted_price_inr, max_comps=max_comps
        )
        delib: Deliberation = self.orchestrator.deliberate(ctx)

        return {
            "valuation": delib.verdict,
            "deliberation": delib.to_dict(),
            "statistical_model": {
                "estimate": base_result["estimate"],
                "interval": base_result["interval"],
                "confidence": base_result["confidence"],
                "explanation": base_result.get("explanation"),
            },
            "comparables": ctx.comparables[:10],
            "comparables_total": len(ctx.comparables),
            "market_signals": ctx.market_signals,
            "statutory": ctx.statutory,
            "location": base_result["location"],
            "methodology": {
                "approach": (
                    "Multi-agent reconciliation. Each agent models one party "
                    "to a transaction with its own objective and information "
                    "set; their disagreement is the negotiation range."
                ),
                "behavioural_parameters": BEHAVIOURAL_PARAMS,
                "panel": self.orchestrator.panel(),
                "acquisition": acquisition_report(
                    [OpenDataProvider()], AcquisitionPolicy()
                ),
            },
            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        }
