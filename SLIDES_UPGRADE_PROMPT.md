# Prompt — upgrade the A.T.L.A.S. submission deck

Paste everything below the line into your AI assistant, with the deck open.

---

You are updating a hackathon submission deck in Google Slides:
`https://docs.google.com/presentation/d/1q5xhNwoGA2FuMn1zpQedZPeKMGHsn9bwHChpt4htioE/edit`

The project is **A.T.L.A.S.**, a multi-agent property valuation engine built for
the iHacks Housing Challenge 2026 (ESAIL, IIT Bombay). Repository:
`https://github.com/Atharvchaskar008/ATLAS`

The deck was written against an **earlier version of this project** and now
contains claims that are factually wrong. The engine was rebuilt: its training
data, its architecture, its accuracy figures and its scope all changed. Your job
is to bring the deck in line with what the system actually does, and to
restructure it around the one thing that makes it different.

## Rules

1. **Do not touch the demo video slide.** Leave its position, layout, embed and
   link exactly as they are. The video will be re-linked separately.
2. **Typography changes; nothing else about the look does.** Reset the whole
   deck in **Poppins**, per the design system below. Keep the colour palette,
   slide dimensions, margins and master layouts exactly as they are. Reuse
   existing images wherever they still fit — replace only the ones named in the
   imagery section, which carry the false claims from section A inside the
   artwork itself.
3. **Do not invent numbers.** Every figure you place is given below. If a slide
   needs a number that is not in this prompt, leave a `[TK]` placeholder and
   list it at the end rather than estimating.
4. **Audit before editing.** Read every slide first and report what you found —
   specifically which slides carry the false claims in section A — then make the
   changes. Do not start editing until you have listed them.

---

## Design system — apply to every slide

### Typography: Poppins throughout

The deck currently mixes **Space Mono**, **Space Grotesk** and **Plus Jakarta
Sans**. Replace all three with Poppins. In Google Slides it is already in the
font list; if not, `Font → More fonts → Poppins`. Apply it to the **master
layouts first**, then sweep each slide for text boxes that carry a local font
override — including table cells, chart labels, diagram callouts, the page
numbers and the speaker notes.

| Role | Weight | Size | Tracking | Colour |
|---|---|---|---|---|
| Eyebrow / category tag | SemiBold, ALL CAPS | 14 pt | +200 | `#8A8A8A` |
| Slide title | Bold | 46–50 pt | −1.5, line 1.1 | `#0A0A0A` |
| Sub-heading / lead | Medium | 20–22 pt | 0 | `#525252` |
| Body and bullets | Regular | 15–16 pt | 0, line 1.5 | `#0A0A0A` |
| Table body | Regular | 14–15 pt | 0 | `#0A0A0A` |
| Key number / metric | Bold | 56–64 pt | −2 | `#0A0A0A` |
| Caption / source note | Regular | 12 pt | 0 | `#8A8A8A` |

Poppins is geometric and runs wider than Space Grotesk at the same point size,
so titles that previously fit on one line may wrap. Tighten tracking before
reducing the size, and never drop a title below 40 pt — rewrite it shorter
instead.

**One exception, and it matters.** Poppins has no monospace cut and no tabular
figures, so a column of currency values set in it will not align on the decimal.
Keep a monospace for exactly two things:

- the Python snippet in section D1,
- the aligned figure columns in the worked example (section B) and the yield
  block (section E).

Use **Roboto Mono** at the same colour and one step smaller. If you would rather
have no exception at all, set those figures in Poppins Medium and right-align
the numeric column — do not left-align proportional figures and hope.

### Colour: unchanged

`#F5F5F4` canvas · `#FFFFFF` cards with `#E5E5E5` 1 px border · `#0A0A0A` ink ·
`#525252` secondary · `#8A8A8A` muted · `#15803D` on `#DCFCE7` for the pass /
approved badge only. Green is reserved for things that passed a test — the IAAO
median ratio, the conformal coverage. Do not use it decoratively, and do not
introduce a second accent. Overpricing verdicts are set in ink, not red; the
number carries the alarm on its own.

### Imagery

Two existing images have to go, because the false claims are drawn into the
artwork and cannot be fixed by editing a caption:

- the two-column price comparison whose right side reads **"registered sales
  deed transaction data"** — there are no registered deeds (section A),
- the **map of Maharashtra** with five highlighted urban nodes — the engine is
  pan-India now.

