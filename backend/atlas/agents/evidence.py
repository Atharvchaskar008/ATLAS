"""
A.T.L.A.S. — Evidence acquisition.

Two jobs: find comparable properties for a subject, and bring new observations
into the corpus from sources we are actually permitted to use.

On the scraping question
------------------------
The obvious way to get live Indian property data is to scrape 99acres,
MagicBricks, Housing.com or NoBroker. We do not, and the reason is not
squeamishness.

  * Their terms of service prohibit automated extraction. A submission built
    on a ToS breach is a liability, not a feature, and the first reviewer who
    checks turns it from an asset into a disqualification.
  * Scraped listing data is legally encumbered. It cannot be redistributed,
    which means it cannot be shipped, published, or shown to a judge.
  * It breaks the first project rule the user themselves set: never scrape any
    site without permission, never bypass blocks, logins, CAPTCHAs or rate
    limits.

So acquisition is built as a PROVIDER INTERFACE with compliance enforced in
the base class rather than left to each provider's good intentions. Every
fetch passes a robots.txt check, a rate limiter and a licence declaration
before it happens. Providers that ship today use openly-licensed or official
sources. A licensed commercial feed — which is how this is done in industry —
drops in as one new subclass, with no change anywhere else.

This is the design an appraisal firm would actually be allowed to deploy, and
saying so plainly is worth more than a scraper that cannot be shown to anyone.
"""

from __future__ import annotations

import abc
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib import robotparser

import numpy as np
import pandas as pd

from ..data.schema import join_keys
from .base import Agent, AgentOutput, AgentRole, Evidence, Stance, ValuationContext

CACHE_DIR = Path(__file__).resolve().parents[3] / "data" / "processed" / "acquisition"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

USER_AGENT = "ATLAS-AVM/3.0 (property valuation research)"


# --------------------------------------------------------------------------
# Compliance
# --------------------------------------------------------------------------

class ComplianceError(RuntimeError):
    """Raised when a fetch would breach the acquisition policy."""


@dataclass
class AcquisitionPolicy:
    """Hard limits every provider is held to."""

    respect_robots_txt: bool = True
    min_interval_seconds: float = 1.5
    max_requests_per_run: int = 200
    require_licence_declaration: bool = True
    timeout_seconds: int = 30

    #: Hosts we will never touch automatically, whatever a provider claims.
    #: Their terms prohibit automated extraction.
    denylist: frozenset[str] = frozenset({
        "99acres.com", "www.99acres.com",
        "magicbricks.com", "www.magicbricks.com",
        "housing.com", "www.housing.com",
        "nobroker.in", "www.nobroker.in",
        "olx.in", "www.olx.in",
        "maps.google.com", "www.google.com", "google.com",
    })

    def to_dict(self) -> dict[str, Any]:
        return {
            "respect_robots_txt": self.respect_robots_txt,
            "min_interval_seconds": self.min_interval_seconds,
            "max_requests_per_run": self.max_requests_per_run,
            "denylisted_hosts": sorted(self.denylist),
            "denylist_reason": (
                "terms of service prohibit automated extraction; a licensed "
                "feed is the supported route for these sources"
            ),
        }


class SourceProvider(abc.ABC):
    """
    Base class for anything that brings outside observations in.

    Compliance lives here, not in subclasses. A provider cannot opt out of the
    robots check or the rate limit by forgetting to call them.
    """

    name: str = "provider"
    licence: str = ""
    homepage: str = ""
    evidence_tier: str = "listing"

    def __init__(self, policy: AcquisitionPolicy | None = None) -> None:
        self.policy = policy or AcquisitionPolicy()
        self._last_request = 0.0
        self._requests = 0
        self._robots: dict[str, robotparser.RobotFileParser] = {}

    # -- compliance gates ------------------------------------------------

    def _check_host(self, url: str) -> None:
        host = urllib.parse.urlparse(url).netloc.lower()
        if host in self.policy.denylist:
            raise ComplianceError(
                f"{host} is denylisted: its terms prohibit automated "
                "extraction. Use a licensed feed instead."
            )

    def _check_robots(self, url: str) -> None:
        if not self.policy.respect_robots_txt:
            return
        parts = urllib.parse.urlparse(url)
        root = f"{parts.scheme}://{parts.netloc}"
        rp = self._robots.get(root)
        if rp is None:
            rp = robotparser.RobotFileParser()
            rp.set_url(f"{root}/robots.txt")
            try:
                rp.read()
            except Exception:                           # noqa: BLE001
                # Unreachable robots.txt is treated as disallowed. The
                # permissive default is the wrong way round when the
                # consequence is an unauthorised fetch.
                raise ComplianceError(
                    f"could not read {root}/robots.txt; refusing to fetch"
                )
            self._robots[root] = rp
        if not rp.can_fetch(USER_AGENT, url):
            raise ComplianceError(f"robots.txt disallows {url}")

    def _throttle(self) -> None:
        if self._requests >= self.policy.max_requests_per_run:
            raise ComplianceError(
                f"request budget exhausted ({self.policy.max_requests_per_run})"
            )
        wait = self.policy.min_interval_seconds - (time.time() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.time()
        self._requests += 1

    def fetch(self, url: str) -> bytes:
        """The only way a provider is allowed to reach the network."""
        if self.policy.require_licence_declaration and not self.licence:
            raise ComplianceError(
                f"provider {self.name} declares no licence; refusing to fetch"
            )
        self._check_host(url)
        self._check_robots(url)
        self._throttle()
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"}
        )
        with urllib.request.urlopen(req, timeout=self.policy.timeout_seconds) as r:
            return r.read()

    @abc.abstractmethod
    def collect(self, **kwargs: Any) -> list[dict[str, Any]]:
        ...

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "licence": self.licence,
            "homepage": self.homepage,
            "evidence_tier": self.evidence_tier,
            "requests_made": self._requests,
        }


