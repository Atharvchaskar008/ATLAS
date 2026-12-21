"""
A.T.L.A.S. — Input diagnostics.

What this fixes
---------------
The engine accepted anything and answered confidently. Probing it found:

    area_sqft = 60          -> Rs 14.2 lakh, HIGH confidence
                               (60 sqft is smaller than a parking space)
    floor = 50, total = 4    -> accepted silently, physically impossible
    age_years = 100          -> identical answer to supplying no age at all
    locality = "zzzqqq999"   -> same answer as leaving it blank

The last two are the interesting ones. `age_years` does nothing because NO
source in the corpus populates it, so the feature is constant and the model
cannot learn from it — yet the API advertises the field, the UI collects it,
and a user reasonably assumes it mattered. Silently ignoring an input is a
worse failure than rejecting it, because the user walks away believing the
valuation accounted for something it never saw.

So every valuation now returns a diagnostic saying which inputs were USED,
which were IGNORED and why, and which are IMPLAUSIBLE. A valuer issuing a
report states their assumptions and the limitations of their instructions;
this is the same obligation discharged automatically.

Three severities:

    REJECT   physically impossible or far outside anything the model has
             seen. The valuation is refused.
    WARN     unusual, accepted, but the user should know the estimate rests
             on thin or extrapolated ground.
    IGNORED  accepted and discarded, because the corpus cannot support it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Severity(str, Enum):
    REJECT = "reject"
    WARN = "warn"
    IGNORED = "ignored"
    OK = "ok"


@dataclass
class Finding:
    field_name: str
    severity: Severity
    value: Any
    message: str
    suggestion: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field_name,
            "severity": self.severity.value,
            "value": self.value,
            "message": self.message,
            "suggestion": self.suggestion,
        }


# --------------------------------------------------------------------------
# What the corpus can actually support
# --------------------------------------------------------------------------
#
# Bounds are the plausibility gate the training corpus itself enforces
# (data/schema.PLAUSIBILITY_BOUNDS), plus physical limits. Keeping serving in
# step with training matters: accepting at inference what was dropped at
# training means predicting in a region with no evidence behind it.

HARD_BOUNDS: dict[str, tuple[float, float, str]] = {
    "area_sqft": (
        150.0, 25_000.0,
        "The corpus drops anything outside 150-25,000 sqft, so a value beyond "
        "it is being predicted with no comparable evidence at all.",
    ),
    "bedrooms": (0.0, 12.0, "Beyond 12 bedrooms is outside residential stock."),
    "bathrooms": (0.0, 14.0, "Beyond 14 bathrooms is outside residential stock."),
    "floor": (-3.0, 100.0, "Floors below -3 or above 100 are not plausible."),
    "total_floors": (1.0, 150.0, "Building height outside 1-150 floors."),
    "age_years": (0.0, 150.0, "Building age outside 0-150 years."),
    "parking_count": (0.0, 10.0, "Parking count outside 0-10."),
}

SOFT_BOUNDS: dict[str, tuple[float, float, str]] = {
    "area_sqft": (
        300.0, 6_000.0,
        "Most of the corpus lies between 300 and 6,000 sqft; outside that the "
        "estimate extrapolates and the interval widens accordingly.",
    ),
    "bedrooms": (1.0, 5.0, "Most comparable stock is 1-5 bedrooms."),
}

#: Fields the API accepts that the model CANNOT use, with the reason.
#: Determined from the corpus, not assumed — see data/ingest.py adapters.
DEAD_FIELDS: dict[str, str] = {
    "age_years": (
        "No source in the training corpus records building age, so this "
        "feature is constant and the model cannot learn from it. Your value "
        "was accepted and had no effect on the estimate."
    ),
    "facing": (
        "Not present in any training source. Vastu orientation is widely "
        "believed to affect Indian property prices, but this corpus carries "
        "no evidence either way, so the engine makes no adjustment rather "
        "than inventing one."
    ),
    "society_amenities": (
        "Not recorded as a distinct field in the corpus. Project-level "
        "amenities are partially captured by the amenity_* scores where the "
        "source provided them."
    ),
}

#: Fields present in the corpus but sparsely, so they work weakly.
SPARSE_FIELDS: dict[str, tuple[str, float]] = {
    "amenity_luxury_score": ("only magicbricks rows carry amenity data", 0.05),
    "amenity_security_score": ("only magicbricks rows carry amenity data", 0.05),
    "amenity_lifestyle_score": ("only magicbricks rows carry amenity data", 0.05),
    "amenity_convenience_score": ("only magicbricks rows carry amenity data", 0.05),
    "floor": ("most listings do not state a floor", 0.10),
    "total_floors": ("most listings do not state building height", 0.10),
    "bathrooms": ("present in roughly half the corpus", 0.50),
}


# --------------------------------------------------------------------------
# The check
# --------------------------------------------------------------------------

def diagnose(payload: dict[str, Any]) -> dict[str, Any]:
    """
    Inspect a valuation request before it is priced.

    Returns findings plus a `blocked` flag. When blocked, the caller must
    refuse the valuation rather than returning a number the evidence cannot
    support.
    """
    findings: list[Finding] = []

    # --- hard bounds ---
    for name, (lo, hi, why) in HARD_BOUNDS.items():
        v = _num(payload.get(name))
        if v is None:
            continue
        if not (lo <= v <= hi):
            findings.append(Finding(
                name, Severity.REJECT, v,
                f"{name}={v:g} is outside the supported range {lo:g}-{hi:g}. {why}",
                suggestion=f"Supply a value between {lo:g} and {hi:g}.",
            ))

    # --- soft bounds ---
    for name, (lo, hi, why) in SOFT_BOUNDS.items():
        v = _num(payload.get(name))
        if v is None:
            continue
        already = any(f.field_name == name and f.severity == Severity.REJECT
                      for f in findings)
        if not already and not (lo <= v <= hi):
            findings.append(Finding(
                name, Severity.WARN, v,
                f"{name}={v:g} is unusual. {why}",
            ))

    # --- cross-field consistency ---
    floor = _num(payload.get("floor"))
    total = _num(payload.get("total_floors"))
    if floor is not None and total is not None and floor > total:
        findings.append(Finding(
            "floor", Severity.REJECT, floor,
            f"floor={floor:g} exceeds total_floors={total:g}. A unit cannot "
            "sit above the top of its own building.",
            suggestion="Check which of the two is wrong.",
        ))

    area = _num(payload.get("area_sqft"))
    beds = _num(payload.get("bedrooms"))
    if area and beds and beds > 0:
        per_bed = area / beds
        if per_bed < 120:
            findings.append(Finding(
                "bedrooms", Severity.WARN, beds,
                f"{beds:g} bedrooms in {area:g} sqft is {per_bed:.0f} sqft per "
                "bedroom, which is below habitable minimums. Check whether the "
                "area is carpet rather than super-built-up.",
            ))
        elif per_bed > 2500:
            findings.append(Finding(
                "bedrooms", Severity.WARN, beds,
                f"{per_bed:.0f} sqft per bedroom is unusually generous; this "
                "may be a villa or a plot rather than an apartment.",
            ))

    baths = _num(payload.get("bathrooms"))
    if baths is not None and beds is not None and beds > 0 and baths > beds + 2:
        findings.append(Finding(
            "bathrooms", Severity.WARN, baths,
            f"{baths:g} bathrooms against {beds:g} bedrooms is atypical.",
        ))

    # --- fields that cannot affect the answer ---
    for name, why in DEAD_FIELDS.items():
        v = payload.get(name)
        if v is None or v == "" or v == "Unfurnished" or v == "Standard CHS":
            continue
        findings.append(Finding(name, Severity.IGNORED, v, why))

    # --- fields that work weakly ---
    for name, (why, coverage) in SPARSE_FIELDS.items():
        v = payload.get(name)
        if v is None or v == "":
            continue
        findings.append(Finding(
            name, Severity.WARN, v,
            f"{name} is sparsely populated in the corpus ({why}, roughly "
            f"{coverage:.0%} coverage), so its influence on the estimate is "
            "weaker than you might expect.",
        ))

    # --- location ---
    loc = str(payload.get("locality") or "").strip()
    city = str(payload.get("city") or "").strip()
    if not loc and not city:
        findings.append(Finding(
            "locality", Severity.WARN, "",
            "Neither locality nor city supplied. Location is the dominant "
            "driver of Indian property value, so without it the estimate is "
            "little better than a national average.",
            suggestion="Supply at least a city.",
        ))
    elif not loc:
        findings.append(Finding(
            "locality", Severity.WARN, "",
            "No locality supplied, so the estimate reflects city-level "
            "patterns only. Prices vary several-fold within a single city.",
        ))

    blocked = any(f.severity == Severity.REJECT for f in findings)
    by_sev: dict[str, int] = {}
    for f in findings:
        by_sev[f.severity.value] = by_sev.get(f.severity.value, 0) + 1

    used = [
        k for k in (
            "locality", "city", "state", "bedrooms", "area_sqft", "bathrooms",
            "property_class", "furnishing", "parking_count", "is_resale",
            "is_ready", "lat", "lng",
        )
        if payload.get(k) not in (None, "")
        and k not in DEAD_FIELDS
    ]

    return {
        "blocked": blocked,
        "findings": [f.to_dict() for f in findings],
        "counts": by_sev,
        "inputs_used": used,
        "inputs_ignored": [
            f.field_name for f in findings if f.severity == Severity.IGNORED
        ],
        "summary": _summary(findings, blocked),
        "policy": (
            "Inputs the corpus cannot support are reported rather than "
            "silently discarded. Accepting a value and ignoring it is worse "
            "than rejecting it, because the user is left believing the "
            "valuation accounted for something it never saw."
        ),
    }


def _summary(findings: list[Finding], blocked: bool) -> str:
    if blocked:
        bad = [f.field_name for f in findings if f.severity == Severity.REJECT]
        return (
            f"Valuation refused: {', '.join(bad)} outside the supported range."
        )
    ignored = [f.field_name for f in findings if f.severity == Severity.IGNORED]
    warns = [f.field_name for f in findings if f.severity == Severity.WARN]
    parts = []
    if ignored:
        parts.append(
            f"{len(ignored)} input(s) had no effect ({', '.join(ignored)}) "
            "because the corpus carries no data for them"
        )
    if warns:
        parts.append(f"{len(warns)} input(s) flagged as unusual or sparse")
    return "; ".join(parts) if parts else "All inputs usable and within range."


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        f = float(v)
        return f if f == f and abs(f) != float("inf") else None
    except (TypeError, ValueError):
        return None


def field_coverage_report() -> dict[str, Any]:
    """
    What the engine can and cannot use, served so the UI can grey out the
    fields that do nothing rather than inviting people to fill them in.
    """
    return {
        "unusable_fields": {k: {"reason": v} for k, v in DEAD_FIELDS.items()},
        "sparse_fields": {
            k: {"reason": why, "approx_coverage": cov}
            for k, (why, cov) in SPARSE_FIELDS.items()
        },
        "hard_bounds": {
            k: {"min": lo, "max": hi, "why": why}
            for k, (lo, hi, why) in HARD_BOUNDS.items()
        },
        "note": (
            "Derived from the training corpus, not asserted. A field listed "
            "as unusable is one no ingest adapter populates, which makes the "
            "feature constant and unlearnable."
        ),
    }