Replace them, in the deck's existing treatment: black line and wireframe work on
`#F5F5F4`, Swiss, high contrast, no gradients, no stock photography of houses or
handshakes, no faces.

- In place of the comparison image: the **negotiation range bar** from section
  B, drawn to scale, five points marked, asking price sitting outside the range
  on the high side. This is the deck's centrepiece — give it a full slide and
  draw it with native shapes rather than generating it, so the figures stay
  editable and sharp.
- In place of the Maharashtra map: an **India** outline in the same geometric
  line style, 60 city nodes sized by listing count, with the 21 priced states
  distinguished from the 15 that have geography only. If the per-city counts are
  not to hand, mark the nodes uniformly rather than implying a distribution you
  have not checked.

Any image you regenerate: no text inside the artwork. Every number and label
belongs in a Slides text box in Poppins, where it can be corrected without a
re-render.

### Sweep at the end

Before reporting, check the deck for: text boxes still in the old fonts, titles
that now wrap to three lines, numbers whose decimal points no longer line up,
tables whose cells kept their old font, and the speaker notes.

---

## A. Claims that are FALSE and must be removed

These are the highest priority. They appeared in the old build and are no longer
true. Search the whole deck, including speaker notes, image captions and
diagrams.

| Remove / replace | Why it is wrong |
|---|---|
| "5,845 registered sale deeds" | Those rows were **synthetically generated**. No registered deeds were ever used. |
| "registered sale deeds", "registered transaction records", "registered sales comps" | The corpus is **public listing asking prices**, not transactions. |
| "Calibrated against registered deeds, not asking prices" | Exactly inverted. It *is* asking prices. |
| "3,500+ comps" / any comp count other than 39,739 | Stale. |
| "36 Maharashtra districts" / "Maharashtra only" | The engine is now pan-India. |
| Any accuracy figure not listed in section C | Stale or unverified. |

Replace the data description with this, verbatim where a sentence is needed:

> Trained on 39,739 real property listings across 60 cities and 21 states.
> These are **asking prices, not registered transactions** — asks sit above
> achieved sale prices, so every estimate is indicative asking-price guidance,
> not a statutory valuation.

---

## B. Restructure the deck around the differentiator

The old deck led with "accurate property valuation", which every competing team
will also claim. Lead instead with the idea below — it is the thing no other
valuation tool does.

### The core idea, to appear by slide 2 or 3

> **A property does not have a price. It has a negotiation range.**
>
> Every automated valuation model outputs a single number. That number serves
> nobody's interest in particular, and it never answers the question people
> actually ask: *am I being overcharged?*
>
> A.T.L.A.S. runs **eight agents, each modelling one party to a transaction**,
> with its own objective and its own information. They see identical evidence
> and disagree on purpose. **The spread between them is the negotiation range.**

### The agent table (one slide)

| Agent | Incentive | Produces |
|---|---|---|
| Statistical model | none | what the data says |
| Comparable sales | none | what similar property nearby costs |
| **Seller** | maximise price | the **asking** price |
| **Buyer** | minimise price | the **walk-away** price |
| **Broker** | close the deal | **clearing price** + days on market |
| **Lender** | survive a forced sale | the **financeable ceiling** |
| Locality context | none | what the surroundings are worth |
| Market trend | none | how far prices have moved since the data |

### The worked example (one slide — make this the visual centrepiece)

Powai, Mumbai · 2BHK · 950 sqft · **asking ₹2.8 Cr**

```
Buyer walks below      ₹  89.9 L
Likely clears at       ₹ 1.21 Cr
FAIR VALUE             ₹ 1.66 Cr
Seller would list at   ₹ 1.90 Cr
Bank funds up to       ₹ 2.03 Cr
```

> **VERDICT: SIGNIFICANTLY OVERPRICED — +74%**
> ₹96 L of negotiation headroom
> **Conflict flagged:** a lender would leave ₹77 L to be found in cash

Render this as a horizontal range bar, drawn to scale, with the five points
marked and the asking price sitting visibly outside the range on the high side.

---

## C. Verified numbers — use these and only these

All measured on held-out localities never seen in training, and reproducible
from the repository.

**Accuracy**

| Metric | Cold-start (unseen locality) | Warm (locality known) |
|---|---|---|
| MdAPE | 28.14% | 22.90% |
| PE10 | 19.66% | 25.38% |
| IAAO COD | 38.77 | 32.83 |

