"""
A.T.L.A.S. — Multi-agent valuation framework.

Why agents here, and not as decoration
--------------------------------------
A property does not have a price. It has a *negotiation range*, and where a
deal lands inside that range depends on who is arguing and what each of them
knows. A seller anchors high on the best comparable on the street. A buyer
anchors low and prices every defect. A broker wants the deal to close this
quarter. A lender cares only that the collateral survives a forced sale.

Every production AVM collapses that into a single regression output. That is
why they are hard to argue with and easy to distrust: the number arrives with
no account of whose interest it serves.

Here, each agent is a *stakeholder with an objective function and an
information set*. They see the same evidence and reach different conclusions,
on purpose. The spread between them is not noise to be averaged away — it is
the negotiation range, and its width is a real measure of how contested the
property is. An adjudicator then reconciles them into a point estimate, a
range, and a verdict on whether a quoted asking price is defensible.

That gives three things a point estimate cannot:

  * A defensible RANGE with named endpoints ("a lender will not fund above X,
    a buyer walks below Y") rather than an opaque confidence interval.
  * An OVERPRICING VERDICT, which is the question people actually ask.
  * An AUDIT TRAIL. Every agent records what it saw, what it concluded and
    why, so a disputed valuation can be reopened and examined rather than
    re-run and hoped over.

Design rules this module enforces
---------------------------------
1.  Agents never mutate shared state. Each returns an immutable `AgentOutput`.
    Concurrency and replay both become trivial, and one agent can never
    silently corrupt another's input.
2.  Every agent declares what evidence it used. An opinion without cited
    evidence is rejected by the adjudicator rather than averaged in.
3.  Every agent must be able to ABSTAIN. An agent with nothing to say returns
    `abstained=True` and is excluded from the reconciliation. This matters
    more than it sounds: the usual failure of ensemble-of-opinions designs is
    that a component with no information still emits a confident number, and
    the mean quietly absorbs it.
4.  Failure is contained. An agent that raises is recorded as failed and the
    valuation proceeds without it, degraded and labelled as such.
"""

from __future__ import annotations

import abc
import time
import traceback
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Sequence


class Stance(str, Enum):
    """Which direction an agent's incentive pushes its estimate."""

    OPTIMISTIC = "optimistic"       # argues the price up (lister)
    PESSIMISTIC = "pessimistic"     # argues the price down (buyer, lender)
    NEUTRAL = "neutral"             # no directional incentive (model, context)
    TRANSACTIONAL = "transactional"  # wants a deal to clear (broker)


class AgentRole(str, Enum):
    MODEL = "model"                 # the statistical estimate
    LISTER = "lister"
    BUYER = "buyer"
    BROKER = "broker"
    LENDER = "lender"
    CONTEXT = "context"             # surroundings, infrastructure
    TREND = "trend"                 # market direction
    EVIDENCE = "evidence"           # comparable acquisition
    ADJUDICATOR = "adjudicator"


@dataclass(frozen=True)
class Evidence:
    """
    One citable fact an agent relied on.

    `weight` is the agent's own view of how much this mattered, used only for
    presentation. `source` must trace to the data manifest or to a named
    computation, so a reader can go and check.
    """

    kind: str                       # "comparable" | "statistic" | "statutory" | ...
    summary: str
    source: str
    value: Any = None
    weight: float = 1.0
    url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "summary": self.summary,
            "source": self.source,
            "value": self.value,
            "weight": round(float(self.weight), 4),
            "url": self.url,
        }


@dataclass(frozen=True)
class AgentOutput:
    """
    An agent's complete contribution. Immutable by construction.

    `value_inr` is that agent's view of the property's worth FROM ITS OWN
    PERSPECTIVE. It is explicitly not an unbiased estimate and must not be
    read as one — a lister's number is meant to be high.
    """

    role: AgentRole
    stance: Stance
    value_inr: float | None
    confidence: float               # 0-1, the agent's own certainty
    reasoning: str
    evidence: tuple[Evidence, ...] = ()
    adjustments: tuple[dict[str, Any], ...] = ()
    abstained: bool = False
    abstain_reason: str | None = None
    failed: bool = False
    error: str | None = None
    elapsed_ms: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        return (
            not self.abstained
            and not self.failed
            and self.value_inr is not None
            and self.value_inr > 0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role.value,
            "stance": self.stance.value,
            "value_inr": (
                None if self.value_inr is None else round(float(self.value_inr), 0)
            ),
            "confidence": round(float(self.confidence), 4),
            "reasoning": self.reasoning,
            "evidence": [e.to_dict() for e in self.evidence],
            "adjustments": list(self.adjustments),
            "abstained": self.abstained,
            "abstain_reason": self.abstain_reason,
            "failed": self.failed,
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "metadata": self.metadata,
        }


@dataclass
class ValuationContext:
    """
    Everything the agents share. Treated as read-only by convention.

    Carries the raw request, the statistical model's output, the comparable
    set, locality statistics and market signals. Agents add nothing to it;
    they only read, so the deliberation is reproducible from this object plus
    the agent code.
    """

    request: dict[str, Any]
    model_value_inr: float | None = None
    model_interval: tuple[float, float] | None = None
    model_rate_per_sqft: float | None = None
    model_confidence: dict[str, Any] = field(default_factory=dict)

    comparables: list[dict[str, Any]] = field(default_factory=list)
    locality_stats: dict[str, Any] = field(default_factory=dict)
    surroundings: dict[str, Any] = field(default_factory=dict)
    market_signals: dict[str, Any] = field(default_factory=dict)
    statutory: dict[str, Any] = field(default_factory=dict)

    quoted_price_inr: float | None = None    # what the user says it costs
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    @property
    def area_sqft(self) -> float:
        return float(self.request.get("area_sqft") or 0.0) or 1.0

    def comps_rates(self) -> list[float]:
        """Price-per-sqft of every comparable that carries one."""
        out: list[float] = []
        for c in self.comparables:
            r = c.get("rate_per_sqft")
            if r and r > 0:
                out.append(float(r))
        return out


