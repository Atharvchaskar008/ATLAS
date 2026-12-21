"""
A.T.L.A.S. — GeoNames bulk gazetteer loader.

Why not Overpass for this
-------------------------
The first implementation resolved locality names through the Overpass API, one
bounding-box query per city. In practice that path is not dependable: the main
instance rejects Python's default User-Agent with HTTP 406, then rate-limits
and times out under repeated use, and two public mirrors were serving a
server-side database fault (`open64: 2 No such file or directory
/opt/osm/db//osm3s_osm_base`). Building a required artifact on a live free
service that can be down at submission time is a bad trade.

GeoNames publishes exactly the thing we need as a single bulk file: every
populated place in India with coordinates, administrative hierarchy,
population and alternate names. One 15 MB download, 660,068 rows, no rate
limit, no per-query latency, and CC BY 4.0 so attribution is the only
obligation. It is also simply better data for this task — a purpose-built
gazetteer rather than a general map database queried sideways.

It additionally carries two POI classes that matter more than any other for
Indian residential value:

    S.RSTN   8,486 railway stations
    S.AIRP     202 airports

Rail proximity is the dominant transit premium in Indian metros, so this
covers the most important geospatial feature without depending on Overpass at
all. Overpass remains an optional enrichment for schools, hospitals, malls and
parks; when it is unavailable those features are reported as unknown rather
than fabricated.

File format (tab-separated, no header), per the GeoNames readme:
    0 geonameid      1 name           2 asciiname      3 alternatenames
    4 latitude       5 longitude      6 feature_class  7 feature_code
    8 country_code   9 cc2           10 admin1_code   11 admin2_code
   12 admin3_code   13 admin4_code   14 population    15 elevation
   16 dem           17 timezone      18 modification_date
"""

from __future__ import annotations

import io
import json
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import numpy as np
import pandas as pd

from .schema import normalise_locality

_HERE = Path(__file__).resolve()
RAW_DIR = _HERE.parents[3] / "data" / "raw"
CACHE_DIR = _HERE.parents[3] / "data" / "processed" / "geonames"
RAW_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)

GEONAMES_URL = "https://download.geonames.org/export/dump/IN.zip"
GEONAMES_ZIP = RAW_DIR / "geonames_IN.zip"
PLACES_PARQUET = CACHE_DIR / "places.parquet"
PLACES_CSV = CACHE_DIR / "places.csv"
POI_PARQUET = CACHE_DIR / "geonames_poi.parquet"
POI_CSV = CACHE_DIR / "geonames_poi.csv"

COLUMNS = [
    "geonameid", "name", "asciiname", "alternatenames", "lat", "lng",
    "feature_class", "feature_code", "country_code", "cc2",
    "admin1_code", "admin2_code", "admin3_code", "admin4_code",
    "population", "elevation", "dem", "timezone", "modification_date",
]

#: Feature codes that represent something a property listing would call a
#: locality. PPLX ("section of populated place") is the closest match to an
#: urban neighbourhood; PPL and its administrative variants cover the rest.
PLACE_CODES: frozenset[str] = frozenset({
    "PPL",    # populated place
    "PPLX",   # section of populated place  <- urban locality
    "PPLA",   # seat of a first-order admin division
    "PPLA2", "PPLA3", "PPLA4",
    "PPLC",   # national capital
    "PPLL",   # populated locality
    "PPLS",   # populated places
})

#: Non-place features worth keeping as POIs.
POI_CODES: dict[str, str] = {
    "RSTN": "rail",
    "AIRP": "airport",
    "HTL": "hotel",
    "TMPL": "temple",
}

#: GeoNames admin1 -> state name. Loaded from GeoNames' own
#: admin1CodesASCII.txt rather than hardcoded.
#:
#: The first version of this file hardcoded a guessed mapping and it was wrong
#: in a way that was easy to miss: Kolkata resolved to Tripura, Chennai to
#: Rajasthan, Bhopal to Goa. Nothing downstream depended on the state field, so
#: nothing broke loudly — which is exactly why it is worth loading the
#: authoritative file instead of trusting a plausible-looking table.
ADMIN1_FILE = RAW_DIR / "geonames_admin1.txt"
ADMIN1_URL = "https://download.geonames.org/export/dump/admin1CodesASCII.txt"


def load_admin1_map(force: bool = False) -> dict[str, str]:
    """Fetch and parse GeoNames' authoritative admin1 code table for India."""
    if force or not ADMIN1_FILE.exists():
        req = urllib.request.Request(
            ADMIN1_URL, headers={"User-Agent": "ATLAS-AVM/3.0", "Accept": "*/*"}
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            ADMIN1_FILE.write_bytes(resp.read())

    out: dict[str, str] = {}
    for line in ADMIN1_FILE.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) < 2 or not parts[0].startswith("IN."):
            continue
        out[parts[0].split(".", 1)[1]] = parts[1]
    return out


# --------------------------------------------------------------------------
# Download / parse
# --------------------------------------------------------------------------

