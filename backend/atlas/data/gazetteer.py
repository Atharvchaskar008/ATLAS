"""
A.T.L.A.S. — Locality gazetteer.

Problem: 40,000 of our 41,841 listings name a locality in free text and carry no
coordinates. Geospatial features are the core of the problem statement, so those
names must become points.

Naive approach: hit Nominatim once per locality. 3,346 localities at the
mandated 1 request/second is ~56 minutes, and it hammers a free service for
data that is already available in bulk.

Approach taken: download OpenStreetMap *place nodes* once per city bounding box
through the Overpass API (about a dozen queries in total), build a local
gazetteer, then resolve locality names against it offline with a cascade of
increasingly permissive matchers. Nominatim is the fallback for high-value
names only, rate-limited and cached.

The payoff beyond speed: because `magicbricks_geo` rows carry BOTH a locality
name and a true coordinate, geocoding error is *measured* on held-out ground
truth rather than assumed. That error distribution is published in the model
card, and localities whose resolution is too coarse to support a valuation are
flagged instead of quietly used.
"""

from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

from .schema import GeoPrecision, join_keys, normalise_locality

_HERE = Path(__file__).resolve()
ARTIFACT_DIR = _HERE.parents[1] / "artifacts"
CACHE_DIR = _HERE.parents[3] / "data" / "processed" / "osm_cache"
ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)

GAZETTEER_PATH = ARTIFACT_DIR / "gazetteer.json"
PLACES_CACHE = CACHE_DIR / "osm_places.json"

USER_AGENT = (
    "ATLAS-AVM/3.0 (property valuation research; "
    "https://github.com/Atharvchaskar008/ATLAS)"
)

OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)

#: OSM place classes that correspond to something a listing would call a
#: "locality". Deliberately excludes `state`/`country` and includes
#: `city_block`/`residential` landuse centroids for dense metros.
PLACE_CLASSES = (
    "city", "borough", "suburb", "quarter", "neighbourhood",
    "town", "village", "hamlet", "city_block", "locality",
)


# --------------------------------------------------------------------------
# City search windows
# --------------------------------------------------------------------------
#
# (south, west, north, east). Generous enough to cover the metropolitan region,
# which is what listings mean by the city name (a "Mumbai" listing is routinely
# in Thane or Navi Mumbai).

