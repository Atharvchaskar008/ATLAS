"""
A.T.L.A.S. — The three approaches to value.

Why this module exists
----------------------
The problem statement covers residential AND commercial property. The obvious
move is to run commercial through the residential model with a multiplier.
That would be wrong, and wrong in a way a valuer would spot immediately.

A flat and a shop are not the same asset priced differently. A flat is bought
for occupation, so its price tracks the attributes of comparable flats — which
is what a hedonic model measures. A shop is bought for the income it throws
off, so its value is the capitalised value of that income. Two shops with
identical floor area, frontage and address can differ threefold in value
because one is let to a bank on a nine-year lease and the other is vacant.
No amount of hedonic feature engineering recovers that, because the
determining variable is the lease, not the building.

The appraisal profession resolves this with three approaches (RICS Red Book,
International Valuation Standards 105):

    SALES COMPARISON   what comparable assets transacted at.
                       Primary for residential, where comparables are dense.

    INCOME CAPITALISATION   the present value of the income stream.
                       Primary for commercial, where the asset IS the income.

    COST               land value plus depreciated replacement cost of the
                       building. Primary for land, for special-purpose
                       buildings, and as a sanity bound everywhere.

A competent valuation runs the applicable approaches and RECONCILES them,
weighting each by how much evidence supports it. That is what this module
does, and it is a stronger answer than a model that pretends one method fits
every asset.

What is honest about the inputs
-------------------------------
The income approach needs rent and a capitalisation rate. We hold neither in
the corpus, so:

  * RENT is supplied by the caller. That is reasonable — anyone valuing a
    commercial property knows what it earns, or what it would earn.
  * CAP RATES are transcribed from published brokerage research with their
    source and vintage attached, and returned as a RANGE, not a point. A cap
    rate asserted to two decimal places from no evidence would be the same
    false precision this project exists to remove.

Where an input is missing the approach ABSTAINS rather than guessing, exactly
as the agent panel does.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import numpy as np


class ApproachType(str, Enum):
    SALES_COMPARISON = "sales_comparison"
    INCOME_CAPITALISATION = "income_capitalisation"
    COST = "cost"


class AssetClass(str, Enum):
    RESIDENTIAL_FLAT = "residential_flat"
    RESIDENTIAL_VILLA = "residential_villa"
    RESIDENTIAL_PLOT = "residential_plot"
    COMMERCIAL_OFFICE = "commercial_office"
    COMMERCIAL_RETAIL = "commercial_retail"
    COMMERCIAL_WAREHOUSE = "commercial_warehouse"
    COMMERCIAL_PLOT = "commercial_plot"
    AGRICULTURAL_LAND = "agricultural_land"
    INDUSTRIAL = "industrial"


#: Which approaches apply to which asset, and their reconciliation weight when
#: all are available. Weights follow standard practice: income dominates for
#: let commercial, comparison for residential, cost for raw land.
APPROACH_APPLICABILITY: dict[AssetClass, dict[ApproachType, float]] = {
    AssetClass.RESIDENTIAL_FLAT: {
        ApproachType.SALES_COMPARISON: 0.80,
        ApproachType.INCOME_CAPITALISATION: 0.20,
        ApproachType.COST: 0.00,
    },
    AssetClass.RESIDENTIAL_VILLA: {
        ApproachType.SALES_COMPARISON: 0.70,
        ApproachType.COST: 0.30,
        ApproachType.INCOME_CAPITALISATION: 0.00,
    },
    AssetClass.RESIDENTIAL_PLOT: {
        ApproachType.SALES_COMPARISON: 0.70,
        ApproachType.COST: 0.30,
        ApproachType.INCOME_CAPITALISATION: 0.00,
    },
    AssetClass.COMMERCIAL_OFFICE: {
        ApproachType.INCOME_CAPITALISATION: 0.70,
        ApproachType.SALES_COMPARISON: 0.20,
        ApproachType.COST: 0.10,
    },
    AssetClass.COMMERCIAL_RETAIL: {
        ApproachType.INCOME_CAPITALISATION: 0.75,
        ApproachType.SALES_COMPARISON: 0.15,
        ApproachType.COST: 0.10,
    },
    AssetClass.COMMERCIAL_WAREHOUSE: {
        ApproachType.INCOME_CAPITALISATION: 0.70,
        ApproachType.COST: 0.30,
        ApproachType.SALES_COMPARISON: 0.00,
    },
    AssetClass.COMMERCIAL_PLOT: {
        ApproachType.SALES_COMPARISON: 0.60,
        ApproachType.COST: 0.40,
        ApproachType.INCOME_CAPITALISATION: 0.00,
    },
    AssetClass.AGRICULTURAL_LAND: {
        ApproachType.SALES_COMPARISON: 0.70,
        ApproachType.INCOME_CAPITALISATION: 0.30,
        ApproachType.COST: 0.00,
    },
    AssetClass.INDUSTRIAL: {
        ApproachType.COST: 0.45,
        ApproachType.INCOME_CAPITALISATION: 0.35,
        ApproachType.SALES_COMPARISON: 0.20,
    },
}

COMMERCIAL_CLASSES = frozenset({
    AssetClass.COMMERCIAL_OFFICE, AssetClass.COMMERCIAL_RETAIL,
    AssetClass.COMMERCIAL_WAREHOUSE, AssetClass.COMMERCIAL_PLOT,
    AssetClass.INDUSTRIAL,
})

LAND_CLASSES = frozenset({
    AssetClass.RESIDENTIAL_PLOT, AssetClass.COMMERCIAL_PLOT,
    AssetClass.AGRICULTURAL_LAND,
})


# --------------------------------------------------------------------------
# Market parameters, with provenance
# --------------------------------------------------------------------------
#
# Cap rates are the single most important commercial input and the one most
# often asserted without basis. These are indicative RANGES transcribed from
# published brokerage research for Indian markets, carried with their vintage.
# They are not measured on our corpus and the payload says so.

CAP_RATE_SOURCE = (
    "Indicative yield ranges compiled from published Indian commercial "
    "real-estate research (CBRE / JLL / Knight Frank India market reports). "
    "Transcribed, not measured on this corpus."
)
CAP_RATE_VINTAGE = "2024-25"

#: asset class -> tier -> (low, typical, high) capitalisation rate, %
CAP_RATES: dict[AssetClass, dict[str, tuple[float, float, float]]] = {
    AssetClass.COMMERCIAL_OFFICE: {
        "tier1_prime": (7.5, 8.25, 9.0),
        "tier1_secondary": (8.5, 9.25, 10.0),
        "tier2": (9.0, 10.0, 11.0),
        "tier3": (10.0, 11.5, 13.0),
    },
    AssetClass.COMMERCIAL_RETAIL: {
        "tier1_prime": (7.0, 8.0, 9.0),
        "tier1_secondary": (8.5, 9.5, 10.5),
        "tier2": (9.5, 10.5, 12.0),
        "tier3": (10.5, 12.0, 14.0),
    },
    AssetClass.COMMERCIAL_WAREHOUSE: {
        "tier1_prime": (7.5, 8.5, 9.5),
        "tier1_secondary": (8.5, 9.5, 10.5),
        "tier2": (9.0, 10.0, 11.5),
        "tier3": (10.0, 11.5, 13.0),
    },
    AssetClass.INDUSTRIAL: {
        "tier1_prime": (8.5, 9.5, 10.5),
        "tier1_secondary": (9.0, 10.0, 11.5),
        "tier2": (10.0, 11.0, 12.5),
        "tier3": (11.0, 12.5, 14.0),
    },
    AssetClass.RESIDENTIAL_FLAT: {
        # Indian residential rental yields are famously thin, which is exactly
        # why the income approach carries little weight for a flat.
        "tier1_prime": (2.0, 2.75, 3.5),
        "tier1_secondary": (2.5, 3.25, 4.0),
        "tier2": (3.0, 3.75, 4.5),
        "tier3": (3.5, 4.25, 5.0),
    },
}

TIER1_CITIES = frozenset({
    "mumbai", "delhi", "bangalore", "bengaluru", "hyderabad",
    "chennai", "kolkata", "pune", "gurgaon", "gurugram", "noida",
})
TIER2_CITIES = frozenset({
    "ahmedabad", "jaipur", "lucknow", "surat", "nagpur", "indore",
    "bhopal", "coimbatore", "kochi", "visakhapatnam", "chandigarh",
    "vadodara", "ludhiana", "nashik", "thane", "navi mumbai", "faridabad",
    "ghaziabad", "greater noida", "patna", "bhubaneswar", "guwahati",
})

#: CPWD plinth-area rates are the standard published basis for replacement
#: cost in India. These are indicative Rs/sqft of built-up area for ordinary
#: construction, before location cost-index adjustment.
CONSTRUCTION_COST_SOURCE = (
    "Indicative replacement cost per sqft of built-up area, benchmarked "
    "against CPWD plinth area rates and published construction cost indices. "
    "Transcribed, not measured on this corpus."
)

CONSTRUCTION_COST_PER_SQFT: dict[str, tuple[float, float]] = {
    # quality -> (low, high) Rs per sqft built-up
    "basic": (1400.0, 1900.0),
    "standard": (1900.0, 2600.0),
    "premium": (2600.0, 3800.0),
    "luxury": (3800.0, 6500.0),
    "warehouse_shed": (900.0, 1500.0),
    "industrial": (1200.0, 2200.0),
}

#: Reinforced concrete residential/commercial construction is conventionally
#: depreciated over this life for valuation purposes.
BUILDING_ECONOMIC_LIFE_YEARS = 60.0


def city_tier(city: str | None, prime: bool = False) -> str:
    c = (city or "").strip().casefold()
    if c in TIER1_CITIES:
        return "tier1_prime" if prime else "tier1_secondary"
    if c in TIER2_CITIES:
        return "tier2"
    return "tier3"


# --------------------------------------------------------------------------
# Approach results
# --------------------------------------------------------------------------

@dataclass
class ApproachResult:
    approach: ApproachType
    value_inr: float | None
    low_inr: float | None = None
    high_inr: float | None = None
    confidence: float = 0.0
    applicable: bool = True
    abstained: bool = False
    abstain_reason: str | None = None
    workings: list[dict[str, Any]] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    narrative: str = ""

    @property
    def usable(self) -> bool:
        return (not self.abstained and self.value_inr is not None
                and self.value_inr > 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "approach": self.approach.value,
            "value_inr": None if self.value_inr is None else round(self.value_inr, 0),
            "range_inr": (
                None if self.low_inr is None
                else [round(self.low_inr, 0), round(self.high_inr or 0, 0)]
            ),
            "confidence": round(self.confidence, 3),
            "applicable": self.applicable,
            "abstained": self.abstained,
            "abstain_reason": self.abstain_reason,
            "workings": self.workings,
            "assumptions": self.assumptions,
            "sources": self.sources,
            "narrative": self.narrative,
        }


def _abstain(approach: ApproachType, reason: str) -> ApproachResult:
    return ApproachResult(
        approach=approach, value_inr=None, abstained=True,
        abstain_reason=reason,
        narrative=f"{approach.value.replace('_', ' ').title()} not applied: {reason}",
    )


# --------------------------------------------------------------------------
# 1. Income capitalisation
# --------------------------------------------------------------------------

def income_approach(
    *,
    asset: AssetClass,
    city: str | None,
    area_sqft: float,
    monthly_rent_inr: float | None = None,
    monthly_rent_per_sqft: float | None = None,
    occupancy_pct: float = 95.0,
    opex_ratio_pct: float | None = None,
    cap_rate_pct: float | None = None,
    is_prime: bool = False,
    lease_years_remaining: float | None = None,
    tenant_quality: str = "standard",
) -> ApproachResult:
    """
    Value as the capitalised net operating income.

        Potential Gross Income  = rent x 12
        Effective Gross Income  = PGI x occupancy
        Net Operating Income    = EGI - operating expenses
        Value                   = NOI / cap rate

    The cap rate carries the risk judgement: a shop let to a bank on a long
    lease capitalises at a tighter rate than the same shop let month-to-month,
    because the income is more certain. That adjustment is made explicitly
    below rather than buried.
    """
    res = ApproachResult(approach=ApproachType.INCOME_CAPITALISATION,
                         value_inr=None)

    if monthly_rent_inr is None and monthly_rent_per_sqft is not None:
        monthly_rent_inr = float(monthly_rent_per_sqft) * float(area_sqft)

    if not monthly_rent_inr or monthly_rent_inr <= 0:
        return _abstain(
            ApproachType.INCOME_CAPITALISATION,
            "no rent supplied. Commercial value is the capitalised income, so "
            "without a rent figure this approach has nothing to work from — "
            "it is not estimated from floor area.",
        )

    # --- operating expenses ---
    if opex_ratio_pct is None:
        opex_ratio_pct = {
            AssetClass.COMMERCIAL_OFFICE: 22.0,
            AssetClass.COMMERCIAL_RETAIL: 18.0,
            AssetClass.COMMERCIAL_WAREHOUSE: 12.0,
            AssetClass.INDUSTRIAL: 15.0,
            AssetClass.RESIDENTIAL_FLAT: 15.0,
        }.get(asset, 20.0)
        res.assumptions.append(
            f"Operating expenses assumed at {opex_ratio_pct:.0f}% of effective "
            f"gross income, typical for {asset.value.replace('_', ' ')}. "
            "Supply opex_ratio_pct to override."
        )

    pgi = monthly_rent_inr * 12.0
    egi = pgi * (occupancy_pct / 100.0)
    noi = egi * (1.0 - opex_ratio_pct / 100.0)

    # --- cap rate ---
    tier = city_tier(city, prime=is_prime)
    band = CAP_RATES.get(asset, {}).get(tier)
    if cap_rate_pct is not None:
        cap_lo = cap_hi = cap_mid = float(cap_rate_pct)
        res.assumptions.append(f"Capitalisation rate supplied: {cap_rate_pct:.2f}%.")
    elif band is None:
        return _abstain(
            ApproachType.INCOME_CAPITALISATION,
            f"no published cap-rate range held for {asset.value} in a "
            f"{tier} market, and none supplied",
        )
    else:
        cap_lo, cap_mid, cap_hi = band
        res.sources.append(f"{CAP_RATE_SOURCE} Vintage {CAP_RATE_VINTAGE}.")
        res.assumptions.append(
            f"Capitalisation rate {cap_mid:.2f}% (range {cap_lo:.2f}-{cap_hi:.2f}%) "
            f"for {asset.value.replace('_', ' ')} in a {tier.replace('_', ' ')} market."
        )

    # --- lease and covenant adjustment ---
    # A longer lease to a stronger tenant is more certain income and
    # capitalises tighter. Compressing the cap rate RAISES value, which is the
    # correct direction and the reason this is stated rather than hidden.
    cap_adj = 0.0
    if lease_years_remaining is not None:
        if lease_years_remaining >= 7:
            cap_adj -= 0.50
        elif lease_years_remaining >= 3:
            cap_adj -= 0.25
        elif lease_years_remaining < 1:
            cap_adj += 0.50
        res.assumptions.append(
            f"Cap rate adjusted {cap_adj:+.2f}pp for {lease_years_remaining:.1f} "
            "years of lease term remaining."
        )
    if tenant_quality == "institutional":
        cap_adj -= 0.50
        res.assumptions.append(
            "Cap rate tightened 0.50pp for an institutional-grade covenant."
        )
    elif tenant_quality == "weak":
        cap_adj += 0.75
        res.assumptions.append(
            "Cap rate widened 0.75pp for a weak covenant."
        )

    cap_mid_adj = max(1.0, cap_mid + cap_adj)
    cap_lo_adj = max(1.0, cap_lo + cap_adj)
    cap_hi_adj = max(1.0, cap_hi + cap_adj)

    value = noi / (cap_mid_adj / 100.0)
    # A LOWER cap rate gives a HIGHER value, so the bounds invert.
    high = noi / (cap_lo_adj / 100.0)
    low = noi / (cap_hi_adj / 100.0)

    res.value_inr, res.low_inr, res.high_inr = value, low, high
    res.confidence = 0.80 if cap_rate_pct is not None else 0.60
    res.workings = [
        {"step": "Potential gross income", "value_inr": round(pgi, 0),
         "detail": f"Rs {monthly_rent_inr:,.0f}/month x 12"},
        {"step": "Effective gross income", "value_inr": round(egi, 0),
         "detail": f"less {100 - occupancy_pct:.0f}% vacancy allowance"},
        {"step": "Net operating income", "value_inr": round(noi, 0),
         "detail": f"less {opex_ratio_pct:.0f}% operating expenses"},
        {"step": "Capitalised value", "value_inr": round(value, 0),
         "detail": f"NOI / {cap_mid_adj:.2f}% cap rate"},
    ]
    res.narrative = (
        f"Net operating income of Rs {noi:,.0f} per annum capitalised at "
        f"{cap_mid_adj:.2f}% gives Rs {value:,.0f}. The range reflects the "
        f"{cap_lo_adj:.2f}-{cap_hi_adj:.2f}% yield band for this market."
    )
    return res


# --------------------------------------------------------------------------
# 2. Cost approach
# --------------------------------------------------------------------------

def cost_approach(
    *,
    asset: AssetClass,
    land_area_sqft: float | None,
    land_rate_per_sqft: float | None,
    built_up_sqft: float | None = None,
    construction_quality: str = "standard",
    age_years: float | None = None,
    construction_cost_per_sqft: float | None = None,
) -> ApproachResult:
    """
    Value as land plus the depreciated replacement cost of the building.

        Value = land value + (replacement cost x remaining life fraction)

    The primary approach for land, and the sanity bound everywhere else: a
    property is rarely worth much more than the cost of acquiring the site and
    rebuilding on it, because a buyer could do exactly that.

    Straight-line depreciation over a 60-year economic life is used. More
    elaborate curves exist, but they would imply a precision the inputs here
    do not support.
    """
    res = ApproachResult(approach=ApproachType.COST, value_inr=None)

    if not land_area_sqft or land_area_sqft <= 0:
        return _abstain(ApproachType.COST, "no land area supplied")
    if not land_rate_per_sqft or land_rate_per_sqft <= 0:
        return _abstain(
            ApproachType.COST,
            "no land rate supplied and none could be derived. A land rate is "
            "not inferred from flat prices: a flat's price embeds floor-space "
            "index and construction, which do not divide back out reliably.",
        )

    land_value = float(land_area_sqft) * float(land_rate_per_sqft)
    res.workings.append({
        "step": "Land value", "value_inr": round(land_value, 0),
        "detail": f"{land_area_sqft:,.0f} sqft x Rs {land_rate_per_sqft:,.0f}/sqft",
    })

    building_value = 0.0
    if built_up_sqft and built_up_sqft > 0:
        if construction_cost_per_sqft is not None:
            cost_lo = cost_hi = float(construction_cost_per_sqft)
        else:
            band = CONSTRUCTION_COST_PER_SQFT.get(
                construction_quality,
                CONSTRUCTION_COST_PER_SQFT["standard"],
            )
            cost_lo, cost_hi = band
            res.sources.append(CONSTRUCTION_COST_SOURCE)
            res.assumptions.append(
                f"Replacement cost Rs {cost_lo:,.0f}-{cost_hi:,.0f}/sqft for "
                f"{construction_quality} construction."
            )
        cost_mid = (cost_lo + cost_hi) / 2.0
        replacement = float(built_up_sqft) * cost_mid

        age = float(age_years or 0.0)
        remaining = max(0.20, 1.0 - age / BUILDING_ECONOMIC_LIFE_YEARS)
        building_value = replacement * remaining

        res.assumptions.append(
            f"Straight-line depreciation over a {BUILDING_ECONOMIC_LIFE_YEARS:.0f}-"
            f"year economic life; {age:.0f} years elapsed leaves "
            f"{remaining:.0%} of replacement cost. A floor of 20% is applied, "
            "because a standing serviceable building retains value however old."
        )
        res.workings.append({
            "step": "Replacement cost (new)", "value_inr": round(replacement, 0),
            "detail": f"{built_up_sqft:,.0f} sqft x Rs {cost_mid:,.0f}/sqft",
        })
        res.workings.append({
            "step": "Depreciated building value",
            "value_inr": round(building_value, 0),
            "detail": f"{remaining:.0%} of replacement cost",
        })

    total = land_value + building_value
    # Spread driven by the land rate, which dominates and is the least certain.
    res.value_inr = total
    res.low_inr = total * 0.85
    res.high_inr = total * 1.15
    res.confidence = 0.65 if built_up_sqft else 0.55
    res.workings.append({"step": "Total", "value_inr": round(total, 0),
                         "detail": "land + depreciated improvements"})
    res.narrative = (
        f"Land of Rs {land_value:,.0f}"
        + (f" plus depreciated improvements of Rs {building_value:,.0f}"
           if building_value else "")
        + f" gives Rs {total:,.0f}."
    )
    return res


# --------------------------------------------------------------------------
# 3. Residual land value, for development sites
# --------------------------------------------------------------------------

def residual_land_value(
    *,
    land_area_sqft: float,
    far: float,
    achievable_sale_rate_per_sqft: float,
    construction_cost_per_sqft: float | None = None,
    construction_quality: str = "standard",
    developer_margin_pct: float = 20.0,
    other_costs_pct: float = 12.0,
    efficiency_pct: float = 80.0,
) -> ApproachResult:
    """
    What a developer could pay for a site and still make their margin.

        Gross development value = saleable area x achievable rate
        Residual land value     = GDV - construction - other costs - margin

    This is how development land is actually priced, and it explains something
    a comparison approach cannot: two identical plots across the road from each
    other differ in value by the ratio of their permitted floor-space index,
    because one can carry twice the saleable area.
    """
    res = ApproachResult(approach=ApproachType.COST, value_inr=None)

    if far <= 0 or land_area_sqft <= 0 or achievable_sale_rate_per_sqft <= 0:
        return _abstain(
            ApproachType.COST,
            "residual valuation needs land area, permitted FAR and an "
            "achievable sale rate",
        )

    built_up = land_area_sqft * far
    saleable = built_up * (efficiency_pct / 100.0)
    gdv = saleable * achievable_sale_rate_per_sqft

    if construction_cost_per_sqft is None:
        lo, hi = CONSTRUCTION_COST_PER_SQFT.get(
            construction_quality, CONSTRUCTION_COST_PER_SQFT["standard"])
        construction_cost_per_sqft = (lo + hi) / 2.0
        res.sources.append(CONSTRUCTION_COST_SOURCE)

    construction = built_up * construction_cost_per_sqft
    other = gdv * (other_costs_pct / 100.0)
    margin = gdv * (developer_margin_pct / 100.0)
    residual = gdv - construction - other - margin

    res.workings = [
        {"step": "Permitted built-up area", "value_inr": None,
         "detail": f"{land_area_sqft:,.0f} sqft x FAR {far} = {built_up:,.0f} sqft"},
        {"step": "Saleable area", "value_inr": None,
         "detail": f"{efficiency_pct:.0f}% efficiency = {saleable:,.0f} sqft"},
        {"step": "Gross development value", "value_inr": round(gdv, 0),
         "detail": f"{saleable:,.0f} sqft x Rs {achievable_sale_rate_per_sqft:,.0f}/sqft"},
        {"step": "Less construction", "value_inr": round(-construction, 0),
         "detail": f"Rs {construction_cost_per_sqft:,.0f}/sqft on built-up area"},
        {"step": "Less approvals, finance, marketing",
         "value_inr": round(-other, 0), "detail": f"{other_costs_pct:.0f}% of GDV"},
        {"step": "Less developer margin", "value_inr": round(-margin, 0),
         "detail": f"{developer_margin_pct:.0f}% of GDV"},
        {"step": "Residual land value", "value_inr": round(residual, 0),
         "detail": f"Rs {residual / land_area_sqft:,.0f}/sqft of land"},
    ]
    res.assumptions.append(
        f"Developer margin {developer_margin_pct:.0f}% and other costs "
        f"{other_costs_pct:.0f}% of gross development value; carpet efficiency "
        f"{efficiency_pct:.0f}%."
    )

    if residual <= 0:
        res.value_inr = 0.0
        res.confidence = 0.4
        res.narrative = (
            "The residual is negative: at the stated sale rate the scheme does "
            "not cover construction, costs and margin, so the site is not "
            "viable for this development at this price."
        )
        return res

    res.value_inr = residual
    res.low_inr = residual * 0.80
    res.high_inr = residual * 1.20
    res.confidence = 0.55
    res.narrative = (
        f"A developer could pay up to Rs {residual:,.0f} "
        f"(Rs {residual / land_area_sqft:,.0f}/sqft of land) and still earn a "
        f"{developer_margin_pct:.0f}% margin."
    )
    return res


# --------------------------------------------------------------------------
# Reconciliation
# --------------------------------------------------------------------------

def reconcile_approaches(
    asset: AssetClass,
    results: list[ApproachResult],
) -> dict[str, Any]:
    """
    Weight the approaches by applicability and by the confidence each earned.

    Applicability is the professional judgement about which method suits the
    asset; confidence is how well the inputs supported it on this occasion.
    Multiplying them means a theoretically-primary approach that had to assume
    most of its inputs does not overrule a secondary one that had real data.
    """
    applicable = APPROACH_APPLICABILITY.get(asset, {})
    usable = [r for r in results if r.usable]

    if not usable:
        return {
            "status": "insufficient_inputs",
            "value_inr": None,
            "message": (
                "No approach could be applied. For commercial property the "
                "income approach needs a rent; for land the cost approach "
                "needs a land rate. The engine declines rather than "
                "substituting a residential model that does not fit the asset."
            ),
            "approaches": [r.to_dict() for r in results],
        }

    weights, values = [], []
    for r in usable:
        w = applicable.get(r.approach, 0.0) * max(0.05, r.confidence)
        weights.append(w)
        values.append(r.value_inr)

    w = np.asarray(weights, dtype=float)
    if w.sum() <= 1e-9:
        w = np.ones_like(w)
    w = w / w.sum()
    value = float(np.sum(np.asarray(values, dtype=float) * w))

    lows = [r.low_inr for r in usable if r.low_inr]
    highs = [r.high_inr for r in usable if r.high_inr]

    primary = max(
        usable,
        key=lambda r: applicable.get(r.approach, 0.0) * max(0.05, r.confidence),
    )

    return {
        "status": "ok",
        "asset_class": asset.value,
        "value_inr": round(value, 0),
        "range_inr": [
            round(min(lows), 0) if lows else None,
            round(max(highs), 0) if highs else None,
        ],
        "primary_approach": primary.approach.value,
        "approach_weights": {
            r.approach.value: round(float(wi), 4) for r, wi in zip(usable, w)
        },
        "approaches": [r.to_dict() for r in results],
        "reconciliation_note": (
            "Weights combine professional applicability for this asset class "
            "with the confidence each approach earned from the inputs "
            "actually supplied. A theoretically-primary approach that had to "
            "assume most of its inputs does not overrule a secondary one "
            "backed by real data."
        ),
        "standard": (
            "RICS Red Book / IVS 105 — Sales Comparison, Income "
            "Capitalisation and Cost approaches, reconciled."
        ),
    }


# --------------------------------------------------------------------------
# Commercial overpricing test
# --------------------------------------------------------------------------

def implied_cap_rate_check(
    *,
    asset: AssetClass,
    city: str | None,
    asking_price_inr: float,
    monthly_rent_inr: float,
    occupancy_pct: float = 95.0,
    opex_ratio_pct: float = 20.0,
    is_prime: bool = False,
) -> dict[str, Any]:
    """
    The commercial overpricing test.

    For a residential flat you ask whether the price per square foot is out of
    line with comparables. For commercial you ask a sharper question: what
    YIELD does the asking price imply, and is that yield plausible for this
    asset in this market?

    It is sharper because it cannot be argued away with finish quality or
    views. If a shop is asking a price that implies a 4% yield in a market
    where comparable shops trade at 9%, the price is wrong by roughly a
    factor of two, and the arithmetic says so plainly.
    """
    if asking_price_inr <= 0 or monthly_rent_inr <= 0:
        return {"available": False,
                "reason": "needs both an asking price and a rent"}

    noi = monthly_rent_inr * 12.0 * (occupancy_pct / 100.0) \
        * (1.0 - opex_ratio_pct / 100.0)
    implied = noi / asking_price_inr * 100.0

    tier = city_tier(city, prime=is_prime)
    band = CAP_RATES.get(asset, {}).get(tier)
    if band is None:
        return {
            "available": True,
            "implied_cap_rate_pct": round(implied, 2),
            "market_band": None,
            "verdict": "no published yield band for this asset and market",
        }

    lo, mid, hi = band
    if implied < lo - 1.0:
        verdict, label = (
            "significantly_overpriced",
            f"The asking price implies a {implied:.2f}% yield against a market "
            f"band of {lo:.1f}-{hi:.1f}%. On income alone the asset is worth "
            f"roughly Rs {noi / (mid / 100.0):,.0f}.",
        )
    elif implied < lo:
        verdict, label = (
            "overpriced",
            f"Implied yield {implied:.2f}% sits below the {lo:.1f}-{hi:.1f}% "
            "market band — priced tight for this market.",
        )
    elif implied > hi + 1.5:
        verdict, label = (
            "significantly_underpriced",
            f"Implied yield {implied:.2f}% is well above the {lo:.1f}-{hi:.1f}% "
            "band. Verify the lease, the title and the tenant covenant before "
            "treating this as a bargain — an unusually high yield usually "
            "prices a risk somebody has already identified.",
        )
    elif implied > hi:
        verdict, label = (
            "underpriced",
            f"Implied yield {implied:.2f}% is above the {lo:.1f}-{hi:.1f}% band.",
        )
    else:
        verdict, label = (
            "fairly_priced",
            f"Implied yield {implied:.2f}% sits inside the {lo:.1f}-{hi:.1f}% "
            "market band.",
        )

    return {
        "available": True,
        "implied_cap_rate_pct": round(implied, 2),
        "market_band_pct": [lo, hi],
        "market_typical_pct": mid,
        "market_tier": tier,
        "noi_inr": round(noi, 0),
        "value_at_market_yield_inr": round(noi / (mid / 100.0), 0),
        "verdict": verdict,
        "explanation": label,
        "source": CAP_RATE_SOURCE,
        "why_this_test": (
            "For commercial property the yield test is sharper than a price "
            "per square foot comparison, because it cannot be argued away "
            "with finish quality or a view. The income is the asset."
        ),
    }