class Agent(abc.ABC):
    """
    Base class. Subclasses implement `_run`; the wrapper handles timing,
    failure containment and the abstain contract.
    """

    role: AgentRole = AgentRole.MODEL
    stance: Stance = Stance.NEUTRAL
    name: str = "agent"
    description: str = ""

    #: Minimum comparables before this agent will speak. Overridden per agent.
    min_comparables: int = 0

    def run(self, ctx: ValuationContext) -> AgentOutput:
        start = time.perf_counter()
        try:
            gate = self._gate(ctx)
            if gate is not None:
                return self._finish(gate, start)
            out = self._run(ctx)
            return self._finish(out, start)
        except Exception as exc:                        # noqa: BLE001
            return AgentOutput(
                role=self.role,
                stance=self.stance,
                value_inr=None,
                confidence=0.0,
                reasoning=f"{self.name} failed and was excluded",
                failed=True,
                error=f"{type(exc).__name__}: {exc}",
                elapsed_ms=(time.perf_counter() - start) * 1000.0,
                metadata={"traceback": traceback.format_exc(limit=3)},
            )

    def _gate(self, ctx: ValuationContext) -> AgentOutput | None:
        """Shared abstention checks, before any agent-specific work."""
        if self.min_comparables and len(ctx.comparables) < self.min_comparables:
            return self.abstain(
                f"needs at least {self.min_comparables} comparables, "
                f"has {len(ctx.comparables)}"
            )
        return None

    def _finish(self, out: AgentOutput, start: float) -> AgentOutput:
        elapsed = (time.perf_counter() - start) * 1000.0
        if out.elapsed_ms:
            return out
        return AgentOutput(
            role=out.role, stance=out.stance, value_inr=out.value_inr,
            confidence=out.confidence, reasoning=out.reasoning,
            evidence=out.evidence, adjustments=out.adjustments,
            abstained=out.abstained, abstain_reason=out.abstain_reason,
            failed=out.failed, error=out.error, elapsed_ms=elapsed,
            metadata=out.metadata,
        )

    @abc.abstractmethod
    def _run(self, ctx: ValuationContext) -> AgentOutput:
        ...

    # -- helpers for subclasses -----------------------------------------

    def abstain(self, reason: str) -> AgentOutput:
        return AgentOutput(
            role=self.role, stance=self.stance, value_inr=None,
            confidence=0.0,
            reasoning=f"{self.name} abstained: {reason}",
            abstained=True, abstain_reason=reason,
        )

    def opinion(
        self,
        value_inr: float,
        confidence: float,
        reasoning: str,
        evidence: Sequence[Evidence] = (),
        adjustments: Sequence[dict[str, Any]] = (),
        **metadata: Any,
    ) -> AgentOutput:
        return AgentOutput(
            role=self.role, stance=self.stance,
            value_inr=float(value_inr),
            confidence=float(max(0.0, min(1.0, confidence))),
            reasoning=reasoning,
            evidence=tuple(evidence),
            adjustments=tuple(adjustments),
            metadata=dict(metadata),
        )

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "role": self.role.value,
            "stance": self.stance.value,
            "description": self.description,
            "min_comparables": self.min_comparables,
        }


@dataclass
class Deliberation:
    """The full record of one multi-agent valuation."""

    trace_id: str
    outputs: list[AgentOutput]
    verdict: dict[str, Any]
    elapsed_ms: float
    context_summary: dict[str, Any] = field(default_factory=dict)

    def usable_outputs(self) -> list[AgentOutput]:
        return [o for o in self.outputs if o.usable]

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "verdict": self.verdict,
            "agents": [o.to_dict() for o in self.outputs],
            "participation": {
                "total": len(self.outputs),
                "contributed": sum(1 for o in self.outputs if o.usable),
                "abstained": sum(1 for o in self.outputs if o.abstained),
                "failed": sum(1 for o in self.outputs if o.failed),
            },
            "context": self.context_summary,
            "elapsed_ms": round(self.elapsed_ms, 2),
        }


class AgentOrchestrator:
    """
    Runs the agent panel and hands the result to the adjudicator.

    Sequential by design. The agents are cheap (microseconds to low
    milliseconds) because the expensive work — the statistical model, the
    comparable search — happens once in context assembly and is shared. Adding
    a thread pool here would buy nothing and cost determinism, which matters
    when a valuation has to be reproduced on demand.
    """

    def __init__(self, agents: Iterable[Agent], adjudicator: "Agent") -> None:
        self.agents = list(agents)
        self.adjudicator = adjudicator

    def deliberate(self, ctx: ValuationContext) -> Deliberation:
        start = time.perf_counter()
        outputs = [agent.run(ctx) for agent in self.agents]

        from .adjudicator import reconcile
        verdict = reconcile(ctx, outputs)

        return Deliberation(
            trace_id=ctx.trace_id,
            outputs=outputs,
            verdict=verdict,
            elapsed_ms=(time.perf_counter() - start) * 1000.0,
            context_summary={
                "comparables_available": len(ctx.comparables),
                "model_value_inr": ctx.model_value_inr,
                "quoted_price_inr": ctx.quoted_price_inr,
                "locality": ctx.request.get("locality"),
                "city": ctx.request.get("city"),
            },
        )

    def panel(self) -> list[dict[str, Any]]:
        return [a.describe() for a in self.agents] + [self.adjudicator.describe()]
