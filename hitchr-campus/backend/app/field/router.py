"""Field-test web client: GET /field serves one self-contained page (app/field/static/index.html).

Mounted only when settings.enable_field_client (never in prod). The page talks to /api/v1 on the
same origin with a Bearer token, so two testers can drive the real engine from Android Chrome.
"""
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

INDEX_HTML = Path(__file__).resolve().parent / "static" / "index.html"

# Limits where an injected script could send the bearer token kept in localStorage.
# 'unsafe-inline' is needed for the page's own inline <script>/<style>; Leaflet comes from unpkg (with SRI).
CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' https://unpkg.com",
    "style-src 'self' 'unsafe-inline' https://unpkg.com",
    "img-src 'self' data: https://unpkg.com https://*.tile.openstreetmap.org",
    "connect-src 'self'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
])

router = APIRouter(tags=["field"])


@router.get("/field", response_class=HTMLResponse, include_in_schema=False)
async def field_client() -> HTMLResponse:
    # Read on each request: tiny file, and edits show up without a restart.
    html = INDEX_HTML.read_text(encoding="utf-8")
    # No Referrer-Policy override: OSM's tile policy needs the default Referer on tile requests.
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                       "Content-Security-Policy": CSP})
