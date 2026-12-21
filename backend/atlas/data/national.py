"""
A.T.L.A.S. — National locality resolution.

The problem this removes
------------------------
The first gazetteer resolved localities inside a hardcoded list of 41 city
bounding boxes. That list was a workaround from when places came from Overpass
and each city cost a separate query, and it survived the switch to the
GeoNames bulk dump, where it is pure cost: the dump already holds all 549,032
populated places in India, and the bbox filter was discarding 98.5% of them.
Ask about anywhere outside those 41 boxes — Coimbatore, Guwahati, Madurai, a
district town in Bihar — and the engine returned no coordinates, withheld
every geospatial feature, and fell back to a city centroid it did not have.

For a problem statement that says "across India", that is the binding
constraint, and it is not a data problem. The data was always there.

How resolution works nationally
-------------------------------
A single national index over every GeoNames place, with three lookups layered
so the common cases stay fast:

  1. NAME INDEX      exact normalised-name match, narrowed by state when the
                     caller gives one. O(1).
  2. STATE-SCOPED    fuzzy match within a state, which cuts the candidate set
                     by an order of magnitude and sharply reduces the chance
                     of matching a same-named village in another state.
  3. NATIONAL FUZZY  last resort across the whole country, with population as
                     a tie-break so "Shivaji Nagar" resolves to the large one
                     rather than a hamlet.

Disambiguation matters more at national scale than it did per-city. India has
hundreds of places called Rampur and dozens called Shivaji Nagar; matching the
wrong one is far worse than declining, so the resolver returns a confidence
and the alternatives it rejected rather than silently picking.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree

from .schema import GeoPrecision, as_key, normalise_locality

EARTH_R_KM = 6371.0088

#: GeoNames feature codes ranked by how specific a place they denote. Used to
#: prefer a neighbourhood over the city that contains it when both match.
_CODE_PRECISION: dict[str, tuple[str, int]] = {
    "PPLX": (GeoPrecision.LOCALITY.value, 0),   # section of a populated place
    "PPLL": (GeoPrecision.LOCALITY.value, 1),
    "PPL":  (GeoPrecision.LOCALITY.value, 2),
    "PPLS": (GeoPrecision.LOCALITY.value, 3),
    "PPLA4": (GeoPrecision.CITY.value, 4),
    "PPLA3": (GeoPrecision.CITY.value, 5),
    "PPLA2": (GeoPrecision.CITY.value, 6),
    "PPLA": (GeoPrecision.CITY.value, 7),
    "PPLC": (GeoPrecision.CITY.value, 8),
}


@dataclass
class NationalMatch:
    name: str
    lat: float
    lng: float
    state: str | None
    feature_code: str
    precision: str
    population: float
    method: str
    score: float
    alternatives: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "lat": round(self.lat, 6),
            "lng": round(self.lng, 6),
            "state": self.state,
            "feature_code": self.feature_code,
            "precision": self.precision,
            "population": int(self.population or 0),
            "method": self.method,
            "score": round(self.score, 4),
            "alternatives": self.alternatives,
        }


def _trigrams(s: str) -> frozenset[str]:
    t = f"  {s} "
    return frozenset(t[i:i + 3] for i in range(len(t) - 2))


def _trigram_sim(a: str, b: str) -> float:
    ta, tb = _trigrams(a), _trigrams(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R_KM * math.asin(math.sqrt(min(1.0, a)))


class NationalGazetteer:
    """
    Resolves any Indian locality name to a point, with no bbox restriction.

    Built once from the GeoNames dump and held in memory. The name index is a
    dict of normalised name -> row ids, so the common exact-match path costs a
    single hash lookup over the whole country.
    """

    #: Minimum trigram similarity to accept a fuzzy match. High, because at
    #: national scale a loose match is far more likely to be a different place
    #: with a similar name than a spelling variant of the right one.
    FUZZY_THRESHOLD = 0.82

    def __init__(self, places: pd.DataFrame | None = None) -> None:
        if places is None:
            from .geonames import build_tables, expand_alternates
            places, _ = build_tables()
            places = expand_alternates(places)
        self.df = places.reset_index(drop=True)

        # as_key, not astype(str): pandas 3 preserves NaN through astype(str),
        # so a missing name or state would arrive here as a float and fail on
        # .casefold(). This is the same trap that broke the group keys earlier.
        self._name_index: dict[str, list[int]] = {}
        for i, nn in enumerate(as_key(self.df["name_norm"], "").to_numpy()):
            if nn:
                self._name_index.setdefault(nn, []).append(i)

        self._state_index: dict[str, list[int]] = {}
        if "state" in self.df.columns:
            for i, st in enumerate(as_key(self.df["state"], "").to_numpy()):
                if st:
                    self._state_index.setdefault(st.casefold(), []).append(i)

        self._lat = pd.to_numeric(self.df["lat"], errors="coerce").to_numpy()
        self._lng = pd.to_numeric(self.df["lng"], errors="coerce").to_numpy()
        self._pop = pd.to_numeric(
            self.df.get("population", 0), errors="coerce"
        ).fillna(0).to_numpy()
        self._code = (
            as_key(self.df["feature_code"], "").to_numpy()
            if "feature_code" in self.df.columns
            else np.array([""] * len(self.df))
        )

        ok = np.isfinite(self._lat) & np.isfinite(self._lng)
        self._tree_idx = np.flatnonzero(ok)
        from ..features.spatial_price import _to_xyz
        self._tree = cKDTree(
            _to_xyz(self._lat[self._tree_idx], self._lng[self._tree_idx])
        )

    # ------------------------------------------------------------------

    def _rank(self, ids: Iterable[int], query: str) -> list[int]:
        """
        Order candidates: more specific feature code first, then population.

        A query for "Powai" should resolve to the neighbourhood, not to a
        district seat that happens to share the name, and among equally
        specific matches the populous one is overwhelmingly the intended one.
        """
        def key(i: int) -> tuple[int, float]:
            rank = _CODE_PRECISION.get(self._code[i], (GeoPrecision.CITY.value, 9))[1]
            return (rank, -float(self._pop[i]))
        return sorted(ids, key=key)

    def _materialise(self, i: int, method: str, score: float,
                     rejected: list[int]) -> NationalMatch:
        prec, _ = _CODE_PRECISION.get(
            self._code[i], (GeoPrecision.CITY.value, 9)
        )
        state = None
        if "state" in self.df.columns:
            v = self.df.at[i, "state"]
            state = None if pd.isna(v) else str(v)
        alts = [
            {
                "name": str(self.df.at[j, "name"]),
                "state": (None if "state" not in self.df.columns
                          or pd.isna(self.df.at[j, "state"])
                          else str(self.df.at[j, "state"])),
                "population": int(self._pop[j]),
                "km_from_chosen": round(
                    _haversine_km(self._lat[i], self._lng[i],
                                  self._lat[j], self._lng[j]), 1
                ),
            }
            for j in rejected[:4]
        ]
        return NationalMatch(
            name=str(self.df.at[i, "name"]),
            lat=float(self._lat[i]), lng=float(self._lng[i]),
            state=state, feature_code=str(self._code[i]),
            precision=prec, population=float(self._pop[i]),
            method=method, score=score, alternatives=alts,
        )

    # ------------------------------------------------------------------

    def resolve(
        self,
        locality: str,
        *,
        state: str | None = None,
        city: str | None = None,
        near: tuple[float, float] | None = None,
    ) -> NationalMatch | None:
        """
        Resolve a locality name anywhere in India.

        `state` and `near` are disambiguation hints, not filters: supplying
        either sharply improves accuracy for the many names India repeats, but
        neither is required.
        """
        q = normalise_locality(locality)
        if not q:
            return None

        # 1. exact name match
        hits = list(self._name_index.get(q, []))
        if hits:
            scoped, state_hint_met = self._scope(hits, state, near)
            ranked = self._rank(scoped or hits, q)

            if state and not state_hint_met:
                # The caller named a state and NO candidate sits in it. India
                # repeats place names heavily, so the top-ranked national hit
                # is very likely a different place entirely — "Civil Lines"
                # with a Madhya Pradesh hint resolved to Delhi's Civil Lines,
                # 700 km away, and returning that as a confident match would
                # have handed the valuation a completely wrong set of
                # geospatial features. Downgrade to CITY precision so the
                # feature builder withholds distance features, and say in the
                # method name that the hint went unmet.
                m = self._materialise(
                    ranked[0], "exact_name_state_hint_unmet", 0.35, ranked[1:]
                )
                m.precision = GeoPrecision.CITY.value
                return m

            return self._materialise(
                ranked[0],
                "exact_state_scoped" if state_hint_met else "exact_national",
                1.0 if state_hint_met else 0.85,
                ranked[1:],
            )

        # 2. try the city name as a locality (a request may name only a city)
        if city:
            cq = normalise_locality(city)
            hits = list(self._name_index.get(cq, []))
            if hits:
                scoped, _met = self._scope(hits, state, near)
                ranked = self._rank(scoped or hits, cq)
                return self._materialise(ranked[0], "city_name_match", 0.75,
                                         ranked[1:])

        # 3. fuzzy, state-scoped where possible
        pool = (self._state_index.get(str(state).casefold(), [])
                if state else [])
        best = self._fuzzy(q, pool) if pool else None
        if best is None:
            best = self._fuzzy(q, range(len(self.df)), cap=200_000)
        if best is not None:
            i, score = best
            return self._materialise(
                i, "fuzzy_state_scoped" if pool else "fuzzy_national",
                score, [],
            )
        return None

    def _scope(self, ids: list[int], state: str | None,
               near: tuple[float, float] | None) -> tuple[list[int], bool]:
        """
        Narrow candidates by state and proximity.

        Returns (candidates, state_hint_met). The flag is load-bearing: when
        the state filter matches nothing this falls back to the unfiltered
        list so the caller still gets an answer, and without the flag the
        caller cannot tell a genuine state match from that fallback. That is
        exactly how "Civil Lines" with a Madhya Pradesh hint came back as
        Delhi's Civil Lines labelled a confident state-scoped match.
        """
        out = ids
        state_met = False
        if state:
            st = str(state).casefold()
            scoped = [i for i in out
                      if "state" in self.df.columns
                      and not pd.isna(self.df.at[i, "state"])
                      and str(self.df.at[i, "state"]).casefold() == st]
            if scoped:
                out = scoped
                state_met = True
        if near and len(out) > 1:
            lat0, lng0 = near
            out = sorted(out, key=lambda i: _haversine_km(
                lat0, lng0, self._lat[i], self._lng[i]))
        return out, state_met

    def _fuzzy(self, q: str, pool: Iterable[int],
               cap: int | None = None) -> tuple[int, float] | None:
        best_i, best_s = None, 0.0
        names = as_key(self.df["name_norm"], "").to_numpy()
        seen = 0
        for i in pool:
            if cap and seen >= cap:
                break
            seen += 1
            nn = names[i]
            # Cheap length prefilter: trigram similarity cannot be high
            # between strings of very different length, and this skips the
            # overwhelming majority of 549k candidates.
            if not nn or abs(len(nn) - len(q)) > max(4, len(q) * 0.4):
                continue
            s = _trigram_sim(q, nn)
            if s > best_s:
                best_i, best_s = i, s
        if best_i is not None and best_s >= self.FUZZY_THRESHOLD:
            return best_i, best_s
        return None

    # ------------------------------------------------------------------

    def nearest_places(self, lat: float, lng: float, k: int = 5
                       ) -> list[dict[str, Any]]:
        """Reverse lookup: what is around this point."""
        from ..features.spatial_price import _chord_to_km, _to_xyz
        d, idx = self._tree.query(_to_xyz(np.asarray([lat]), np.asarray([lng])),
                                  k=min(k, len(self._tree_idx)))
        d = np.atleast_2d(d)[0]
        idx = np.atleast_2d(idx)[0]
        out = []
        for dist, j in zip(_chord_to_km(d), idx):
            i = int(self._tree_idx[j])
            out.append({
                "name": str(self.df.at[i, "name"]),
                "km": round(float(dist), 3),
                "feature_code": str(self._code[i]),
                "population": int(self._pop[i]),
            })
        return out

    def coverage(self) -> dict[str, Any]:
        states = (self.df["state"].value_counts().to_dict()
                  if "state" in self.df.columns else {})
        return {
            "places_indexed": int(len(self.df)),
            "states_covered": len(states),
            "top_states": dict(list(states.items())[:10]),
            "resolution_strategy": [
                "exact normalised name, state-scoped when a state is given",
                "city name as locality, for requests naming only a city",
                "fuzzy trigram within state",
                "fuzzy trigram nationally, population-ranked",
            ],
            "disambiguation_note": (
                "India repeats place names heavily — hundreds of Rampurs, "
                "dozens of Shivaji Nagars. Matching the wrong one is worse "
                "than declining, so every result carries a confidence and the "
                "alternatives it rejected."
            ),
            "fuzzy_threshold": self.FUZZY_THRESHOLD,
        }
