"""
A.T.L.A.S. — Adjudication.

Turns a panel of self-interested opinions into one defensible answer.

The naive move is to average the agents. That would be wrong, and wrong in a
way that destroys the whole point of running them: averaging a seller's ask
with a buyer's walk-away yields a number that describes nobody's behaviour and
hides the disagreement that is the most informative thing we learned.

What this module does instead:

1.  Treats the panel as a NEGOTIATION RANGE with named endpoints. The buyer's
    walk-away is the floor, the lister's ask the ceiling. These are reported
    as what they are, so a user reads "a seller would list at X, a buyer walks
    below Y" rather than an anonymous confidence band.

2.  Computes the FAIR POINT as an incentive-weighted reconciliation, not a
    mean. Directionally-biased agents are deliberately down-weighted relative
    to neutral ones, because a lister's optimism and a buyer's pessimism are
    features of their role rather than evidence about the property.

3.  Measures CONTESTEDNESS: how far apart the panel is, normalised. A tight
    panel means the property is easy to price; a wide one means genuine
    disagreement and the user should be told so rather than handed false
    precision.

4.  Issues a VERDICT on a quoted price. This is the question people actually
    ask — "am I being overcharged?" — and no mainstream AVM answers it
    directly.

5.  Flags CONFLICTS. Where the statutory floor exceeds the market estimate, or
    the lender's ceiling sits below the asking price, that is materially
    important and is surfaced rather than smoothed into the average.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from .base import AgentOutput, AgentRole, Stance, ValuationContext

#: How much weight an opinion carries, by stance. Directional agents are
#: discounted because their bias is a property of their role, not evidence.
#: Neutral agents (the model, context, trend) carry full weight.
STANCE_WEIGHT: dict[Stance, float] = {
    Stance.NEUTRAL: 1.00,
    Stance.TRANSACTIONAL: 0.85,   # broker is closest to observed behaviour
    Stance.OPTIMISTIC: 0.45,
    Stance.PESSIMISTIC: 0.55,     # slightly above optimistic: downside
                                  # pressure (lender, defects) is more often
                                  # binding than upside aspiration
}

#: Verdict bands on (quoted / fair) - 1.
VERDICT_BANDS: tuple[tuple[float, float, str, str], ...] = (
    (-math.inf, -0.20, "significantly_underpriced",
     "Quoted well below the defensible range. Verify there is no undisclosed "
     "defect, title problem or distress before treating it as a bargain."),
    (-0.20, -0.07, "underpriced",
     "Quoted below the fair range. Favourable to a buyer if the property "
     "checks out."),
    (-0.07, 0.07, "fairly_priced",
     "Quoted within the defensible range."),
    (0.07, 0.20, "overpriced",
     "Quoted above the fair range. There is room to negotiate, and the "
     "property will likely sit on the market."),
    (0.20, math.inf, "significantly_overpriced",
     "Quoted well above anything the evidence supports. A lender is unlikely "
     "to fund at this level."),
)


def _weighted_stats(outputs: list[AgentOutput]) -> tuple[float, float, float]:
    """Incentive-and-confidence-weighted mean, plus weighted sd and total weight."""
    vals, wts = [], []
    for o in outputs:
        if not o.usable:
            continue
        # A lender whose valuation has been raised to the statutory floor is
        # no longer expressing a market view — it is restating a legal
        # minimum. Letting that into the market reconciliation drags the fair
        # value toward the circle rate, which is precisely the number the
        # market estimate is supposed to be compared AGAINST. It is reported
        # separately, and the binding floor is raised as a conflict.
        if o.role == AgentRole.LENDER and o.metadata.get("statutory_floor_binds"):
            continue
        w = STANCE_WEIGHT.get(o.stance, 0.5) * max(0.05, o.confidence)
        vals.append(float(o.value_inr))
        wts.append(w)
    if not vals:
        return 0.0, 0.0, 0.0
    v = np.asarray(vals, dtype=float)
    w = np.asarray(wts, dtype=float)
    w = w / w.sum()
    mean = float(np.sum(v * w))
    var = float(np.sum(w * (v - mean) ** 2))
    return mean, math.sqrt(max(var, 0.0)), float(np.sum(wts))


def _by_role(outputs: list[AgentOutput]) -> dict[AgentRole, AgentOutput]:
    return {o.role: o for o in outputs if o.usable}


def reconcile(ctx: ValuationContext, outputs: list[AgentOutput]) -> dict[str, Any]:
    """Produce the verdict payload from a completed panel."""
    usable = [o for o in outputs if o.usable]
    roles = _by_role(outputs)

    if not usable:
        return {
            "status": "insufficient_evidence",
            "fair_value_inr": None,
            "message": (
                "No agent could form an opinion. The engine declines to "
                "return a number rather than produce one without basis."
            ),
            "participation": {
                "abstained": [o.role.value for o in outputs if o.abstained],
                "failed": [o.role.value for o in outputs if o.failed],
            },
        }

    fair, dispersion, total_weight = _weighted_stats(usable)

    # --- negotiation range, from the agents that define its ends ---
    lister = roles.get(AgentRole.LISTER)
    buyer = roles.get(AgentRole.BUYER)
    broker = roles.get(AgentRole.BROKER)
    lender = roles.get(AgentRole.LENDER)

    ask = float(lister.value_inr) if lister else None
    walk_away = float(buyer.value_inr) if buyer else None
    clearing = float(broker.value_inr) if broker else None

    # Fall back to the dispersion of the panel when the endpoint agents
    # abstained, rather than pretending we have a negotiation range.
    if ask is None or walk_away is None:
        lo = fair - dispersion
        hi = fair + dispersion
        range_basis = "panel dispersion (endpoint agents abstained)"
    else:
        lo, hi = min(walk_away, ask), max(walk_away, ask)
        range_basis = "buyer walk-away to seller ask"

    contested = (hi - lo) / fair if fair > 0 else 0.0

    # --- conflicts worth surfacing ---
    conflicts: list[dict[str, Any]] = []

    floor = (ctx.statutory or {}).get("circle_rate_value_inr")
    if floor and fair > 0 and float(floor) > fair:
        conflicts.append({
            "type": "statutory_floor_exceeds_market",
            "severity": "high",
            "detail": (
                f"The circle-rate floor (Rs {float(floor):,.0f}) is above the "
                f"market estimate (Rs {fair:,.0f}). Stamp duty is charged on "
                "the higher figure, and the gap is itself a taxable addition "
                "under Section 56(2)(x)."
            ),
        })

    if lender and ctx.quoted_price_inr:
        max_loan = float(lender.metadata.get("max_loan_inr", 0.0))
        if max_loan and ctx.quoted_price_inr > 0:
            shortfall = ctx.quoted_price_inr - max_loan
            if shortfall > 0:
                conflicts.append({
                    "type": "financing_shortfall",
                    "severity": "medium",
                    "detail": (
                        f"A lender would fund at most Rs {max_loan:,.0f} "
                        f"against this collateral, leaving Rs {shortfall:,.0f} "
                        "to be found from own funds at the quoted price."
                    ),
                })

    if contested > 0.60:
        conflicts.append({
            "type": "panel_strongly_disagrees",
            "severity": "medium",
            "detail": (
                f"The negotiation range spans {contested:.0%} of the fair "
                "value. The evidence does not pin this property down; treat "
                "the range, not the point, as the answer."
            ),
        })

    # --- verdict on a quoted price ---
    verdict: dict[str, Any] | None = None
    if ctx.quoted_price_inr and ctx.quoted_price_inr > 0 and fair > 0:
        ratio = ctx.quoted_price_inr / fair - 1.0
        label, advice = "fairly_priced", ""
        for lo_b, hi_b, lbl, adv in VERDICT_BANDS:
            if lo_b <= ratio < hi_b:
                label, advice = lbl, adv
                break
        within_range = lo <= ctx.quoted_price_inr <= hi
        verdict = {
            "quoted_inr": round(ctx.quoted_price_inr, 0),
            "fair_value_inr": round(fair, 0),
            "deviation_pct": round(ratio * 100, 2),
            "label": label,
            "within_negotiation_range": bool(within_range),
            "advice": advice,
            "negotiation_headroom_inr": (
                round(ctx.quoted_price_inr - fair, 0) if ratio > 0 else 0
            ),
        }

    confidence = _panel_confidence(usable, contested, len(ctx.comparables))

    return {
        "status": "ok",
        "fair_value_inr": round(fair, 0),
        "fair_rate_per_sqft": round(fair / ctx.area_sqft, 0),
        "negotiation_range": {
            "low_inr": round(lo, 0),
            "high_inr": round(hi, 0),
            "basis": range_basis,
            "buyer_walk_away_inr": None if walk_away is None else round(walk_away, 0),
            "expected_clearing_inr": None if clearing is None else round(clearing, 0),
            "seller_ask_inr": None if ask is None else round(ask, 0),
            "lender_collateral_inr": (
                None if lender is None else round(float(lender.value_inr), 0)
            ),
            "max_financeable_inr": (
                None if lender is None
                else lender.metadata.get("max_loan_inr")
            ),
        },
        "contestedness": {
            "score": round(contested, 4),
            "interpretation": (
                "tight — the evidence agrees" if contested < 0.20
                else "moderate — normal negotiating spread" if contested < 0.40
                else "wide — genuinely contested, rely on the range"
            ),
        },
        "expected_days_on_market": (
            broker.metadata.get("expected_days_on_market") if broker else None
        ),
        "verdict": verdict,
        "conflicts": conflicts,
        "panel_confidence": confidence,
        "reconciliation": {
            "method": (
                "incentive-weighted reconciliation, not a mean: directionally "
                "biased agents are down-weighted because their bias reflects "
                "their role rather than evidence about the property"
            ),
            "stance_weights": {k.value: v for k, v in STANCE_WEIGHT.items()},
            "contributing_agents": [o.role.value for o in usable],
            "abstained_agents": [
                {"role": o.role.value, "reason": o.abstain_reason}
                for o in outputs if o.abstained
            ],
            "failed_agents": [
                {"role": o.role.value, "error": o.error}
                for o in outputs if o.failed
            ],
            "weighted_dispersion_inr": round(dispersion, 0),
        },
    }


def _panel_confidence(
    usable: list[AgentOutput], contested: float, n_comps: int
) -> dict[str, Any]:
    """
    How much the panel as a whole should be trusted.

    Three independent signals, each able to cap the result: how many agents
    could speak, how much they disagree, and how much comparable evidence sat
    underneath them.
    """
    reasons: list[str] = []
    score = 1.0

    if len(usable) >= 5:
        reasons.append(f"{len(usable)} of the panel contributed")
    elif len(usable) >= 3:
        score = min(score, 0.65)
        reasons.append(f"only {len(usable)} agents contributed")
    else:
        score = min(score, 0.35)
        reasons.append(f"only {len(usable)} agents could form an opinion")

    if contested > 0.60:
        score = min(score, 0.35)
        reasons.append(f"panel spread is {contested:.0%} of fair value")
    elif contested > 0.40:
        score = min(score, 0.6)
        reasons.append(f"panel spread is {contested:.0%} of fair value")

    if n_comps >= 15:
        reasons.append(f"{n_comps} comparable listings available")
    elif n_comps >= 5:
        score = min(score, 0.7)
        reasons.append(f"only {n_comps} comparables available")
    else:
        score = min(score, 0.4)
        reasons.append(f"only {n_comps} comparables — thin evidence")

    tier = ("high" if score >= 0.8 else
            "moderate" if score >= 0.55 else
            "low" if score >= 0.3 else "insufficient")
    return {"score": round(score, 3), "tier": tier, "reasons": reasons}