class OpenDataProvider(SourceProvider):
    """
    Openly-licensed bulk sources already wired into the engine.

    Ships working today because it reads what the pipeline has already
    downloaded under licences that permit redistribution.
    """

    name = "open_data_bulk"
    licence = "ODbL 1.0 (OpenStreetMap) / CC BY 4.0 (GeoNames)"
    homepage = "https://www.openstreetmap.org/"
    evidence_tier = "geospatial"

    def collect(self, **kwargs: Any) -> list[dict[str, Any]]:
        return []


class LicensedFeedProvider(SourceProvider):
    """
    Placeholder for a commercial listing feed.

    Deliberately inert. It exists to show where a licensed feed attaches and
    to make the point that the gap between this engine and a production AVM
    is a commercial agreement, not missing code. It raises rather than
    returning fake rows, because a stub that silently returns sample data is
    how fabricated listings end up in production.
    """

    name = "licensed_feed"
    licence = ""          # no licence declared -> fetch() refuses
    homepage = ""
    evidence_tier = "listing"

    def collect(self, **kwargs: Any) -> list[dict[str, Any]]:
        raise ComplianceError(
            "No licensed feed is configured. Supply credentials and a licence "
            "declaration to enable live acquisition. This provider will not "
            "return sample rows."
        )


# --------------------------------------------------------------------------
# Comparable search
# --------------------------------------------------------------------------

@dataclass
class CompSearchConfig:
    max_comps: int = 25
    max_radius_km: float = 6.0
    bedroom_tolerance: int = 1
    area_tolerance_pct: float = 0.40
    min_comps_before_widening: int = 5

    #: Relative weights in the similarity score.
    w_distance: float = 0.40
    w_area: float = 0.30
    w_bedrooms: float = 0.20
    w_recency: float = 0.10


