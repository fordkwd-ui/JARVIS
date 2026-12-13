"""OpenRouter cloud AI provider (enforces ':free' / 'openrouter/free' under zero-budget policy)."""

from __future__ import annotations

import httpx

from backend.ai.base import (
    ModelCapabilities,
    OpenAICompatibleCloudProvider,
    PaidModelBlockedError,
)

OPENROUTER_COMMON_FREE_MODELS = frozenset(
    {
        "openrouter/free",
        "meta-llama/llama-3.3-70b-instruct:free",
        "google/gemma-3-27b-it:free",
        "mistralai/mistral-small-3.1-24b-instruct:free",
        "qwen/qwen3-32b:free",
    }
)


class OpenRouterProvider(OpenAICompatibleCloudProvider):
    """OpenRouter inference API client with strict zero-budget model guard."""

    def __init__(
        self,
        *,
        api_key: str,
        credential_source: str = "environment",
        default_model: str = "meta-llama/llama-3.3-70b-instruct:free",
        base_url: str = "https://openrouter.ai/api/v1",
        http_client: httpx.AsyncClient,
    ) -> None:
        super().__init__(
            name="openrouter",
            api_key=api_key,
            credential_source=credential_source,
            default_model=default_model,
            base_url=base_url,
            approved_models=OPENROUTER_COMMON_FREE_MODELS,
            http_client=http_client,
            extra_headers={
                "HTTP-Referer": "https://localhost.jarvis.local",
                "X-Title": "JARVIS",
            },
        )

    def get_model_capabilities(self, model: str) -> ModelCapabilities:
        normalized = model.strip().lower()
        if "gemma" in normalized:
            return ModelCapabilities(
                supports_streaming=True,
                supports_structured_output=False,
                supports_tools=False,
                free_tier=True,
            )
        return ModelCapabilities(
            supports_streaming=True,
            supports_structured_output=True,
            supports_tools=True,
            free_tier=True,
        )

    def validate_model_policy(self, model: str, allow_paid_models: bool) -> None:
        cleaned = model.strip()
        if not cleaned:
            raise PaidModelBlockedError("openrouter: model identifier cannot be empty.")
        if allow_paid_models:
            return
        normalized = cleaned.lower()
        if normalized != "openrouter/free" and not normalized.endswith(":free"):
            raise PaidModelBlockedError(
                f"OpenRouter model '{model}' is blocked under zero-budget policy "
                "(only ':free' models or 'openrouter/free' are permitted)."
            )
