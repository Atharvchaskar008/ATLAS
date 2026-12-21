"""
A.T.L.A.S. — Statutory circle-rate lookup.

Circle rates (the Annual Statement of Rates, or Ready Reckoner) are the
government's minimum assessed value for a property. They matter for three
concrete reasons:

  * Stamp duty is charged on the HIGHER of the agreed price and the circle
    rate, so a below-circle transaction still pays duty on the circle rate.
  * Under Section 56(2)(x) of the Income Tax Act, buying materially below the
    circle rate makes the difference taxable income in the buyer's hands.
  * Lenders treat it as a floor on collateral value.

So a market estimate beneath the circle rate is not merely low, it is a
flagged condition, and the lender agent and adjudicator both act on it.

Coverage
--------
Maharashtra only, at district and major-locality granularity, read from the
existing IGR registry already in this repository. Everywhere else returns
`available: False` and the lender agent reports no floor rather than inventing
one. A guessed circle rate would be worse than none: it carries statutory
weight it has not earned.
"""

from __future__ import annotations

from typing import Any

from ..data.schema import normalise_locality


def _band_aliases(band_name: str) -> set[str]:
    """
    Normalised aliases for a circle-rate band.

    Bands are written as "Powai / Hiranandani" or "Mumbai City / Island", so
    an exact whole-string comparison against a query of "Powai" fails and the
    lookup silently falls back to the district average. That is not a harmless
    miss: Powai sits in Mumbai Suburban at Rs 20,000/sqft while the Mumbai
    City district average is Rs 36,000, so the fallback overstated the
    statutory floor by 80% and made it bind when it should not have.
    """
    out = {normalise_locality(band_name)}
    for part in band_name.replace("(", "/").replace(")", "/").split("/"):
        n = normalise_locality(part)
        if len(n) >= 4:
            out.add(n)
    return {a for a in out if a}