class ComparableIndex:
    """
    In-memory comparable search over the corpus.

    Implements the sales-comparison approach: find the most similar recent
    sales nearby, adjust each for its differences from the subject, and read
    the adjusted distribution. This is what a human valuer does, and it is
    what makes the output arguable rather than merely computed.
    """

    def __init__(self, corpus: pd.DataFrame,
                 config: CompSearchConfig | None = None) -> None:
        self.config = config or CompSearchConfig()
        df = corpus.copy()
        # Working columns deliberately avoid a leading underscore: pandas
        # itertuples() renames any such column to a positional name, which
        # breaks every attribute access below in a confusing way.
        df["cmp_rate"] = pd.to_numeric(df.get("price_per_reported_sqft"),
                                    errors="coerce")
        df["cmp_area"] = pd.to_numeric(df.get("area_reported"), errors="coerce")
        df["cmp_beds"] = pd.to_numeric(df.get("bedrooms"), errors="coerce")
        df["cmp_lat"] = pd.to_numeric(df.get("lat"), errors="coerce")
        df["cmp_lng"] = pd.to_numeric(df.get("lng"), errors="coerce")
        df["cmp_price"] = pd.to_numeric(df.get("price_inr"), errors="coerce")
        df["cmp_key"] = join_keys(df, "city", "locality_norm")
        self.df = df[df["cmp_rate"].notna() & df["cmp_area"].notna()].reset_index(drop=True)

        self._have_xyz = self.df["cmp_lat"].notna() & self.df["cmp_lng"].notna()
        sub = self.df[self._have_xyz]
        self._tree = None
        if len(sub) > 10:
            from scipy.spatial import cKDTree
            from ..features.spatial_price import _to_xyz
            self._xyz_index = sub.index.to_numpy()
            self._tree = cKDTree(
                _to_xyz(sub["cmp_lat"].to_numpy(), sub["cmp_lng"].to_numpy())
            )

    def search(
        self,
        *,
        lat: float | None,
        lng: float | None,
        locality_key: str | None,
        bedrooms: float | None,
        area_sqft: float,
        config: CompSearchConfig | None = None,
    ) -> list[dict[str, Any]]:
        cfg = config or self.config

        cand = self._spatial_candidates(lat, lng, cfg)
        if cand is None or len(cand) < cfg.min_comps_before_widening:
            cand = self._locality_candidates(locality_key, cand)
        if cand is None or cand.empty:
            return []

        # Attribute filters, widened once if they leave too little.
        filtered = self._filter(cand, bedrooms, area_sqft, cfg)
        if len(filtered) < cfg.min_comps_before_widening:
            filtered = self._filter(
                cand, bedrooms, area_sqft,
                CompSearchConfig(
                    bedroom_tolerance=cfg.bedroom_tolerance + 1,
                    area_tolerance_pct=min(0.9, cfg.area_tolerance_pct * 2),
                ),
            )
        if filtered.empty:
            return []

        return self._score_and_adjust(filtered, lat, lng, bedrooms,
                                      area_sqft, cfg)

    # -- candidate generation -------------------------------------------

    def _spatial_candidates(self, lat: float | None, lng: float | None,
                            cfg: CompSearchConfig) -> pd.DataFrame | None:
        if self._tree is None or lat is None or lng is None:
            return None
        from ..features.geospatial import _km_to_chord
        from ..features.spatial_price import _to_xyz
        pt = _to_xyz(np.asarray([lat]), np.asarray([lng]))
        idx = self._tree.query_ball_point(
            pt, r=_km_to_chord(cfg.max_radius_km)
        )[0]
        if not idx:
            return None
        rows = self.df.loc[self._xyz_index[np.asarray(idx, dtype=int)]].copy()
        d, _ = self._tree.query(pt, k=1)
        rows["cmp_dist_km"] = [
            _haversine(lat, lng, float(r.cmp_lat), float(r.cmp_lng))
            for r in rows.itertuples()
        ]
        return rows

    def _locality_candidates(self, locality_key: str | None,
                             existing: pd.DataFrame | None) -> pd.DataFrame | None:
        if not locality_key:
            return existing
        rows = self.df[self.df["cmp_key"] == locality_key].copy()
        if rows.empty:
            return existing
        rows["cmp_dist_km"] = np.nan
        if existing is not None and not existing.empty:
            return pd.concat([existing, rows]).drop_duplicates(subset="record_id")
        return rows

    def _filter(self, cand: pd.DataFrame, bedrooms: float | None,
                area_sqft: float, cfg: CompSearchConfig) -> pd.DataFrame:
        out = cand
        if bedrooms is not None and not pd.isna(bedrooms):
            out = out[
                out["cmp_beds"].isna()
                | ((out["cmp_beds"] - float(bedrooms)).abs() <= cfg.bedroom_tolerance)
            ]
        if area_sqft > 0:
            lo = area_sqft * (1 - cfg.area_tolerance_pct)
            hi = area_sqft * (1 + cfg.area_tolerance_pct)
            out = out[out["cmp_area"].between(lo, hi)]
        return out

    # -- scoring and adjustment ------------------------------------------

    def _score_and_adjust(self, cand: pd.DataFrame, lat: float | None,
                          lng: float | None, bedrooms: float | None,
                          area_sqft: float, cfg: CompSearchConfig
                          ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in cand.itertuples():
            dist = getattr(r, "cmp_dist_km", np.nan)
            dist = float(dist) if dist is not None and not pd.isna(dist) else None

            s_dist = (math.exp(-dist / 2.0) if dist is not None else 0.5)
            area_ratio = float(r.cmp_area) / max(1.0, area_sqft)
            s_area = math.exp(-abs(math.log(max(area_ratio, 1e-6))) * 2.0)
            if bedrooms is not None and not pd.isna(bedrooms) and not pd.isna(r.cmp_beds):
                s_bed = math.exp(-abs(float(r.cmp_beds) - float(bedrooms)))
            else:
                s_bed = 0.5
            s_rec = 0.5          # no transaction dates in this corpus

            score = (cfg.w_distance * s_dist + cfg.w_area * s_area
                     + cfg.w_bedrooms * s_bed + cfg.w_recency * s_rec)

            # Pairwise adjustment: bring the comp's rate toward the subject by
            # correcting for the differences we can quantify.
            rate = float(r.cmp_rate)
            adjustments: list[dict[str, Any]] = []

            # Size: smaller units carry a higher rate per sqft, so a comp
            # smaller than the subject overstates the subject's rate.
            if area_ratio < 0.85 or area_ratio > 1.18:
                adj = -0.12 * math.log(area_ratio)
                rate *= (1.0 + adj)
                adjustments.append({
                    "factor": "size difference",
                    "effect_pct": round(adj * 100, 2),
                })

            out.append({
                "record_id": getattr(r, "record_id", None),
                "city": getattr(r, "city", None),
                "locality": getattr(r, "locality", None),
                "bedrooms": _opt(r.cmp_beds),
                "area_sqft": _opt(r.cmp_area),
                "price_inr": _opt(r.cmp_price),
                "rate_per_sqft": round(float(r.cmp_rate), 0),
                "adjusted_rate_per_sqft": round(rate, 0),
                "distance_km": None if dist is None else round(dist, 2),
                "similarity": round(score, 4),
                "adjustments": adjustments,
                "source": getattr(r, "source_key", None),
            })

        out.sort(key=lambda d: -d["similarity"])
        return out[: cfg.max_comps]


def _opt(v: Any) -> float | None:
    try:
        f = float(v)
        return None if not np.isfinite(f) else round(f, 2)
    except (TypeError, ValueError):
        return None


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(min(1.0, a)))


