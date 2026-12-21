"""
A.T.L.A.S. — Canonical property record schema.

Every heterogeneous source is normalised into `CANONICAL_COLUMNS` before it is
allowed anywhere near a model. Nothing downstream ever sees a source-specific
column name, so adding a new state, city or data provider is a change to one
adapter in `ingest.py` and nothing else.

Two conventions carry real weight and are worth stating plainly:

1.  AREA BASIS.  Indian listings quote area on three incompatible bases:
    carpet (RERA, the legal definition since 2016), built-up, and
    super-built-up (the portal default, which includes a share of common
    areas). They differ by up to 40%. We never compare two areas without
    first stating their basis and converting to carpet with a factor that is
    MEASURED from `bengaluru_detail`, not assumed.

2.  PRICE BASIS.  A listing ask is not a transaction price. We carry both, and
    the conversion between them is an explicit, auditable step
    (`models/calibration.py`) rather than a silent fudge.
"""

from __future__ import annotations

import enum
from typing import Final


class AreaBasis(str, enum.Enum):
    """What an area figure actually measures."""

    CARPET = "carpet"                    # RERA carpet area — the legal basis
    BUILT_UP = "built_up"                # carpet + walls (~1.10-1.15x carpet)
    SUPER_BUILT_UP = "super_built_up"    # + common areas (~1.25-1.55x carpet)
    PLOT = "plot"                        # land parcel — NOT a dwelling area
    UNKNOWN = "unknown"


class PriceBasis(str, enum.Enum):
    """What a price figure actually represents."""

    REGISTERED_TRANSACTION = "registered_transaction"   # a deed exists
    LISTING_ASK = "listing_ask"                         # a seller asked
    LENDER_ASSESSMENT = "lender_assessment"             # a valuer assessed
    STATUTORY_FLOOR = "statutory_floor"                 # circle rate
    UNKNOWN = "unknown"


class GeoPrecision(str, enum.Enum):
    """
    How much to trust a coordinate.

    This drives map labelling: anything coarser than BUILDING is rendered as an
    approximate pin and said to be approximate, per project rules.
    """

    BUILDING = "building"          # rooftop / unit level
    SOCIETY = "society"            # project or society centroid (~100 m)
    LOCALITY = "locality"          # neighbourhood centroid (~1-3 km)
    CITY = "city"                  # city centroid — near useless for valuation
    UNKNOWN = "unknown"


class PropertyClass(str, enum.Enum):
    """
    Top-level asset class. The problem statement covers residential AND
    commercial; they obey different pricing logic and get different models.
    """

    RESIDENTIAL_APARTMENT = "residential_apartment"
    RESIDENTIAL_VILLA = "residential_villa"
    RESIDENTIAL_INDEPENDENT_HOUSE = "residential_independent_house"
    RESIDENTIAL_STUDIO = "residential_studio"
    RESIDENTIAL_PLOT = "residential_plot"
    COMMERCIAL_OFFICE = "commercial_office"
    COMMERCIAL_RETAIL = "commercial_retail"
    COMMERCIAL_WAREHOUSE = "commercial_warehouse"
    UNKNOWN = "unknown"


RESIDENTIAL_CLASSES: Final[frozenset[PropertyClass]] = frozenset({
    PropertyClass.RESIDENTIAL_APARTMENT,
    PropertyClass.RESIDENTIAL_VILLA,
    PropertyClass.RESIDENTIAL_INDEPENDENT_HOUSE,
    PropertyClass.RESIDENTIAL_STUDIO,
})

COMMERCIAL_CLASSES: Final[frozenset[PropertyClass]] = frozenset({
    PropertyClass.COMMERCIAL_OFFICE,
    PropertyClass.COMMERCIAL_RETAIL,
    PropertyClass.COMMERCIAL_WAREHOUSE,
})


# --------------------------------------------------------------------------
# Canonical columns
# --------------------------------------------------------------------------

CANONICAL_COLUMNS: Final[tuple[str, ...]] = (
    # --- identity & provenance ---
    "record_id",             # stable, deterministic hash
    "source_key",            # FK into data.sources.SOURCES
    "evidence_tier",         # denormalised from the manifest for fast filtering
    "source_url",            # per-row traceability where the source gives it

    # --- geography ---
    "city",
    "state",
    "locality",              # free text as published
    "locality_norm",         # casefolded / punctuation-stripped join key
    "society",
    "lat",
    "lng",
    "geo_precision",

    # --- asset ---
    "property_class",
    "bedrooms",
    "bathrooms",
    "area_reported",         # as published
    "area_basis",
    "carpet_sqft",           # normalised, the ONLY area a model may use
    "floor",
    "total_floors",
    "age_years",
    "furnishing",
    "parking_count",
    "is_resale",
    "is_ready",              # False => under construction

    # --- amenities ---
    "amenity_count",
    "amenity_luxury_score",      # pool / golf / clubhouse style
    "amenity_security_score",    # 24x7 security / intercom / power backup
    "amenity_lifestyle_score",   # gym / park / play area / jogging track
    "amenity_convenience_score", # lift / mall / school / hospital / ATM

    # --- price ---
    "price_inr",
    "price_basis",
    "price_per_reported_sqft",   # MODELLING basis — consistent across corpora
    "price_per_carpet_sqft",     # PRESENTATION basis — applies a stated factor
    "listing_epoch",             # ISO date or quarter the price refers to
)


#: Columns that must be non-null for a row to be usable as a training target.
REQUIRED_FOR_TRAINING: Final[tuple[str, ...]] = (
    "price_inr",
    "carpet_sqft",
    "city",
    "locality_norm",
    "property_class",
)


