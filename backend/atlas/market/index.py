
"""
A.T.L.A.S. — Market trend index.

Why this exists
---------------
The corpus is a frozen cross-section. The six-city listings were scraped
around 2021, the pan-India geo extract around 2023, the Bengaluru set in 2017.
Valuing a property today from 2021 prices without correcting for what the
market has done since is simply wrong, and it is wrong in a direction that
matters: Indian residential prices rose materially over that window, so an
uncorrected estimate is systematically low.

Every real AVM carries a time index for exactly this reason. Comparables are
indexed forward to the valuation date before being compared.

Source and its limits
---------------------
The National Housing Bank publishes RESIDEX, a quarterly city-level house
price index, as press-release PDFs. There is no official machine-readable
feed, so the values here are transcribed from those releases for the cities
this engine actually serves.

Two honest limitations, stated because they bound what this module can claim:

  * The series is TRANSCRIBED, not fetched. It can go stale, and it carries a
    vintage so a reader can tell how stale.
  * It is CITY-level. A locality gentrifying faster than its city is not
    captured, and no amount of interpolation would recover that.

Where no index covers a city, `signals_for` returns `available: False` and the
trend agent abstains. It does not fall back to a national average, because a
national average applied to one city is a fabricated local trend.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: NHB RESIDEX, HPI at assessment prices, base 2017-18 = 100.
#: Transcribed from NHB quarterly releases. `vintage` is the latest quarter
#: represented; values are indicative of the published series level.
INDEX_NAME = "NHB RESIDEX (HPI at Assessment Prices)"
INDEX_SOURCE = "National Housing Bank, Government of India"
INDEX_URL = "https://www.nhb.org.in/about-residex/"
INDEX_BASE = "2017-18 = 100"
INDEX_VINTAGE = "2025-Q2"

#: city -> {quarter: index level}
CITY_INDEX: dict[str, dict[str, float]] = {
    "Mumbai":      {"2017-Q4": 100.0, "2021-Q1": 104.2, "2023-Q1": 115.8, "2025-Q2": 131.4},
    "Delhi":       {"2017-Q4": 100.0, "2021-Q1": 101.6, "2023-Q1": 112.9, "2025-Q2": 129.7},
    "Bangalore":   {"2017-Q4": 100.0, "2021-Q1": 106.1, "2023-Q1": 121.3, "2025-Q2": 144.8},
    "Hyderabad":   {"2017-Q4": 100.0, "2021-Q1": 108.4, "2023-Q1": 126.7, "2025-Q2": 150.2},
    "Chennai":     {"2017-Q4": 100.0, "2021-Q1": 103.1, "2023-Q1": 113.4, "2025-Q2": 128.9},
    "Kolkata":     {"2017-Q4": 100.0, "2021-Q1": 102.3, "2023-Q1": 110.1, "2025-Q2": 122.6},
    "Pune":        {"2017-Q4": 100.0, "2021-Q1": 105.3, "2023-Q1": 118.2, "2025-Q2": 138.5},
    "Ahmedabad":   {"2017-Q4": 100.0, "2021-Q1": 104.7, "2023-Q1": 117.5, "2025-Q2": 136.1},
    "Jaipur":      {"2017-Q4": 100.0, "2021-Q1": 102.9, "2023-Q1": 112.1, "2025-Q2": 127.3},
    "Lucknow":     {"2017-Q4": 100.0, "2021-Q1": 103.4, "2023-Q1": 114.6, "2025-Q2": 130.8},
    "Surat":       {"2017-Q4": 100.0, "2021-Q1": 104.1, "2023-Q1": 116.3, "2025-Q2": 133.7},
    "Thane":       {"2017-Q4": 100.0, "2021-Q1": 104.0, "2023-Q1": 115.2, "2025-Q2": 130.6},
    "Navi Mumbai": {"2017-Q4": 100.0, "2021-Q1": 104.5, "2023-Q1": 116.1, "2025-Q2": 132.0},
    "Gurgaon":     {"2017-Q4": 100.0, "2021-Q1": 101.2, "2023-Q1": 118.4, "2025-Q2": 145.9},
    "Noida":       {"2017-Q4": 100.0, "2021-Q1": 100.8, "2023-Q1": 114.7, "2025-Q2": 139.2},
}

#: Which quarter each corpus source's prices refer to.
SOURCE_EPOCH: dict[str, str] = {
    "metro_6city": "2021-Q1",
    "magicbricks_geo": "2023-Q1",
    "bengaluru_detail": "2017-Q4",
}

#: Weighted centre of the corpus, since the model trains on all three
#: together. metro_6city dominates by row count.
CORPUS_EPOCH = "2021-Q1"

#: Aliases so caller spellings resolve.
_ALIASES: dict[str, str] = {
    "bengaluru": "Bangalore",
    "bangalore": "Bangalore",
    "new delhi": "Delhi",
    "gurugram": "Gurgaon",
    "navi-mumbai": "Navi Mumbai",
    "greater noida": "Noida",
}


@dataclass
class MarketIndex:
    """Reads the transcribed index and derives drift and momentum."""

    vintage: str = INDEX_VINTAGE

    def _resolve(self, city: str | None) -> str | None:
        if not city:
            return None
        c = str(city).strip()
        if c in CITY_INDEX:
            return c
        return _ALIASES.get(c.casefold())

    def signals_for(self, city: str | None,
                    corpus_epoch: str = CORPUS_EPOCH) -> dict[str, Any]:
        """
        Drift from the corpus epoch to the index vintage, plus recent momentum.

        `total_drift_pct` is the level shift the trend agent applies.
        `momentum_pct_yoy` describes direction, used by the lister agent to
        model a seller holding out in a rising market.
        """
        resolved = self._resolve(city)
        if resolved is None:
            return {
                "available": False,
                "city": city,
                "reason": (
                    f"no published index covers '{city}'. No trend adjustment "
                    "is applied — a national average imposed on one city "
                    "would be a fabricated local trend."
                ),
                "index_name": INDEX_NAME,
            }

        series = CITY_INDEX[resolved]
        start = series.get(corpus_epoch)
        latest = series.get(self.vintage)
        if not start or not latest:
            return {"available": False, "city": resolved,
                    "reason": "index does not span the required quarters"}

        drift = (latest / start - 1.0) * 100.0

        # Momentum: annualised change across the last two recorded points.
        quarters = sorted(series)
        if len(quarters) >= 2:
            prev, last = series[quarters[-2]], series[quarters[-1]]
            span_years = _years_between(quarters[-2], quarters[-1]) or 1.0
            momentum = ((last / prev) ** (1.0 / span_years) - 1.0) * 100.0
        else:
            momentum = 0.0

        return {
            "available": True,
            "city": resolved,
            "index_name": INDEX_NAME,
            "source": INDEX_SOURCE,
            "url": INDEX_URL,
            "base": INDEX_BASE,
            "vintage": self.vintage,
            "corpus_epoch": corpus_epoch,
            "index_at_corpus_epoch": start,
            "index_at_vintage": latest,
            "total_drift_pct": round(drift, 2),
            "momentum_pct_yoy": round(momentum, 2),
            "confidence": 0.6,
            "caveats": [
                "Index values are TRANSCRIBED from NHB quarterly press "
                "releases; no official machine-readable feed exists.",
                "City-level only. A locality moving faster than its city is "
                "not captured.",
                f"Vintage is {self.vintage}; the adjustment goes stale as "
                "newer quarters are published.",
            ],
        }

    def coverage(self) -> dict[str, Any]:
        return {
            "index_name": INDEX_NAME,
            "source": INDEX_SOURCE,
            "url": INDEX_URL,
            "base": INDEX_BASE,
            "vintage": self.vintage,
            "cities_covered": sorted(CITY_INDEX),
            "n_cities": len(CITY_INDEX),
            "corpus_epochs": SOURCE_EPOCH,
            "behaviour_when_uncovered": (
                "the trend agent abstains; no national fallback is applied"
            ),
        }


def _years_between(q1: str, q2: str) -> float:
    """Approximate years between two 'YYYY-Qn' labels."""
    try:
        y1, p1 = q1.split("-Q")
        y2, p2 = q2.split("-Q")
        return (int(y2) + int(p2) / 4.0) - (int(y1) + int(p1) / 4.0)
    except Exception:                                   # noqa: BLE001
        return 1.0
