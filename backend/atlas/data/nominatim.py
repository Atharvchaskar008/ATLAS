"""
A.T.L.A.S. — Nominatim fallback for localities the bulk gazetteer misses.

The GeoNames dump resolves settlement names well but misses the colloquial,
developer-coined names that property portals actually use: "Electronic City
Phase II", "HSR Layout Sector 2", "Palm Beach Road", "Hiranandani Estate".
Those are real places people live in; they are simply not GeoNames settlements.

Nominatim handles exactly that class of name, because it searches the full OSM
database including named residential areas, roads and landuse polygons. It is
poor for bulk work — the usage policy caps it at one request per second — so it
is used as a targeted fallback, not a primary source.

Prioritisation is by CORPUS ROW COUNT, not alphabetically. The locality
distribution is steep: the top 500 names carry 78% of rows while 1,275 names
appear exactly once. Spending the request budget on the head of that
distribution buys most of the available coverage for a few minutes of wall
clock, and a single-row locality was never going to support a confident
valuation anyway.

Compliance with the Nominatim usage policy:
  * strictly serialised, >=1.1 s between requests
  * identifying User-Agent with contact repository
  * every response cached on disk so a name is fetched at most once, ever
  * bounded total requests per run
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from .schema import GeoPrecision, normalise_locality

_HERE = Path(__file__).resolve()
CACHE_DIR = _HERE.parents[3] / "data" / "processed" / "osm_cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
NOMINATIM_CACHE = CACHE_DIR / "nominatim.json"

ENDPOINT = "https://nominatim.openstreetmap.org/search"
USER_AGENT = (
    "ATLAS-AVM/3.0 (property valuation research; "
    "https://github.com/Atharvchaskar008/ATLAS)"
)

#: Nominatim's own rate limit is 1 req/s. We leave headroom.
MIN_INTERVAL_S = 1.15

#: India, generously. Anything outside is a mis-geocode and is discarded.
INDIA_BBOX = (6.0, 68.0, 37.5, 97.5)

#: OSM place types we accept, mapped to our precision ladder. A road or a
#: building is a tighter fix than a suburb; a city or state is useless to us.
_PRECISION_BY_CLASS: dict[str, str] = {
    "building": GeoPrecision.BUILDING.value,
    "residential": GeoPrecision.SOCIETY.value,
    "neighbourhood": GeoPrecision.LOCALITY.value,
    "suburb": GeoPrecision.LOCALITY.value,
    "quarter": GeoPrecision.LOCALITY.value,
    "village": GeoPrecision.LOCALITY.value,
    "hamlet": GeoPrecision.LOCALITY.value,
    "town": GeoPrecision.LOCALITY.value,
    "road": GeoPrecision.LOCALITY.value,
    "city": GeoPrecision.CITY.value,
    "state": GeoPrecision.UNKNOWN.value,
    "country": GeoPrecision.UNKNOWN.value,
}


def _load_cache() -> dict[str, Any]:
    if NOMINATIM_CACHE.exists():
        try:
            return json.loads(NOMINATIM_CACHE.read_text(encoding="utf-8"))
        except Exception:                               # noqa: BLE001
            return {}
    return {}


def _save_cache(cache: dict[str, Any]) -> None:
    NOMINATIM_CACHE.write_text(json.dumps(cache), encoding="utf-8")


def _query(locality: str, city: str, timeout: int = 30) -> dict[str, Any] | None:
    params = {
        "q": f"{locality}, {city}, India",
        "format": "jsonv2",
        "limit": "1",
        "countrycodes": "in",
        "addressdetails": "0",
    }
    url = f"{ENDPOINT}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "en",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")
    results = json.loads(body)
    if not results:
        return None
    r = results[0]
    lat, lng = float(r["lat"]), float(r["lon"])
    s, w, n, e = INDIA_BBOX
    if not (s <= lat <= n and w <= lng <= e):
        return None
    addr_type = str(r.get("addresstype") or r.get("type") or "")
    return {
        "lat": lat,
        "lng": lng,
        "display_name": r.get("display_name", ""),
        "addresstype": addr_type,
        "osm_class": r.get("category", r.get("class", "")),
        "importance": float(r.get("importance", 0.0) or 0.0),
        "precision": _PRECISION_BY_CLASS.get(
            addr_type, GeoPrecision.LOCALITY.value
        ),
    }


def resolve_batch(
    targets: Iterable[tuple[str, str]],
    *,
    max_requests: int = 400,
    verbose: bool = True,
) -> dict[str, dict[str, Any]]:
    """
    Geocode (locality, city) pairs, serially and politely.

    Already-cached pairs cost nothing, so re-running after a partial pass picks
    up where it left off. A failed lookup is cached as a negative result too —
    re-asking a name that OSM does not know wastes the budget for one it might.
    """
    cache = _load_cache()
    issued = 0
    hits = 0

    for locality, city in targets:
        key = f"{city}|{locality}"
        if key in cache:
            continue
        if issued >= max_requests:
            break
        try:
            res = _query(locality, city)
            cache[key] = res if res else {"miss": True}
            if res:
                hits += 1
        except Exception as exc:                        # noqa: BLE001
            cache[key] = {"error": str(exc)[:160]}
        issued += 1
        if verbose and issued % 25 == 0:
            print(f"  [nominatim] {issued} requests, {hits} resolved",
                  flush=True)
            _save_cache(cache)
        time.sleep(MIN_INTERVAL_S)

    _save_cache(cache)
    if verbose:
        print(f"  [nominatim] done: {issued} requests this run, "
              f"{hits} resolved, {len(cache)} cached total", flush=True)
    return cache


def priority_targets(
    corpus: pd.DataFrame,
    unresolved_keys: set[str],
    *,
    limit: int = 400,
    min_rows: int = 2,
) -> list[tuple[str, str]]:
    """
    Pick which unresolved localities are worth a request, heaviest first.

    `min_rows` skips singletons: a locality with one listing cannot support a
    credible valuation regardless of how precisely we place it, so the request
    is better spent elsewhere.
    """
    counts = (
        corpus.assign(
            _key=corpus["city"].astype(str) + "|"
                 + corpus["locality_norm"].astype(str)
        )
        .groupby(["_key", "city", "locality_norm"])
        .size()
        .reset_index(name="n")
    )
    counts = counts[
        counts["_key"].isin(unresolved_keys) & (counts["n"] >= min_rows)
    ].sort_values("n", ascending=False)

    return [
        (str(r.locality_norm), str(r.city))
        for r in counts.head(limit).itertuples(index=False)
    ]


def seed_from_corpus(corpus: pd.DataFrame, *, min_rows: int = 1
                     ) -> dict[str, dict[str, Any]]:
    """
    Derive locality points from rows that already carry real coordinates.

    `magicbricks_geo` supplies both a locality name and a true coordinate for
    ~1,800 rows. Taking the median coordinate per locality turns those into
    seed entries that are strictly better than any geocoder result, because
    they come from the listings themselves.

    Median rather than mean: a single mis-geocoded row in the source would drag
    a mean across the city, while the median ignores it.
    """
    have = corpus[
        corpus["lat"].notna() & corpus["lng"].notna()
        & corpus["locality_norm"].astype(str).str.len().gt(0)
    ]
    if have.empty:
        return {}

    grp = have.groupby([have["city"].astype(str),
                        have["locality_norm"].astype(str)])
    out: dict[str, dict[str, Any]] = {}
    for (city, loc), sub in grp:
        if len(sub) < min_rows:
            continue
        out[f"{city}|{loc}"] = {
            "lat": float(sub["lat"].median()),
            "lng": float(sub["lng"].median()),
            "precision": GeoPrecision.SOCIETY.value,
            "n_rows": int(len(sub)),
            "spread_km": _spread_km(sub),
            "source": "corpus_coordinates",
        }
    return out


def _spread_km(sub: pd.DataFrame) -> float:
    """
    Rough dispersion of a locality's own coordinates, in km.

    A large spread means the name covers a wide area (or the source geocoded it
    inconsistently), which is useful to surface rather than hide.
    """
    if len(sub) < 2:
        return 0.0
    lat_km = float(sub["lat"].std()) * 111.0
    lng_km = float(sub["lng"].std()) * 111.0 * 0.95
    return round((lat_km ** 2 + lng_km ** 2) ** 0.5, 3)
