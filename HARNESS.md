# A.T.L.A.S. — Operating Harness

Everything needed to build, run, test and demonstrate the engine. Copy-paste
ready. Windows paths use Git Bash / PowerShell as noted.

---

## 0. One-time setup

```bash
# Python 3.11+ (developed on 3.14)
pip install -r requirements.txt

# Frontend
cd frontend && npm install && cd ..
```

> **Hosting note.** The full dependency set installs to ~1.1 GB (torch 520 MB,
> catboost 345 MB). That is 4.5× Vercel's 250 MB serverless cap. **This engine
> needs a container host** — Render, Railway, Fly.io — or runs locally. See §7.

---

## 1. Build the data and train — the full pipeline

Run in order. Total ~20 minutes cold.

```bash
cd backend

# 1. Fetch raw sources and build the canonical corpus (~2 min)
python -m atlas.data.ingest --fetch --build
#    -> 39,739 rows, 60 cities, 21 states
#    -> every dropped row attributed to a named reason
#    -> writes data/processed/corpus.csv + artifacts/build_report.json

# 2. Resolve localities and attach geospatial features (~4 min)
python -m atlas.features.enrich --rebuild-gazetteer
#    -> GeoNames bulk dump, 549k places
#    -> 81.6% usable coordinates
#    -> writes data/processed/corpus_geo.csv + artifacts/geo_report.json

# 3. Train the ensemble (~13 min)
python -m atlas.train
#    -> LightGBM + CatBoost + entity-embedding net, NNLS stacked
#    -> grouped-by-locality CV, conformal calibration
#    -> writes artifacts/avm.joblib + artifacts/model_card.json

# Fast smoke run instead (~3 min)
python -m atlas.train --quick --no-random-contrast
```

### Individual stages

```bash
python -m atlas.data.geonames              # rebuild the place/POI tables
python -m atlas.data.gazetteer --build     # rebuild locality resolution only
python -m atlas.data.ingest --fetch --force  # re-download raw sources
```

---

## 2. Run the API

```bash
cd backend
python -m uvicorn atlas.serve.app:app --host 0.0.0.0 --port 8000

# Skip the 15s startup warm (tests, fast iteration)
ATLAS_WARM_ON_START=0 python -m uvicorn atlas.serve.app:app --port 8000
```

**Always warm before demoing.** Cold start is ~15 s; warm requests are 150–250 ms.

```bash
curl -X POST localhost:8000/api/agentic/warmup
```

---

## 3. Run the tests

```bash
python backend/tests/test_atlas.py        # no pytest needed
python -m pytest backend/tests -q         # if pytest installed
```

29 tests. Each pins down a bug that actually reached a working system.

---

## 4. Demo script — the 3-minute walkthrough

### Setup (before anyone is watching)

```bash
cd backend && python -m uvicorn atlas.serve.app:app --port 8000 &
sleep 20 && curl -X POST localhost:8000/api/agentic/warmup
cd ../frontend && npm run dev
```

### Beat 1 — the negotiation range *(the hook)*

```bash
curl -s -X POST localhost:8000/api/agentic/value \
  -H 'Content-Type: application/json' \
  -d '{"locality":"Powai","city":"Mumbai","state":"Maharashtra",
       "bedrooms":2,"area_sqft":950,"quoted_price_inr":28000000}' | python -m json.tool
```

**Say:** *"Every valuation tool gives you one number. A property doesn't have
a price — it has a negotiation range. We run eight agents, each modelling one
party to the deal, with its own objective and information. They see identical
evidence and disagree on purpose. The spread between them is the range."*

Expected: fair ≈ ₹1.66 Cr · buyer walks ₹89.9 L · seller lists ₹1.90 Cr ·
**verdict: significantly overpriced, +74%** · conflict: ₹77 L financing shortfall.

### Beat 2 — it refuses bad input

```bash
curl -s -X POST localhost:8000/api/valuation/estimate \
  -H 'Content-Type: application/json' \
  -d '{"locality":"Powai","city":"Mumbai","bedrooms":1,"area_sqft":60}'
```

