import { useMemo } from 'react';

/**
 * The negotiation range and pricing verdict.
 *
 * Every other valuation tool shows a single number. This shows the range a
 * deal would actually land in, with each endpoint attributed to the party
 * whose interest sets it, and answers the question people really ask: is this
 * asking price defensible?
 */

type PanelAgent = {
  role: string;
  stance: string;
  value_lakhs: number | null;
  confidence: number;
  reasoning: string;
  abstained: boolean;
  abstain_reason?: string | null;
};

type Conflict = { type: string; severity: string; detail: string };

export type AgenticVerdict = {
  fair_value_lakhs: number | null;
  negotiation_range_lakhs: {
    low: number | null;
    high: number | null;
    buyer_walk_away: number | null;
    expected_clearing: number | null;
    seller_ask: number | null;
    max_financeable: number | null;
  };
  contestedness?: { score: number; interpretation: string };
  expected_days_on_market?: number | null;
  conflicts?: Conflict[];
  panel?: PanelAgent[];
};

const ROLE_LABEL: Record<string, string> = {
  model: 'Statistical model',
  evidence: 'Comparable sales',
  lister: 'Seller',
  buyer: 'Buyer',
  broker: 'Broker',
  lender: 'Lender',
  context: 'Locality context',
  trend: 'Market trend',
};

const STANCE_TONE: Record<string, string> = {
  optimistic: 'text-rose-600 bg-rose-50 border-rose-200',
  pessimistic: 'text-sky-700 bg-sky-50 border-sky-200',
  transactional: 'text-amber-700 bg-amber-50 border-amber-200',
  neutral: 'text-slate-700 bg-slate-50 border-slate-200',
};

function fmt(lakhs: number | null | undefined): string {
  if (lakhs === null || lakhs === undefined || !isFinite(lakhs)) return '—';
  if (lakhs >= 100) return `₹${(lakhs / 100).toFixed(2)} Cr`;
  return `₹${lakhs.toFixed(1)} L`;
}

