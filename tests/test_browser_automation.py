"""Tests for BrowserAutomation capability detection and fail-closed unavailability errors."""

from __future__ import annotations

import pytest

from backend.app.config import Settings
from backend.automation.browser import BrowserAutomation, BrowserUnavailableError


async def test_browser_disabled_raises_unavailable() -> None:
    settings = Settings(_env_file=None, jarvis_enable_browser_automation=False)  # type: ignore[call-arg]
    browser = BrowserAutomation(settings)
    status = browser.get_status()
    assert status["enabled"] is False
    assert status["ready"] is False

    with pytest.raises(BrowserUnavailableError, match="disabled"):
        await browser.extract_page("https://example.com")


async def test_browser_missing_playwright_raises_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(_env_file=None, jarvis_enable_browser_automation=True)  # type: ignore[call-arg]
    browser = BrowserAutomation(settings)
    monkeypatch.setattr(browser, "is_playwright_installed", lambda: False)

    with pytest.raises(BrowserUnavailableError, match="not installed"):
        await browser.extract_page("https://example.com")
