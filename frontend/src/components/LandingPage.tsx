import React, { useState, useEffect } from 'react';
import { ArrowRight, ChevronRight, CheckCircle2 } from 'lucide-react';
import { ScrollStack } from './ScrollStack';
import { DecryptedText } from './reactbits/DecryptedText';
import { CountUp } from './reactbits/CountUp';
import { AsciiArchitecture } from './AsciiArchitecture';

interface LandingPageProps {
  onLaunchDashboard: () => void;
  onSelectPreset?: (presetName: string) => void;
}

export const LandingPage: React.FC<LandingPageProps> = ({ onLaunchDashboard }) => {
  const [scrollProgress, setScrollProgress] = useState(0);

  // Large interactive scrollbar progress tracker
  useEffect(() => {
    const handleScroll = () => {
      const totalScroll = document.documentElement.scrollHeight - window.innerHeight;
      const currentProgress = totalScroll > 0 ? (window.scrollY / totalScroll) * 100 : 0;
      setScrollProgress(currentProgress);
    };

    window.addEventListener('scroll', handleScroll, { passive: true });
    return () => window.removeEventListener('scroll', handleScroll);
  }, []);

  return (
    <div className="bg-[var(--canvas)] text-[var(--ink)] min-h-screen flex flex-col font-sans relative overflow-hidden transition-colors duration-250">
      
      {/* Top Large Scroll Progress Bar (Architectural Precision Indicator) */}
      <div className="fixed top-16 left-0 right-0 h-1 bg-[var(--line)] z-40">
        <div
          className="h-full bg-[var(--ink)] transition-all duration-150"
          style={{ width: `${scrollProgress}%` }}
        />
      </div>

      {/* Hero Section */}
      <section className="relative z-10 max-w-7xl mx-auto px-6 pt-16 pb-20 w-full grid grid-cols-1 lg:grid-cols-12 gap-12 lg:gap-16 items-center">
        
        {/* Left Column: Natural Language Typography */}
        <div className="lg:col-span-7 space-y-6">
          <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full border border-[var(--line)] bg-[var(--surface-elevated)] text-[11px] font-mono uppercase tracking-widest text-[var(--ink-secondary)]">
            <span className="w-1.5 h-1.5 rounded-full bg-[var(--ink)]" />
            <span>AI Valuation & Locality Intelligence</span>
          </div>

          <h1 className="text-4xl sm:text-6xl lg:text-7xl font-bold tracking-tight text-[var(--ink)] leading-[1.08] font-sans">
            <DecryptedText
              text="A property doesn't have a price. It has a range."
              speed={30}
              maxIterations={12}
              animateOn="view"
            />
          </h1>

          <p className="text-base sm:text-lg text-[var(--ink-secondary)] max-w-xl font-normal leading-relaxed font-sans">
            Every valuation tool gives you one number that serves nobody's interest. ATLAS runs eight agents — seller, buyer, broker, lender and four more — each modelling one party to the deal. The spread between them is the range a transaction actually lands in, and it tells you plainly whether an asking price is defensible.
          </p>

          <div className="pt-2 flex flex-col sm:flex-row items-stretch sm:items-center gap-4">
            <button
              onClick={onLaunchDashboard}
              className="bg-[var(--btn-primary-bg)] text-[var(--btn-primary-text)] hover:opacity-90 px-8 py-4 rounded-md text-xs font-mono font-bold uppercase tracking-wider flex items-center justify-center gap-2.5 transition-all active:scale-95 shadow-sm group"
            >
              <span>Estimate Property Value</span>
              <ArrowRight className="w-4 h-4 group-hover:translate-x-1 transition-transform" />
            </button>
            
            <a
              href="#solution"
              className="border border-[var(--line)] text-[var(--ink-secondary)] hover:text-[var(--ink)] hover:bg-[var(--surface-hover)] px-8 py-4 rounded-md text-xs font-mono font-semibold text-center transition-all flex items-center justify-center gap-1.5"
            >
              <span>See How It Works</span>
              <ChevronRight className="w-4 h-4" />
            </a>
          </div>
        </div>

        {/* Right Column: Architectural ASCII Building Elevation (Locked proportions, centered) */}
        <div className="lg:col-span-5 flex items-center justify-center">
          <AsciiArchitecture />
        </div>
      </section>

      {/* Statistics Grid (Clean Architectural Boxed Cells) */}
      <section className="border-t border-b border-[var(--line)] bg-[var(--surface)] py-10 transition-colors duration-250">
        <div className="max-w-7xl mx-auto px-6 grid grid-cols-2 md:grid-cols-4 gap-6 text-center">
          
          <div className="rounded-xl border border-[var(--line)] bg-[var(--surface-elevated)] p-5 hover:border-[var(--line-strong)] transition-all">
            <div className="font-mono text-3xl sm:text-4xl font-bold text-[var(--ink)] tracking-tight">
              <CountUp to={39739} duration={2} />
            </div>
            <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--ink-secondary)] mt-2">
              Real Listings Analysed
            </div>
          </div>

          <div className="rounded-xl border border-[var(--line)] bg-[var(--surface-elevated)] p-5 hover:border-[var(--line-strong)] transition-all">
            <div className="font-mono text-3xl sm:text-4xl font-bold text-[var(--ink)] tracking-tight">
              <CountUp to={21} duration={1.6} />
            </div>
            <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--ink-secondary)] mt-2">
              States &middot; 60 Cities
            </div>
          </div>

          <div className="rounded-xl border border-[var(--line)] bg-[var(--surface-elevated)] p-5 hover:border-[var(--line-strong)] transition-all">
            <div className="font-mono text-3xl sm:text-4xl font-bold text-[var(--ink)] tracking-tight">
              <CountUp to={8} duration={1.4} />
            </div>
            <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--ink-secondary)] mt-2">
              Stakeholder Agents
            </div>
          </div>

          <div className="rounded-xl border border-[var(--line)] bg-[var(--surface-elevated)] p-5 hover:border-[var(--line-strong)] transition-all">
            <div className="font-mono text-3xl sm:text-4xl font-bold text-[var(--ink)] tracking-tight">
              <CountUp to={90.9} duration={1.8} suffix="%" />
            </div>
            <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--ink-secondary)] mt-2">
              Interval Coverage
            </div>
          </div>

        </div>
      </section>

      {/* Two Solution Boxes (Architectural Framing) */}
      <section id="solution" className="py-24 bg-[var(--canvas)] transition-colors duration-250">
        <div className="max-w-7xl mx-auto px-6">
          <div className="mb-12 flex items-center justify-between border-b border-[var(--line)] pb-4">
            <span className="text-[11px] font-mono uppercase tracking-widest text-[var(--ink-secondary)] font-semibold">
              01 // CORE ASSESSMENT FOUNDATIONS
            </span>
            <span className="text-[11px] font-mono uppercase tracking-widest text-[var(--ink-muted)]">
              STATEWIDE RECKONER
            </span>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-8">
            
            {/* Box 1 */}
            <div className="rounded-2xl border border-[var(--line)] bg-[var(--surface)] hover:border-[var(--line-strong)] p-8 flex flex-col justify-between transition-all shadow-sm">
              <div>
                <span className="text-[10px] font-mono uppercase tracking-widest text-[var(--ink-muted)] block mb-3">
                  01.1 / TRANSACTION PARITY
                </span>
                <h3 className="text-2xl sm:text-3xl font-bold tracking-tight text-[var(--ink)] mb-3 font-sans">
                  No listing portal markups.
                </h3>
                <p className="text-sm sm:text-base text-[var(--ink-secondary)] leading-relaxed font-sans">
                  Sellers quote above what they expect to get. ATLAS models the seller, the buyer, the broker and the lender separately, so you see the range a deal actually lands in — not one number that serves nobody.
                </p>
              </div>
              <div className="pt-6 border-t border-[var(--line)] mt-8 text-xs font-mono text-[var(--ink-secondary)] flex items-center gap-2">
                <CheckCircle2 className="w-4 h-4 text-[var(--ink)]" />
                <span>Trained on 39,739 real listings — asking prices, labelled as such</span>
              </div>
            </div>

            {/* Box 2 */}
            <div className="rounded-2xl border border-[var(--line)] bg-[var(--surface)] hover:border-[var(--line-strong)] p-8 flex flex-col justify-between transition-all shadow-sm">
              <div>
                <span className="text-[10px] font-mono uppercase tracking-widest text-[var(--ink-muted)] block mb-3">
                  01.2 / LEGAL TRANSPARENCY
                </span>
                <h3 className="text-2xl sm:text-3xl font-bold tracking-tight text-[var(--ink)] mb-3 font-sans">
                  Official government circle rates.
                </h3>
                <p className="text-sm sm:text-base text-[var(--ink-secondary)] leading-relaxed font-sans">
                  Instantly verify the legal minimum valuation and exact stamp duty based on the official Maharashtra Ready Reckoner gazette. No surprises at the registration office.
                </p>
              </div>
              <div className="pt-6 border-t border-[var(--line)] mt-8 text-xs font-mono text-[var(--ink-secondary)] flex items-center gap-2">
                <CheckCircle2 className="w-4 h-4 text-[var(--ink)]" />
                <span>Annual Statement of Rates (ASR 2024–2026) verified</span>
              </div>
            </div>

          </div>
        </div>
      </section>

      {/* Pro Scroll Stack Component */}
      <ScrollStack />

      {/* Giant Architectural Statement */}
      <section className="border-t border-b border-[var(--line)] py-20 sm:py-28 bg-[var(--surface)] overflow-hidden select-none transition-colors duration-250">
        <div className="max-w-7xl mx-auto px-6 text-center">
          <h2 className="font-mono text-[14vw] sm:text-[16vw] font-black tracking-tighter leading-none text-[var(--ink)] uppercase">
            ATLAS
          </h2>
          <p className="mt-4 text-xs sm:text-sm font-mono text-[var(--ink-secondary)] uppercase tracking-widest">
            Automated Terrain & Asset Location Assessment System
          </p>
        </div>
      </section>

      {/* Editorial Minimal Footer */}
      <footer className="bg-[var(--canvas)] border-t border-[var(--line)] py-12 mt-auto transition-colors duration-250">
        <div className="max-w-7xl mx-auto px-6 flex flex-col sm:flex-row items-start sm:items-center justify-between gap-6 text-xs text-[var(--ink-muted)] font-mono">
          <div className="flex items-center space-x-2">
            <span className="font-bold text-[var(--ink)]">ATLAS</span>
            <span>— Property Valuation & Assessment Engine</span>
          </div>
          <div className="flex items-center space-x-6">
            <span>Pan-India · 21 States · 1.1M places</span>
            <span>ASR 2024–2026</span>
            <span>© 2026 ATLAS</span>
          </div>
        </div>
      </footer>
    </div>
  );
};

export default LandingPage;
