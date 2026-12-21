"""
A.T.L.A.S. — Geospatial enrichment entrypoint.

Joins the pieces that already exist into the corpus the trainer reads:

    corpus.csv  ->  resolve coordinates (gazetteer)
                ->  compute distance / density features
                ->  corpus_geo.csv

POI sources, in order of reliability:

  GeoNames   8,486 railway stations and 202 airports, from the bulk dump.
             Always available, no network dependency at build time. Rail
             proximity is the single most valuable accessibility feature in
             Indian metros, so this covers the important case on its own.

  Overpass   schools, hospitals, malls, parks, offices. Richer, but the public
             instances proved unreliable (HTTP 406 against Python's default
             User-Agent, then rate-limiting, with two mirrors serving a
             database fault). Used only if a cache is already on disk.

When Overpass data is absent the affected features are simply not emitted.
They are not emitted as zero: "no mapped hospital nearby" and "we did not
check for hospitals" are different claims, and conflating them teaches the
model a relationship that does not exist.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree

from ..data.gazetteer import CITY_CENTRE, apply_to_corpus, load_gazetteer
from ..data.geonames import build_tables
from ..data.ingest import PROCESSED_DIR, load_corpus
from ..data.schema import GeoPrecision
from .geospatial import (
    DENSITY_RADII_M,
    POI_CACHE,
    POIIndex,
    _chord_to_km,
    _km_to_chord,
    _to_xyz,
    coverage_report,
)

ARTIFACT_DIR = Path(__file__).resolve().parents[1] / "artifacts"

#: Usable for distance features. A city centroid is a different quantity from
#: a locality point and must not be treated as one.
USABLE_PRECISION = frozenset({
    GeoPrecision.BUILDING.value,
    GeoPrecision.SOCIETY.value,
    GeoPrecision.LOCALITY.value,
})


def build_poi_index() -> tuple[POIIndex, dict[str, Any]]:
    """
    Assemble a POI index from GeoNames, plus the Overpass cache if present.
    """
    _places, pois = build_tables()

    pooled: dict[str, list[list[float]]] = {}
    for group, sub in pois.groupby("poi_group"):
        pooled[str(group)] = sub[["lat", "lng"]].to_numpy().tolist()

    provenance: dict[str, Any] = {
        "geonames": {g: len(v) for g, v in pooled.items()},
        "overpass": {},
        "overpass_used": False,
    }

    if POI_CACHE.exists():
        try:
            cache = json.loads(POI_CACHE.read_text(encoding="utf-8"))
            counts: dict[str, int] = {}
            for city_buckets in cache.values():
                for group, pts in city_buckets.items():
                    if not pts:
                        continue
                    pooled.setdefault(group, []).extend(pts)
                    counts[group] = counts.get(group, 0) + len(pts)
            if counts:
                provenance["overpass"] = counts
                provenance["overpass_used"] = True
        except Exception as exc:                        # noqa: BLE001
            provenance["overpass_error"] = str(exc)[:160]

    trees: dict[str, cKDTree] = {}
    counts: dict[str, int] = {}
    for group, pts in pooled.items():
        if not pts:
            counts[group] = 0
            continue
        arr = np.unique(np.round(np.asarray(pts, dtype=float), 5), axis=0)
        counts[group] = int(arr.shape[0])
        trees[group] = cKDTree(_to_xyz(arr[:, 0], arr[:, 1]))

    return POIIndex(trees=trees, counts=counts), provenance


def city_centre_distance(df: pd.DataFrame) -> np.ndarray:
    """
    Kilometres from the city's centre.

    The most robust single geospatial feature there is: the monocentric
    gradient (price falls with distance from the centre) is the oldest result
    in urban economics and holds strongly in Indian cities. It also degrades
    gracefully, since a city centroid is known even when a locality is not.
    """
    lat = pd.to_numeric(df["lat"], errors="coerce").to_numpy(dtype=float)
    lng = pd.to_numeric(df["lng"], errors="coerce").to_numpy(dtype=float)
    city = df["city"].astype(str).to_numpy()

    out = np.full(len(df), np.nan)
    for c in np.unique(city):
        centre = CITY_CENTRE.get(c)
        if centre is None:
            continue
        m = city == c
        clat, clng = centre
        p1 = np.radians(lat[m])
        p2 = math.radians(clat)
        dp = p2 - p1
        dl = np.radians(clng - lng[m])
        a = (np.sin(dp / 2) ** 2
             + np.cos(p1) * math.cos(p2) * np.sin(dl / 2) ** 2)
        out[m] = 2 * 6371.0088 * np.arcsin(np.sqrt(np.clip(a, 0, 1)))
    return out


def enrich(corpus: pd.DataFrame, index: POIIndex) -> pd.DataFrame:
    """Attach distance, density and index features to the corpus."""
    df = corpus.copy()

    lat = pd.to_numeric(df["lat"], errors="coerce").to_numpy(dtype=float)
    lng = pd.to_numeric(df["lng"], errors="coerce").to_numpy(dtype=float)
    prec = df.get("geo_precision", pd.Series([""] * len(df))).astype(str)
    usable = (np.isfinite(lat) & np.isfinite(lng)
              & prec.isin(USABLE_PRECISION).to_numpy())

    df["geo_usable"] = usable.astype(float)
    safe_lat = np.where(usable, lat, 0.0)
    safe_lng = np.where(usable, lng, 0.0)

    # City-centre distance is computed for EVERY row with a coordinate,
    # including city-precision ones, where it is exactly 0 and therefore
    # honest rather than misleading.
    df["dist_city_centre_km"] = city_centre_distance(df)
    df.loc[~usable, "dist_city_centre_km"] = np.nan

    available = [g for g, c in index.counts.items() if c > 0]

    for group in available:
        d = index.nearest_km(safe_lat, safe_lng, group)
        df[f"dist_{group}_km"] = np.where(usable, d, np.nan)
        # Exponential decay: accessibility benefit falls off smoothly rather
        # than at an arbitrary cliff, and the transform is bounded, which
        # keeps a far-flung outlier from dominating a split.
        tau = {"rail": 1.5, "airport": 15.0}.get(group, 2.0)
        df[f"access_{group}"] = np.where(usable, np.exp(-d / tau) * 100.0, np.nan)

    for group in available:
        if index.counts.get(group, 0) < 200:
            # Too sparse for a density to mean anything.
            continue
        for r in DENSITY_RADII_M:
            c = index.count_within(safe_lat, safe_lng, group, r)
            df[f"n_{group}_{r}m"] = np.where(usable, c, np.nan)

    return df


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="Attach geospatial features")
    ap.add_argument("--rebuild-gazetteer", action="store_true")
    args = ap.parse_args()

    corpus = load_corpus()
    print(f"Corpus: {len(corpus):,} rows")

    if args.rebuild_gazetteer:
        from ..data.gazetteer import build_gazetteer, save_gazetteer
        print("Rebuilding gazetteer...")
        res, rep = build_gazetteer(corpus, fetch=True)
        save_gazetteer(res, rep)
    else:
        res, rep = load_gazetteer()

    corpus = apply_to_corpus(corpus, res)
    print(f"  geo precision: "
          f"{corpus['geo_precision'].value_counts().to_dict()}")

    print("Building POI index...")
    index, provenance = build_poi_index()
    print(f"  POI groups: "
          f"{ {k: v for k, v in sorted(index.counts.items(), key=lambda x: -x[1])} }")

    print("Computing features...")
    enriched = enrich(corpus, index)

    geo_cols = [c for c in enriched.columns
                if c.startswith(("dist_", "n_", "access_", "idx_", "geo_usable"))]
    print(f"  {len(geo_cols)} geospatial columns")
    usable_n = int(enriched["geo_usable"].sum())
    print(f"  usable coordinates: {usable_n:,} / {len(enriched):,} "
          f"({usable_n / len(enriched):.1%})")

    out = PROCESSED_DIR / "corpus_geo.csv"
    enriched.to_csv(out, index=False)

    report = coverage_report(index, enriched)
    report["poi_provenance"] = provenance
    report["geo_columns"] = geo_cols
    report["gazetteer"] = rep
    (ARTIFACT_DIR / "geo_report.json").write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )
    print(f"\nWritten: {out}")
    print(f"Report : {ARTIFACT_DIR / 'geo_report.json'}")


if __name__ == "__main__":
    main()
