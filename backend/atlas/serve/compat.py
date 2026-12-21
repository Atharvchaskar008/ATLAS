"""
A.T.L.A.S. — Compatibility layer for the existing frontend.

The React app was written against the previous engine's response shape. That
engine trained on synthetically generated rows, so leaving the frontend
pointed at it means the demo shows numbers from the generator this project
removed, no matter how good the replacement is.

This module serves the OLD response shape from the NEW engine. The frontend
keeps working untouched and immediately shows real valuations, and the new
capabilities — the agent panel, the negotiation range, the pricing verdict —
arrive through new endpoints the UI can adopt incrementally rather than in one
risky rewrite.

Two things are handled carefully rather than faked:

  * Fields the old shape had but the new engine genuinely cannot populate are
    returned EMPTY with an explicit note, never filled with plausible-looking
    numbers. The previous engine's habit of emitting confident values for
    things it did not know is the specific failure this project exists to fix.

  * Lakh and crore formatting is preserved, because that is how the number is
    actually read in India.
"""

from __future__ import annotations

from typing import Any

from .valuation import ValuationRequest, ValuationService

LAKH = 100_000.0


def _to_lakhs(v: float | None) -> float | None:
    return None if v is None else round(float(v) / LAKH, 2)


def legacy_estimate(
    service: ValuationService,
    *,
    locality: str,
    city: str = "",
    state: str = "",
    bhk: int = 2,
    carpet_sqft: float = 650.0,
    floor: int | None = None,
    total_floors: int | None = None,
    age_years: int | None = None,
    parking: str = "Covered",
    furnishing: str = "Unfurnished",
    lat: float | None = None,
    lng: float | None = None,
    agentic: Any = None,
) -> dict[str, Any]:
    """
    Produce the legacy payload from the current engine.

    `carpet_sqft` is taken at face value as the reported area. The previous
    engine treated its area input as RERA carpet area; this one models on the
    area as reported and states the basis, so the response carries an explicit
    `area_basis` rather than silently reinterpreting the number.
    """
    req = ValuationRequest(
        locality=locality, city=city, state=state,
        bedrooms=float(bhk), area_sqft=float(carpet_sqft),
        floor=None if floor is None else float(floor),
        total_floors=None if total_floors is None else float(total_floors),
        age_years=None if age_years is None else float(age_years),
        parking_count=_parking_to_count(parking),
        furnishing=furnishing, lat=lat, lng=lng,
    )

    result = service.value(req, explain=True)
    est = result["estimate"]
    iv = result["interval"]
    conf = result["confidence"]
    loc = result["location"]

    value_inr = float(est["value_inr"])

    # --- statutory, where we actually hold it ---
    try:
        from ..market.statutory import circle_rate_for
        statutory = circle_rate_for(
            state=state, city=city, locality=locality, area_sqft=carpet_sqft
        )
    except Exception:                                   # noqa: BLE001
        statutory = {"available": False}

    gov: dict[str, Any] = {
        "available": bool(statutory.get("available")),
        "ready_reckoner_rate_carpet": statutory.get("circle_rate_per_carpet_sqft"),
        "government_floor_value_lakhs": _to_lakhs(
            statutory.get("circle_rate_value_inr")
        ),
        "stamp_duty_pct": statutory.get("stamp_duty_pct"),
        "stamp_duty_estimate_lakhs": _to_lakhs(statutory.get("stamp_duty_inr")),
        "registration_charge_inr": statutory.get("registration_inr"),
        "statutory_authority": statutory.get("district"),
        "statutory_note": statutory.get(
            "reason",
            statutory.get("legal_note", ""),
        ),
        "source": statutory.get("source"),
    }
    if statutory.get("available") and statutory.get("circle_rate_value_inr"):
        floor_val = float(statutory["circle_rate_value_inr"])
        gov["market_premium_pct"] = round(
            (value_inr - floor_val) / floor_val * 100.0, 1
        )

    # --- explainability, from real SHAP ---
    explanation = result.get("explanation") or {}
    factors: list[dict[str, Any]] = []
    if explanation.get("available"):
        for w in explanation.get("waterfall", []):
            factors.append({
                "factor": w["factor"],
                "impact_lakhs": _to_lakhs(w["rupee_delta"]),
                "direction": "positive" if w["rupee_delta"] >= 0 else "negative",
                "description": (
                    f"{w['effect_pct']:+.1f}% effect on the rate "
                    f"({w['direction']} the valuation)"
                ),
            })
        baseline_lakhs = _to_lakhs(explanation["baseline"]["value_inr"])
    else:
        baseline_lakhs = None

    payload: dict[str, Any] = {
        "estimated_value_lakhs": _to_lakhs(value_inr),
        "estimated_value_crores": round(value_inr / 1e7, 3),
        "value_range_lakhs": {
            "min": _to_lakhs(iv["low_inr"]),
            "max": _to_lakhs(iv["high_inr"]),
            "confidence_level": (
                f"{iv['target_coverage']:.0%} conformal interval "
                "(finite-sample coverage guarantee)"
            ),
        },
        "rate_per_sqft_carpet": int(est["rate_per_sqft_reported_basis"]),
        "area_basis": est["area_basis"],
        "area_basis_note": (
            "The model is trained on area AS REPORTED by listings, which is "
            "super-built-up by portal convention. Supply a true RERA carpet "
            "area for a carpet-basis rate."
        ),
        "property_summary": {
            "locality": loc.get("matched_name") or locality,
            "city": city,
            "state": state,
            "district": statutory.get("district"),
            "formatted_address": loc.get("matched_name") or f"{locality}, {city}",
            "bhk": bhk,
            "typology": f"{bhk} BHK",
            "carpet_sqft": carpet_sqft,
            "floor": floor,
            "total_floors": total_floors,
            "age_years": age_years,
            "parking": parking,
            "furnishing": furnishing,
            "lat": loc.get("lat"),
            "lng": loc.get("lng"),
            "location_precision": loc.get("precision"),
            "location_method": loc.get("method"),
            "coverage_tier": loc.get("coverage"),
        },
        "government_benchmark": gov,
        "explainability_waterfall": {
            "baseline_expected_lakhs": baseline_lakhs,
            "factors": factors,
            "method": explanation.get("method", "unavailable"),
            "note": explanation.get("waterfall_note", ""),
        },
        "confidence": conf,
        "price_basis": result["price_basis"],
        "latency_ms": result.get("latency_ms"),
    }

    # --- fields the old shape had that this engine will not fabricate ---
    payload["gemini_ai_layer"] = {
        "available": False,
        "note": (
            "Narrative generation is disabled. The previous build produced "
            "qualitative locality commentary that read as evidence but was "
            "not grounded in the valuation. Factual surroundings are served "
            "at /api/evidence/geocoding and the agent panel at "
            "/api/agentic/value gives reasoned, cited analysis instead."
        ),
    }

    # --- comparables and the agent verdict, when the agentic service is on ---
    payload["comparable_properties"] = []
    payload["comparable_reconciliation"] = ""
    if agentic is not None:
        try:
            ag = agentic.value(req, quoted_price_inr=None, max_comps=8)
            payload["comparable_properties"] = [
                {
                    "locality": c.get("locality"),
                    "bhk": c.get("bedrooms"),
                    "carpet_sqft": c.get("area_sqft"),
                    "price_lakhs": _to_lakhs(c.get("price_inr")),
                    "price_per_sqft_carpet": c.get("rate_per_sqft"),
                    "adjusted_price_per_sqft": c.get("adjusted_rate_per_sqft"),
                    "distance_km": c.get("distance_km"),
                    "similarity_score": round(
                        float(c.get("similarity", 0)) * 100, 1
                    ),
                    "source": c.get("source"),
                }
                for c in ag.get("comparables", [])
            ]
            v = ag["valuation"]
            payload["agentic_verdict"] = {
                "fair_value_lakhs": _to_lakhs(v.get("fair_value_inr")),
                "negotiation_range_lakhs": {
                    "low": _to_lakhs(v["negotiation_range"]["low_inr"]),
                    "high": _to_lakhs(v["negotiation_range"]["high_inr"]),
                    "buyer_walk_away": _to_lakhs(
                        v["negotiation_range"].get("buyer_walk_away_inr")),
                    "expected_clearing": _to_lakhs(
                        v["negotiation_range"].get("expected_clearing_inr")),
                    "seller_ask": _to_lakhs(
                        v["negotiation_range"].get("seller_ask_inr")),
                    "max_financeable": _to_lakhs(
                        v["negotiation_range"].get("max_financeable_inr")),
                },
                "contestedness": v.get("contestedness"),
                "expected_days_on_market": v.get("expected_days_on_market"),
                "conflicts": v.get("conflicts", []),
                "panel": [
                    {
                        "role": a["role"],
                        "stance": a["stance"],
                        "value_lakhs": _to_lakhs(a["value_inr"]),
                        "confidence": a["confidence"],
                        "reasoning": a["reasoning"],
                        "abstained": a["abstained"],
                        "abstain_reason": a.get("abstain_reason"),
                    }
                    for a in ag["deliberation"]["agents"]
                ],
            }
            payload["comparable_reconciliation"] = (
                f"{ag['comparables_total']} comparable listings found; "
                "each adjusted toward the subject property for size, "
                "distance and configuration."
            )
        except Exception as exc:                        # noqa: BLE001
            payload["agentic_verdict"] = {"available": False,
                                          "error": str(exc)[:200]}

    # Geospatial scores: only what we can actually measure.
    payload["geospatial_scores"] = _geo_scores(service, loc, city)
    return payload


def _geo_scores(service: ValuationService, loc: dict[str, Any],
                city: str) -> dict[str, Any]:
    lat, lng = loc.get("lat"), loc.get("lng")
    if lat is None or lng is None:
        return {"available": False, "note": "location not resolved"}
    try:
        f = service._geo_features(lat, lng, loc.get("precision", "unknown"), city)
    except Exception:                                   # noqa: BLE001
        return {"available": False}
    if not f.get("geo_usable"):
        return {
            "available": False,
            "note": (
                "Location resolved only to city level, so distance features "
                "are withheld rather than measured from an arbitrary point."
            ),
        }
    return {
        "available": True,
        "nearest_rail_km": _r(f.get("dist_rail_km")),
        "nearest_airport_km": _r(f.get("dist_airport_km")),
        "distance_city_centre_km": _r(f.get("dist_city_centre_km")),
        "transit_access_score": _r(f.get("access_rail")),
        "source": "GeoNames (CC BY 4.0) / OpenStreetMap (ODbL)",
    }


def _r(v: Any) -> float | None:
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _parking_to_count(parking: str) -> float | None:
    return {
        "None": 0.0, "none": 0.0,
        "Open": 1.0, "Covered": 1.0,
        "2 Covered": 2.0,
    }.get(parking)
