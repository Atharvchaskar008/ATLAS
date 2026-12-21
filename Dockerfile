# A.T.L.A.S. — container image
#
# This engine does not fit a serverless function. The dependency set installs
# to roughly 1.1 GB (torch ~520 MB, catboost ~345 MB) against Vercel's 250 MB
# cap, so it is built as a container and run on App Runner, Render, Railway,
# Fly.io or ECS.
#
# Memory: allow at least 2 GB. Torch alone is ~200 MB resident and the loaded
# ensemble plus the comparable index push the working set well past a 512 MB
# free tier, which will OOM at warmup rather than at boot.

# ---------------------------------------------------------------------------
# Stage 1 — frontend
# ---------------------------------------------------------------------------
FROM node:20-alpine AS frontend-builder
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# ---------------------------------------------------------------------------
# Stage 2 — backend + server
# ---------------------------------------------------------------------------
FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    # 7860 is what Hugging Face Spaces probes by default. Render overrides
    # this to 8000 via render.yaml; any other host can set PORT freely.
    PORT=7860 \
    # Warm the model at startup rather than on the first user request, which
    # would otherwise pay ~15 s of artifact loading. Set to 0 where the host
    # times out a slow startup hook.
    ATLAS_WARM_ON_START=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libgomp1 \
        curl \
    && rm -rf /var/lib/apt/lists/*

# Root requirements.txt, not backend/requirements.txt: the latter still lists
# the previous engine's dependencies and has no lightgbm, catboost, torch,
# shap or pandas, so the image would build and then fail at import.
COPY requirements.txt ./
# CPU-only torch first. The default index resolves torch to its CUDA build and
# drags in ~3 GB of nvidia-* wheels, which no container host without a GPU can
# use — it only inflates the image and the cold start. Installing the CPU wheel
# first satisfies requirements.txt's torch>=2.2.0, so the line below is a no-op
# for torch rather than a second download.
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
    && pip install --no-cache-dir -r requirements.txt

COPY backend/ ./backend/

# The comparable index. data/processed/ is gitignored apart from this file;
# without it the comparable search returns nothing, every stakeholder agent
# abstains for lack of evidence, and the panel silently collapses to the
# statistical model alone.
COPY data/processed/comps_slim.csv ./data/processed/comps_slim.csv

COPY --from=frontend-builder /app/frontend/dist ./frontend/dist

# Hugging Face Spaces runs the container as uid 1000, not root. Every module
# above creates its cache directory at import time (gazetteer.py:45-47,
# evidence.py:53-54), so a /app owned by root makes the app die on the first
# import rather than at boot, with a PermissionError that reads like a code bug.
RUN useradd -m -u 1000 atlas && chown -R atlas:atlas /app
USER atlas

WORKDIR /app/backend

EXPOSE 7860

# Fail the container's health check if the model artifact never loaded,
# instead of serving 503s that look like a working deployment.
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
    CMD curl -fsS "http://localhost:${PORT:-7860}/api/health" \
        | grep -q '"model_artifact": *true' || exit 1

# atlas.serve.app, not main:app. main.py is the previous build, which trained
# on synthetically generated rows; serving it would ship the generator this
# project removed.
CMD ["sh", "-c", "python -m uvicorn atlas.serve.app:app --host 0.0.0.0 --port ${PORT:-7860}"]
