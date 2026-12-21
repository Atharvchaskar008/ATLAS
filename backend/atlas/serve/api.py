"""
A.T.L.A.S. — FastAPI surface for the valuation engine.

Three endpoint groups, and the second two matter as much as the first:

  /api/valuation/*   the estimate itself
  /api/evidence/*    where every number came from, and how well the model
                     actually performs on held-out data
  /api/health, /api/meta

Exposing provenance and the model card over HTTP is a deliberate choice. A
valuation engine that cannot be interrogated is a black box, and "trust me"
is not an acceptable answer from something that prices collateral. Anything
the project claims about its accuracy is served from the same artifact the
training run wrote, so the claim and the evidence cannot drift apart.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..data.schema import AreaBasis, PropertyClass
from ..data.sources import citation_block, manifest_summary
from .diagnostics import diagnose, field_coverage_report
from .valuation import TIERS, ValuationRequest, ValuationService

ARTIFACT_DIR = Path(__file__).resolve().parents[1] / "artifacts"

router = APIRouter()
_service = ValuationService()


# --------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------

class ValuationInput(BaseModel):
    locality: str = Field(default="", description="Locality or neighbourhood name")
    city: str = Field(default="", description="City")
    state: str = Field(default="", description="State or union territory")
    lat: float | None = Field(default=None, ge=6.0, le=37.5)
    lng: float | None = Field(default=None, ge=68.0, le=97.5)

    bedrooms: float | None = Field(default=2, ge=0, le=12)
    bathrooms: float | None = Field(default=None, ge=0, le=14)
    area_sqft: float = Field(default=650.0, gt=50, le=50_000)
    area_basis: str = Field(default=AreaBasis.SUPER_BUILT_UP.value)
    property_class: str = Field(
        default=PropertyClass.RESIDENTIAL_APARTMENT.value
    )

    floor: float | None = Field(default=None, ge=-5, le=120)
    total_floors: float | None = Field(default=None, ge=1, le=150)
    age_years: float | None = Field(default=None, ge=0, le=120)
    furnishing: str = Field(default="Unfurnished")
    parking_count: float | None = Field(default=None, ge=0, le=10)
    is_resale: bool | None = None
    is_ready: bool | None = True

    amenity_luxury_score: float | None = Field(default=None, ge=0, le=1)
    amenity_security_score: float | None = Field(default=None, ge=0, le=1)
    amenity_lifestyle_score: float | None = Field(default=None, ge=0, le=1)
    amenity_convenience_score: float | None = Field(default=None, ge=0, le=1)
    amenity_count: float | None = Field(default=None, ge=0, le=50)

    def to_request(self) -> ValuationRequest:
        """
        Build the service request, ignoring fields this model adds beyond it.

        Filtered rather than splatted because subclasses legitimately carry
        extra fields — AgenticInput adds a quoted price and a comparable
        limit — and a bare **model_dump() turns that into a TypeError at
        request time rather than a type error at import time.
        """
        import dataclasses
        allowed = {f.name for f in dataclasses.fields(ValuationRequest)}
        return ValuationRequest(
            **{k: v for k, v in self.model_dump().items() if k in allowed}
        )


# --------------------------------------------------------------------------
# Valuation
# --------------------------------------------------------------------------

@router.post("/valuation/estimate")
def estimate(payload: ValuationInput) -> dict[str, Any]:
    """
    Value a single property.

    Always returns a confidence tier and the evidence count behind it. When
    the engine has too little to go on it says so rather than returning a
    confident-looking number.
    """
    if not _service.ready:
        raise HTTPException(
            status_code=503,
            detail="Model artifact not built. Run: python -m atlas.train",
        )

    # Check the inputs BEFORE pricing. A 60 sqft flat used to come back at
    # Rs 14 lakh with high confidence; a floor above the top of its own
    # building was accepted silently.
    checks = diagnose(payload.model_dump())
    if checks["blocked"]:
        raise HTTPException(
            status_code=422,
            detail={"error": checks["summary"], "diagnostics": checks},
        )

    try:
        result = _service.value(payload.to_request())
    except Exception as exc:                            # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    result["input_diagnostics"] = checks
    return result


@router.get("/valuation/confidence-policy")
def confidence_policy() -> dict[str, Any]:
    """The rules that decide a valuation's confidence tier, stated openly."""
    return {
        "tiers": {
            k: {"label": v.label, "guidance": v.guidance}
            for k, v in TIERS.items()
        },
        "signals": [
            "number of corpus records in the locality",
            "how far up the geography hierarchy the encoder fell back",
            "precision of the resolved coordinate",
            "width of the conformal interval relative to the estimate",
        ],
        "policy": (
            "Each signal can independently cap confidence; the lowest cap "
            "wins. Deliberately conservative — overstating confidence on a "
            "thin locality is the failure that costs someone money."
        ),
    }


# --------------------------------------------------------------------------
# Evidence
# --------------------------------------------------------------------------

def _load_artifact(name: str) -> dict[str, Any]:
    path = ARTIFACT_DIR / name
    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail=f"{name} not built yet. Run the pipeline first.",
        )
    return json.loads(path.read_text(encoding="utf-8"))


@router.get("/evidence/provenance")
def provenance() -> dict[str, Any]:
    """
    Every data source behind the engine: publisher, licence, retrieval date,
    evidence tier and declared caveats.
    """
    return manifest_summary()


