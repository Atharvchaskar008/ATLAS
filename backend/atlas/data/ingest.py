"""
A.T.L.A.S. — Source adapters and the canonical ingestion pipeline.

Each `_adapt_*` function owns exactly one source and knows nothing about the
others. They all emit the same canonical frame (`schema.CANONICAL_COLUMNS`), so
the rest of the system is source-agnostic.

The pipeline is deliberately loud. Every row that gets dropped is counted and
attributed to a named reason, and the tally is written into the build report.
A silent drop is a data-quality bug you never find; a counted drop is a number
you can defend in a viva.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np
import pandas as pd

from .schema import (
    AMENITY_FURNISHING_FLAGS,
    AMENITY_GROUPS,
    AREA_TO_CARPET_FACTOR_PRIOR,
    CANONICAL_COLUMNS,
    PLAUSIBILITY_BOUNDS,
    REQUIRED_FOR_TRAINING,
    AreaBasis,
    GeoPrecision,
    PriceBasis,
    PropertyClass,
    normalise_locality,
)
from .outliers import OutlierPolicy, detect_local_outliers, noise_probe
from .sources import SOURCES, EvidenceTier, verify_manifest

# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------

_HERE = Path(__file__).resolve()
PROJECT_ROOT = _HERE.parents[3]              # .../ATLAS
RAW_DIR = PROJECT_ROOT / "data" / "raw"
PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"
ARTIFACT_DIR = _HERE.parents[1] / "artifacts"

for _d in (RAW_DIR, PROCESSED_DIR, ARTIFACT_DIR):
    _d.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------
# Download registry
# --------------------------------------------------------------------------
#
# Raw bytes are fetched at build time and NEVER vendored into this repository:
# the upstream files carry no redistribution licence, so we link rather than
# copy. `python -m atlas.data.ingest --fetch` pulls them into data/raw/, which
# is git-ignored.

_GH = "https://raw.githubusercontent.com"

DOWNLOADS: dict[str, list[tuple[str, str]]] = {
    "metro_6city": [
        (f"{_GH}/TusharPaul01/House-Price-Prediction/main/{c}.csv",
         f"metro_6city/{c}.csv")
        for c in ("Bangalore", "Chennai", "Delhi", "Hyderabad",
                  "Kolkata", "Mumbai")
    ],
    "magicbricks_geo": [
        (f"{_GH}/Mbhanvadia/Real-Estate-Price-Prediction/main/"
         f"data/processed/magicbricks_cleaned.csv",
         "magicbricks_geo.csv"),
    ],
    "bengaluru_detail": [
        (f"{_GH}/Lokeshrathi/Bangalore-House-Prices/master/"
         f"Bengaluru_House_Data.csv",
         "bengaluru_detail.csv"),
    ],
}


def fetch_all(force: bool = False, timeout: int = 90) -> dict[str, Any]:
    """
    Download every registered raw file into data/raw/, skipping what exists.

    Returns a report containing each file's SHA-256 so a build is reproducible
    and a silently-changed upstream file is detectable.
    """
    import urllib.request

    report: dict[str, Any] = {"fetched": [], "skipped": [], "failed": []}
    for source_key, items in DOWNLOADS.items():
        for url, rel in items:
            dest = RAW_DIR / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists() and not force:
                report["skipped"].append(rel)
                continue
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "ATLAS-AVM/3.0 (research build)"},
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    blob = resp.read()
                dest.write_bytes(blob)
                report["fetched"].append({
                    "path": rel,
                    "source_key": source_key,
                    "bytes": len(blob),
                    "sha256": hashlib.sha256(blob).hexdigest(),
                })
                time.sleep(0.4)          # be gentle with the host
            except Exception as exc:     # noqa: BLE001
                report["failed"].append({"path": rel, "error": str(exc)})
    return report


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------
# Drop accounting
# --------------------------------------------------------------------------

@dataclass
class DropLedger:
    """Counts every discarded row against a named, auditable reason."""

    counts: dict[str, int] = field(default_factory=dict)
    examples: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def record(self, reason: str, n: int,
               sample: pd.DataFrame | None = None) -> None:
        if n <= 0:
            return
        self.counts[reason] = self.counts.get(reason, 0) + int(n)
        if sample is not None and not sample.empty:
            keep = self.examples.setdefault(reason, [])
            if len(keep) < 3:
                cols = [c for c in ("source_key", "city", "locality",
                                    "carpet_sqft", "price_inr",
                                    "price_per_carpet_sqft")
                        if c in sample.columns]
                keep.extend(
                    sample.head(3 - len(keep))[cols]
                    .to_dict(orient="records")
                )

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_dropped": self.total,
            "by_reason": dict(
                sorted(self.counts.items(), key=lambda kv: -kv[1])
            ),
            "examples": self.examples,
        }


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------

def _record_id(source_key: str, *parts: Any) -> str:
    raw = "|".join([source_key, *(str(p) for p in parts)])
    return f"{source_key[:3].upper()}-{hashlib.sha1(raw.encode()).hexdigest()[:14]}"


def _blank_canonical(n: int) -> pd.DataFrame:
    """An all-null canonical frame of length n, so adapters only set what they know."""
    return pd.DataFrame(
        {c: pd.Series([None] * n, dtype="object") for c in CANONICAL_COLUMNS}
    )


_NUM_RE = re.compile(r"[-+]?\d*\.?\d+")


def _parse_numeric_or_range(val: Any) -> float | None:
    """
    Parse '1056', '2100 - 2850', '34.46Sq. Meter', '4125Perch'.

    Ranges collapse to their midpoint. Units other than sqft are converted
    where the unit is stated and recognised; otherwise the row is rejected by
    returning None rather than guessing.
    """
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return None
    s = str(val).strip()
    if not s:
        return None

    nums = [float(m) for m in _NUM_RE.findall(s)]
    if not nums:
        return None
    base = (nums[0] + nums[1]) / 2.0 if ("-" in s and len(nums) >= 2) else nums[0]

    low = s.casefold()
    # Unit conversions to square feet.
    if "sq. meter" in low or "sq.meter" in low or "sq meter" in low:
        return base * 10.7639
    if "sq. yards" in low or "sq.yards" in low or "sq yard" in low:
        return base * 9.0
    if "acre" in low:
        return base * 43_560.0
    if "cent" in low:
        return base * 435.6
    if "guntha" in low:
        return base * 1_089.0
    if "grounds" in low:
        return base * 2_400.0
    if "perch" in low:
        return base * 272.25
    return base


def _coerce_numeric(df: pd.DataFrame, cols: Iterable[str]) -> None:
    for c in cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")


def _score_amenities(df: pd.DataFrame, raw: pd.DataFrame) -> None:
    """
    Collapse 36 sparse binary flags into four interpretable scores.

    Raw flags are near-collinear (a project with a pool usually has a gym and a
    clubhouse), so feeding all 36 to a tree model mostly adds variance. Grouping
    them keeps the signal, cuts the dimensionality, and — importantly — yields
    coefficients a valuer can actually read.

    Scores are the MEAN of available flags in each group, i.e. a 0-1 share, so
    a source that carries only some of a group's flags is not penalised.
    """
    present_any = False
    for group, flags in AMENITY_GROUPS.items():
        cols = [f for f in flags if f in raw.columns]
        if cols:
            present_any = True
            vals = raw[cols].apply(pd.to_numeric, errors="coerce")
            # Source encodes 9 for "not specified"; treat as missing, not as 9.
            vals = vals.where(vals.isin([0, 1]))
            df[f"amenity_{group}_score"] = vals.mean(axis=1).round(4)
        else:
            df[f"amenity_{group}_score"] = np.nan

    all_flags = [f for grp in AMENITY_GROUPS.values() for f in grp]
    all_flags += list(AMENITY_FURNISHING_FLAGS)
    cols = [f for f in all_flags if f in raw.columns]
    if cols:
        vals = raw[cols].apply(pd.to_numeric, errors="coerce")
        vals = vals.where(vals.isin([0, 1]))
        df["amenity_count"] = vals.sum(axis=1, min_count=1)
    else:
        df["amenity_count"] = np.nan

    if not present_any:
        # Explicit: this source does not report amenities. Downstream must see
        # NaN ("unknown"), never 0 ("has none") — they are different claims.
        for group in AMENITY_GROUPS:
            df[f"amenity_{group}_score"] = np.nan


def _infer_furnishing_from_flags(raw: pd.DataFrame) -> pd.Series | None:
    """Derive a furnishing level from in-unit white-goods flags."""
    cols = [f for f in AMENITY_FURNISHING_FLAGS if f in raw.columns]
    if not cols:
        return None
    vals = raw[cols].apply(pd.to_numeric, errors="coerce")
    vals = vals.where(vals.isin([0, 1]))
    share = vals.mean(axis=1)
    return pd.cut(
        share,
        bins=[-0.01, 0.05, 0.40, 1.01],
        labels=["Unfurnished", "Semi-Furnished", "Fully Furnished"],
    ).astype("object")


# --------------------------------------------------------------------------
# Adapter: metro_6city
# --------------------------------------------------------------------------

def _adapt_metro_6city(ledger: DropLedger) -> pd.DataFrame:
    """
    Six per-city CSVs: Price, Area, Location, No. of Bedrooms, Resale,
    plus 35 binary amenity flags.

    No coordinates, no area basis, no date. Area is treated as super-built-up
    (the portal default) and resolved to carpet downstream; locality is
    resolved by the gazetteer.
    """
    src_dir = RAW_DIR / "metro_6city"
    if not src_dir.exists():
        return _blank_canonical(0)

    frames: list[pd.DataFrame] = []
    for path in sorted(src_dir.glob("*.csv")):
        city = path.stem
        raw = pd.read_csv(path)
        raw["__city"] = city
        frames.append(raw)
    if not frames:
        return _blank_canonical(0)

    raw = pd.concat(frames, ignore_index=True)

    before = len(raw)
    # reset_index is load-bearing: drop_duplicates keeps the ORIGINAL index,
    # and every assignment below aligns a Series against the canonical frame's
    # RangeIndex. Without it, gaps in the index silently become NaN rows.
    raw = raw.drop_duplicates().reset_index(drop=True)
    ledger.record("metro_6city: exact duplicate row at source",
                  before - len(raw))

    df = _blank_canonical(len(raw))
    df["source_key"] = "metro_6city"
    df["evidence_tier"] = EvidenceTier.LISTING.value
    df["source_url"] = SOURCES["metro_6city"].url

    df["city"] = raw["__city"].astype(str)
    df["state"] = raw["__city"].map({
        "Mumbai": "Maharashtra", "Delhi": "Delhi",
        "Bangalore": "Karnataka", "Hyderabad": "Telangana",
        "Chennai": "Tamil Nadu", "Kolkata": "West Bengal",
    })
    df["locality"] = raw["Location"].astype(str).str.strip()
    df["locality_norm"] = df["locality"].map(normalise_locality)
    df["geo_precision"] = GeoPrecision.UNKNOWN.value   # gazetteer fills this

    df["property_class"] = PropertyClass.RESIDENTIAL_APARTMENT.value
    df["bedrooms"] = pd.to_numeric(raw["No. of Bedrooms"], errors="coerce")
    df["area_reported"] = pd.to_numeric(raw["Area"], errors="coerce")
    df["area_basis"] = AreaBasis.SUPER_BUILT_UP.value

    resale = pd.to_numeric(raw.get("Resale"), errors="coerce")
    df["is_resale"] = resale.map({1: True, 0: False})
    # Resale implies an existing building; new-build implies not yet ready.
    df["is_ready"] = df["is_resale"]

    parking = pd.to_numeric(raw.get("CarParking"), errors="coerce")
    df["parking_count"] = parking.where(parking.isin([0, 1]))

    furn = _infer_furnishing_from_flags(raw)
    if furn is not None:
        df["furnishing"] = furn

    _score_amenities(df, raw)

    df["price_inr"] = pd.to_numeric(raw["Price"], errors="coerce")
    df["price_basis"] = PriceBasis.LISTING_ASK.value
    df["listing_epoch"] = "2021-Q1"   # scrape epoch of this corpus lineage

    df["record_id"] = [
        _record_id("metro_6city", c, l, a, p, b)
        for c, l, a, p, b in zip(df["city"], df["locality"],
                                 df["area_reported"], df["price_inr"],
                                 df["bedrooms"])
    ]
    return df


# --------------------------------------------------------------------------
# Adapter: magicbricks_geo
# --------------------------------------------------------------------------

_MB_TYPE_MAP = {
    "Flat": PropertyClass.RESIDENTIAL_APARTMENT,
    "Villa": PropertyClass.RESIDENTIAL_VILLA,
    "House": PropertyClass.RESIDENTIAL_INDEPENDENT_HOUSE,
    "Studio Apartment": PropertyClass.RESIDENTIAL_STUDIO,
}


def _adapt_magicbricks_geo(ledger: DropLedger) -> pd.DataFrame:
    """
    Pan-India extract that carries real coordinates, property type, furnishing
    and construction status. Small (2k rows) but geographically broad, and it
    is what lets us MEASURE the gazetteer's geocoding error.
    """
    path = RAW_DIR / "magicbricks_geo.csv"
    if not path.exists():
        return _blank_canonical(0)

    raw = pd.read_csv(path)
    before = len(raw)
    raw = raw.drop_duplicates(subset=["Property Id"]).reset_index(drop=True)
    ledger.record("magicbricks_geo: duplicate Property Id", before - len(raw))

    df = _blank_canonical(len(raw))
    df["source_key"] = "magicbricks_geo"
    df["evidence_tier"] = EvidenceTier.LISTING.value
    df["source_url"] = raw["URL"].astype(str)

    df["city"] = raw["City"].astype(str).str.replace("-", " ", regex=False)
    df["state"] = raw["State/Territory"].astype(str)
    df["locality"] = raw["Address"].astype(str).str.strip()
    df["locality_norm"] = df["locality"].map(normalise_locality)
    df["society"] = raw["Society Name"].astype(str)

    lat = pd.to_numeric(raw["Latitude"], errors="coerce")
    lng = pd.to_numeric(raw["Longitude"], errors="coerce")
    df["lat"] = lat
    df["lng"] = lng
    # Coordinates are society/project centroids, not rooftops.
    df["geo_precision"] = np.where(
        lat.notna() & lng.notna(),
        GeoPrecision.SOCIETY.value,
        GeoPrecision.UNKNOWN.value,
    )

    df["property_class"] = (
        raw["Property Type"].map(_MB_TYPE_MAP)
        .map(lambda v: v.value if isinstance(v, PropertyClass) else
             PropertyClass.UNKNOWN.value)
    )
    df["bedrooms"] = pd.to_numeric(raw["Bedrooms"], errors="coerce")
    df["bathrooms"] = pd.to_numeric(raw["Bathroom"], errors="coerce")
    df["parking_count"] = pd.to_numeric(raw["Parking"], errors="coerce")

    df["area_reported"] = pd.to_numeric(raw["Area(sqft)"], errors="coerce")
    df["area_basis"] = AreaBasis.SUPER_BUILT_UP.value

    df["furnishing"] = raw["Furnishing"].astype(str).replace(
        {"Furnished": "Fully Furnished"}
    )
    df["is_resale"] = raw["Transaction"].astype(str).eq("Resale")
    df["is_ready"] = raw["Status"].astype(str).eq("Ready to Move")

    _score_amenities(df, raw)      # source has none -> NaN, correctly

    df["price_inr"] = pd.to_numeric(raw["Price"], errors="coerce")
    df["price_basis"] = PriceBasis.LISTING_ASK.value
    df["listing_epoch"] = "2023-Q1"

    df["record_id"] = [
        _record_id("magicbricks_geo", pid)
        for pid in raw["Property Id"].astype(str)
    ]
    return df


# --------------------------------------------------------------------------
# Adapter: bengaluru_detail
# --------------------------------------------------------------------------

_BLR_BASIS_MAP = {
    "Super built-up  Area": AreaBasis.SUPER_BUILT_UP,
    "Built-up  Area": AreaBasis.BUILT_UP,
    "Carpet  Area": AreaBasis.CARPET,
    "Plot  Area": AreaBasis.PLOT,
}

_BHK_RE = re.compile(r"(\d+)")


def _adapt_bengaluru_detail(ledger: DropLedger) -> pd.DataFrame:
    """
    The only source that states its area basis per row, which makes it uniquely
    valuable: it lets us measure the super-built-up to carpet ratio instead of
    assuming it. Plot rows are kept here (tagged PLOT) purely so that the ratio
    measurement can exclude them explicitly.
    """
    path = RAW_DIR / "bengaluru_detail.csv"
    if not path.exists():
        return _blank_canonical(0)

    raw = pd.read_csv(path)
    before = len(raw)
    raw = raw.drop_duplicates().reset_index(drop=True)
    ledger.record("bengaluru_detail: exact duplicate row", before - len(raw))

    df = _blank_canonical(len(raw))
    df["source_key"] = "bengaluru_detail"
    df["evidence_tier"] = EvidenceTier.LISTING.value
    df["source_url"] = SOURCES["bengaluru_detail"].url

    df["city"] = "Bangalore"
    df["state"] = "Karnataka"
    df["locality"] = raw["location"].astype(str).str.strip()
    df["locality_norm"] = df["locality"].map(normalise_locality)
    df["society"] = raw["society"].astype(str)
    df["geo_precision"] = GeoPrecision.UNKNOWN.value

    basis = raw["area_type"].map(_BLR_BASIS_MAP)
    df["area_basis"] = basis.map(
        lambda v: v.value if isinstance(v, AreaBasis) else AreaBasis.UNKNOWN.value
    )
    df["property_class"] = np.where(
        basis.eq(AreaBasis.PLOT),
        PropertyClass.RESIDENTIAL_PLOT.value,
        PropertyClass.RESIDENTIAL_APARTMENT.value,
    )

    df["area_reported"] = raw["total_sqft"].map(_parse_numeric_or_range)
    df["bedrooms"] = (
        raw["size"].astype(str).str.extract(_BHK_RE, expand=False)
        .pipe(pd.to_numeric, errors="coerce")
    )
    df["bathrooms"] = pd.to_numeric(raw["bath"], errors="coerce")
    df["is_ready"] = raw["availability"].astype(str).eq("Ready To Move")

    _score_amenities(df, raw)

    # price is quoted in lakhs in this source
    df["price_inr"] = pd.to_numeric(raw["price"], errors="coerce") * 100_000.0
    df["price_basis"] = PriceBasis.LISTING_ASK.value
    df["listing_epoch"] = "2017-Q4"

    df["record_id"] = [
        _record_id("bengaluru_detail", l, s, a, p)
        for l, s, a, p in zip(df["locality"], df["society"],
                              df["area_reported"], df["price_inr"])
    ]
    return df


ADAPTERS: dict[str, Callable[[DropLedger], pd.DataFrame]] = {
    "metro_6city": _adapt_metro_6city,
    "magicbricks_geo": _adapt_magicbricks_geo,
    "bengaluru_detail": _adapt_bengaluru_detail,
}


# --------------------------------------------------------------------------
# Area-basis calibration (measured, not assumed)
# --------------------------------------------------------------------------

def measure_area_factors(df: pd.DataFrame) -> dict[str, Any]:
    """
    Try to MEASURE area-basis -> carpet conversion factors, and refuse the
    estimate when the data cannot support it.

    Method (paired): restrict to Bengaluru, which is the only source stating a
    per-row area basis. Within each locality, compare the median
    price-per-reported-sqft of carpet-quoted stock against super-built-up and
    built-up stock. Pairing within locality removes the location effect, which
    otherwise dwarfs the loading factor. The ratio of those medians estimates
    the conversion factor, because quoting a smaller denominator (carpet)
    mechanically raises price per unit area for the same asset.

    Two acceptance gates, both of which the current data FAILS:

      1. Sample adequacy: at least `MIN_PAIRED_LOCALITIES` localities holding
         at least two carpet-quoted rows each.
      2. Physical consistency: super-built-up area contains built-up area
         contains carpet area, so the factors must satisfy
         f(super_built_up) >= f(built_up) >= 1.0. An estimate that inverts this
         ordering is measuring a confound, not a loading factor.

    When a gate fails we fall back to the documented prior and say so loudly.
    This is deliberate: 86 carpet-quoted rows from a 2017 Bengaluru scrape,
    concentrated in ready-to-move premium stock, are not grounds to overturn
    the 1.25-1.40 loading factor that RERA disclosure norms and published
    builder filings consistently show.

    Why this matters less than it appears
    ------------------------------------
    All three corpora quote on the SAME basis (super-built-up, the portal
    default). A conversion factor applied uniformly is therefore a constant
    multiplier on price-per-carpet-sqft: it shifts the absolute level but
    changes no relative valuation and no accuracy metric. It only bites when
    comparing against an external carpet-denominated benchmark such as the IGR
    circle rate. The model is accordingly trained on price per REPORTED sqft,
    and the carpet conversion is applied at the presentation boundary where it
    is visible, versioned and overridable.
    """
    MIN_PAIRED_LOCALITIES = 20
    MIN_CARPET_PER_LOCALITY = 2

    prior = {k.value: v for k, v in AREA_TO_CARPET_FACTOR_PRIOR.items()}
    out: dict[str, Any] = {
        "method": "paired within-locality median price-per-reported-sqft ratio "
                  "(carpet-quoted vs other bases), Bengaluru",
        "prior": prior,
        "gates": {
            "min_paired_localities": MIN_PAIRED_LOCALITIES,
            "min_carpet_rows_per_locality": MIN_CARPET_PER_LOCALITY,
            "physical_ordering": "f(super_built_up) >= f(built_up) >= 1.0",
        },
        "accepted": False,
        "factors": dict(prior),
    }

    blr = df[(df["source_key"] == "bengaluru_detail")
             & df["price_inr"].notna()
             & df["area_reported"].gt(0)].copy()
    if blr.empty:
        out["decision"] = "bengaluru_detail unavailable; using documented prior"
        return out

    blr["pps_reported"] = blr["price_inr"] / blr["area_reported"]
    blr = blr[blr["pps_reported"].between(500, 60_000)]

    carpet = blr[blr["area_basis"] == AreaBasis.CARPET.value]
    out["carpet_rows_available"] = int(len(carpet))

    estimates: dict[str, dict[str, Any]] = {}
    for basis in (AreaBasis.SUPER_BUILT_UP, AreaBasis.BUILT_UP):
        other = blr[blr["area_basis"] == basis.value]
        ratios: list[float] = []
        for loc, c_grp in carpet.groupby("locality_norm"):
            if len(c_grp) < MIN_CARPET_PER_LOCALITY:
                continue
            o_grp = other[other["locality_norm"] == loc]
            if o_grp.empty:
                continue
            o_med = float(o_grp["pps_reported"].median())
            if o_med > 0:
                ratios.append(float(c_grp["pps_reported"].median()) / o_med)
        estimates[basis.value] = {
            "paired_localities": len(ratios),
            "median_ratio": round(float(np.median(ratios)), 4) if ratios else None,
            "iqr": (
                [round(float(np.percentile(ratios, 25)), 4),
                 round(float(np.percentile(ratios, 75)), 4)]
                if len(ratios) >= 4 else None
            ),
        }
    out["paired_estimates"] = estimates

    sbu = estimates[AreaBasis.SUPER_BUILT_UP.value]
    bu = estimates[AreaBasis.BUILT_UP.value]

    reasons: list[str] = []
    if (sbu["paired_localities"] < MIN_PAIRED_LOCALITIES
            or bu["paired_localities"] < MIN_PAIRED_LOCALITIES):
        reasons.append(
            f"sample inadequate: {sbu['paired_localities']} / "
            f"{bu['paired_localities']} paired localities, "
            f"need {MIN_PAIRED_LOCALITIES}"
        )
    if sbu["median_ratio"] is None or bu["median_ratio"] is None:
        reasons.append("no paired estimate computable")
    elif not (sbu["median_ratio"] >= bu["median_ratio"] >= 1.0):
        reasons.append(
            f"physical ordering violated: super_built_up="
            f"{sbu['median_ratio']} < built_up={bu['median_ratio']} — "
            "the estimate is tracking a confound (carpet-quoted stock here is "
            "disproportionately ready-to-move premium inventory), not loading"
        )

    if reasons:
        out["accepted"] = False
        out["rejection_reasons"] = reasons
        out["decision"] = (
            "MEASUREMENT REJECTED — using documented prior "
            f"(super_built_up={prior[AreaBasis.SUPER_BUILT_UP.value]}). "
            "Reported above for transparency."
        )
        return out

    out["accepted"] = True
    out["decision"] = "measurement accepted; overrides prior"
    out["factors"][AreaBasis.SUPER_BUILT_UP.value] = sbu["median_ratio"]
    out["factors"][AreaBasis.BUILT_UP.value] = bu["median_ratio"]
    out["factors"][AreaBasis.UNKNOWN.value] = sbu["median_ratio"]
    return out


# --------------------------------------------------------------------------
# The pipeline
# --------------------------------------------------------------------------

def build_corpus(
    *,
    fetch_if_missing: bool = True,
    drop_plots: bool = True,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """
    Run every adapter, normalise areas, enforce plausibility, dedupe across
    sources, and return (corpus, build_report).

    The build report is written to artifacts/ and surfaced by the API, so the
    exact composition of the training corpus is inspectable from the UI.
    """
    verify_manifest()
    ledger = DropLedger()

    missing = [
        key for key, items in DOWNLOADS.items()
        if not all((RAW_DIR / rel).exists() for _, rel in items)
    ]
    fetch_report: dict[str, Any] | None = None
    if missing and fetch_if_missing:
        fetch_report = fetch_all()

    # --- adapt ---
    parts: list[pd.DataFrame] = []
    per_source_raw: dict[str, int] = {}
    for key, adapt in ADAPTERS.items():
        part = adapt(ledger)
        per_source_raw[key] = len(part)
        if len(part):
            parts.append(part)

    if not parts:
        raise RuntimeError(
            "No source data found. Run: python -m atlas.data.ingest --fetch"
        )

    df = pd.concat(parts, ignore_index=True)
    df = df.reindex(columns=list(CANONICAL_COLUMNS))

    _coerce_numeric(df, [
        "bedrooms", "bathrooms", "area_reported", "carpet_sqft", "floor",
        "total_floors", "age_years", "parking_count", "amenity_count",
        "amenity_luxury_score", "amenity_security_score",
        "amenity_lifestyle_score", "amenity_convenience_score",
        "price_inr", "lat", "lng",
    ])

    # --- area normalisation (measured factors) ---
    area_cal = measure_area_factors(df)
    factors = area_cal["factors"]
    df["carpet_sqft"] = df["area_reported"] / df["area_basis"].map(
        lambda b: float(factors.get(b, factors.get(AreaBasis.UNKNOWN.value, 1.35)))
    )

    # --- plots are land, not dwellings: different pricing logic entirely ---
    if drop_plots:
        mask = df["property_class"] == PropertyClass.RESIDENTIAL_PLOT.value
        ledger.record("land plot (not a dwelling; excluded from the "
                      "dwelling model)", int(mask.sum()), df[mask])
        df = df[~mask]

    # --- derived price ---
    # Two denominators, deliberately. The model learns on the REPORTED basis,
    # which is consistent across all three corpora, so the carpet conversion
    # (a declared assumption, see measure_area_factors) cannot leak into
    # training or into any accuracy metric. The carpet figure exists for
    # presentation and for comparison against carpet-denominated statutory
    # rates, where the assumption is stated at the point of use.
    df["price_per_reported_sqft"] = df["price_inr"] / df["area_reported"]
    df["price_per_carpet_sqft"] = df["price_inr"] / df["carpet_sqft"]

    # --- required fields ---
    for col in REQUIRED_FOR_TRAINING:
        mask = df[col].isna() | (df[col].astype(str).str.strip() == "")
        ledger.record(f"missing required field: {col}", int(mask.sum()),
                      df[mask])
        df = df[~mask]

    # --- plausibility gate ---
    for col, (lo, hi) in PLAUSIBILITY_BOUNDS.items():
        if col not in df.columns:
            continue
        vals = pd.to_numeric(df[col], errors="coerce")
        # Only judge rows that HAVE a value; missing is handled elsewhere.
        mask = vals.notna() & ~vals.between(lo, hi)
        ledger.record(
            f"implausible {col} (outside [{lo:g}, {hi:g}])",
            int(mask.sum()), df[mask],
        )
        df = df[~mask]

    # --- cross-source duplicates ---
    # The same unit can appear in two corpora. Match on the tuple that
    # identifies a physical unit closely enough, at rounded precision.
    before = len(df)
    dedup_key = (
        df["city"].astype(str).str.casefold() + "|"
        + df["locality_norm"].astype(str) + "|"
        + df["bedrooms"].round(0).astype("Int64").astype(str) + "|"
        + (df["carpet_sqft"] / 10).round(0).astype("Int64").astype(str) + "|"
        + (df["price_inr"] / 100_000).round(1).astype(str)
    )
    df = df.assign(__k=dedup_key).drop_duplicates(subset="__k").drop(columns="__k")
    ledger.record("cross-source duplicate unit", before - len(df))

    df = df.reset_index(drop=True)

    # --- local robust outlier removal ---
    #
    # A probe on near-identical listings (same locality, same bedrooms, area
    # within 5%) found a MEDIAN price disagreement of 70.9% and a p90 of 621%.
    # A six-fold gap between two listings of the same thing in the same
    # neighbourhood is bad data, not market dispersion. Training on it teaches
    # the model that such prices occur; scoring against it measures the
    # model's ability to reproduce typos.
    noise_before = noise_probe(df)
    outlier_policy = OutlierPolicy(max_log_deviation=1.45)
    flags, outlier_report = detect_local_outliers(df, policy=outlier_policy)
    ledger.record(
        "price inconsistent with local peers (robust median/MAD rule)",
        int(flags.sum()), df[flags],
    )
    df = df[~flags].reset_index(drop=True)
    noise_after = noise_probe(df)

    outlier_report["noise_probe_before"] = noise_before
    outlier_report["noise_probe_after"] = noise_after
    outlier_report["threshold_rationale"] = (
        "4.3x a peer group's median rate. Chosen conservatively from a "
        "threshold sweep: it removes 5.0% of rows and cuts the implied MdAPE "
        "noise floor from 36.4% to 26.9%, while still retaining genuine "
        "premium stock priced up to ~4x its locality median."
    )
    outlier_report["known_limitation_price_band_imbalance"] = (
        "Removal is roughly 9x heavier in the outer price quartiles than the "
        "middle, at EVERY threshold tested, so the imbalance is structural "
        "rather than a tuning artifact: data errors produce extreme prices, "
        "which land in the outer quartiles by construction. The risk that "
        "some genuine luxury or distressed stock is removed with the errors "
        "is real and not fully eliminated. Per-quartile accuracy is reported "
        "in the model card's `slices` section so the effect is visible rather "
        "than assumed away."
    )

    # --- report ---
    report: dict[str, Any] = {
        "built_at": pd.Timestamp.utcnow().isoformat(),
        "rows_final": int(len(df)),
        "rows_per_source_raw": per_source_raw,
        "rows_per_source_final": (
            df.groupby("source_key").size().to_dict() if len(df) else {}
        ),
        "rows_per_city": (
            df.groupby("city").size().sort_values(ascending=False).to_dict()
            if len(df) else {}
        ),
        "rows_per_state": (
            df.groupby("state").size().sort_values(ascending=False).to_dict()
            if len(df) else {}
        ),
        "unique_localities": int(df["locality_norm"].nunique()) if len(df) else 0,
        "rows_with_coordinates": int(df["lat"].notna().sum()) if len(df) else 0,
        "evidence_tier_mix": (
            df.groupby("evidence_tier").size().to_dict() if len(df) else {}
        ),
        "area_calibration": area_cal,
        "outlier_filter": outlier_report,
        "drops": ledger.to_dict(),
        "raw_file_hashes": {
            str(p.relative_to(RAW_DIR)): _sha256_file(p)
            for p in sorted(RAW_DIR.rglob("*.csv"))
        },
    }
    if fetch_report is not None:
        report["fetch"] = fetch_report

    if len(df):
        pps = df["price_per_carpet_sqft"]
        report["price_per_carpet_sqft"] = {
            "p01": round(float(pps.quantile(0.01)), 1),
            "p25": round(float(pps.quantile(0.25)), 1),
            "median": round(float(pps.median()), 1),
            "p75": round(float(pps.quantile(0.75)), 1),
            "p99": round(float(pps.quantile(0.99)), 1),
        }

    return df, report


def save_corpus(df: pd.DataFrame, report: dict[str, Any]) -> dict[str, Path]:
    """Persist the corpus and its build report."""
    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    corpus_path = PROCESSED_DIR / "corpus.parquet"
    try:
        df.to_parquet(corpus_path, index=False)
    except Exception:                       # pyarrow absent
        corpus_path = PROCESSED_DIR / "corpus.csv"
        df.to_csv(corpus_path, index=False)
    report_path = ARTIFACT_DIR / "build_report.json"
    report_path.write_text(json.dumps(report, indent=2, default=str),
                           encoding="utf-8")
    return {"corpus": corpus_path, "report": report_path}


def load_corpus() -> pd.DataFrame:
    for name in ("corpus.parquet", "corpus.csv"):
        p = PROCESSED_DIR / name
        if p.exists():
            return (pd.read_parquet(p) if p.suffix == ".parquet"
                    else pd.read_csv(p))
    raise FileNotFoundError(
        "No corpus built. Run: python -m atlas.data.ingest --build"
    )


def _main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="A.T.L.A.S. data ingestion")
    ap.add_argument("--fetch", action="store_true", help="download raw sources")
    ap.add_argument("--force", action="store_true", help="re-download")
    ap.add_argument("--build", action="store_true", help="build the corpus")
    args = ap.parse_args()

    if args.fetch or args.force:
        rep = fetch_all(force=args.force)
        print(json.dumps(rep, indent=2)[:4000])

    if args.build or not args.fetch:
        df, report = build_corpus()
        paths = save_corpus(df, report)
        print(f"\nCorpus rows      : {report['rows_final']:,}")
        print(f"Unique localities: {report['unique_localities']:,}")
        print(f"With coordinates : {report['rows_with_coordinates']:,}")
        print(f"Dropped          : {report['drops']['total_dropped']:,}")
        print("\nPer source:")
        for k, v in report["rows_per_source_final"].items():
            print(f"  {k:20s} {v:>7,}")
        print("\nTop drop reasons:")
        for k, v in list(report["drops"]["by_reason"].items())[:10]:
            print(f"  {v:>7,}  {k}")
        print(f"\nArea factors: {report['area_calibration']['factors']}")
        print(f"\nWritten: {paths['corpus']}")
        print(f"Report : {paths['report']}")


if __name__ == "__main__":
    _main()
