"""
A.T.L.A.S. — Stakeholder agents.

Each agent below models one party to a property transaction. They receive
identical evidence and reach different conclusions, because their incentives
and their information sets genuinely differ. That disagreement is the product,
not a defect to be tuned away.

The behavioural parameters are not invented. Each is sourced to a documented
regularity in housing-market research or to Indian market practice, and each
carries its provenance in `BEHAVIOURAL_PARAMS` so a reviewer can challenge the
number rather than guess at it. Where a figure is a reasoned estimate rather
than a measured constant, it says so.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from .base import Agent, AgentOutput, AgentRole, Evidence, Stance, ValuationContext


# --------------------------------------------------------------------------
# Behavioural parameters, with provenance
# --------------------------------------------------------------------------

BEHAVIOURAL_PARAMS: dict[str, dict[str, Any]] = {
    "ask_to_sale_spread": {
        "value": 0.08,
        "range": [0.05, 0.15],
        "basis": (
            "Indian residential asking prices are quoted above achieved sale "
            "prices to preserve negotiating room. Reported industry estimates "
            "cluster in the 5-15% band; 8% is used as a central value."
        ),
        "status": "reasoned estimate, not measured on this corpus",
        "sensitivity": "directly scales the lister-to-buyer spread",
    },
    "seller_anchor_percentile": {
        "value": 75,
        "basis": (
            "Sellers anchor on the best comparable they can point to, not the "
            "median. Anchoring on favourable reference points is one of the "
            "most robust findings in behavioural price research."
        ),
        "status": "modelling choice",
    },
    "buyer_anchor_percentile": {
        "value": 30,
        "basis": (
            "Buyers anchor on the cheapest credible comparable and treat it as "
            "the achievable price. The asymmetry with the seller percentile is "
            "what produces a negotiation range rather than a point."
        ),
        "status": "modelling choice",
    },
    "lender_haircut": {
        "value": 0.15,
        "basis": (
            "Lenders value collateral for forced-sale realisation, not open "
            "market value, and apply a margin for distress discount and "
            "disposal cost. 10-20% is typical practice."
        ),
        "status": "reasoned estimate",
    },
    "max_ltv": {
        "value": 0.80,
        "basis": (
            "RBI LTV ceiling for housing loans above Rs 30 lakh is 75-80%; 80% "
            "is the common retail case."
        ),
        "status": "regulatory, India",
    },
    "broker_time_preference": {
        "value": 0.03,
        "basis": (
            "A broker is paid on completion, so a deal that closes now beats a "
            "higher deal that may not close. Modelled as a discount applied to "
            "the clearing price to raise transaction probability."
        ),
        "status": "modelling choice",
    },
    "illiquidity_discount_thin_market": {
        "value": 0.07,
        "basis": (
            "Where few comparables exist the buyer faces resale uncertainty and "
            "prices it in. Applied only when the local comparable count is low."
        ),
        "status": "reasoned estimate",
    },
}


def _percentile(values: list[float], pct: float, default: float) -> float:
    if not values:
        return default
    return float(np.percentile(np.asarray(values, dtype=float), pct))


def _comp_evidence(ctx: ValuationContext, pct: float, label: str) -> Evidence | None:
    rates = ctx.comps_rates()
    if not rates:
        return None
    v = _percentile(rates, pct, 0.0)
    return Evidence(
        kind="comparable_statistic",
        summary=(
            f"{label}: Rs {v:,.0f}/sqft (p{pct:.0f} of {len(rates)} "
            f"comparable listings)"
        ),
        source="corpus comparable search",
        value=round(v, 2),
        weight=min(1.0, len(rates) / 20.0),
    )


# --------------------------------------------------------------------------
# Model agent — the statistical baseline
# --------------------------------------------------------------------------

class ModelAgent(Agent):
    role = AgentRole.MODEL
    stance = Stance.NEUTRAL
    name = "Statistical model"
    description = (
        "The trained ensemble's own estimate, with its conformal interval. "
        "Carries no stakeholder incentive and anchors the panel."
    )

    def _run(self, ctx: ValuationContext) -> AgentOutput:
        if not ctx.model_value_inr or ctx.model_value_inr <= 0:
            return self.abstain("statistical model produced no estimate")

        ev = [Evidence(
            kind="statistic",
            summary=(
                f"Ensemble estimate Rs {ctx.model_value_inr:,.0f} "
                f"(Rs {ctx.model_rate_per_sqft or 0:,.0f}/sqft)"
            ),
            source="LightGBM + CatBoost + embedding-net stack, "
                   "validated on held-out localities",
            value=round(ctx.model_value_inr, 0),
        )]
        if ctx.model_interval:
            lo, hi = ctx.model_interval
            ev.append(Evidence(
                kind="statistic",
                summary=f"90% conformal interval Rs {lo:,.0f} - Rs {hi:,.0f}",
                source="conformalised quantile regression",
                value=[round(lo, 0), round(hi, 0)],
            ))

        tier = (ctx.model_confidence or {}).get("tier", "unknown")
        conf = {"high": 0.85, "moderate": 0.6, "low": 0.35}.get(tier, 0.4)

        return self.opinion(
            ctx.model_value_inr, conf,
            reasoning=(
                f"Trained ensemble estimate with {tier} confidence, based on "
                f"{(ctx.model_confidence or {}).get('locality_records', 0)} "
                "records in this locality."
            ),
            evidence=ev,
            model_confidence_tier=tier,
        )


# --------------------------------------------------------------------------
# Lister agent — argues the price up
# --------------------------------------------------------------------------

class ListerAgent(Agent):
    role = AgentRole.LISTER
    stance = Stance.OPTIMISTIC
    name = "Lister / seller"
    description = (
        "Models the seller's asking price: anchors on the strongest "
        "comparable on the street, adds negotiating room, and credits every "
        "positive attribute at full value."
    )
    min_comparables = 3

    def _run(self, ctx: ValuationContext) -> AgentOutput:
        rates = ctx.comps_rates()
        anchor_pct = BEHAVIOURAL_PARAMS["seller_anchor_percentile"]["value"]
        base_rate = _percentile(rates, anchor_pct, ctx.model_rate_per_sqft or 0.0)
        if base_rate <= 0:
            return self.abstain("no usable comparable rate to anchor on")

        adjustments: list[dict[str, Any]] = []
        rate = base_rate

        # Negotiating room: the ask is deliberately above expected realisation.
        spread = BEHAVIOURAL_PARAMS["ask_to_sale_spread"]["value"]
        rate *= (1.0 + spread)
        adjustments.append({
            "factor": "negotiating margin",
            "effect_pct": round(spread * 100, 2),
            "why": "asking prices are quoted above expected realisation",
        })

        # Sellers credit amenities at full value; buyers discount them.
        req = ctx.request
        amen = _amenity_strength(req)
        if amen > 0:
            bump = 0.04 * amen
            rate *= (1.0 + bump)
            adjustments.append({
                "factor": "amenities credited in full",
                "effect_pct": round(bump * 100, 2),
                "why": "seller prices the project's facilities at full value",
            })

        # A seller in a rising market holds out for tomorrow's price.
        momentum = float((ctx.market_signals or {}).get("momentum_pct_yoy", 0.0))
        if momentum > 0:
            bump = min(0.05, momentum / 100.0 * 0.5)
            rate *= (1.0 + bump)
            adjustments.append({
                "factor": "rising market",
                "effect_pct": round(bump * 100, 2),
                "why": f"locality trending {momentum:.1f}% YoY; seller holds out",
            })

        value = rate * ctx.area_sqft
        ev = [e for e in [_comp_evidence(ctx, anchor_pct, "Seller anchor")] if e]

        return self.opinion(
            value,
            confidence=min(0.8, 0.35 + len(rates) / 40.0),
            reasoning=(
                f"Anchored on the p{anchor_pct:.0f} comparable rate "
                f"(Rs {base_rate:,.0f}/sqft), added {spread:.0%} negotiating "
                "margin, and credited amenities at full value. This is what "
                "the property would be LISTED at, not what it would fetch."
            ),
            evidence=ev,
            adjustments=adjustments,
            anchor_rate=round(base_rate, 0),
            final_rate=round(rate, 0),
        )


# --------------------------------------------------------------------------
# Buyer agent — argues the price down
# --------------------------------------------------------------------------

class BuyerAgent(Agent):
    role = AgentRole.BUYER
    stance = Stance.PESSIMISTIC
    name = "Buyer"
    description = (
        "Models the buyer's walk-away price: anchors on the cheapest credible "
        "comparable, prices every defect, and discounts for illiquidity where "
        "the local market is thin."
    )
    min_comparables = 3

    def _run(self, ctx: ValuationContext) -> AgentOutput:
        rates = ctx.comps_rates()
        anchor_pct = BEHAVIOURAL_PARAMS["buyer_anchor_percentile"]["value"]
        base_rate = _percentile(rates, anchor_pct, ctx.model_rate_per_sqft or 0.0)
        if base_rate <= 0:
            return self.abstain("no usable comparable rate to anchor on")

        adjustments: list[dict[str, Any]] = []
        rate = base_rate
        req = ctx.request

        # Age: buyers price remaining structural life and imminent repairs.
        age = _num(req.get("age_years"))
        if age and age > 10:
            disc = min(0.18, (age - 10) * 0.012)
            rate *= (1.0 - disc)
            adjustments.append({
                "factor": f"building age {age:.0f} years",
                "effect_pct": round(-disc * 100, 2),
                "why": "buyer prices remaining structural life and repair risk",
            })

        # No parking is a hard defect in Indian metros.
        parking = _num(req.get("parking_count"))
        if parking is not None and parking <= 0:
            rate *= 0.95
            adjustments.append({
                "factor": "no dedicated parking",
                "effect_pct": -5.0,
                "why": "parking is close to mandatory in metro resale demand",
            })

        # Thin market: resale uncertainty is priced in.
        if len(rates) < 8:
            disc = BEHAVIOURAL_PARAMS["illiquidity_discount_thin_market"]["value"]
            rate *= (1.0 - disc)
            adjustments.append({
                "factor": "thin comparable market",
                "effect_pct": round(-disc * 100, 2),
                "why": f"only {len(rates)} comparables; resale is uncertain",
            })

        # Poor transit access is the single most-cited buyer objection.
        transit_km = (ctx.surroundings or {}).get("dist_rail_km")
        if transit_km is not None and transit_km > 5:
            disc = min(0.08, (float(transit_km) - 5.0) * 0.008)
            rate *= (1.0 - disc)
            adjustments.append({
                "factor": f"nearest rail {float(transit_km):.1f} km",
                "effect_pct": round(-disc * 100, 2),
                "why": "commute cost is capitalised into price",
            })

        value = rate * ctx.area_sqft
        ev = [e for e in [_comp_evidence(ctx, anchor_pct, "Buyer anchor")] if e]

        return self.opinion(
            value,
            confidence=min(0.8, 0.35 + len(rates) / 40.0),
            reasoning=(
                f"Anchored on the p{anchor_pct:.0f} comparable rate "
                f"(Rs {base_rate:,.0f}/sqft) and priced defects down from "
                "there. This is the buyer's WALK-AWAY price, below which they "
                "would rather keep looking."
            ),
            evidence=ev,
            adjustments=adjustments,
            anchor_rate=round(base_rate, 0),
            final_rate=round(rate, 0),
        )


# --------------------------------------------------------------------------
# Broker agent — wants the deal to clear
# --------------------------------------------------------------------------

class BrokerAgent(Agent):
    role = AgentRole.BROKER
    stance = Stance.TRANSACTIONAL
    name = "Broker"
    description = (
        "Models the price at which the property actually transacts, and the "
        "time it takes. Paid on completion, so prefers a certain sale now to "
        "a speculative one later."
    )
    min_comparables = 2

    def _run(self, ctx: ValuationContext) -> AgentOutput:
        rates = ctx.comps_rates()
        median = _percentile(rates, 50, ctx.model_rate_per_sqft or 0.0)
        if median <= 0:
            return self.abstain("no comparable rates to work from")

        tp = BEHAVIOURAL_PARAMS["broker_time_preference"]["value"]
        rate = median * (1.0 - tp)

        # Time on market rises with how far above the local median one prices.
        quoted = ctx.quoted_price_inr
        dom_days = 45
        if quoted and quoted > 0:
            over = (quoted / ctx.area_sqft) / median - 1.0
            # Roughly 20 extra days per 10% above the local median, floored at
            # a fast-market 20 days. A modelling convenience, labelled as one.
            dom_days = int(max(20, 45 + over * 200))

        spread = (
            float(np.std(rates) / max(1e-9, np.mean(rates)))
            if len(rates) > 2 else 0.0
        )
        value = rate * ctx.area_sqft

        return self.opinion(
            value,
            confidence=min(0.85, 0.4 + len(rates) / 30.0),
            reasoning=(
                f"Clearing price is the local median (Rs {median:,.0f}/sqft) "
                f"less a {tp:.0%} time preference. At this price the broker "
                f"expects roughly {dom_days} days on market."
            ),
            evidence=[e for e in [_comp_evidence(ctx, 50, "Local median")] if e],
            adjustments=[{
                "factor": "time preference",
                "effect_pct": round(-tp * 100, 2),
                "why": "commission is paid on completion, not on listing",
            }],
            expected_days_on_market=dom_days,
            local_rate_dispersion=round(spread, 4),
        )


# --------------------------------------------------------------------------
# Lender agent — the financeable ceiling
# --------------------------------------------------------------------------

class LenderAgent(Agent):
    role = AgentRole.LENDER
    stance = Stance.PESSIMISTIC
    name = "Lender / appraiser"
    description = (
        "Values the property as collateral rather than as a home: applies a "
        "forced-sale haircut, respects the statutory circle-rate floor, and "
        "reports the maximum financeable amount."
    )

    def _run(self, ctx: ValuationContext) -> AgentOutput:
        base = ctx.model_value_inr
        rates = ctx.comps_rates()
        if not base and rates:
            base = _percentile(rates, 40, 0.0) * ctx.area_sqft
        if not base or base <= 0:
            return self.abstain("no basis for a collateral valuation")

        haircut = BEHAVIOURAL_PARAMS["lender_haircut"]["value"]
        collateral = base * (1.0 - haircut)

        adjustments = [{
            "factor": "forced-sale haircut",
            "effect_pct": round(-haircut * 100, 2),
            "why": "collateral is valued for distressed disposal, not open market",
        }]
        evidence: list[Evidence] = []

        # Statutory floor, where we hold it.
        floor = (ctx.statutory or {}).get("circle_rate_value_inr")
        if floor and floor > 0:
            evidence.append(Evidence(
                kind="statutory",
                summary=f"Circle-rate floor Rs {float(floor):,.0f}",
                source=(ctx.statutory or {}).get("source", "state ASR schedule"),
                value=round(float(floor), 0),
            ))
            if collateral < float(floor):
                # Stamp duty is charged on the circle rate regardless, so a
                # valuation beneath it has no practical meaning.
                collateral = float(floor)
                adjustments.append({
                    "factor": "statutory floor applied",
                    "effect_pct": 0.0,
                    "why": (
                        "duty is levied on the circle rate even if the market "
                        "price is lower, so the floor binds"
                    ),
                })

        floor_binds = bool(
            floor and float(floor) > 0 and collateral <= float(floor) + 1.0
            and base * (1.0 - haircut) < float(floor)
        )

        ltv = BEHAVIOURAL_PARAMS["max_ltv"]["value"]
        max_loan = collateral * ltv

        return self.opinion(
            collateral,
            confidence=0.75,
            reasoning=(
                f"Collateral value is the market estimate less a {haircut:.0%} "
                f"forced-sale haircut. At {ltv:.0%} LTV the maximum "
                f"financeable amount is Rs {max_loan:,.0f}. A lender will not "
                "fund above this regardless of the agreed price."
            ),
            evidence=evidence,
            adjustments=adjustments,
            max_loan_inr=round(max_loan, 0),
            ltv_applied=ltv,
            statutory_floor_binds=floor_binds,
        )


# --------------------------------------------------------------------------
# Context agent — the surroundings
# --------------------------------------------------------------------------

class ContextAgent(Agent):
    role = AgentRole.CONTEXT
    stance = Stance.NEUTRAL
    name = "Locality context"
    description = (
        "Prices the surroundings: transit, civic infrastructure and position "
        "relative to the city centre. Reports an adjustment, not a level."
    )

    def _run(self, ctx: ValuationContext) -> AgentOutput:
        s = ctx.surroundings or {}
        if not s or not s.get("geo_usable"):
            return self.abstain(
                "location could not be resolved precisely enough to assess "
                "surroundings; no adjustment claimed"
            )

        base = ctx.model_value_inr
        if not base or base <= 0:
            return self.abstain("no base valuation to adjust")

        adjustments: list[dict[str, Any]] = []
        evidence: list[Evidence] = []
        total = 0.0

        rail = s.get("dist_rail_km")
        if rail is not None:
            r = float(rail)
            # Exponential decay with a 1.5 km scale, centred so that ~2 km is
            # neutral: closer earns a premium, further a penalty.
            effect = (math.exp(-r / 1.5) - math.exp(-2.0 / 1.5)) * 0.12
            total += effect
            adjustments.append({
                "factor": f"rail station {r:.1f} km",
                "effect_pct": round(effect * 100, 2),
                "why": "transit access capitalises strongly in Indian metros",
            })
            evidence.append(Evidence(
                kind="geospatial",
                summary=f"Nearest railway station {r:.2f} km",
                source="GeoNames / OpenStreetMap",
                value=round(r, 3),
            ))

        centre = s.get("dist_city_centre_km")
        if centre is not None:
            c = float(centre)
            # Monocentric gradient: value falls with distance from the core.
            effect = max(-0.12, (8.0 - c) * 0.006)
            total += effect
            adjustments.append({
                "factor": f"{c:.1f} km from city centre",
                "effect_pct": round(effect * 100, 2),
                "why": "classic monocentric rent gradient",
            })

        total = float(np.clip(total, -0.25, 0.25))
        value = base * (1.0 + total)

        return self.opinion(
            value,
            confidence=0.6,
            reasoning=(
                f"Surroundings imply a net {total:+.1%} adjustment to the "
                "statistical estimate, driven mainly by transit access and "
                "position relative to the city centre."
            ),
            evidence=evidence,
            adjustments=adjustments,
            net_adjustment_pct=round(total * 100, 2),
        )


# --------------------------------------------------------------------------
# Trend agent — market direction
# --------------------------------------------------------------------------

class TrendAgent(Agent):
    role = AgentRole.TREND
    stance = Stance.NEUTRAL
    name = "Market trend"
    description = (
        "Adjusts for how far the corpus is from today and which way the local "
        "market has moved since. Abstains when no index covers the city."
    )

    def _run(self, ctx: ValuationContext) -> AgentOutput:
        sig = ctx.market_signals or {}
        if not sig or sig.get("available") is False:
            return self.abstain(
                "no market index available for this city; refusing to invent "
                "a trend adjustment"
            )

        base = ctx.model_value_inr
        if not base or base <= 0:
            return self.abstain("no base valuation to adjust")

        drift = float(sig.get("total_drift_pct", 0.0)) / 100.0
        value = base * (1.0 + drift)

        return self.opinion(
            value,
            confidence=float(sig.get("confidence", 0.5)),
            reasoning=(
                f"Training data is centred on {sig.get('corpus_epoch')}, and "
                f"the index for {sig.get('city')} has moved "
                f"{drift:+.1%} since. Applied as a level shift."
            ),
            evidence=[Evidence(
                kind="index",
                summary=(
                    f"{sig.get('index_name')} {sig.get('city')}: "
                    f"{sig.get('momentum_pct_yoy', 0):+.1f}% YoY"
                ),
                source=sig.get("source", "market index"),
                value=sig.get("momentum_pct_yoy"),
                url=sig.get("url"),
            )],
            adjustments=[{
                "factor": "time adjustment to valuation date",
                "effect_pct": round(drift * 100, 2),
                "why": "comparable prices are stale and must be indexed forward",
            }],
            drift_pct=round(drift * 100, 2),
        )


# --------------------------------------------------------------------------

def _num(v: Any) -> float | None:
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _amenity_strength(req: dict[str, Any]) -> float:
    """Mean of whichever amenity scores the caller supplied, 0 if none."""
    keys = (
        "amenity_luxury_score", "amenity_security_score",
        "amenity_lifestyle_score", "amenity_convenience_score",
    )
    vals = [_num(req.get(k)) for k in keys]
    vals = [v for v in vals if v is not None]
    return float(np.mean(vals)) if vals else 0.0


DEFAULT_PANEL: tuple[type[Agent], ...] = (
    ModelAgent, ListerAgent, BuyerAgent, BrokerAgent,
    LenderAgent, ContextAgent, TrendAgent,
)