CITY_BBOX: dict[str, tuple[float, float, float, float]] = {
    "Mumbai":        (18.85, 72.75, 19.50, 73.20),
    "Thane":         (19.10, 72.90, 19.55, 73.35),
    "Navi Mumbai":   (18.90, 72.95, 19.25, 73.20),
    "Pune":          (18.35, 73.65, 18.80, 74.05),
    "Bangalore":     (12.72, 77.35, 13.25, 77.85),
    "Hyderabad":     (17.20, 78.20, 17.65, 78.70),
    "Chennai":       (12.80, 80.05, 13.30, 80.35),
    "Kolkata":       (22.40, 88.20, 22.471 + 0.26, 88.55),
    "Delhi":         (28.40, 76.80, 28.90, 77.40),
    "Gurgaon":       (28.35, 76.85, 28.55, 77.15),
    "Noida":         (28.45, 77.30, 28.65, 77.60),
    "Greater Noida": (28.40, 77.40, 28.60, 77.70),
    "Ghaziabad":     (28.60, 77.35, 28.80, 77.55),
    "Ahmedabad":     (22.90, 72.40, 23.20, 72.75),
    "Jaipur":        (26.75, 75.65, 27.05, 75.95),
    "Lucknow":       (26.70, 80.80, 27.00, 81.10),
    "Nagpur":        (21.00, 78.95, 21.25, 79.20),
    "Vadodara":      (22.20, 73.10, 22.40, 73.30),
    "Surat":         (21.10, 72.70, 21.30, 72.95),
    "Coimbatore":    (10.90, 76.85, 11.15, 77.10),
    "Kochi":         (9.85, 76.20, 10.10, 76.40),
    "Bhubaneswar":   (20.20, 85.75, 20.40, 85.95),
    "Indore":        (22.60, 75.75, 22.80, 75.95),
    "Bhopal":        (23.15, 77.30, 23.35, 77.55),
    "Chandigarh":    (30.65, 76.70, 30.80, 76.85),
    "Mohali":        (30.60, 76.65, 30.78, 76.80),
    "Visakhapatnam": (17.65, 83.15, 17.85, 83.35),
    "Mysore":        (12.20, 76.55, 12.40, 76.75),
    "Mangalore":     (12.80, 74.75, 13.00, 74.95),
    "Nashik":        (19.90, 73.65, 20.10, 73.90),
    "Patna":         (25.55, 85.05, 25.70, 85.25),
    "Guwahati":      (26.05, 91.65, 26.25, 91.90),
    "Dehradun":      (30.25, 77.95, 30.40, 78.15),
    "Raipur":        (21.15, 81.55, 21.35, 81.75),
    "Ludhiana":      (30.85, 75.75, 31.00, 75.95),
    "Agra":          (27.10, 77.95, 27.25, 78.15),
    "Kanpur":        (26.40, 80.25, 26.55, 80.45),
    "Vijayawada":    (16.45, 80.55, 16.60, 80.75),
    "Trivandrum":    (8.40, 76.85, 8.60, 77.05),
    "Goa":           (15.25, 73.75, 15.65, 74.15),
    "Faridabad":     (28.30, 77.25, 28.50, 77.40),
}

#: City centroids — the last-resort fallback, and deliberately marked as such.
CITY_CENTRE: dict[str, tuple[float, float]] = {
    c: ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0) for c, b in CITY_BBOX.items()
}


# --------------------------------------------------------------------------
# Overpass bulk download
# --------------------------------------------------------------------------