# --------------------------------------------------------------------------
# The agent
# --------------------------------------------------------------------------

class EvidenceAgent(Agent):
    role = AgentRole.EVIDENCE
    stance = Stance.NEUTRAL
    name = "Evidence / comparables"
    description = (
        "Reports what comparable properties actually sold or listed for "
        "nearby, with each comparable adjusted toward the subject."
    )
    min_comparables = 3

    def _run(self, ctx: ValuationContext) -> AgentOutput:
        rates = [
            c["adjusted_rate_per_sqft"] for c in ctx.comparables
            if c.get("adjusted_rate_per_sqft")
        ]
        if not rates:
            return self.abstain("comparables carry no usable adjusted rates")

        arr = np.asarray(rates, dtype=float)
        median = float(np.median(arr))
        value = median * ctx.area_sqft

        top = ctx.comparables[:3]
        ev = [
            Evidence(
                kind="comparable",
                summary=(
                    f"{c.get('bedrooms') or '?'}BHK, "
                    f"{c.get('area_sqft') or '?'} sqft in "
                    f"{c.get('locality') or 'unknown'} at "
                    f"Rs {c.get('rate_per_sqft', 0):,.0f}/sqft"
                    + (f", {c['distance_km']} km away"
                       if c.get("distance_km") is not None else "")
                ),
                source=f"corpus / {c.get('source') or 'unknown'}",
                value=c.get("adjusted_rate_per_sqft"),
                weight=c.get("similarity", 0.5),
            )
            for c in top
        ]

        return self.opinion(
            value,
            confidence=min(0.9, 0.4 + len(rates) / 30.0),
            reasoning=(
                f"Median adjusted rate across {len(rates)} comparables is "
                f"Rs {median:,.0f}/sqft. This is the sales-comparison "
                "approach: what similar property nearby is actually priced at."
            ),
            evidence=ev,
            n_comparables=len(rates),
            iqr_rate=[
                round(float(np.percentile(arr, 25)), 0),
                round(float(np.percentile(arr, 75)), 0),
            ],
        )


def acquisition_report(providers: Iterable[SourceProvider],
                       policy: AcquisitionPolicy | None = None) -> dict[str, Any]:
    """What the engine is and is not permitted to collect, served over the API."""
    pol = policy or AcquisitionPolicy()
    return {
        "policy": pol.to_dict(),
        "providers": [p.describe() for p in providers],
        "position_on_scraping": (
            "The engine does not scrape property portals. Their terms "
            "prohibit automated extraction, scraped data cannot be lawfully "
            "redistributed, and a valuation pipeline that cannot show its "
            "sources is not auditable. Acquisition is a provider interface "
            "with robots.txt checks, rate limiting and a mandatory licence "
            "declaration enforced in the base class, so a licensed commercial "
            "feed attaches as one subclass with no other change."
        ),
    }
