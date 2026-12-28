"""BatchWatch: the phone screen (/app), the JSON API (/purchases, /matches) and GET /health.

The screen needs a password sign-in and the JSON API a bearer token (app/auth.py). GET /health is public:
scripts/deploy.sh, the boot service and the container health check call it.

Removed in v1.1.0 (BatchWatch never used them; CHANGELOG.md): the original FormLens form flow
(/templates/scan, /templates/{id}/decision, /forms/{id}/submissions) and the cascade review API (/documents).
The FormLens cascade itself stays: BatchWatch reads purchases with it, and the FUNSD benchmark measures it.
"""
from __future__ import annotations

from fastapi import FastAPI

from .matching.api import router as matches_router
from .purchases.api import router as purchases_router
from .web import views

app = FastAPI(title="BatchWatch", version="1.4.0")
app.include_router(purchases_router)   # /purchases (app/purchases/api.py)
app.include_router(matches_router)     # /matches (app/matching/api.py)
views.install(app)                     # /app: the phone screen (app/web/views.py)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