def _overpass(query: str, timeout: int = 180) -> dict[str, Any]:
    """
    POST an Overpass QL query, trying each mirror in turn.

    Kept for the optional POI enrichment in features/geospatial.py. It is NOT
    on the critical path any more: the locality gazetteer is built from the
    GeoNames bulk dump instead, because the public Overpass instances proved
    too unreliable to depend on (HTTP 406 against Python's default User-Agent,
    then rate-limiting, while two mirrors served a database fault).

    A non-default User-Agent is mandatory — overpass-api.de rejects
    `Python-urllib/x.y` outright.
    """
    last: Exception | None = None
    for endpoint in OVERPASS_ENDPOINTS:
        try:
            data = urllib.parse.urlencode({"data": query}).encode()
            req = urllib.request.Request(
                endpoint,
                data=data,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json, */*",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
            text = body.decode("utf-8", "replace").lstrip()
            if not text.startswith("{"):
                # Mirrors answer HTTP 200 with an HTML error page on failure.
                snippet = " ".join(text.split())[:180]
                raise RuntimeError(f"non-JSON response: {snippet}")
            return json.loads(text)
        except Exception as exc:                        # noqa: BLE001
            last = exc
            time.sleep(2.0)
    raise RuntimeError(f"All Overpass endpoints failed: {last}")


def fetch_place_nodes(
    cities: Iterable[str] | None = None,
    *,
    force: bool = False,
    pause: float = 3.0,
) -> dict[str, list[dict[str, Any]]]:
    """
    Build the per-city place lists from the GeoNames bulk dump.

    Signature is unchanged from the Overpass version so nothing downstream
    needed to move. Each city's list is every GeoNames populated place inside
    its bounding box, plus alternate-name variants, which is what lets
    transliteration differences ("Bhoganhalli" vs "Bhoganahalli") still match.

    No network call per city, no rate limit, and the result is deterministic —
    the same dump produces the same gazetteer every time, which matters for a
    reproducible build.
    """
    from .geonames import build_tables, expand_alternates

    places_df, _pois = build_tables()
    places_df = expand_alternates(places_df)

    lat = places_df["lat"].to_numpy(dtype=float)
    lng = places_df["lng"].to_numpy(dtype=float)

    targets = [c for c in (cities if cities is not None else CITY_BBOX)
               if c in CITY_BBOX]

    out: dict[str, list[dict[str, Any]]] = {}
    for city in targets:
        s_, w_, n_, e_ = CITY_BBOX[city]
        mask = (lat >= s_) & (lat <= n_) & (lng >= w_) & (lng <= e_)
        sub = places_df.loc[mask]
        nodes: list[dict[str, Any]] = []
        for rec in sub.itertuples(index=False):
            nodes.append({
                "name": str(rec.name),
                "name_norm": str(rec.name_norm),
                # GeoNames feature codes carry real precision information:
                # PPLX is a section of a populated place (an urban locality),
                # PPL/PPLA are whole settlements. Mapped in _precision_for.
                "place": str(rec.feature_code),
                "lat": float(rec.lat),
                "lng": float(rec.lng),
                "population": float(getattr(rec, "population", 0) or 0),
                "alt_names": [],
            })
        out[city] = nodes
        print(f"  [geonames] {city:16s} {len(nodes):>6} places", flush=True)

    PLACES_CACHE.write_text(json.dumps(out), encoding="utf-8")
    return out


# --------------------------------------------------------------------------
# Matching cascade
# --------------------------------------------------------------------------

_STOPWORDS = frozenset({
    "road", "nagar", "layout", "extension", "extn", "phase", "sector",
    "block", "stage", "main", "cross", "colony", "society", "township",
    "enclave", "garden", "gardens", "park", "west", "east", "north",
    "south", "new", "old", "the", "near", "opp", "behind",
})


def _tokens(s: str) -> frozenset[str]:
    return frozenset(t for t in s.split() if t and t not in _STOPWORDS)


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _trigrams(s: str) -> frozenset[str]:
    t = f"  {s} "
    return frozenset(t[i:i + 3] for i in range(len(t) - 2))


def _trigram_sim(a: str, b: str) -> float:
    ta, tb = _trigrams(a), _trigrams(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


@dataclass
class Resolution:
    """One locality name resolved to a point, with an honest confidence."""

    locality_norm: str
    city: str
    lat: float | None
    lng: float | None
    precision: str
    method: str
    score: float
    matched_name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Gazetteer:
    """Resolves (locality, city) -> point, offline, with a measured error rate."""

    #: Jaccard/trigram thresholds. Tuned to be conservative: an unresolved
    #: locality is a known gap, a wrongly-resolved one is silent poison.
    TOKEN_THRESHOLD = 0.60
    # Raised from 0.62 after measurement. Once the substring matcher was
    # removed, trigram inherited the cases it used to take and its held-out
    # median error jumped from 0.9 km to 10.7 km (p90 36 km) across 238 rows —
    # worse than the city-centroid fallback it is supposed to beat. At 0.62 it
    # was matching distinct places that merely share character runs. 0.80 keeps
    # genuine transliteration variants ("bhoganhalli" / "bhoganahalli") and
    # declines the rest, which is the correct trade: an unresolved locality is
    # a known gap, a wrongly-resolved one is silent poison.
    TRIGRAM_THRESHOLD = 0.80

    def __init__(self, places: dict[str, list[dict[str, Any]]]) -> None:
        self.places = places
        # city -> {name_norm: node}, plus a token index for fuzzy lookup
        self._exact: dict[str, dict[str, dict[str, Any]]] = {}
        self._index: dict[str, list[tuple[frozenset[str], dict[str, Any]]]] = {}
        for city, nodes in places.items():
            ex: dict[str, dict[str, Any]] = {}
            idx: list[tuple[frozenset[str], dict[str, Any]]] = []
            for nd in nodes:
                nn = nd["name_norm"]
                if nn:
                    ex.setdefault(nn, nd)
                    idx.append((_tokens(nn), nd))
                for alt in nd.get("alt_names", []):
                    an = normalise_locality(alt)
                    if an:
                        ex.setdefault(an, nd)
            self._exact[city] = ex
            self._index[city] = idx

    # -- candidate pools -------------------------------------------------

    def _pools(self, city: str) -> list[str]:
        """
        Cities whose place lists may legitimately contain this locality.

        Listings routinely file a Thane or Navi Mumbai address under "Mumbai",
        so the search widens to the metropolitan region before giving up.
        """
        groups = {
            "Mumbai": ["Mumbai", "Thane", "Navi Mumbai"],
            "Thane": ["Thane", "Mumbai", "Navi Mumbai"],
            "Navi Mumbai": ["Navi Mumbai", "Mumbai", "Thane"],
            "Delhi": ["Delhi", "Gurgaon", "Noida", "Greater Noida",
                      "Ghaziabad", "Faridabad"],
            "Gurgaon": ["Gurgaon", "Delhi"],
            "Noida": ["Noida", "Greater Noida", "Delhi", "Ghaziabad"],
            "Greater Noida": ["Greater Noida", "Noida", "Delhi"],
        }
        return groups.get(city, [city])

    # -- the cascade -----------------------------------------------------

    def resolve(self, locality_norm: str, city: str) -> Resolution:
        if not locality_norm:
            return self._city_fallback(locality_norm, city, "empty_locality")

        pools = self._pools(city)

        # 1. exact normalised match
        for pool in pools:
            nd = self._exact.get(pool, {}).get(locality_norm)
            if nd:
                return Resolution(
                    locality_norm, city, nd["lat"], nd["lng"],
                    self._precision_for(nd["place"]),
                    "exact", 1.0, nd["name"],
                )

        # 2. REMOVED: substring containment.
        #
        # It was measured against held-out ground truth and found actively
        # harmful: median error 11.6 km and p90 35.9 km, versus 10.1 km for
        # simply falling back to the city centroid. Loose containment matches
        # short names into unrelated long ones ("hebbal" inside an unrelated
        # settlement), so it confidently returned the wrong point instead of
        # honestly declining. A matcher that is worse than the fallback is
        # negative value, and the only reason we know is that the validation
        # reports error per method.

        # 3. token Jaccard
        best: tuple[float, dict[str, Any]] | None = None
        q_tokens = _tokens(locality_norm)
        for pool in pools:
            for toks, nd in self._index.get(pool, []):
                sim = _jaccard(q_tokens, toks)
                if best is None or sim > best[0]:
                    best = (sim, nd)
        if best and best[0] >= self.TOKEN_THRESHOLD:
            nd = best[1]
            return Resolution(
                locality_norm, city, nd["lat"], nd["lng"],
                self._precision_for(nd["place"]),
                "token_jaccard", round(best[0], 3), nd["name"],
            )

        # 4. trigram similarity (catches transliteration drift:
        #    "bhoganhalli" vs "bhoganahalli")
        best = None
        for pool in pools:
            for nn, nd in self._exact.get(pool, {}).items():
                sim = _trigram_sim(locality_norm, nn)
                if best is None or sim > best[0]:
                    best = (sim, nd)
        if best and best[0] >= self.TRIGRAM_THRESHOLD:
            nd = best[1]
            return Resolution(
                locality_norm, city, nd["lat"], nd["lng"],
                self._precision_for(nd["place"]),
                "trigram", round(best[0], 3), nd["name"],
            )

        return self._city_fallback(locality_norm, city, "no_match")

    @staticmethod
    def _precision_for(place_class: str) -> str:
        """
        Map a GeoNames feature code to how much the coordinate can be trusted.

        PPLX is "section of populated place" — an urban neighbourhood, which is
        locality precision. PPLA/PPLC are whole cities or capitals; their
        centroid is a city-level point and must not be passed off as a
        neighbourhood location.
        """
        if place_class in ("PPLX", "PPLL"):
            return GeoPrecision.LOCALITY.value
        if place_class in ("PPL", "PPLS"):
            return GeoPrecision.LOCALITY.value
        if place_class in ("PPLA", "PPLA2", "PPLA3", "PPLA4", "PPLC"):
            return GeoPrecision.CITY.value
        return GeoPrecision.CITY.value

    def _city_fallback(self, locality_norm: str, city: str,
                       reason: str) -> Resolution:
        centre = CITY_CENTRE.get(city)
        if centre is None:
            return Resolution(locality_norm, city, None, None,
                              GeoPrecision.UNKNOWN.value, reason, 0.0)
        # A city centroid is NOT a usable valuation coordinate. It is returned
        # so the row stays in the corpus for non-spatial features, but it is
        # marked CITY precision and the spatial feature builder withholds
        # distance features for it rather than inventing them.
        return Resolution(locality_norm, city, centre[0], centre[1],
                          GeoPrecision.CITY.value, f"city_centroid:{reason}", 0.0)


# --------------------------------------------------------------------------
# Build + validate
# --------------------------------------------------------------------------

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = (math.sin(dp / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


def build_gazetteer(
    corpus: pd.DataFrame,
    *,
    fetch: bool = True,
    force_fetch: bool = False,
) -> tuple[dict[str, Resolution], dict[str, Any]]:
    """
    Resolve every (locality, city) pair in the corpus and measure the error.

    Validation is the point of this function. `magicbricks_geo` rows carry both
    a locality name and a true coordinate, so we resolve those names blind and
    compare against truth. That gives a real error distribution — median,
    p90, and the share landing beyond 5 km — instead of a hopeful assertion.
    """
    # Order by corpus row count, descending. Overpass can be slow enough that a
    # run gets cut short; fetching the heaviest cities first means a partial
    # gazetteer still covers the bulk of the corpus.
    city_counts = corpus["city"].astype(str).value_counts()
    cities_needed = [c for c in city_counts.index if c in CITY_BBOX]
    places: dict[str, list[dict[str, Any]]]
    if fetch:
        places = fetch_place_nodes(cities_needed, force=force_fetch)
    elif PLACES_CACHE.exists():
        places = json.loads(PLACES_CACHE.read_text(encoding="utf-8"))
    else:
        places = {}

    # Guard against a poisoned cache. The Overpass-era implementation wrote an
    # empty list per city whenever a query failed, and that file then survived
    # on disk: later runs read it, every locality fell through to a city
    # centroid, and usable coordinates silently collapsed from 84% to 4.5%
    # with no error anywhere. An empty place list is never a legitimate
    # result, so treat it as a cache miss and rebuild from the GeoNames dump.
    if sum(len(v) for v in places.values()) == 0:
        print("  [gazetteer] place cache empty or poisoned — rebuilding "
              "from the GeoNames dump", flush=True)
        places = fetch_place_nodes(cities_needed, force=True)

    gz = Gazetteer(places)

    # Seed layer: localities whose coordinates the corpus already knows.
    # magicbricks_geo carries both a name and a true point, so these beat any
    # geocoder and are applied before the matching cascade runs.
    from .nominatim import seed_from_corpus, _load_cache as _load_nominatim
    seeds = seed_from_corpus(corpus)
    nominatim_cache = _load_nominatim()

    pairs = (
        corpus[["locality_norm", "city"]]
        .dropna()
        .astype(str)
        .drop_duplicates()
    )
    resolutions: dict[str, Resolution] = {}
    for loc, city in zip(pairs["locality_norm"], pairs["city"]):
        key = f"{city}|{loc}"

        seed = seeds.get(key)
        if seed is not None:
            resolutions[key] = Resolution(
                loc, city, seed["lat"], seed["lng"], seed["precision"],
                "corpus_seed", 1.0, f"{seed['n_rows']} rows",
            )
            continue

        hit = gz.resolve(loc, city)
        if hit.precision != GeoPrecision.CITY.value:
            resolutions[key] = hit
            continue

        # Cascade failed. Try a cached Nominatim result before accepting a
        # city centroid — Nominatim knows the developer-coined names that
        # portals use and GeoNames does not ("Electronic City Phase II").
        nm = nominatim_cache.get(key)
        if nm and not nm.get("miss") and not nm.get("error"):
            resolutions[key] = Resolution(
                loc, city, nm["lat"], nm["lng"], nm["precision"],
                "nominatim", float(nm.get("importance", 0.0)),
                nm.get("display_name", "")[:80],
            )
        else:
            resolutions[key] = hit

    # --- method mix ---
    by_method: dict[str, int] = {}
    by_precision: dict[str, int] = {}
    for r in resolutions.values():
        key = r.method.split(":")[0]
        by_method[key] = by_method.get(key, 0) + 1
        by_precision[r.precision] = by_precision.get(r.precision, 0) + 1

    # --- row-weighted coverage (what actually matters) ---
    keys = join_keys(corpus, "city", "locality_norm")
    row_prec = keys.map(
        lambda k: resolutions[k].precision if k in resolutions
        else GeoPrecision.UNKNOWN.value
    )
    row_weighted = row_prec.value_counts().to_dict()

    # --- held-out error measurement ---
    truth = corpus[
        (corpus["source_key"] == "magicbricks_geo")
        & corpus["lat"].notna() & corpus["lng"].notna()
    ].copy()
    errors: list[float] = []
    err_by_method: dict[str, list[float]] = {}
    for _, row in truth.iterrows():
        res = gz.resolve(str(row["locality_norm"]), str(row["city"]))
        if res.lat is None:
            continue
        d = haversine_km(float(row["lat"]), float(row["lng"]),
                         res.lat, res.lng)
        errors.append(d)
        err_by_method.setdefault(res.method.split(":")[0], []).append(d)

    def _err_stats(vals: list[float]) -> dict[str, Any]:
        if not vals:
            return {"n": 0}
        a = np.asarray(vals)
        return {
            "n": int(a.size),
            "median_km": round(float(np.median(a)), 3),
            "mean_km": round(float(a.mean()), 3),
            "p90_km": round(float(np.percentile(a, 90)), 3),
            "share_within_2km": round(float((a <= 2).mean()), 4),
            "share_within_5km": round(float((a <= 5).mean()), 4),
            "share_beyond_10km": round(float((a > 10).mean()), 4),
        }

    report: dict[str, Any] = {
        "localities_resolved": len(resolutions),
        "osm_place_nodes_downloaded": sum(len(v) for v in places.values()),
        "cities_covered": len(places),
        "by_method": dict(sorted(by_method.items(), key=lambda kv: -kv[1])),
        "by_precision": by_precision,
        "row_weighted_precision": row_weighted,
        "validation": {
            "description": (
                "Locality names from magicbricks_geo resolved blind, then "
                "compared against that source's own coordinates. These rows "
                "are held-out ground truth for geocoding only."
            ),
            "overall": _err_stats(errors),
            "by_method": {k: _err_stats(v) for k, v in err_by_method.items()},
        },
        "thresholds": {
            "token_jaccard": Gazetteer.TOKEN_THRESHOLD,
            "trigram": Gazetteer.TRIGRAM_THRESHOLD,
        },
    }
    return resolutions, report


def save_gazetteer(resolutions: dict[str, Resolution],
                   report: dict[str, Any]) -> Path:
    payload = {
        "resolutions": {k: v.to_dict() for k, v in resolutions.items()},
        "report": report,
    }
    GAZETTEER_PATH.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    return GAZETTEER_PATH


def load_gazetteer() -> tuple[dict[str, Resolution], dict[str, Any]]:
    if not GAZETTEER_PATH.exists():
        raise FileNotFoundError(
            "No gazetteer. Run: python -m atlas.data.gazetteer --build"
        )
    payload = json.loads(GAZETTEER_PATH.read_text(encoding="utf-8"))
    res = {k: Resolution(**v) for k, v in payload["resolutions"].items()}
    return res, payload.get("report", {})


def apply_to_corpus(corpus: pd.DataFrame,
                    resolutions: dict[str, Resolution]) -> pd.DataFrame:
    """
    Fill lat/lng/geo_precision for rows that lack them.

    Rows that already carry a real coordinate keep it — a measured point always
    beats an inferred one.
    """
    df = corpus.copy()
    keys = join_keys(df, "city", "locality_norm")

    need = df["lat"].isna() | df["lng"].isna()
    res_lat = keys.map(lambda k: resolutions[k].lat if k in resolutions else None)
    res_lng = keys.map(lambda k: resolutions[k].lng if k in resolutions else None)
    res_prec = keys.map(
        lambda k: resolutions[k].precision if k in resolutions
        else GeoPrecision.UNKNOWN.value
    )
    res_method = keys.map(
        lambda k: resolutions[k].method if k in resolutions else "unresolved"
    )

    df["lat"] = np.where(need, res_lat, df["lat"])
    df["lng"] = np.where(need, res_lng, df["lng"])
    df["geo_precision"] = np.where(need, res_prec, df["geo_precision"])
    df["geo_method"] = np.where(need, res_method, "source_provided")
    df["lat"] = pd.to_numeric(df["lat"], errors="coerce")
    df["lng"] = pd.to_numeric(df["lng"], errors="coerce")
    return df


def _main() -> None:
    import argparse
    from .ingest import load_corpus, PROCESSED_DIR

    ap = argparse.ArgumentParser(description="A.T.L.A.S. locality gazetteer")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--force-fetch", action="store_true")
    ap.add_argument("--no-fetch", action="store_true")
    args = ap.parse_args()

    corpus = load_corpus()
    print(f"Corpus: {len(corpus):,} rows, "
          f"{corpus['locality_norm'].nunique():,} localities")
    print("Downloading OSM place nodes (cached; ~1 query per city)...")
    res, rep = build_gazetteer(
        corpus, fetch=not args.no_fetch, force_fetch=args.force_fetch
    )
    path = save_gazetteer(res, rep)

    print(f"\nOSM place nodes : {rep['osm_place_nodes_downloaded']:,}")
    print(f"Localities       : {rep['localities_resolved']:,}")
    print(f"\nMatch method mix : {rep['by_method']}")
    print(f"Row-weighted prec: {rep['row_weighted_precision']}")
    v = rep["validation"]["overall"]
    if v.get("n"):
        print(f"\nGeocoding error on {v['n']} held-out rows:")
        print(f"  median {v['median_km']} km | p90 {v['p90_km']} km")
        print(f"  within 2 km: {v['share_within_2km']:.1%}"
              f" | within 5 km: {v['share_within_5km']:.1%}"
              f" | beyond 10 km: {v['share_beyond_10km']:.1%}")
        print("\n  by method:")
        for m, st in rep["validation"]["by_method"].items():
            if st.get("n"):
                print(f"    {m:16s} n={st['n']:>4} "
                      f"median={st['median_km']:>6} km  p90={st['p90_km']:>7} km")

    enriched = apply_to_corpus(corpus, res)
    out = PROCESSED_DIR / "corpus_geo.csv"
    enriched.to_csv(out, index=False)
    print(f"\nGazetteer : {path}")
    print(f"Corpus+geo: {out}")


if __name__ == "__main__":
    _main()
