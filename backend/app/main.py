"""FastAPI application factory, lifespan management, and gateway router assembly."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from backend import __version__
from backend.api.middleware import RemoteAccessGuardMiddleware
from backend.api.routes import (
    approvals,
    auth,
    chat,
    dashboard,
    dev,
    health,
    integrations,
    memory,
    office,
    providers,
    scheduler,
    system,
    tasks,
    tools,
)
from backend.api.websocket import router as websocket_router
from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.logging import configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the JARVIS FastAPI application."""
    resolved_settings = settings or Settings()
    configure_logging(
        level=resolved_settings.jarvis_log_level,
        json_logs=resolved_settings.jarvis_log_json,
        log_dir=(
            None
            if resolved_settings.jarvis_environment == "test"
            else resolved_settings.jarvis_log_dir
        ),
        max_bytes=resolved_settings.jarvis_log_max_bytes,
        backup_count=resolved_settings.jarvis_log_backup_count,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        container = AppContainer.build(resolved_settings)
        app.state.container = container
        await container.startup()
        try:
            yield
        finally:
            await container.shutdown()

    app = FastAPI(
        title="JARVIS Autonomous Personal AI Assistant",
        version=__version__,
        description="Cloud-powered autonomous personal assistant backend for Windows.",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RemoteAccessGuardMiddleware, settings=resolved_settings)

    for router in (
        dashboard.router,
        auth.router,
        health.router,
        system.router,
        chat.router,
        dev.router,
        office.router,
        providers.router,
        memory.router,
        tools.router,
        approvals.router,
        tasks.router,
        scheduler.router,
        integrations.router,
        websocket_router,
    ):
        app.include_router(router)

    assets_dir = (resolved_settings.jarvis_frontend_dist_dir / "assets").resolve()
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend-assets")

    return app


app = create_app()
