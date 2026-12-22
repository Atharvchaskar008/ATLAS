"""
A.T.L.A.S. — FastAPI application.

Mounts the valuation, evidence, agentic and learning routers, and warms the
model on startup so the first real request does not pay the cold start.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .agent_api import router as agent_router
from .api import router as core_router

ARTIFACT_DIR = Path(__file__).resolve().parents[1] / "artifacts"

#: Warming loads ~2 GB of model and index. Skippable for tests and for
#: serverless cold paths where the platform would time the startup hook out.
WARM_ON_START = os.environ.get("ATLAS_WARM_ON_START", "1") != "0"

_startup: dict[str, Any] = {"warmed": False}


@asynccontextmanager
async def lifespan(app: FastAPI):
    if WARM_ON_START:
        try:
            from .agent_api import _service
            _startup["stages"] = _service.warmup()
            _startup["warmed"] = True
        except Exception as exc:                        # noqa: BLE001
            # A failed warm-up must not stop the service: endpoints that do
            # not need the model still work, and those that do return a clear
            # 503 rather than a timeout.
            _startup["error"] = str(exc)[:300]
    yield


app = FastAPI(
    title="A.T.L.A.S. Property Valuation Engine",
    description=(
        "Multi-agent automated valuation for Indian residential property. "
        "Trained on 39,739 real listings with full provenance; every accuracy "
        "claim is served from the artifact the training run produced."
    ),
    version="3.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

app.include_router(core_router, prefix="/api")
app.include_router(agent_router, prefix="/api")


@app.get("/api/startup")
def startup_state() -> dict[str, Any]:
    return _startup


@app.get("/api")
def index() -> dict[str, Any]:
    """Route directory, so the surface is discoverable without docs."""
    return {
        "service": "A.T.L.A.S.",
        "version": "3.0.0",
        "warmed": _startup.get("warmed", False),
        "endpoints": {
            "valuation": [
                "POST /api/valuation/estimate",
                "POST /api/valuation/estimate-legacy",
                "POST /api/valuation/commercial",
                "GET  /api/valuation/commercial/parameters",
                "GET  /api/valuation/confidence-policy",
            ],
            "agentic": [
                "POST /api/agentic/value",
                "GET  /api/agentic/panel",
                "GET  /api/agentic/comparables",
            ],
            "evidence": [
                "GET /api/evidence/provenance",
                "GET /api/evidence/model-card",
                "GET /api/evidence/accuracy-summary",
                "GET /api/evidence/data-quality",
                "GET /api/evidence/geocoding",
            ],
            "learning": [
                "POST /api/learning/feedback",
                "GET  /api/learning/drift",
                "GET  /api/learning/acquisition-targets",
                "GET  /api/learning/registry",
            ],
            "market": [
                "GET /api/market/index",
                "GET /api/market/statutory",
            ],
            "meta": [
                "GET  /api/meta/enums",
                "GET  /api/meta/field-coverage",
                "POST /api/warmup",
            ],
        },
        "attribution": (
            "Map data (c) OpenStreetMap contributors (ODbL 1.0). "
            "Place data (c) GeoNames (CC BY 4.0). "
            "House price index: NHB RESIDEX, Government of India."
        ),
    }


# The container COPYs the built frontend to /app/frontend/dist, but nothing
# served it, so the deployed root returned 404 while every /api route worked.
# Mounted last, after the routers, so "/" never shadows an API path. Absent in
# a local checkout without a build, in which case the API serves alone.
_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"
if _DIST.is_dir():
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=str(_DIST), html=True), name="frontend")


@app.exception_handler(Exception)
async def unhandled(request, exc: Exception) -> JSONResponse:   # noqa: ANN001
    return JSONResponse(
        status_code=500,
        content={"detail": f"{type(exc).__name__}: {exc}"},
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("atlas.serve.app:app", host="0.0.0.0", port=8000, reload=False)