def download(force: bool = False, timeout: int = 300) -> Path:
    """Fetch the GeoNames India dump once and cache it on disk."""
    if GEONAMES_ZIP.exists() and not force:
        return GEONAMES_ZIP
    req = urllib.request.Request(
        GEONAMES_URL,
        headers={"User-Agent": "ATLAS-AVM/3.0", "Accept": "*/*"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        blob = resp.read()
    GEONAMES_ZIP.write_bytes(blob)
    return GEONAMES_ZIP


def _read_raw(path: Path) -> pd.DataFrame:
    with zipfile.ZipFile(path) as zf:
        member = next(n for n in zf.namelist() if n.upper().endswith("IN.TXT"))
        with zf.open(member) as fh:
            return pd.read_csv(
                io.TextIOWrapper(fh, encoding="utf-8"),
                sep="\t", header=None, names=COLUMNS,
                dtype={
                    "admin1_code": "string", "admin2_code": "string",
                    "alternatenames": "string", "name": "string",
                    "asciiname": "string", "feature_class": "string",
                    "feature_code": "string",
                },
                quoting=3,              # QUOTE_NONE — names contain bare quotes
                na_values=[], keep_default_na=False,
                low_memory=False,
            )


def build_tables(force: bool = False) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Parse the dump into a places table and a POI table, both cached.

    Returns (places, pois).
    """
    if not force:
        places = _load_cached(PLACES_PARQUET, PLACES_CSV)
        pois = _load_cached(POI_PARQUET, POI_CSV)
        if places is not None and pois is not None:
            return places, pois

    raw = _read_raw(download(force=force))
    raw["lat"] = pd.to_numeric(raw["lat"], errors="coerce")
    raw["lng"] = pd.to_numeric(raw["lng"], errors="coerce")
    raw["population"] = pd.to_numeric(raw["population"], errors="coerce").fillna(0)
    raw = raw[raw["lat"].notna() & raw["lng"].notna()]

    # --- places ---
    places = raw[
        (raw["feature_class"] == "P")
        & raw["feature_code"].isin(PLACE_CODES)
    ].copy()
    places["name_norm"] = places["name"].map(normalise_locality)
    # Normalise to a zero-padded string first. Round-tripping through CSV turns
    # "16" into 16.0, after which a string-keyed lookup silently returns null
    # for every row.
    admin1_map = load_admin1_map()
    places["admin1_code"] = (
        places["admin1_code"].astype(str).str.replace(r"\.0$", "", regex=True)
        .str.strip().str.zfill(2)
    )
    places["state"] = places["admin1_code"].map(admin1_map)
    places = places[[
        "geonameid", "name", "name_norm", "alternatenames", "lat", "lng",
        "feature_code", "admin1_code", "admin2_code", "state", "population",
    ]].reset_index(drop=True)

    # --- POIs ---
    pois = raw[
        (raw["feature_class"] == "S")
        & raw["feature_code"].isin(POI_CODES)
    ].copy()
    pois["poi_group"] = pois["feature_code"].map(POI_CODES)
    pois = pois[[
        "geonameid", "name", "lat", "lng", "poi_group", "admin1_code",
    ]].reset_index(drop=True)

    _save_cached(places, PLACES_PARQUET, PLACES_CSV)
    _save_cached(pois, POI_PARQUET, POI_CSV)
    return places, pois


def _load_cached(parquet: Path, csv: Path) -> pd.DataFrame | None:
    if parquet.exists():
        try:
            return pd.read_parquet(parquet)
        except Exception:                           # noqa: BLE001
            pass
    if csv.exists():
        return pd.read_csv(csv, keep_default_na=False, na_values=[""])
    return None


def _save_cached(df: pd.DataFrame, parquet: Path, csv: Path) -> None:
    try:
        df.to_parquet(parquet, index=False)
    except Exception:                               # noqa: BLE001
        df.to_csv(csv, index=False)


# --------------------------------------------------------------------------
# Alternate-name expansion
# --------------------------------------------------------------------------

def expand_alternates(places: pd.DataFrame, *, max_per_place: int = 12
                      ) -> pd.DataFrame:
    """
    Explode `alternatenames` into extra lookup rows that share a place's point.

    This is what handles transliteration drift, which is pervasive in Indian
    place names: Bhoganhalli / Bhoganahalli, Bangalore / Bengaluru,
    Sambhajinagar / Aurangabad. Matching only on the primary name loses a
    meaningful share of localities for no good reason.

    Non-Latin scripts are skipped. Our corpus writes localities in Latin
    script, so Devanagari or Kannada variants would only inflate the index.
    """
    keep_cols = [
        "geonameid", "name", "name_norm", "lat", "lng",
        "feature_code", "admin1_code", "state", "population",
    ]
    keep_cols = [c for c in keep_cols if c in places.columns]

    base = places[keep_cols].copy()
    base["is_alternate"] = False

    if "alternatenames" not in places.columns:
        return base.reset_index(drop=True)

    rows: list[dict[str, Any]] = []
    for rec in places.itertuples(index=False):
        alts = getattr(rec, "alternatenames", "") or ""
        if not alts:
            continue
        for alt in str(alts).split(",")[:max_per_place]:
            alt = alt.strip()
            if len(alt) < 3 or not alt.isascii():
                continue
            nn = normalise_locality(alt)
            if not nn or nn == rec.name_norm:
                continue
            row = {c: getattr(rec, c, None) for c in keep_cols}
            row["name"] = alt
            row["name_norm"] = nn
            row["is_alternate"] = True
            rows.append(row)

    if not rows:
        return base.reset_index(drop=True)

    alt_df = pd.DataFrame(rows, columns=keep_cols + ["is_alternate"])
    return pd.concat([base, alt_df], ignore_index=True)


def summary(places: pd.DataFrame, pois: pd.DataFrame) -> dict[str, Any]:
    return {
        "source": "GeoNames India dump (IN.zip)",
        "url": GEONAMES_URL,
        "licence": "CC BY 4.0 — attribution required",
        "places": int(len(places)),
        "places_by_code": places["feature_code"].value_counts().to_dict(),
        "places_by_state": (
            places["state"].value_counts().head(12).to_dict()
        ),
        "pois": int(len(pois)),
        "pois_by_group": pois["poi_group"].value_counts().to_dict(),
    }


if __name__ == "__main__":
    pl, po = build_tables()
    print(json.dumps(summary(pl, po), indent=2, default=str))