- Leakage gap: **5.24 percentage points**
- IAAO median ratio: **1.006** — passes the appraisal-level standard
- Beats the best baseline by **12.3% relative** (32.09% → 28.14%)

**Intervals**

- Nominal quantile coverage: **86.6%**
- After conformalisation: **90.9%** against a 90% target → *calibrated*
- Method: Conformalised Quantile Regression (Romano et al., NeurIPS 2019),
  Mondrian-stratified by city × price band
- Property: finite-sample, distribution-free coverage guarantee

**Data**

- 39,739 listings · 60 cities · 21 states · 3,276 localities
- 8,548 rows dropped, each attributed to a named reason
- Geography: 1.1M places, all 36 states, sub-millisecond resolution
- 8,486 railway stations, 202 airports

**Scale and engineering**

- 27 API endpoints · 29/29 tests passing · ~14,000 lines across 43 modules
- Warm latency: 150–250 ms

---

## D. Two slides that will set this deck apart — add both

### D1. "We found our own data was fake"

This is the credibility moment. Deliver it plainly, not apologetically.

> The project we inherited claimed **"5,845 registered sale deeds."**
>
> ```python
> np.random.seed(42)
> # generate 5,830 properties from each locality's own average rate
> # then train a model on them
> ```
>
> **The model was learning to invert its own generator.**

| | Before | After |
|---|---|---|
| Training data | synthetic | 39,739 real listings |
| Coverage | 43 Maharashtra hubs | 60 cities · 21 states |
| Provenance | none | manifest; build **fails** if a source is undocumented |
| Dropped rows | untracked | 8,548, each with a named reason |

### D2. "We measured our own ceiling"

This turns the weakest-looking number into the strongest claim.

> **Why isn't accuracy 5%?**
>
> Among listings **identical** on locality, bedroom count and area to within 5%:
>
> - Median price disagreement: **70.9%**
> - p90: **621%**
>
> Two listings for the same thing, in the same neighbourhood, **six times
> apart.** That is not market dispersion — it is bad data.

| | |
|---|---|
| Measured noise floor | 36.4% MdAPE |
| After cleaning | 26.9% |
| **Our model** | **28.14%** |

> **The engine operates at the information limit of open Indian data.**

---

## E. Commercial and land — one slide

> **You cannot value a shop with a model trained on flats.**
>
> A flat is bought to live in, so its price tracks comparable flats. A shop is
> bought for its income, so its value *is* that income capitalised. Two shops
> with identical area and address differ **threefold** if one is let to a bank
> on a nine-year lease and the other is vacant.

Implements the framework valuers actually use (RICS Red Book / IVS 105): Sales
Comparison · **Income Capitalisation** · Cost — reconciled.

The commercial overpricing test is the **implied yield**:

```
Mumbai shop · ₹2,00,000/month rent · asking ₹5.5 Cr
  implied yield      3.32%
  market band        8.5 – 10.5%
  income supports    ₹1.92 Cr
```

Sharper than price-per-sqft, because it cannot be argued away with finish
quality.

---

## F. "What we have not done" — add this slide, do not skip it

It is the most trust-building slide in the deck.

- **No commercial or land training data.** The valuation framework is
  implemented; no statistical model is fitted for those classes, because the
  corpus holds none.
- **No satellite imagery is ingested.** Built-up density and greenness are
  computed from vector footprints and labelled `*_proxy`. We do not claim
  imagery we did not process.
- **Mumbai MdAPE is 47.9%** — prices swing 5× within kilometres there.
- **Statutory circle rates: Maharashtra only.** Elsewhere the engine returns
  `available: false` rather than guessing a figure that carries legal weight.
- **Price knowledge covers 21 of 36 states**, though geography covers all 36.
- **The graph neural network is written but untrained**, so no accuracy is
  claimed for it.

---

## G. Closing slide

> **Every other team will show you a number.
> We show you the range, who it serves, and what we don't know.**

---

## H. Deliverable

After editing, report back with:

1. Which slides contained the false claims from section A, and what each became.
2. The final slide order with one-line descriptions.
3. Any `[TK]` placeholders you left, and what number each needs.
4. Confirmation that the demo video slide is untouched.
5. Confirmation that every text box, table cell, chart label and speaker note is
   in Poppins, naming anything you deliberately left in a monospace and why.
6. Which images you replaced, which you reused, and any title you had to rewrite
   shorter because Poppins made it wrap.