@router.get("/evidence/attribution")
def attribution() -> dict[str, str]:
    """Human-readable attribution block for the UI footer."""
    return {"text": citation_block()}


@router.get("/evidence/model-card")
def model_card(section: str | None = Query(default=None)) -> dict[str, Any]:
    """
    Held-out accuracy, interval calibration, per-slice breakdowns, baselines
    and the leakage gap. `section` returns one top-level key.
    """
    card = _load_artifact("model_card.json")
    if section:
        if section not in card:
            raise HTTPException(
                status_code=404,
                detail=f"unknown section '{section}'. "
                       f"Available: {sorted(card)}",
            )
        return {section: card[section]}
    return card


@router.get("/evidence/accuracy-summary")
def accuracy_summary() -> dict[str, Any]:
    """
    The short version: the numbers a reviewer asks for first, with the
    caveats attached rather than omitted.
    """
    card = _load_artifact("model_card.json")
    main = card.get("headline_metrics", {})
    intervals = card.get("intervals", {}).get("conformalised", {})
    uplift = card.get("uplift_vs_best_baseline", {})
    contrast = card.get("random_split_contrast") or {}

    return {
        "evaluated_on": "held-out localities never seen in training",
        "n_test_properties": main.get("n"),
        "median_absolute_percentage_error": main.get("mdape"),
        "within_10_percent": main.get("pe10"),
        "within_20_percent": main.get("pe20"),
        "iaao_cod": main.get("cod"),
        "iaao_compliance": main.get("iaao_compliance", {}).get("summary"),
        "interval": {
            "target_coverage": intervals.get("target_coverage"),
            "empirical_coverage": intervals.get("empirical_coverage"),
            "verdict": intervals.get("verdict"),
        },
        "versus_baseline": uplift,
        "random_split_contrast": {
            "mdape_random_split": contrast.get("mdape"),
            "mdape_grouped_split": main.get("mdape"),
            "note": card.get("leakage_gap_note"),
        },
        "honest_caveats": [
            "Trained on public listing ASKING prices, not registered "
            "transaction values. Asks sit above achieved prices.",
            "Area basis is assumed super-built-up and converted to carpet "
            "with a documented factor; that factor is a stated assumption, "
            "not a measurement.",
            "Not a statutory valuation and not a lending decision input.",
        ],
    }


@router.get("/evidence/data-quality")
def data_quality() -> dict[str, Any]:
    """Corpus composition and the full ledger of dropped rows."""
    report = _load_artifact("build_report.json")
    return {
        "rows_final": report.get("rows_final"),
        "rows_per_source": report.get("rows_per_source_final"),
        "rows_per_city": report.get("rows_per_city"),
        "rows_per_state": report.get("rows_per_state"),
        "unique_localities": report.get("unique_localities"),
        "rows_with_coordinates": report.get("rows_with_coordinates"),
        "evidence_tier_mix": report.get("evidence_tier_mix"),
        "dropped": report.get("drops"),
        "area_calibration": report.get("area_calibration"),
        "price_distribution": report.get("price_per_carpet_sqft"),
    }


@router.get("/evidence/geocoding")
def geocoding() -> dict[str, Any]:
    """
    Geocoding coverage and MEASURED error, broken out per matching method.

    Included because geocoding error propagates straight into every
    distance feature, and an engine that will not report it is asking to be
    taken on faith.
    """
    report = _load_artifact("geo_report.json")
    gz = report.get("gazetteer", {})
    return {
        "coverage": {
            "row_weighted_precision": gz.get("row_weighted_precision"),
            "match_methods": gz.get("by_method"),
        },
        "measured_error": gz.get("validation"),
        "poi_sources": report.get("poi_provenance"),
        "poi_counts": report.get("poi_counts_by_group"),
        "satellite_note": report.get("satellite_imagery_note"),
        "osm_caveat": report.get("interpretation"),
    }


# --------------------------------------------------------------------------
# Meta
# --------------------------------------------------------------------------

@router.post("/warmup")
def warmup() -> dict[str, Any]:
    """
    Preload the model, gazetteer, POI index and explainer.

    Called at application startup. Without it the first real request pays a
    ~29 second cold start that the user sees.
    """
    if not _service.ready:
        raise HTTPException(status_code=503, detail="Model artifact not built")
    return {"warmed": True, "stage_ms": _service.warmup()}


@router.get("/health")
def health() -> dict[str, Any]:
    card_exists = (ARTIFACT_DIR / "model_card.json").exists()
    return {
        "status": "healthy" if _service.ready else "model_not_built",
        "model_artifact": _service.ready,
        "model_card": card_exists,
        "artifacts": sorted(p.name for p in ARTIFACT_DIR.glob("*.json")),
    }


@router.get("/meta/field-coverage")
def field_coverage() -> dict[str, Any]:
    """
    Which request fields the engine can actually use.

    Served so a UI can grey out fields that do nothing instead of inviting
    people to fill them in. `age_years` is the clearest case: no ingest
    adapter populates it, so the feature is constant and unlearnable.
    """
    return field_coverage_report()


@router.get("/meta/enums")
def enums() -> dict[str, Any]:
    """Valid values for the valuation request, for UI dropdowns."""
    return {
        "property_class": [c.value for c in PropertyClass],
        "area_basis": [a.value for a in AreaBasis],
        "furnishing": ["Unfurnished", "Semi-Furnished", "Fully Furnished"],
    }
