"""Shared pytest fixtures for isolated JARVIS subsystem and API tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.security.credentials import InMemoryCredentialStore


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    win_default = Path(r"c:\JARVIS")
    repo_root = (
        win_default
        if win_default.exists()
        else Path(__file__).resolve().parents[1]
    )
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "jarvis_test.db",
        jarvis_workspace_root=repo_root,
        jarvis_allowed_read_roots=str(repo_root),
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        jarvis_enable_browser_automation=False,
        telegram_enabled=False,
        hermes_integration_mode="disabled",
    )


@pytest.fixture
async def container(test_settings: Settings) -> AsyncIterator[AppContainer]:
    app_container = AppContainer.build(test_settings, credential_store=InMemoryCredentialStore())
    await app_container.startup()
    try:
        yield app_container
    finally:
        await app_container.shutdown()
