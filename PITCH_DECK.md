# A.T.L.A.S. — Slide Content

Drop-in copy for your deck. Speaker notes in *italics*. Ten slides; cut 7–8
if you have under 5 minutes.

---

## Slide 1 — Title

# A.T.L.A.S.
### Automated Transaction & Land Appraisal System
**A multi-agent property valuation engine for India**

iHacks Housing Challenge 2026 · ESAIL, IIT Bombay

*Say nothing yet. Let them read.*

---

## Slide 2 — The problem with every valuation tool

> ### A property does not have a price.
> ### It has a **negotiation range**.

Every AVM on the market outputs **one number**.

That number serves nobody's interest in particular, so nobody trusts it —
and it never answers the question people actually ask:

### **"Am I being overcharged?"**

*This is the whole pitch. If they remember one slide, make it this one.*

---

## Slide 3 — Eight agents, eight interests

| Agent | Wants | Produces |
|---|---|---|
| Statistical model | nothing | what the data says |
| Comparable sales | nothing | what similar property costs |
| **Seller** | maximise price | the **ask** |
| **Buyer** | minimise price | the **walk-away** |
| **Broker** | close the deal | **clearing price** + days on market |
| **Lender** | survive a forced sale | the **financeable ceiling** |
| Locality context | nothing | what surroundings are worth |
| Market trend | nothing | how far prices moved |

**They see identical evidence and disagree on purpose.**
The spread between them *is* the negotiation range.

*Emphasise: this is not an ensemble averaging into one answer. Averaging a
seller's ask with a buyer's walk-away describes nobody's behaviour.*

---

## Slide 4 — Live output

### Powai, Mumbai · 2BHK · 950 sqft · **quoted ₹2.8 Cr**

```
Buyer walks below      ₹  89.9 L
Likely clears at       ₹ 1.21 Cr
FAIR VALUE             ₹ 1.66 Cr
Seller would list at   ₹ 1.90 Cr
Bank funds up to       ₹ 2.03 Cr
```

> ## ⚠ SIGNIFICANTLY OVERPRICED — **+74%**
> **₹96 L** of negotiation headroom
> **Conflict:** a lender leaves **₹77 L** to be found in cash

**222 ms.** Every agent's reasoning expandable.

*Demo this live if you can. If the laptop misbehaves, this slide carries it.*

---

## Slide 5 — We found our own data was fake

### The project we inherited claimed **"5,845 registered sale deeds."**

```python
np.random.seed(42)
# ...generate 5,830 properties from each locality's own average rate
# ...then train a model on them
```

**The model was learning to invert its own generator.**

| | Before | After |
|---|---|---|
| Training data | synthetic | **39,739 real listings** |
| Coverage | 43 Maharashtra hubs | **60 cities · 21 states** |
| Provenance | none | manifest; **build fails if undocumented** |
| Dropped rows | untracked | **8,548, each with a named reason** |

*This is your credibility moment. Deliver it plainly, not apologetically —
finding and fixing it is the engineering story.*

---

## Slide 6 — Honest accuracy

Validated on **localities never seen in training** — strictly harder than the
random split most housing-ML results quote.

| | Cold-start | Locality known |
|---|---|---|
| **MdAPE** | **28.14%** | **22.90%** |
| PE10 | 19.66% | 25.38% |
| IAAO COD | 38.77 | 32.83 |

### Leakage gap: **5.24 pp**

*"That gap is how much a randomly-validated housing model borrows from
memorising locality prices. Everyone else reports only the optimistic number.
We report both."*

✅ **Median ratio 1.006** — passes IAAO appraisal level
✅ **Beats best baseline by 12.3%** relative

---

## Slide 7 — We measured our own ceiling

### Why isn't MdAPE 5%?

Among listings **identical** on locality, bedrooms and area to within 5%:

> ## Median price disagreement: **70.9%**
> ## p90: **621%**

Two listings for the same thing, in the same neighbourhood, **six times apart.**
That is not market dispersion — it is bad data.

| | |
|---|---|
| Measured noise floor | **36.4%** MdAPE |
| After cleaning | **26.9%** |
| **Our model** | **28.14%** |

### **We operate at the information limit of open Indian data.**

*Nobody else in that room will have measured their own ceiling. This turns
your weakest-looking number into your strongest claim.*

---

## Slide 8 — Intervals with a guarantee

**Before:** `value × (1 ± 4.5%)` — the same band for a ₹40 L flat with 400
comparables and a ₹12 Cr penthouse with none. That is decoration.

**Now:** Conformalised Quantile Regression *(Romano et al., NeurIPS 2019)*