def _load_registry() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read the IGR tables already present in backend/data."""
    try:
        from data.igr_circle_rates import DISTRICT_CIRCLE_RATES
    except Exception:                                   # noqa: BLE001
        DISTRICT_CIRCLE_RATES = {}
    try:
        from data.maharashtra_registry import MAHARASHTRA_LOCALITY_HUBS
    except Exception:                                   # noqa: BLE001
        MAHARASHTRA_LOCALITY_HUBS = []
    return DISTRICT_CIRCLE_RATES, list(MAHARASHTRA_LOCALITY_HUBS)


#: Cities we can map onto a Maharashtra district for the district-level rate.
#: Localities that sit in Mumbai Suburban rather than Mumbai City. Using the
#: island-city rate for a suburb overstates the statutory floor badly.
_MUMBAI_SUBURBAN_HINTS: frozenset[str] = frozenset({
    "powai", "andheri", "borivali", "kandivali", "malad", "goregaon",
    "juhu", "vile parle", "santacruz", "bandra", "khar", "jogeshwari",
    "kurla", "ghatkopar", "mulund", "bhandup", "vikhroli", "chembur",
    "dahisar", "kanjurmarg", "sion", "versova", "lokhandwala", "oshiwara",
    "hiranandani", "chandivali", "marol", "sakinaka",
})

_CITY_TO_DISTRICT: dict[str, str] = {
    "mumbai": "Mumbai City",
    "navi mumbai": "Thane",
    "thane": "Thane",
    "pune": "Pune",
    "nashik": "Nashik",
    "nagpur": "Nagpur",
    "aurangabad": "Chhatrapati Sambhajinagar",
    "sambhajinagar": "Chhatrapati Sambhajinagar",
    "kolhapur": "Kolhapur",
    "solapur": "Solapur",
}

MAHARASHTRA_ALIASES = {"maharashtra", "mh"}


def circle_rate_for(
    *,
    state: str | None,
    city: str | None,
    locality: str | None,
    area_sqft: float,
) -> dict[str, Any]:
    """
    Resolve a statutory floor for a subject property.

    Resolution order: exact locality band, then city's district rate. The
    returned `value_inr` is on a CARPET-area basis, and the conversion from
    the caller's reported area is stated in the payload rather than applied
    silently — the two bases differ by up to 40% and conflating them would
    misstate a statutory figure.
    """
    district_rates, hubs = _load_registry()

    if not state or str(state).strip().casefold() not in MAHARASHTRA_ALIASES:
        return {
            "available": False,
            "reason": (
                f"no statutory rate schedule is loaded for '{state}'. "
                "Coverage is Maharashtra only; no floor is claimed elsewhere."
            ),
            "coverage": "Maharashtra (IGR Annual Statement of Rates)",
        }

    loc_norm = normalise_locality(locality or "")
    matched: dict[str, Any] | None = None

    # 1. locality band inside a district
    for district, meta in (district_rates or {}).items():
        for band_name, rate in (meta.get("locality_bands") or {}).items():
            if loc_norm and loc_norm in _band_aliases(band_name):
                matched = {
                    "rate_per_carpet_sqft": float(rate),
                    "district": district,
                    "granularity": "locality band",
                    "matched_name": band_name,
                    "stamp_duty_pct": meta.get("stamp_duty_pct"),
                    "registration_pct": meta.get("registration_pct"),
                }
                break
        if matched:
            break

    # 2. hub registry
    if matched is None and loc_norm:
        for hub in hubs:
            if loc_norm in _band_aliases(hub.get("locality", "") or ""):
                matched = {
                    "rate_per_carpet_sqft": float(
                        hub.get("ready_reckoner_carpet_sqft", 0)
                    ),
                    "district": hub.get("district"),
                    "granularity": "locality hub",
                    "matched_name": hub.get("locality"),
                    "stamp_duty_pct": hub.get("stamp_duty_pct"),
                }
                break

    # 3. district fallback via city
    if matched is None and city:
        district = _CITY_TO_DISTRICT.get(str(city).strip().casefold())
        if district == "Mumbai City" and any(
            h in loc_norm for h in _MUMBAI_SUBURBAN_HINTS
        ):
            district = "Mumbai Suburban"
        meta = (district_rates or {}).get(district)
        if meta:
            matched = {
                "rate_per_carpet_sqft": float(meta.get("asr_rate_per_sqft", 0)),
                "district": district,
                "granularity": "district average",
                "matched_name": district,
                "stamp_duty_pct": meta.get("stamp_duty_pct"),
                "registration_pct": meta.get("registration_pct"),
            }

    if not matched or matched["rate_per_carpet_sqft"] <= 0:
        return {
            "available": False,
            "reason": f"no circle rate resolved for {locality or city}",
            "coverage": "Maharashtra (IGR Annual Statement of Rates)",
        }

    # Reported area is super-built-up by portal convention; the statutory rate
    # is on carpet. State the conversion rather than hide it.
    carpet_factor = 1.35
    carpet_sqft = float(area_sqft) / carpet_factor
    value = matched["rate_per_carpet_sqft"] * carpet_sqft

    duty_pct = matched.get("stamp_duty_pct") or 6.0
    reg_pct = matched.get("registration_pct") or 1.0

    return {
        "available": True,
        "circle_rate_per_carpet_sqft": round(matched["rate_per_carpet_sqft"], 0),
        "circle_rate_value_inr": round(value, 0),
        "assumed_carpet_sqft": round(carpet_sqft, 1),
        "area_basis_conversion": {
            "reported_area_sqft": round(float(area_sqft), 1),
            "assumed_basis": "super_built_up",
            "factor_applied": carpet_factor,
            "note": (
                "The statutory rate is quoted on CARPET area while portals "
                "quote super-built-up. The factor is a declared assumption; "
                "supply a true carpet area for an exact statutory figure."
            ),
        },
        "district": matched["district"],
        "granularity": matched["granularity"],
        "matched_name": matched["matched_name"],
        "stamp_duty_pct": duty_pct,
        "stamp_duty_inr": round(value * duty_pct / 100.0, 0),
        "registration_inr": round(min(value * reg_pct / 100.0, 30_000), 0),
        "source": "IGR Maharashtra, Annual Statement of Rates 2024-26",
        "legal_note": (
            "Stamp duty is charged on the higher of the agreed price and this "
            "figure. Buying materially below it can make the difference "
            "taxable under Section 56(2)(x) of the Income Tax Act."
        ),
    }
