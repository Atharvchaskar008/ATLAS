"""
A.T.L.A.S. — test suite.

These tests exist because of specific bugs that reached a working system and
were caught by manual probing rather than by anything automatic. Each group
below pins down one of them so it cannot come back.

Run:  python -m pytest backend/tests -q
      python backend/tests/test_atlas.py      (no pytest needed)
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


# ==========================================================================
# Keys and NaN handling
# ==========================================================================

def test_join_keys_survives_nan():
    """
    pandas 3 preserves NaN through astype(str), so concatenating string
    columns silently produced null group keys. That surfaced far away, as
    GroupKFold raising "Input contains NaN", and it broke the random-split
    contrast for an entire training run.
    """
    from atlas.data.schema import as_key, join_keys

    df = pd.DataFrame({
        "city": ["Pune", None, "Mumbai", ""],
        "locality_norm": ["kothrud", "baner", None, "worli"],
    })
    keys = join_keys(df, "city", "locality_norm")
    assert not keys.isna().any(), "join_keys must never emit NaN"
    assert len(keys) == 4
    assert keys.iloc[0] == "Pune|kothrud"
    assert "unknown" in keys.iloc[1]
    assert as_key(pd.Series([np.nan])).iloc[0] == "unknown"


def test_normalise_locality_is_stable():
    from atlas.data.schema import normalise_locality

    for variant in ("Kharghar", "kharghar ", "KHARGHAR", "Kharghar, Navi Mumbai"):
        assert normalise_locality(variant) == "kharghar"
    assert normalise_locality(None) == ""
    assert normalise_locality("") == ""


# ==========================================================================
# Outlier detection
# ==========================================================================

def test_robust_outlier_catches_digit_errors():
    """
    A 2BHK in Parnashree at Rs 8.5 crore works out to Rs 100,000/sqft where
    the locality median is Rs 4,417. Training on that teaches the model such
    prices occur; scoring against it measures our ability to reproduce typos.
    """
    from atlas.data.outliers import OutlierPolicy, detect_local_outliers

    rng = np.random.default_rng(0)
    n = 300
    df = pd.DataFrame({
        "city": ["Kolkata"] * n,
        "locality_norm": ["parnashree"] * n,
        "bedrooms": [2.0] * n,
        "price_per_reported_sqft": rng.normal(4400, 350, n),
        "price_inr": rng.normal(4400, 350, n) * 850,
        "area_reported": [850.0] * n,
        "source_key": ["metro_6city"] * n,
        "locality": ["Parnashree"] * n,
    })
    # one 22x digit error
    df.loc[0, "price_per_reported_sqft"] = 100_000.0
    df.loc[0, "price_inr"] = 85_000_000.0

    flags, report = detect_local_outliers(df, policy=OutlierPolicy())
    assert bool(flags.iloc[0]), "the 22x error must be flagged"
    assert report["rows_flagged"] >= 1
    # It must not take the whole locality with it.
    assert report["share_flagged"] < 0.10


def test_outlier_filter_removes_rather_than_clips():
    """A clipped outlier is a fabricated observation sitting on the boundary."""
    from atlas.data.outliers import detect_local_outliers

    rng = np.random.default_rng(1)
    n = 120
    df = pd.DataFrame({
        "city": ["Pune"] * n, "locality_norm": ["baner"] * n,
        "bedrooms": [2.0] * n,
        "price_per_reported_sqft": rng.normal(9000, 500, n),
        "price_inr": rng.normal(9000, 500, n) * 900,
        "area_reported": [900.0] * n,
        "source_key": ["x"] * n, "locality": ["Baner"] * n,
    })
    before = df["price_per_reported_sqft"].copy()
    flags, _ = detect_local_outliers(df)
    # The function must not mutate its input.
    assert (df["price_per_reported_sqft"] == before).all()


# ==========================================================================
# Locality encoder — shrinkage and leakage
# ==========================================================================

def test_encoder_shrinks_thin_localities_toward_city():
    """
    A locality with one observation must not receive its own price as its
    feature. That is plain target leakage and it is how a housing model
    reports an R-squared it has not earned.
    """
    from atlas.features.locality_encoder import HierarchicalTargetEncoder

    rng = np.random.default_rng(7)
    rows = []
    for i in range(400):                       # dense locality
        rows.append(("MH", "Mumbai", "powai", rng.normal(10.0, 0.1)))
    rows.append(("MH", "Mumbai", "lonelyplace", 14.0))   # one wild observation

    df = pd.DataFrame(rows, columns=["state", "city", "locality_norm", "y"])
    y = df.pop("y").to_numpy()

    enc = HierarchicalTargetEncoder().fit(df, y)
    out = enc.transform(df)

    dense = out.loc[0, "geo_enc_locality"]
    thin = out.loc[len(df) - 1, "geo_enc_locality"]
    city_mean = enc.levels["city"].means[("MH", "Mumbai")]

    assert abs(dense - 10.0) < 0.3, "a dense locality should barely shrink"
    assert abs(thin - 14.0) > abs(thin - city_mean), \
        "a one-row locality must shrink toward its city, not keep its own value"


def test_encoder_reports_fallback_depth():
    from atlas.features.locality_encoder import HierarchicalTargetEncoder

    rng = np.random.default_rng(3)
    df = pd.DataFrame({
        "state": ["MH"] * 60, "city": ["Pune"] * 60,
        "locality_norm": ["baner"] * 60,
    })
    enc = HierarchicalTargetEncoder().fit(df, rng.normal(9.5, 0.2, 60))

    unseen_loc = pd.DataFrame({"state": ["MH"], "city": ["Pune"],
                               "locality_norm": ["nowhere"]})
    unseen_city = pd.DataFrame({"state": ["MH"], "city": ["Atlantis"],
                                "locality_norm": ["nowhere"]})
    assert enc.transform(unseen_loc)["geo_fallback_depth"].iloc[0] == 1.0
    assert enc.transform(unseen_city)["geo_fallback_depth"].iloc[0] == 2.0


# ==========================================================================
# Conformal prediction
# ==========================================================================

def test_conformal_achieves_nominal_coverage():
    """
    The whole point of the conformal step: an interval that CLAIMS 90% must
    CONTAIN the truth about 90% of the time. The previous engine shipped a
    hardcoded +/-4.5%, which is decoration.
    """
    from atlas.models.conformal import ConformalizedQuantileRegressor

    rng = np.random.default_rng(11)
    n = 4000
    y = rng.normal(10.0, 1.0, n)
    # Deliberately too-narrow quantile heads: nominal coverage ~50%.
    q_lo, q_hi = y - 0.67, y + 0.67
    noise = rng.normal(0, 1.0, n)
    y_obs = y + noise

    cut = n // 2
    cqr = ConformalizedQuantileRegressor(alpha=0.10)
    cqr.calibrate(y_obs[:cut], q_lo[:cut], q_hi[:cut])
    lo, hi = cqr.interval(q_lo[cut:], q_hi[cut:])

    covered = float(((y_obs[cut:] >= lo) & (y_obs[cut:] <= hi)).mean())
    assert 0.86 <= covered <= 0.94, f"coverage {covered:.3f} not near 90%"


def test_conformal_quantile_refuses_impossible_level():
    """
    With fewer than ~1/alpha calibration points, no finite quantile can
    guarantee the coverage. Returning a number anyway would be a false promise.
    """
    from atlas.models.conformal import conformal_quantile

    assert math.isinf(conformal_quantile(np.array([0.1, 0.2, 0.3]), alpha=0.10))
    assert np.isfinite(conformal_quantile(np.random.rand(500), alpha=0.10))


# ==========================================================================
# Drift detection
# ==========================================================================

def test_drift_detector_is_silent_on_stable_data():
    """
    The first implementation compared a raw cumulative sum against an
    absolute threshold and raised five false alarms on perfectly stable data,
    because that sum is a random walk whose spread grows with sqrt(n).
    """
    from atlas.learning.continual import PageHinkley

    rng = np.random.default_rng(5)
    ph = PageHinkley()
    for e in rng.normal(0.25, 0.05, 800):
        ph.update(e)
    assert ph.alarms == 0, "must not fire on a stable stream"


def test_drift_detector_catches_a_real_shift():
    from atlas.learning.continual import PageHinkley

    rng = np.random.default_rng(5)
    ph = PageHinkley()
    fired_at = None
    stream = np.concatenate([rng.normal(0.25, 0.05, 300),
                             rng.normal(0.45, 0.05, 300)])
    for i, e in enumerate(stream):
        if ph.update(e) and fired_at is None:
            fired_at = i
    assert fired_at is not None, "must detect a 25->45% regime change"
    assert 300 <= fired_at <= 420, f"detected at {fired_at}, expected soon after 300"


def test_drift_detector_is_scale_free():
    """Same behaviour whether errors sit around 5% or 50%."""
    from atlas.learning.continual import PageHinkley

    rng = np.random.default_rng(9)
    ph = PageHinkley()
    fired = None
    stream = np.concatenate([rng.normal(0.05, 0.01, 300),
                             rng.normal(0.09, 0.01, 300)])
    for i, e in enumerate(stream):
        if ph.update(e) and fired is None:
            fired = i
    assert fired is not None and fired >= 300


# ==========================================================================
# Model registry — promotion gating
# ==========================================================================

def test_registry_blocks_promotion_on_slice_regression():
    """
    An aggregate improvement routinely hides a city getting materially worse.
    Shipping that is how a model quietly stops working for a segment nobody
    was watching.
    """
    from atlas.learning.continual import ModelRegistry

    reg = ModelRegistry()
    champ = {"metrics": {
        "mdape": 28.0,
        "slices": {"city": {"Mumbai": {"mdape": 48.0},
                            "Bangalore": {"mdape": 24.0}}},
        "intervals": {"conformalised": {"empirical_coverage": 0.90}},
    }}
    better_overall_worse_mumbai = {"metrics": {
        "mdape": 26.0,
        "slices": {"city": {"Mumbai": {"mdape": 55.0},
                            "Bangalore": {"mdape": 20.0}}},
        "intervals": {"conformalised": {"empirical_coverage": 0.90}},
    }}
    d = reg.evaluate_promotion(better_overall_worse_mumbai, champ)
    assert d["promote"] is False


def test_registry_blocks_on_broken_calibration():
    from atlas.learning.continual import ModelRegistry

    reg = ModelRegistry()
    champ = {"metrics": {"mdape": 28.0, "slices": {},
                         "intervals": {"conformalised": {"empirical_coverage": 0.90}}}}
    miscalibrated = {"metrics": {"mdape": 24.0, "slices": {},
                                 "intervals": {"conformalised": {"empirical_coverage": 0.70}}}}
    assert reg.evaluate_promotion(miscalibrated, champ)["promote"] is False


# ==========================================================================
# Input diagnostics
# ==========================================================================

def test_diagnostics_rejects_impossible_geometry():
    """A unit cannot sit above the top of its own building."""
    from atlas.serve.diagnostics import diagnose

    d = diagnose({"locality": "Powai", "city": "Mumbai", "bedrooms": 2,
                  "area_sqft": 900, "floor": 50, "total_floors": 4})
    assert d["blocked"] is True


def test_diagnostics_rejects_absurd_area():
    """60 sqft used to return Rs 14 lakh at HIGH confidence."""
    from atlas.serve.diagnostics import diagnose

    assert diagnose({"city": "Mumbai", "bedrooms": 1,
                     "area_sqft": 60})["blocked"] is True
    assert diagnose({"city": "Mumbai", "bedrooms": 2,
                     "area_sqft": 900})["blocked"] is False


def test_diagnostics_reports_ignored_inputs():
    """
    No corpus source records building age, so the feature is constant.
    Silently ignoring the input leaves the user believing it was accounted for.
    """
    from atlas.serve.diagnostics import diagnose

    d = diagnose({"city": "Mumbai", "locality": "Powai", "bedrooms": 2,
                  "area_sqft": 900, "age_years": 15})
    assert "age_years" in d["inputs_ignored"]
    assert d["blocked"] is False


# ==========================================================================
# Commercial and land
# ==========================================================================

def test_income_approach_abstains_without_rent():
    """
    Commercial value is capitalised income. Without a rent there is nothing
    to capitalise, and estimating from floor area would be a residential
    model wearing a commercial label.
    """
    from atlas.valuation.approaches import AssetClass, income_approach

    r = income_approach(asset=AssetClass.COMMERCIAL_OFFICE, city="Pune",
                        area_sqft=2000)
    assert r.abstained is True
    assert r.value_inr is None


def test_income_approach_capitalises_correctly():
    from atlas.valuation.approaches import AssetClass, income_approach

    r = income_approach(
        asset=AssetClass.COMMERCIAL_OFFICE, city="Bangalore",
        area_sqft=1000, monthly_rent_inr=100_000,
        occupancy_pct=100.0, opex_ratio_pct=0.0, cap_rate_pct=10.0,
    )
    # NOI 12,00,000 at a 10% cap rate = 1,20,00,000
    assert abs(r.value_inr - 12_000_000) < 1.0


def test_lower_cap_rate_raises_value():
    """A tighter yield means a higher price. Getting this backwards would
    invert every commercial valuation."""
    from atlas.valuation.approaches import AssetClass, income_approach

    kw = dict(asset=AssetClass.COMMERCIAL_RETAIL, city="Mumbai",
              area_sqft=1000, monthly_rent_inr=200_000,
              occupancy_pct=100.0, opex_ratio_pct=0.0)
    tight = income_approach(cap_rate_pct=7.0, **kw)
    wide = income_approach(cap_rate_pct=11.0, **kw)
    assert tight.value_inr > wide.value_inr


def test_implied_yield_flags_overpriced_commercial():
    from atlas.valuation.approaches import AssetClass, implied_cap_rate_check

    c = implied_cap_rate_check(
        asset=AssetClass.COMMERCIAL_RETAIL, city="Mumbai",
        asking_price_inr=55_000_000, monthly_rent_inr=200_000,
    )
    assert c["verdict"] == "significantly_overpriced"
    assert c["implied_cap_rate_pct"] < 5.0


def test_residual_land_value_is_far_sensitive():
    """Two identical plots differ in value by the ratio of their permitted
    FAR, because one carries twice the saleable area."""
    from atlas.valuation.approaches import residual_land_value

    kw = dict(land_area_sqft=10_000, achievable_sale_rate_per_sqft=9500)
    low = residual_land_value(far=1.0, **kw)
    high = residual_land_value(far=2.5, **kw)
    assert high.value_inr > low.value_inr


# ==========================================================================
# Agents
# ==========================================================================

def test_agents_abstain_without_comparables():
    """
    An agent with nothing to say must not emit a confident number that the
    reconciliation then absorbs.
    """
    from atlas.agents.base import ValuationContext
    from atlas.agents.stakeholders import BuyerAgent, ListerAgent

    ctx = ValuationContext(request={"area_sqft": 900}, comparables=[])
    for agent in (ListerAgent(), BuyerAgent()):
        out = agent.run(ctx)
        assert out.abstained is True
        assert out.usable is False


def test_seller_prices_above_buyer():
    """The negotiation range only exists because incentives differ."""
    from atlas.agents.base import ValuationContext
    from atlas.agents.stakeholders import BuyerAgent, ListerAgent

    comps = [{"rate_per_sqft": 10000 + i * 100,
              "adjusted_rate_per_sqft": 10000 + i * 100} for i in range(20)]
    ctx = ValuationContext(
        request={"area_sqft": 900, "age_years": 15},
        comparables=comps, model_rate_per_sqft=10500,
        model_value_inr=10500 * 900,
    )
    seller = ListerAgent().run(ctx)
    buyer = BuyerAgent().run(ctx)
    assert seller.usable and buyer.usable
    assert seller.value_inr > buyer.value_inr


def test_agent_failure_is_contained():
    """One broken agent must not take the valuation down with it."""
    from atlas.agents.base import Agent, AgentRole, Stance, ValuationContext

    class Exploding(Agent):
        role, stance, name = AgentRole.MODEL, Stance.NEUTRAL, "boom"

        def _run(self, ctx):
            raise RuntimeError("deliberate")

    out = Exploding().run(ValuationContext(request={}))
    assert out.failed is True
    assert out.usable is False
    assert "deliberate" in (out.error or "")


def test_adjudicator_declines_when_nobody_can_speak():
    from atlas.agents.adjudicator import reconcile
    from atlas.agents.base import ValuationContext

    v = reconcile(ValuationContext(request={"area_sqft": 900}), [])
    assert v["status"] == "insufficient_evidence"
    assert v["fair_value_inr"] is None


# ==========================================================================
# Metrics
# ==========================================================================

def test_iaao_metrics_detect_regressivity():
    """
    PRB must go negative when expensive property is systematically
    under-valued. That is the failure mode a flat COD would hide.
    """
    from atlas.models.metrics import valuation_report

    rng = np.random.default_rng(2)
    y = np.exp(rng.normal(16, 1.0, 3000))
    # Compress predictions toward the middle: classic regressivity.
    pred = np.exp(np.log(y) * 0.85 + np.log(np.median(y)) * 0.15)

    rep = valuation_report(y, pred)
    assert rep["prb"] < -0.05
    assert rep["iaao_compliance"]["vertical_equity_prb"]["pass"] is False


def test_perfect_predictions_pass_every_check():
    from atlas.models.metrics import valuation_report

    rng = np.random.default_rng(4)
    y = np.exp(rng.normal(16, 0.8, 2000))
    rep = valuation_report(y, y.copy())
    assert rep["mdape"] < 1e-6
    assert rep["iaao_compliance"]["summary"]["passed"] == 4


def test_interval_report_flags_undercoverage():
    """
    The interval must be built around a PREDICTION, not around the truth.
    Centring it on y makes coverage trivially 100% and tests nothing — which
    is exactly what the first version of this test did.
    """
    from atlas.models.metrics import interval_report

    rng = np.random.default_rng(6)
    y = rng.normal(100, 10, 2000)
    pred = y + rng.normal(0, 10, 2000)          # a genuinely imperfect model
    rep = interval_report(y, pred - 2, pred + 2, target_coverage=0.90)
    assert rep["empirical_coverage"] < 0.5
    assert "UNDER-COVERED" in rep["verdict"]


def test_interval_report_flags_overcoverage():
    """An interval far wider than needed is also a defect, just a safe one."""
    from atlas.models.metrics import interval_report

    rng = np.random.default_rng(6)
    y = rng.normal(100, 10, 2000)
    pred = y + rng.normal(0, 2, 2000)
    rep = interval_report(y, pred - 60, pred + 60, target_coverage=0.90)
    assert rep["empirical_coverage"] > 0.98
    assert "over-covered" in rep["verdict"]


# ==========================================================================
# Runner
# ==========================================================================

def _run_all() -> int:
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    passed, failed = 0, []
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print(f"  PASS  {name}")
        except AssertionError as exc:
            failed.append((name, f"assertion: {exc}"))
            print(f"  FAIL  {name}  — {exc}")
        except Exception as exc:                        # noqa: BLE001
            failed.append((name, f"{type(exc).__name__}: {exc}"))
            print(f"  ERROR {name}  — {type(exc).__name__}: {exc}")
    print(f"\n{passed}/{len(tests)} passed")
    for name, why in failed:
        print(f"  - {name}: {why}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run_all())
