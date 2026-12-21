"""
A.T.L.A.S. — Agentic and continual-learning API surface.

Three groups:

  /api/agentic/*   multi-agent valuation, the negotiation range and the
                   over/under-priced verdict
  /api/learning/*  drift status, acquisition priorities, model registry,
                   outcome feedback
  /api/market/*    index coverage and statutory rates

The learning endpoints are deliberately public-readable. A system that claims
to improve with data should be willing to show what it currently knows, where
it knows it is weak, and what it would do about it.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..agents.service import AgenticValuationService
from ..agents.stakeholders import BEHAVIOURAL_PARAMS
from ..learning.continual import (
    ActiveLearner,
    DriftMonitor,
    FeedbackStore,
    ModelRegistry,
)
from ..market.index import MarketIndex
from ..market.statutory import circle_rate_for
from .api import ValuationInput
from .diagnostics import diagnose

router = APIRouter()

_service = AgenticValuationService()
def _build_drift_monitor() -> DriftMonitor:
    """
    Give the monitor the training corpus as its reference distribution.

    Constructed bare, DriftMonitor had nothing to compare incoming requests
    against, so covariate drift always reported `available: false` — the PSI
    machinery was real and permanently idle. Concept drift (from realised
    errors) worked either way; this is the half that warns EARLIER, before
    accuracy has degraded, which is the half worth having.
    """
    try:
        return DriftMonitor(
            reference=_service.comps.df,
            watch_features=("area_reported", "bedrooms",
                            "price_per_reported_sqft"),
        )
    except Exception:                                   # noqa: BLE001
        # A missing corpus must not stop the API booting; concept drift
        # still works and the covariate report says it is unavailable.
        return DriftMonitor()


_drift = _build_drift_monitor()
_active = ActiveLearner()
_registry = ModelRegistry()
_feedback = FeedbackStore()


# --------------------------------------------------------------------------
# Agentic valuation
# --------------------------------------------------------------------------

class AgenticInput(ValuationInput):
    quoted_price_inr: float | None = Field(
        default=None, ge=0,
        description=(
            "An asking price to assess. When supplied the engine returns a "
            "verdict on whether it is defensible."
        ),
    )
    max_comparables: int = Field(default=25, ge=5, le=100)


@router.post("/agentic/value")
def agentic_value(payload: AgenticInput) -> dict[str, Any]:
    """
    Run the full agent panel.

    Returns a fair value, a negotiation range with named endpoints, each
    agent's own opinion and reasoning, detected conflicts, and — when a
    quoted price is supplied — a verdict on whether it is defensible.
    """
    if not _service.base.ready:
        raise HTTPException(
            status_code=503,
            detail="Model artifact not built. Run: python -m atlas.train",
        )
    checks = diagnose(payload.model_dump())
    if checks["blocked"]:
        raise HTTPException(
            status_code=422,
            detail={"error": checks["summary"], "diagnostics": checks},
        )

    req = payload.to_request()
    if req.city and req.locality:
        _active.record_query(req.city, req.locality)
    try:
        out = _service.value(
            req,
            quoted_price_inr=payload.quoted_price_inr,
            max_comps=payload.max_comparables,
        )
    except Exception as exc:                            # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    out["input_diagnostics"] = checks
    return out


@router.post("/agentic/warmup")
def agentic_warmup() -> dict[str, Any]:
    return {"warmed": True, "stages": _service.warmup()}


@router.get("/agentic/panel")
def agentic_panel() -> dict[str, Any]:
    """The agent roster and the behavioural parameters each one uses."""
    return {
        "panel": _service.orchestrator.panel(),
        "behavioural_parameters": BEHAVIOURAL_PARAMS,
        "design_note": (
            "Each agent models one party to a transaction with its own "
            "objective and information set. They see identical evidence and "
            "disagree on purpose: the spread between them is the negotiation "
            "range. The adjudicator reconciles rather than averages, because "
            "averaging a seller's ask with a buyer's walk-away describes "
            "nobody's behaviour and hides the disagreement."
        ),
    }


@router.get("/agentic/comparables")
def comparables(
    city: str = Query(...),
    locality: str = Query(...),
    bedrooms: float | None = Query(default=None),
    area_sqft: float = Query(default=900.0, gt=0),
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    """Comparable properties with each one adjusted toward the subject."""
    from ..data.schema import normalise_locality
    from ..agents.evidence import CompSearchConfig

    comps = _service.comps.search(
        lat=None, lng=None,
        locality_key=f"{city}|{normalise_locality(locality)}",
        bedrooms=bedrooms, area_sqft=area_sqft,
        config=CompSearchConfig(max_comps=limit),
    )
    return {
        "count": len(comps),
        "comparables": comps,
        "method": (
            "sales-comparison approach: nearest similar properties, each "
            "adjusted toward the subject for the differences we can quantify"
        ),
    }


# --------------------------------------------------------------------------
# Legacy compatibility
# --------------------------------------------------------------------------

class LegacyPropertyInput(BaseModel):
    """The request shape the existing React frontend already sends."""

    locality: str = Field(default="Powai")
    city: str = Field(default="")
    state: str = Field(default="")
    bhk: int = Field(default=2, ge=0, le=12)
    carpet_sqft: float = Field(default=650.0, gt=50, le=50_000)
    floor: int | None = Field(default=None, ge=-5, le=120)
    total_floors: int | None = Field(default=None, ge=1, le=150)
    age_years: int | None = Field(default=None, ge=0, le=120)
    parking: str = Field(default="Covered")
    facing: str = Field(default="East")
    furnishing: str = Field(default="Unfurnished")
    society_amenities: str = Field(default="Standard CHS")
    lat: float | None = None
    lng: float | None = None


@router.post("/valuation/estimate-legacy")
def estimate_legacy(payload: LegacyPropertyInput) -> dict[str, Any]:
    """
    The old response shape, served from the current engine.

    Exists so the existing frontend shows real valuations immediately instead
    of continuing to call the synthetic engine this project removed. New
    capabilities arrive through the agentic endpoints as the UI adopts them.
    """
    from .compat import legacy_estimate

    if not _service.base.ready:
        raise HTTPException(status_code=503, detail="Model artifact not built")
    if payload.city and payload.locality:
        _active.record_query(payload.city, payload.locality)
    try:
        return legacy_estimate(
            _service.base,
            locality=payload.locality, city=payload.city, state=payload.state,
            bhk=payload.bhk, carpet_sqft=payload.carpet_sqft,
            floor=payload.floor, total_floors=payload.total_floors,
            age_years=payload.age_years, parking=payload.parking,
            furnishing=payload.furnishing, lat=payload.lat, lng=payload.lng,
            agentic=_service,
        )
    except Exception as exc:                            # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# --------------------------------------------------------------------------
# Continual learning
# --------------------------------------------------------------------------

class FeedbackInput(BaseModel):
    trace_id: str = Field(..., min_length=1, max_length=64)
    predicted_inr: float = Field(..., gt=0)
    actual_inr: float | None = Field(default=None, gt=0)
    outcome: str = Field(
        ..., description="transacted | listed | withdrawn | disputed"
    )
    city: str = ""
    locality: str = ""
    notes: str = Field(default="", max_length=500)


@router.post("/learning/feedback")
def submit_feedback(payload: FeedbackInput) -> dict[str, Any]:
    """
    Report a realised outcome.

    Only `transacted` counts as ground truth and feeds drift detection. A
    listing price is another ask, and treating it as an outcome would train
    the model on its own input distribution.
    """
    try:
        rec = _feedback.record(**payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if rec["counts_as_ground_truth"] and rec["actual_inr"]:
        _drift.observe_error(rec["predicted_inr"], rec["actual_inr"])
    return {"recorded": rec, "drift": _drift.status()}


@router.get("/learning/drift")
def drift_status() -> dict[str, Any]:
    try:
        covariate = _drift.covariate_report(_service.comps.df.tail(2000))
    except Exception:                                   # noqa: BLE001
        covariate = {"available": False, "reason": "corpus unavailable"}

    return {
        "status": _drift.status(),
        "covariate_drift": covariate,
        "feedback": _feedback.summary(),
        "explanation": (
            "Concept drift is detected from realised errors with a "
            "Page-Hinkley test on standardised residuals, so it is scale-free "
            "and does not fire on noise. Covariate drift is detected from the "
            "input distribution with PSI, which needs no ground truth and "
            "therefore warns earlier."
        ),
    }


@router.get("/learning/acquisition-targets")
def acquisition_targets(limit: int = Query(default=25, ge=1, le=100)
                        ) -> dict[str, Any]:
    """
    Where the engine wants more data, ranked.

    This is what makes "improves with more data" operational rather than
    aspirational: most new rows teach nothing, and value concentrates where
    the engine is both uncertain and actually queried.
    """
    try:
        import pandas as pd
        corpus = _service.comps.df
        return _active.report(corpus, top_n=limit)
    except Exception as exc:                            # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/learning/registry")
def registry() -> dict[str, Any]:
    """Model versions, the current champion, and the promotion policy."""
    return {
        "champion": _registry.champion(),
        "history": _registry.history(),
        "promotion_policy": {
            "min_improvement_pp": ModelRegistry.MIN_IMPROVEMENT_PP,
            "max_slice_regression_pp": ModelRegistry.MAX_SLICE_REGRESSION_PP,
            "interval_calibration_tolerance": 0.04,
            "note": (
                "A model is never promoted for being new. Aggregate gains "
                "routinely hide a city or price band getting materially "
                "worse, so a slice regression blocks promotion regardless of "
                "the headline number."
            ),
        },
    }


# --------------------------------------------------------------------------
# Commercial and land valuation
# --------------------------------------------------------------------------

class CommercialInput(BaseModel):
    """
    A commercial or land asset.

    Rent is optional but decisive: without it the income approach abstains,
    and for a let commercial asset that is the approach that matters. The
    engine will not substitute a residential model, because a shop is not a
    flat priced differently — it is a claim on an income stream.
    """

    asset_class: str = Field(
        default="commercial_office",
        description=(
            "commercial_office | commercial_retail | commercial_warehouse | "
            "commercial_plot | residential_plot | agricultural_land | industrial"
        ),
    )
    city: str = ""
    state: str = ""
    locality: str = ""
    is_prime: bool = Field(
        default=False, description="prime micro-market within the city"
    )

    # income approach
    area_sqft: float = Field(default=0.0, ge=0, le=5_000_000)
    monthly_rent_inr: float | None = Field(default=None, ge=0)
    monthly_rent_per_sqft: float | None = Field(default=None, ge=0)
    occupancy_pct: float = Field(default=95.0, ge=0, le=100)
    opex_ratio_pct: float | None = Field(default=None, ge=0, le=90)
    cap_rate_pct: float | None = Field(default=None, gt=0, le=30)
    lease_years_remaining: float | None = Field(default=None, ge=0, le=99)
    tenant_quality: str = Field(
        default="standard", description="institutional | standard | weak"
    )

    # cost approach
    land_area_sqft: float | None = Field(default=None, ge=0, le=50_000_000)
    land_rate_per_sqft: float | None = Field(default=None, ge=0)
    built_up_sqft: float | None = Field(default=None, ge=0, le=5_000_000)
    construction_quality: str = Field(default="standard")
    age_years: float | None = Field(default=None, ge=0, le=150)

    # residual method, for development sites
    far: float | None = Field(
        default=None, ge=0, le=20, description="permitted floor area ratio"
    )
    achievable_sale_rate_per_sqft: float | None = Field(default=None, ge=0)
    developer_margin_pct: float = Field(default=20.0, ge=0, le=60)

    # verdict
    asking_price_inr: float | None = Field(default=None, ge=0)


@router.post("/valuation/commercial")
def value_commercial(payload: CommercialInput) -> dict[str, Any]:
    """
    Value a commercial or land asset using the three approaches to value.

    A hedonic model trained on flats is not applied here. Commercial property
    is valued on its income, land on comparable rates and residual analysis —
    which is both correct practice and the only honest option, since the
    corpus holds no commercial or land transactions at all.
    """
    from ..valuation.approaches import (
        AssetClass, ApproachType, LAND_CLASSES,
        cost_approach, implied_cap_rate_check, income_approach,
        reconcile_approaches, residual_land_value,
    )

    try:
        asset = AssetClass(payload.asset_class)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"unknown asset_class. Valid: {[a.value for a in AssetClass]}",
        )

    results = []

    results.append(income_approach(
        asset=asset, city=payload.city, area_sqft=payload.area_sqft or 1.0,
        monthly_rent_inr=payload.monthly_rent_inr,
        monthly_rent_per_sqft=payload.monthly_rent_per_sqft,
        occupancy_pct=payload.occupancy_pct,
        opex_ratio_pct=payload.opex_ratio_pct,
        cap_rate_pct=payload.cap_rate_pct,
        is_prime=payload.is_prime,
        lease_years_remaining=payload.lease_years_remaining,
        tenant_quality=payload.tenant_quality,
    ))

    if payload.far and payload.achievable_sale_rate_per_sqft and payload.land_area_sqft:
        results.append(residual_land_value(
            land_area_sqft=payload.land_area_sqft, far=payload.far,
            achievable_sale_rate_per_sqft=payload.achievable_sale_rate_per_sqft,
            construction_quality=payload.construction_quality,
            developer_margin_pct=payload.developer_margin_pct,
        ))
    else:
        results.append(cost_approach(
            asset=asset,
            land_area_sqft=payload.land_area_sqft,
            land_rate_per_sqft=payload.land_rate_per_sqft,
            built_up_sqft=payload.built_up_sqft,
            construction_quality=payload.construction_quality,
            age_years=payload.age_years,
        ))

    out: dict[str, Any] = reconcile_approaches(asset, results)

    if payload.asking_price_inr and payload.monthly_rent_inr:
        out["yield_test"] = implied_cap_rate_check(
            asset=asset, city=payload.city,
            asking_price_inr=payload.asking_price_inr,
            monthly_rent_inr=payload.monthly_rent_inr,
            occupancy_pct=payload.occupancy_pct,
            opex_ratio_pct=payload.opex_ratio_pct or 20.0,
            is_prime=payload.is_prime,
        )

    if payload.asking_price_inr and out.get("value_inr"):
        dev = payload.asking_price_inr / out["value_inr"] - 1.0
        out["asking_price_assessment"] = {
            "asking_inr": round(payload.asking_price_inr, 0),
            "assessed_inr": out["value_inr"],
            "deviation_pct": round(dev * 100, 2),
            "label": (
                "significantly_overpriced" if dev > 0.20 else
                "overpriced" if dev > 0.07 else
                "fairly_priced" if dev > -0.07 else
                "underpriced" if dev > -0.20 else
                "significantly_underpriced"
            ),
        }

    out["coverage_note"] = (
        "The training corpus holds no commercial or land transactions, so no "
        "statistical model is applied to this asset. These are the standard "
        "appraisal approaches computed from the inputs supplied, with every "
        "assumption and source listed. That is a deliberate choice: running a "
        "flat-trained hedonic model over a shop would produce a confident "
        "number with no basis."
    )
    return out


@router.get("/valuation/commercial/parameters")
def commercial_parameters() -> dict[str, Any]:
    """Published cap-rate bands and construction costs, with their provenance."""
    from ..valuation.approaches import (
        APPROACH_APPLICABILITY, CAP_RATE_SOURCE, CAP_RATE_VINTAGE, CAP_RATES,
        CONSTRUCTION_COST_PER_SQFT, CONSTRUCTION_COST_SOURCE,
        BUILDING_ECONOMIC_LIFE_YEARS,
    )
    return {
        "cap_rates": {
            a.value: {k: list(v) for k, v in bands.items()}
            for a, bands in CAP_RATES.items()
        },
        "cap_rate_source": CAP_RATE_SOURCE,
        "cap_rate_vintage": CAP_RATE_VINTAGE,
        "construction_cost_per_sqft": {
            k: list(v) for k, v in CONSTRUCTION_COST_PER_SQFT.items()
        },
        "construction_cost_source": CONSTRUCTION_COST_SOURCE,
        "building_economic_life_years": BUILDING_ECONOMIC_LIFE_YEARS,
        "approach_applicability": {
            a.value: {k.value: w for k, w in m.items()}
            for a, m in APPROACH_APPLICABILITY.items()
        },
        "standard": "RICS Red Book / IVS 105",
    }


# --------------------------------------------------------------------------
# Market
# --------------------------------------------------------------------------

@router.get("/market/index")
def market_index(city: str | None = Query(default=None)) -> dict[str, Any]:
    idx = MarketIndex()
    if city:
        return idx.signals_for(city)
    return idx.coverage()


@router.get("/market/statutory")
def statutory(
    state: str = Query(...),
    city: str = Query(...),
    locality: str = Query(default=""),
    area_sqft: float = Query(default=900.0, gt=0),
) -> dict[str, Any]:
    """
    Statutory circle rate, stamp duty and registration charge.

    Maharashtra only. Elsewhere this returns `available: false` rather than
    estimating — a guessed circle rate would carry statutory weight it has
    not earned.
    """
    return circle_rate_for(
        state=state, city=city, locality=locality, area_sqft=area_sqft
    )