**Say:** *"A 60 sqft flat is smaller than a parking space. It returns 422, not
a confident number."*

```bash
curl -s -X POST localhost:8000/api/valuation/estimate \
  -H 'Content-Type: application/json' \
  -d '{"locality":"Powai","city":"Mumbai","state":"Maharashtra",
       "bedrooms":2,"area_sqft":950,"age_years":15}' | python -m json.tool
```

**Say:** *"And it tells you which inputs it couldn't use. No source in our
corpus records building age, so that field is constant and unlearnable. We say
so rather than silently ignoring it."*

### Beat 3 — commercial is a different method

```bash
curl -s -X POST localhost:8000/api/valuation/commercial \
  -H 'Content-Type: application/json' \
  -d '{"asset_class":"commercial_retail","city":"Mumbai","area_sqft":1200,
       "monthly_rent_inr":200000,"asking_price_inr":55000000}' | python -m json.tool
```

**Say:** *"A shop isn't a flat priced differently. It's bought for its income.
Two shops with identical area and address differ threefold if one's let to a
bank on a nine-year lease. So commercial uses income capitalisation, and the
overpricing test is the implied yield — 3.32% against a market band of
8.5–10.5%. The income supports ₹1.92 crore, not ₹5.5."*

### Beat 4 — the evidence *(the closer)*

```bash
curl -s localhost:8000/api/evidence/accuracy-summary | python -m json.tool
curl -s localhost:8000/api/evidence/provenance | python -m json.tool
```

**Say:** *"Every number traces to a source with its licence and caveats, and
the build refuses to run if a dataset is undocumented. MdAPE is 28% on
localities never seen in training — and we measured our own ceiling: among
listings identical on locality, bedrooms and area, the median price
disagreement is 70.9%. We're at the information limit of open Indian data."*

---

## 5. Every endpoint

```bash
B=localhost:8000/api

# --- valuation ---
curl -X POST $B/valuation/estimate -H 'Content-Type: application/json' \
  -d '{"locality":"Powai","city":"Mumbai","state":"Maharashtra","bedrooms":2,"area_sqft":950}'
curl -X POST $B/valuation/estimate-legacy -H 'Content-Type: application/json' \
  -d '{"locality":"Powai","city":"Mumbai","state":"Maharashtra","bhk":2,"carpet_sqft":950}'
curl -X POST $B/valuation/commercial -H 'Content-Type: application/json' \
  -d '{"asset_class":"commercial_office","city":"Bangalore","area_sqft":5000,"monthly_rent_inr":475000}'
curl $B/valuation/commercial/parameters
curl $B/valuation/confidence-policy

# --- agentic ---
curl -X POST $B/agentic/value -H 'Content-Type: application/json' \
  -d '{"locality":"Baner","city":"Pune","state":"Maharashtra","bedrooms":2,"area_sqft":900,"quoted_price_inr":9500000}'
curl $B/agentic/panel
curl "$B/agentic/comparables?city=Mumbai&locality=Powai&bedrooms=2&area_sqft=950"

# --- evidence ---
curl $B/evidence/accuracy-summary
curl $B/evidence/provenance
curl $B/evidence/data-quality
curl $B/evidence/geocoding
curl "$B/evidence/model-card?section=headline_metrics"
curl $B/evidence/attribution

# --- learning ---
curl $B/learning/drift
curl "$B/learning/acquisition-targets?limit=10"
curl $B/learning/registry
curl -X POST $B/learning/feedback -H 'Content-Type: application/json' \
  -d '{"trace_id":"demo","predicted_inr":16000000,"actual_inr":15400000,"outcome":"transacted","city":"Mumbai","locality":"Powai"}'

# --- market ---
curl "$B/market/index?city=Bangalore"
curl "$B/market/statutory?state=Maharashtra&city=Mumbai&locality=Powai&area_sqft=950"

# --- meta ---
curl $B/meta/enums
curl $B/meta/field-coverage
curl $B/health
curl $B
```

