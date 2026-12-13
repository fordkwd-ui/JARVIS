"""Authenticated web dashboard serving compiled React dist (if built) or built-in HTML."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from backend.api.dependencies import get_container
from backend.app.container import AppContainer

router = APIRouter(tags=["dashboard"])

_FALLBACK_DASHBOARD_PATH = Path(__file__).resolve().parents[3] / "frontend" / "dashboard.html"


@router.get("/", include_in_schema=False)
async def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/dashboard")


def _render_dashboard_html(container: AppContainer) -> HTMLResponse:
    dist_index = (container.settings.jarvis_frontend_dist_dir / "index.html").resolve()
    target = dist_index if dist_index.is_file() else _FALLBACK_DASHBOARD_PATH
    html = target.read_text(encoding="utf-8")
    return HTMLResponse(content=html)


@router.get("/dashboard", response_class=HTMLResponse)
async def remote_dashboard(container: AppContainer = Depends(get_container)) -> HTMLResponse:
    return _render_dashboard_html(container)


@router.get("/dashboard/{_spa_path:path}", response_class=HTMLResponse, include_in_schema=False)
async def remote_dashboard_spa(
    _spa_path: str,
    container: AppContainer = Depends(get_container),
) -> HTMLResponse:
    return _render_dashboard_html(container)


@router.get("/manifest.webmanifest", include_in_schema=False)
async def frontend_manifest(container: AppContainer = Depends(get_container)) -> FileResponse:
    manifest = (container.settings.jarvis_frontend_dist_dir / "manifest.webmanifest").resolve()
    if not manifest.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    return FileResponse(manifest)
