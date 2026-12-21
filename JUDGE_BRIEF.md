# A.T.L.A.S. — Judge Brief

**Problem statement:** Build an AI/ML-powered property valuation engine capable of
accurately estimating the fair market value of residential and commercial
properties across India, leveraging transaction data, government records,
satellite imagery, geo-spatial information, market trends and property
attributes to develop reliable, explainable and scalable valuations.

Read time: 4 minutes. Every number here is reproducible from this repository
and served live at `/api/evidence/*`.

---

## 1. The one thing that makes this different

Every automated valuation model — ours included, at the statistical layer —
outputs a single number. But a property does not *have* a price. It has a
**negotiation range**, and where a deal lands inside it depends on who is
arguing and what each party knows.

So the engine runs **eight agents, each modelling one party to a
transaction**, with its own objective function and information set:

| Agent | Incentive | Answers |
|---|---|---|
| Statistical model | none | what the data says |
| Comparable sales | none | what similar property nearby costs |
| Seller | maximise price | what it would be **listed** at |
| Buyer | minimise price | the **walk-away** price |
| Broker | close the deal | the **clearing** price + days on market |
| Lender | survive a forced sale | the **financeable** ceiling |
| Locality context | none | what the surroundings are worth |
| Market trend | none | how far prices have moved since the data |

They see identical evidence and disagree **on purpose**. The spread between
them *is* the negotiation range, and its width measures how contested the
property is.

**Worked example** — Powai, Mumbai, 2BHK, 950 sqft, quoted at ₹2.8 Cr:

```
Buyer walks below     ₹ 89.9 L
Likely clears at      ₹1.21 Cr
Fair value            ₹1.66 Cr
Seller would list at  ₹1.90 Cr
Bank funds up to      ₹2.03 Cr

VERDICT: SIGNIFICANTLY OVERPRICED  (+74% above fair value)
         ₹96 L of negotiation headroom
CONFLICT: a lender would leave ₹77 L to be found in cash
```

No mainstream AVM answers *"am I being overcharged?"* — the question people
actually ask. This one does, with the reasoning attached.

---

## 2. Honest accuracy

Validated on **held-out localities never seen in training** (grouped split —
strictly harder than the random split most housing-ML results quote).

| Metric | Cold-start<br>*(unseen locality)* | Warm<br>*(locality known)* |
|---|---|---|
| MdAPE | **28.14%** | **22.90%** |
| PE10 | 19.66% | 25.38% |
| IAAO COD | 38.77 | 32.83 |
| Median ratio | **1.006** ✅ passes IAAO appraisal level | — |

**Leakage gap: 5.24 pp.** This is the number almost every competing
submission hides — they report only the random-split figure. We report both,
because the difference *is* how much a randomly-validated housing model
borrows from memorising locality price levels.

**Beats the best baseline by 12.3% relative** (32.09% → 28.14%). A model that
cannot beat a median lookup has not earned its complexity; this one has, and
the report says so either way.

### Why MdAPE is 28% and not 5%

Because of the data, not the model — and we measured it rather than guessed.

Among listings **identical** on locality, bedroom count and area to within
5%, the **median price disagreement is 70.9%** and the p90 is **621%**. Two
listings for the same thing in the same neighbourhood, six times apart. That
is not market dispersion; it is bad data, and it caps what any model can do.

The measured noise floor was 36.4% MdAPE. After removing listings whose price
is inconsistent with their local peers, 26.9%. **The model operates at
roughly the information limit of the data available.** Industry AVMs reach
5–10% on *registered transactions* with verified areas and prior-sale
histories — inputs no open Indian dataset provides.

---

## 3. Intervals you can actually rely on

The previous build reported `value × (1 ± 0.045)` — the same ±4.5% for a ₹40
lakh flat with hundreds of comparables and a ₹12 crore penthouse with none.
That is decoration, and in a lending context a decorative confidence interval
is worse than none because it invites reliance.

Replaced with **Conformalised Quantile Regression** (Romano, Patterson &
Candès, NeurIPS 2019), Mondrian-stratified by city × price band:

| | Coverage |
|---|---|
| Nominal quantile heads | 86.6% |
| **After conformalisation** | **90.9%** against a 90% target → *calibrated* |

Under exchangeability this is a **finite-sample, distribution-free coverage
guarantee** — no Gaussian assumption, no assumption the model is correct.

---

## 4. Data you can audit

**39,739 real listings · 60 cities · 21 states · 3,276 localities**

Every dataset is registered in a machine-readable manifest declaring
publisher, licence, retrieval date, evidence tier and — required, not
optional — its **caveats**. The build **refuses to run** if a source is
under-documented.

All 8,548 dropped rows are attributed to a named reason.

> **Stated plainly:** these are public listing **asking prices**, not
> registered sale deeds. Asks sit above achieved prices. Every estimate is
> indicative asking-price guidance, **not** a statutory valuation or a
> lending input. An earlier version of this README claimed the engine trained
> on *"5,845 registered sale deeds"* — that figure counted synthetically
> generated rows. The generator is deleted and the claim is gone.

Serve it yourself: `GET /api/evidence/provenance`, `/data-quality`,
`/model-card`, `/geocoding`.

---

## 5. Problem-statement coverage

| Requirement | How |
|---|---|
| **Across India** | National gazetteer, **1.1 M places, all 36 states**, sub-ms lookup |
| **Commercial property** | Income capitalisation (NOI / cap rate), lease & covenant adjustment, implied-yield overpricing test |
| **Land** | Cost approach + **residual method** (GDV − construction − costs − margin), FAR-aware |
| **Transaction data** | 39,739 real listings; pipeline accepts registered deeds when licensed |
| **Government records** | IGR Maharashtra circle rates → statutory floor, stamp duty, §56(2)(x) flag |
| **Market trends** | NHB RESIDEX city index → time-adjusts stale comparables forward |
| **Geo-spatial** | 8,486 rail stations, 202 airports, city-centre gradient, POI density |
| **Satellite imagery** | **Not ingested.** Built-up intensity and greenness are computed from vector footprints and labelled `*_proxy`. We do not claim imagery we did not process. |
| **Explainable** | Exact TreeSHAP + every agent's cited reasoning |
| **Reliable** | Conformal guarantee, IAAO ratio statistics, confidence tiers |
| **Scalable** | 222 ms warm, stateless, adding a state is a data file |

---

## 5b. Commercial and land — why not the same model

Running the residential hedonic model over a shop would be wrong, not just
inaccurate. A flat is bought for occupation, so its price tracks comparable
flats. A shop is bought for its income, so its value is that income
capitalised — two shops with identical area and address differ threefold if
one is let to a bank on a nine-year lease and the other is vacant.

So commercial and land use the framework the profession actually uses (RICS
Red Book / IVS 105): **sales comparison, income capitalisation and cost**,
reconciled by applicability × evidence.

**The commercial overpricing test is the implied yield** — sharper than
price-per-sqft because it cannot be argued away with finish quality:

```
Mumbai shop, ₹2,00,000/month rent, asking ₹5.5 Cr
  implied yield     3.32%
  market band       8.5 – 10.5%
  VERDICT           SIGNIFICANTLY OVERPRICED
  income supports   ₹1.92 Cr
```

Land uses the **residual method** — gross development value less
construction, costs and developer margin. It explains what comparison cannot:
two identical plots across a road differ in value by the ratio of their
permitted FAR, because one carries twice the saleable area.

**Every approach abstains rather than guessing.** Ask for a commercial
valuation with no rent and you get `insufficient_inputs` with an explanation,
not a number derived from floor area.

---

## 6. ML and agentic depth

- **Hierarchical empirical-Bayes locality encoder** — 3,276 localities, 1,275
  appearing once. Shrinkage constant derived from the within/between variance
  decomposition. Fitted **out-of-fold**; in-fold target encoding is the most
  common way a housing model reports an R² it has not earned.
- **Stacked ensemble** — LightGBM + CatBoost + an **entity-embedding neural
  network**, combined by **non-negative** least squares (negative weights let
  a stack extrapolate past every member).