export default function NegotiationPanel({
  verdict,
  quotedLakhs,
}: {
  verdict: AgenticVerdict | null | undefined;
  quotedLakhs?: number | null;
}) {
  const range = verdict?.negotiation_range_lakhs;

  // Position each marker along the range so the bar is to scale rather than
  // decorative. A range drawn with evenly-spaced ticks would misrepresent how
  // far apart the parties actually are, which is the whole point of showing it.
  const geometry = useMemo(() => {
    if (!range?.low || !range?.high || range.high <= range.low) return null;
    const span = range.high - range.low;
    const pct = (v: number | null | undefined) =>
      v === null || v === undefined
        ? null
        : Math.max(0, Math.min(100, ((v - range.low!) / span) * 100));
    return {
      walkAway: pct(range.buyer_walk_away),
      clearing: pct(range.expected_clearing),
      ask: pct(range.seller_ask),
      fair: pct(verdict?.fair_value_lakhs),
      quoted: pct(quotedLakhs),
      quotedOutside:
        quotedLakhs != null &&
        (quotedLakhs < range.low! || quotedLakhs > range.high!),
    };
  }, [range, verdict?.fair_value_lakhs, quotedLakhs]);

  if (!verdict || !range?.low) {
    return (
      <section className="rounded-xl border border-[var(--line)] bg-[var(--surface-elevated)] p-5">
        <h3 className="text-sm font-semibold text-[var(--ink)]">
          Negotiation range
        </h3>
        <p className="mt-2 text-sm text-[var(--ink-secondary)]">
          Not enough comparable evidence nearby to model a negotiation range.
          The engine declines rather than inventing endpoints.
        </p>
      </section>
    );
  }

  const contested = verdict.contestedness;

  return (
    <section className="rounded-xl border border-[var(--line)] bg-[var(--surface-elevated)] p-5">
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-[11px] font-mono uppercase tracking-widest text-[var(--ink-muted)]">
          What this property would actually trade at
        </h3>
        {contested && (
          <span className="text-xs text-[var(--ink-secondary)]">
            {contested.interpretation}
          </span>
        )}
      </header>

      <p className="mt-2 text-3xl font-semibold tabular-nums text-[var(--ink)] font-mono">
        {fmt(verdict.fair_value_lakhs)}
      </p>
      <p className="text-xs text-[var(--ink-secondary)]">
        reconciled across {verdict.panel?.filter((a) => !a.abstained).length ?? 0}{' '}
        stakeholder perspectives
      </p>

      {/* to-scale range bar */}
      <div className="mt-6">
        <div className="relative h-2 rounded-full bg-gradient-to-r from-sky-300 via-emerald-300 to-rose-300">
          {geometry?.fair != null && (
            <div
              className="absolute -top-1 h-4 w-0.5 bg-[var(--ink)]"
              style={{ left: `${geometry.fair}%` }}
              title={`Fair value ${fmt(verdict.fair_value_lakhs)}`}
            />
          )}
          {geometry?.quoted != null && !geometry.quotedOutside && (
            <div
              className="absolute -top-2 h-6 w-0.5 bg-rose-600"
              style={{ left: `${geometry.quoted}%` }}
              title={`Quoted ${fmt(quotedLakhs)}`}
            />
          )}
        </div>
        <div className="mt-2 flex justify-between text-[11px] font-mono text-[var(--ink-muted)]">
          <span>{fmt(range.low)}</span>
          <span>{fmt(range.high)}</span>
        </div>
      </div>

      {/* endpoints, each attributed */}
      <dl className="mt-5 grid grid-cols-2 gap-3 sm:grid-cols-4">
        {[
          ['Buyer walks below', range.buyer_walk_away],
          ['Likely clears at', range.expected_clearing],
          ['Seller would list at', range.seller_ask],
          ['Bank funds up to', range.max_financeable],
        ].map(([label, value]) => (
          <div key={label as string} className="rounded-lg border border-[var(--line)] bg-[var(--canvas)] p-3">
            <dt className="text-[10px] font-mono uppercase tracking-wider text-[var(--ink-muted)]">
              {label as string}
            </dt>
            <dd className="mt-1 text-sm font-semibold tabular-nums font-mono text-[var(--ink)]">
              {fmt(value as number | null)}
            </dd>
          </div>
        ))}
      </dl>

      {verdict.expected_days_on_market != null && (
        <p className="mt-3 text-xs text-[var(--ink-secondary)]">
          At the clearing price a broker would expect roughly{' '}
          <strong className="text-[var(--ink)]">
            {verdict.expected_days_on_market} days
          </strong>{' '}
          on market.
        </p>
      )}

      {/* conflicts */}
      {!!verdict.conflicts?.length && (
        <ul className="mt-4 space-y-2">
          {verdict.conflicts.map((c) => (
            <li
              key={c.type}
              className={`rounded-lg border p-3 text-xs leading-relaxed ${
                c.severity === 'high'
                  ? 'border-rose-200 bg-rose-50 text-rose-900'
                  : 'border-amber-200 bg-amber-50 text-amber-900'
              }`}
            >
              <span className="font-semibold uppercase tracking-wide">
                {c.type.replace(/_/g, ' ')}
              </span>
              <p className="mt-1">{c.detail}</p>
            </li>
          ))}
        </ul>
      )}

      {/* the panel itself */}
      {!!verdict.panel?.length && (
        <details className="mt-5">
          <summary className="cursor-pointer text-xs font-medium text-[var(--ink-secondary)] hover:text-[var(--ink)]">
            How each perspective valued it
          </summary>
          <ul className="mt-3 space-y-2">
            {verdict.panel.map((a) => (
              <li
                key={a.role}
                className="rounded-lg border border-[var(--line)] bg-[var(--canvas)] p-3"
              >
                <div className="flex items-center justify-between gap-3">
                  <span className="text-xs font-semibold text-[var(--ink)]">
                    {ROLE_LABEL[a.role] ?? a.role}
                  </span>
                  <div className="flex items-center gap-2">
                    <span
                      className={`rounded border px-1.5 py-0.5 text-[10px] uppercase ${
                        STANCE_TONE[a.stance] ?? STANCE_TONE.neutral
                      }`}
                    >
                      {a.stance}
                    </span>
                    <span className="text-xs font-semibold tabular-nums font-mono text-[var(--ink)]">
                      {a.abstained ? 'abstained' : fmt(a.value_lakhs)}
                    </span>
                  </div>
                </div>
                <p className="mt-1.5 text-[11px] leading-relaxed text-[var(--ink-secondary)]">
                  {a.abstained ? a.abstain_reason : a.reasoning}
                </p>
              </li>
            ))}
          </ul>
        </details>
      )}

      <p className="mt-4 border-t border-[var(--line)] pt-3 text-[11px] leading-relaxed text-[var(--ink-muted)]">
        Each agent models one party to a transaction with its own objective and
        information. They see identical evidence and disagree on purpose — the
        spread between them is the negotiation range. Indicative asking-price
        guidance, not a statutory valuation.
      </p>
    </section>
  );
}
