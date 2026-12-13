"""Tests for configuration validation and strict zero-budget / cloud-only policy."""

from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from backend.ai.base import AIRequest, ChatMessage, PaidModelBlockedError
from backend.ai.gemini import GeminiProvider
from backend.ai.groq import GroqProvider
from backend.ai.openrouter import OpenRouterProvider
from backend.app.config import Settings


def test_rejects_ollama_and_local_providers() -> None:
    with pytest.raises(ValidationError, match="prohibited"):
        Settings(_env_file=None, jarvis_provider_priority="ollama,gemini")  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="prohibited"):
        Settings(_env_file=None, jarvis_provider_priority="llamacpp")  # type: ignore[call-arg]


def test_rejects_non_https_or_ollama_base_urls() -> None:
    with pytest.raises(ValidationError, match="HTTPS"):
        Settings(_env_file=None, gemini_base_url="http://localhost:11434/v1")  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="Ollama"):
        Settings(_env_file=None, openrouter_base_url="https://ollama.local/v1")  # type: ignore[call-arg]


async def test_free_tier_model_guards() -> None:
    async with httpx.AsyncClient() as client:
        gemini = GeminiProvider(api_key="test-key", http_client=client)
        groq = GroqProvider(api_key="test-key", http_client=client)
        openrouter = OpenRouterProvider(api_key="test-key", http_client=client)

        # Allowed free-tier models pass validation
        gemini.validate_model_policy("gemini-2.5-flash", allow_paid_models=False)
        groq.validate_model_policy("llama-3.3-70b-versatile", allow_paid_models=False)
        openrouter.validate_model_policy(
            "meta-llama/llama-3.3-70b-instruct:free", allow_paid_models=False
        )
        openrouter.validate_model_policy("openrouter/free", allow_paid_models=False)

        # Paid models are blocked when allow_paid_models=False
        with pytest.raises(PaidModelBlockedError):
            await gemini.complete(
                AIRequest(
                    messages=[ChatMessage(role="user", content="hi")], model="gemini-2.5-pro"
                ),
                allow_paid_models=False,
            )

        with pytest.raises(PaidModelBlockedError):
            await groq.complete(
                AIRequest(
                    messages=[ChatMessage(role="user", content="hi")], model="paid-custom-model"
                ),
                allow_paid_models=False,
            )

        with pytest.raises(PaidModelBlockedError):
            await openrouter.complete(
                AIRequest(
                    messages=[ChatMessage(role="user", content="hi")],
                    model="anthropic/claude-sonnet-4",
                ),
                allow_paid_models=False,
            )