- **Spatial price field** — inverse-distance weighted neighbour price level,
  weighted by evidence count as well as distance. Became the **single largest
  feature by gain**.
- **Graph neural network** — 2-layer GraphSAGE over the locality adjacency
  graph. Inductive, so a locality absent at training can be attached and
  embedded immediately. *Written, not yet integrated — see §8.*
- **Continual learning** — Page-Hinkley drift detection on standardised
  errors, PSI covariate drift, **active learning** that ranks where to acquire
  data by sparsity × uncertainty × realised query demand, and
  champion/challenger promotion that **blocks on per-slice regression**.

---

## 7. On scraping — a deliberate choice

We do **not** scrape 99acres, MagicBricks, Housing.com, NoBroker or Google
Maps. Their terms prohibit automated extraction, scraped data cannot be
lawfully redistributed, and a valuation pipeline that cannot show its sources
is not auditable.

Acquisition is a **provider interface with compliance enforced in the base
class** — robots.txt checks, rate limiting and a mandatory licence
declaration all run before any fetch, with those hosts on a denylist. The
licensed-feed provider **raises rather than returning sample rows**, because
a stub that quietly emits fake listings is how fabricated data reaches
production.

A commercial feed attaches as one subclass. This is the design an appraisal
firm would be permitted to deploy.

---

## 8. What is not done

Stated because a submission that hides its gaps is not trustworthy.

- **No commercial or land training data.** The valuation framework is
  implemented (income capitalisation, cost, residual) but no *statistical
  model* is fitted for these classes, because the corpus holds none. Inputs
  come from the caller; the engine abstains rather than guessing.
- **GNN not integrated** — written and documented, not yet trained or
  measured. Any accuracy claim for it would be unearned.
- **Mumbai MdAPE is 47.9%** — far worse than Thane (10.1%) or Bangalore
  (24.5%). Prices swing 5× within kilometres and geocoding is coarse there.
- **Statutory rates: Maharashtra only.** Elsewhere returns `available: false`
  rather than guessing a figure carrying legal weight.
- **Price knowledge is not national** even though geography is — 21 of 36
  states. Jabalpur returns `low` confidence and a wide interval, honestly.

---

## 9. Bugs found by validation, not luck

Each was caught because the pipeline reports a number that made it visible.

| Bug | Impact |
|---|---|
| `drop_duplicates` index misalignment | silently nulled ~3,900 real rows |
| Substring locality matcher | 11.6 km median error — **worse than giving up**; deleted |
| Hardcoded `admin1` table | Kolkata→Tripura, Chennai→Rajasthan |
| Empty place cache persisted | geocoding **84% → 4.5%**, no error raised |
| Neural net on unseen `age_years` | log-rate 47 → **₹10 trillion/sqft**; ₹2 Cr flat became ₹971 bn |
| Page-Hinkley absolute threshold | **5 false drift alarms** on stable data |
| Circle-rate band exact-match | Powai floor overstated **80%** |
| State hint silently ignored | Civil Lines, Jabalpur → **Delhi**, 700 km away |

The neural-net one is the most instructive: `age_years` is NaN in every
source, so the network learned it as a constant and `age_years=12` was a
twelve-sigma extrapolation. Trees were immune — a split sends an unseen value
one way — but a network with unbounded activations has no such floor.

---

## 10. Run it

```bash
# Build data and train (one-time, ~15 min)
cd backend
python -m atlas.data.ingest --fetch --build
python -m atlas.features.enrich --rebuild-gazetteer
python -m atlas.train

# Serve
python -m uvicorn atlas.serve.app:app --port 8000
curl -X POST localhost:8000/api/agentic/warmup

# Ask it something
curl -X POST localhost:8000/api/agentic/value \
  -H 'Content-Type: application/json' \
  -d '{"locality":"Powai","city":"Mumbai","state":"Maharashtra",
       "bedrooms":2,"area_sqft":950,"quoted_price_inr":28000000}'
```

---

**Attribution** — Map data © OpenStreetMap contributors (ODbL 1.0). Place
data © GeoNames (CC BY 4.0). House price index: NHB RESIDEX, Government of
India. Circle rates: IGR Maharashtra.