# --------------------------------------------------------------------------
# Plausibility bounds — a hard gate against garbage reaching the model
# --------------------------------------------------------------------------

#: (min, max) inclusive. Rows outside these are DROPPED and counted, never
#: silently clipped: a clipped outlier is a fabricated observation.
PLAUSIBILITY_BOUNDS: Final[dict[str, tuple[float, float]]] = {
    # A 150 sqft carpet unit is a legal single room; 25,000 sqft is a mansion.
    "carpet_sqft": (150.0, 25_000.0),
    # 5 lakh is below any urban Indian flat; 200 crore is above any sane comp.
    "price_inr": (500_000.0, 2_000_000_000.0),
    # Below 800/sqft is rural land mispriced as a flat; above 150k/sqft beats
    # the most expensive verified Indian transactions on record.
    "price_per_carpet_sqft": (800.0, 150_000.0),
    "price_per_reported_sqft": (600.0, 150_000.0),
    "bedrooms": (0.0, 12.0),
    "bathrooms": (0.0, 14.0),
    "floor": (-3.0, 100.0),
    "total_floors": (1.0, 120.0),
    "age_years": (0.0, 100.0),
    # India's land bounds, generously.
    "lat": (6.0, 37.5),
    "lng": (68.0, 97.5),
}


# --------------------------------------------------------------------------
# Area conversion
# --------------------------------------------------------------------------
#
# Defaults below are PRIORS, overwritten at build time by factors measured from
# `bengaluru_detail`, which is the only source that states its area basis per
# row. See `ingest.measure_area_factors()`.
#
# Direction: carpet = reported / factor
AREA_TO_CARPET_FACTOR_PRIOR: Final[dict[AreaBasis, float]] = {
    AreaBasis.CARPET: 1.00,
    AreaBasis.BUILT_UP: 1.12,
    AreaBasis.SUPER_BUILT_UP: 1.35,
    AreaBasis.PLOT: 1.00,       # not convertible; such rows are excluded
    AreaBasis.UNKNOWN: 1.35,    # portals default to super-built-up
}


# --------------------------------------------------------------------------
# Amenity taxonomy — maps raw source flags onto the four scores above
# --------------------------------------------------------------------------

AMENITY_GROUPS: Final[dict[str, tuple[str, ...]]] = {
    "luxury": (
        "SwimmingPool", "GolfCourse", "ClubHouse", "StaffQuarter",
        "Cafeteria", "MultipurposeRoom", "LandscapedGardens",
    ),
    "security": (
        "24X7Security", "Intercom", "PowerBackup", "MaintenanceStaff",
    ),
    "lifestyle": (
        "Gymnasium", "JoggingTrack", "SportsFacility", "IndoorGames",
        "Children'splayarea", "RainWaterHarvesting",
    ),
    "convenience": (
        "LiftAvailable", "ShoppingMall", "School", "Hospital", "ATM",
        "CarParking", "Gasconnection", "VaastuCompliant",
    ),
}

#: In-unit white goods. Deliberately separated: these are chattels, depreciate
#: fast, and are a furnishing signal rather than a building-quality signal.
AMENITY_FURNISHING_FLAGS: Final[tuple[str, ...]] = (
    "WashingMachine", "AC", "Wifi", "BED", "Microwave", "TV",
    "DiningTable", "Sofa", "Wardrobe", "Refrigerator",
)


def normalise_locality(raw: str | None) -> str:
    """
    Build a stable join key from free-text locality names.

    Portals write the same place a dozen ways ("Kharghar", "kharghar ",
    "Kharghar, Navi Mumbai", "KHARGHAR-"). Without this the locality encoder
    would shatter one neighbourhood into many sparse, unlearnable groups.
    """
    if not raw:
        return ""
    s = str(raw).strip().casefold()
    # Drop anything after a comma — portals append the parent city.
    s = s.split(",")[0]
    # Collapse punctuation and whitespace.
    out: list[str] = []
    prev_space = False
    for ch in s:
        if ch.isalnum():
            out.append(ch)
            prev_space = False
        elif not prev_space:
            out.append(" ")
            prev_space = True
    s = "".join(out).strip()
    # Strip common noise suffixes that do not distinguish a locality.
    for suffix in (
        " road", " nagar road", " main road", " extension", " extn",
        " phase", " sector", " block", " stage", " layout", " area",
    ):
        if s.endswith(suffix) and len(s) > len(suffix) + 3:
            s = s[: -len(suffix)].strip()
    return s


def as_key(series: "pd.Series", fill: str = "unknown") -> "pd.Series":
    """
    Coerce a column to a safe string key.

    pandas 3.0 changed `Series.astype(str)`: it now PRESERVES NaN instead of
    rendering it as the string "nan". Any key built by concatenating
    `.astype(str)` columns therefore becomes NaN whenever one part is missing,
    which silently produces null group labels and makes GroupKFold raise
    "Input contains NaN" a long way from the cause.

    Every grouping key in this codebase goes through here so that behaviour is
    handled in exactly one place.
    """
    import pandas as pd
    return (
        series.astype("string")
        .fillna(fill)
        .replace("", fill)
        .astype(str)
    )


def join_keys(df: "pd.DataFrame", *columns: str, sep: str = "|") -> "pd.Series":
    """Build a composite string key from several columns, NaN-safe."""
    out = as_key(df[columns[0]])
    for c in columns[1:]:
        out = out + sep + as_key(df[c])
    return out
