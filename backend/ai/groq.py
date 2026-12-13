"""Groq cloud AI provider (free-tier allowlist and model capabilities)."""

from __future__ import annotations

import httpx

from backend.ai.base import ModelCapabilities, OpenAICompatibleCloudProvider

DEFAULT_GROQ_FREE_MODELS = frozenset(
    {
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
        "gemma2-9b-it",
        "mixtral-8x7b-32768",
        "qwen/qwen3-32b",
        "deepseek-r1-distill-llama-70b",
        "meta-llama/llama-4-scout-17b-16e-instruct",
    }
)

GROQ_MODEL_CAPABILITIES: dict[str, ModelCapabilities] = {
    "llama-3.3-70b-versatile": ModelCapabilities(
        supports_streaming=True,
        supports_structured_output=True,
        supports_tools=True,
        context_window=131072,
    ),
    "llama-3.1-8b-instant": ModelCapabilities(
        supports_streaming=True,
        supports_structured_output=True,
        supports_tools=True,
        context_window=131072,
    ),
    "gemma2-9b-it": ModelCapabilities(
        supports_streaming=True,
        supports_structured_output=False,
        supports_tools=False,
        context_window=8192,
    ),
    "deepseek-r1-distill-llama-70b": ModelCapabilities(
        supports_streaming=True,
        supports_structured_output=True,
        supports_tools=True,
        context_window=131072,
    ),
}


class GroqProvider(OpenAICompatibleCloudProvider):
    """Groq inference API client."""

    def __init__(
        self,
        *,
        api_key: str,
        credential_source: str = "environment",
        default_model: str = "llama-3.3-70b-versatile",
        base_url: str = "https://api.groq.com/openai/v1",
        approved_models: frozenset[str] = DEFAULT_GROQ_FREE_MODELS,
        http_client: httpx.AsyncClient,
    ) -> None:
        super().__init__(
            name="groq",
            api_key=api_key,
            credential_source=credential_source,
            default_model=default_model,
            base_url=base_url,
            approved_models=approved_models,
            capabilities_map=GROQ_MODEL_CAPABILITIES,
            http_client=http_client,
        )