| | Coverage |
|---|---|
| Nominal quantile heads | 86.6% |
| **After conformalisation** | **90.9%** → *calibrated* |

> **Finite-sample, distribution-free coverage guarantee.**
> No Gaussian assumption. No assumption the model is correct.

---

## Slide 9 — Commercial is a different question

### You cannot value a shop with a model trained on flats.

A flat is bought **to live in** → price tracks comparable flats.
A shop is bought **for its income** → value *is* that income capitalised.

*Two shops, identical area and address — one let to a bank on a 9-year lease,
one vacant. **Threefold** difference. No feature engineering recovers that.*

**So we implement the framework valuers actually use** (RICS Red Book / IVS 105):
Sales Comparison · **Income Capitalisation** · Cost · reconciled.

### The commercial overpricing test is the implied yield

```
Mumbai shop · ₹2,00,000/month · asking ₹5.5 Cr
  implied yield      3.32%
  market band        8.5 – 10.5%
  income supports    ₹1.92 Cr
```

*Sharper than price-per-sqft — it cannot be argued away with marble flooring.*

---

## Slide 10 — It refuses, and it says why

**The engine declines rather than guessing.**

| Input | Response |
|---|---|
| 60 sqft flat | **422** — smaller than a parking space |
| Floor 50 of a 4-storey building | **422** — physically impossible |
| `age_years = 15` | *accepted, but flagged:* **"no corpus source records building age — your value had no effect"** |
| Commercial, no rent given | **"the income is the asset"** — abstains |
| Circle rate outside Maharashtra | `available: false` — never guessed |

> **Silently ignoring an input is worse than rejecting it** — the user walks
> away believing the valuation accounted for something it never saw.

---

## Slide 11 — What else is in there

**Pan-India** · 1.1 M places, all 36 states, sub-ms resolution
**Hierarchical empirical-Bayes** locality encoding, fitted out-of-fold
**Stacked ensemble** · LightGBM + CatBoost + entity-embedding network
**Spatial price field** · became the single largest feature by gain
**Continual learning** · drift detection, active learning, champion/challenger
**Compliance-first acquisition** · robots.txt + rate limits + licence checks in
the base class. *We do not scrape portals — their ToS forbids it, and scraped
data cannot be lawfully redistributed.*

**29/29 tests** · **31 API endpoints** · every claim served at `/api/evidence/*`

---

## Slide 12 — What we have not done

*Put this in. It is the most trust-building slide in the deck.*

- **No commercial training data.** The framework is implemented; no statistical
  model is fitted for those classes, because the corpus holds none.
- **No satellite imagery ingested.** Built-up density and greenness are
  computed from vector footprints and labelled `*_proxy`. We do not claim
  imagery we did not process.
- **Mumbai MdAPE is 47.9%** — prices swing 5× within kilometres.
- **Statutory rates: Maharashtra only.** Elsewhere returns `available: false`.
- **Price knowledge covers 21 of 36 states**, though geography covers all 36.

*"A submission that hides its gaps invites someone to find them."*

---

## Closing line

> **"Every other team will show you a number.
> We show you the range, who it serves, and what we don't know."**

---

# Q&A — prepared answers

**"Why is your accuracy only 28%?"**
*Because the data's ceiling is 26.9% and we measured it. Industry AVMs hit
5–10% on registered transactions with verified areas and prior-sale history —
inputs no open Indian dataset provides. Give us registry data and the same
pipeline runs on it.*

**"Isn't the multi-agent thing just a gimmick?"**
*Each agent has a different objective function and a different information
set — that's what makes them disagree. The lister anchors on the 75th
percentile comparable and adds negotiating margin; the buyer anchors on the
30th and prices defects. Those are documented behavioural parameters with
sources, not multipliers. And every agent can abstain, which is the part
that matters — a component with nothing to say doesn't get averaged in.*

**"Why didn't you scrape 99acres for more data?"**
*Their terms prohibit it, scraped listings can't be lawfully redistributed,
and it breaks the first rule we set. Compliance is enforced in the base class —
robots.txt, rate limiting, mandatory licence declaration — so a licensed feed
attaches as one subclass. That's the design an appraisal firm could deploy.*

**"How do you know it works?"**
*29 regression tests, each pinning a bug that actually reached a working
system. Plus the model card is generated by the training run itself and served
over HTTP, so no claim can drift from its evidence.*

**"What would you do with another month?"**
*Three things in order: licensed registry data, which moves MdAPE more than
any modelling change; train the graph network that's written but unmeasured,
aimed at Mumbai; and a commercial corpus so those classes get a fitted model
rather than a framework.*
