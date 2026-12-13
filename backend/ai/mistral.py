"""Mistral cloud AI provider (Experiment free-tier allowlist & capability metadata)."""

from __future__ import annotations

import httpx

from backend.ai.base import ModelCapabilities, OpenAICompatibleCloudProvider

DEFAULT_MISTRAL_FREE_MODELS = frozenset(
    {
        "mistral-small-latest",
        "open-mistral-nemo",
        "ministral-8b-latest",
        "codestral-latest",
        "pixtral-12b-2409",
    }
)

MISTRAL_MODEL_CAPABILITIES: dict[str, ModelCapabilities] = {
    "mistral-small-latest": ModelCapabilities(
        supports_streaming=True,
        supports_structured_output=True,
        supports_tools=True,
        context_window=32768,
    ),
    "open-mistral-nemo": ModelCapabilities(
        supports_streaming=True,
        supports_structured_output=True,
        supports_tools=True,
        context_window=131072,
    ),
    "ministral-8b-latest": ModelCapabilities(
        supports_streaming=True,
        supports_structured_output=True,
        supports_tools=True,
        context_window=131072,
    ),
    "codestral-latest": ModelCapabilities(
        supports_streaming=True,
        supports_structured_output=True,
        supports_tools=False,
        context_window=256000,
    ),
    "pixtral-12b-2409": ModelCapabilities(
        supports_streaming=True,
        supports_structured_output=True,
        supports_tools=True,
        context_window=131072,
    ),
}


class MistralProvider(OpenAICompatibleCloudProvider):
    """Official Mistral AI API client (`https://api.mistral.ai/v1`)."""

    def __init__(
        self,
        *,
        api_key: str,
        credential_source: str = "environment",
        default_model: str = "mistral-small-latest",
        base_url: str = "https://api.mistral.ai/v1",
        approved_models: frozenset[str] = DEFAULT_MISTRAL_FREE_MODELS,
        http_client: httpx.AsyncClient,
    ) -> None:
        super().__init__(
            name="mistral",
            api_key=api_key,
            credential_source=credential_source,
            default_model=default_model,
            base_url=base_url,
            approved_models=approved_models,
            capabilities_map=MISTRAL_MODEL_CAPABILITIES,
            http_client=http_client,
        )