---

## 6. Pan-India spot checks

Proves geography works nationally while price confidence degrades honestly.

```bash
for c in "Powai|Mumbai|Maharashtra" "Whitefield|Bangalore|Karnataka" \
         "Gandhipuram|Coimbatore|Tamil Nadu" "Dispur|Guwahati|Assam" \
         "Hazratganj|Lucknow|Uttar Pradesh" "Panampilly Nagar|Kochi|Kerala"; do
  IFS='|' read -r loc city st <<< "$c"
  curl -s -X POST localhost:8000/api/valuation/estimate \
    -H 'Content-Type: application/json' \
    -d "{\"locality\":\"$loc\",\"city\":\"$city\",\"state\":\"$st\",\"bedrooms\":2,\"area_sqft\":950}" \
    | python -c "import sys,json;d=json.load(sys.stdin);print(f\"$loc, $city: Rs {d['estimate']['value_inr']:,.0f} [{d['confidence']['tier']}] {d['location']['coverage']}\")"
done
```

---

## 7. Deployment

### Render (recommended — Docker, no size cap)

`render.yaml` already present.

```bash
# Build locally first to check it fits
docker build -t atlas .
docker run -p 8000:8000 -e PORT=8000 atlas
```

> **Watch the memory.** Render's free tier is 512 MB RAM and torch alone is
> ~200 MB resident. If it OOMs, use `requirements-slim.txt` and retrain
> LightGBM-only — a real accuracy cost, honestly recorded in the model card.

### Vercel — will not work

1.1 GB of dependencies against a 250 MB cap. `api/index.py` points at the
current app, but the function cannot be built. Use a container host.

### Environment variables

| Name | Purpose | Required |
|---|---|---|
| `ATLAS_WARM_ON_START` | `0` disables the 15 s startup warm | no |
| `PORT` | listen port | by host |

No API keys are required. The engine makes no paid external calls.

---

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `503 Model artifact not built` | no `avm.joblib` | run `python -m atlas.train` |
| First request takes 15–30 s | lazy load | `curl -X POST .../api/agentic/warmup` first |
| `no comparable corpus found` | missing `data/processed/` | ships as `comps_slim.csv`; or re-run ingest |
| Every agent abstains | no comparables for that locality | expected in thin markets — check `comparables_total` |
| `422` with diagnostics | input outside supported range | read `detail.diagnostics.findings` |
| Geocoding collapses to 4% | poisoned place cache | `python -m atlas.features.enrich --rebuild-gazetteer` |
| Port 8080 refuses to bind | reserved on Windows | use 8000 or 8711 |

---

## 9. Where things live

```
backend/atlas/
  data/        ingest, schema, manifest, outliers, gazetteer, national index
  features/    locality encoder, spatial price field, geospatial, assembly
  models/      ensemble, conformal, embedding net, GNN, SHAP, IAAO metrics
  agents/      8 stakeholder agents, adjudicator, evidence acquisition
  learning/    drift detection, active learning, model registry, feedback
  market/      NHB RESIDEX index, IGR statutory circle rates
  valuation/   three approaches to value (commercial + land)
  serve/       FastAPI routers, diagnostics, legacy compat
  artifacts/   avm.joblib, model_card.json, gazetteer.json, build_report.json
backend/tests/ 29 regression tests
```

---

## 10. Key numbers

| | |
|---|---|
| Corpus | 39,739 listings · 60 cities · 21 states · 3,276 localities |
| Geography | 1.1 M places · all 36 states |
| MdAPE (unseen locality) | **28.14%** |
| MdAPE (locality known) | **22.90%** — leakage gap 5.24 pp |
| Beats best baseline by | 12.3% relative |
| Conformal coverage | 86.6% nominal → **90.9%** calibrated (90% target) |
| IAAO median ratio | **1.006** — passes appraisal level |
| Measured data noise floor | 26.9% MdAPE |
| Warm latency | 150–250 ms |
| Tests | 29/29 |
