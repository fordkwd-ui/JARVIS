"""Optional OpenAI-compatible custom cloud endpoint adapter (HTTPS-only, zero local LLMs)."""

from __future__ import annotations

import httpx

from backend.ai.base import (
    ModelCapabilities,
    OpenAICompatibleCloudProvider,
    PaidModelBlockedError,
    ProviderNotConfiguredError,
)


class CustomOpenAICompatibleProvider(OpenAICompatibleCloudProvider):
    """Configurable HTTPS OpenAI-compatible cloud provider with explicit model allowlist."""

    def __init__(
        self,
        *,
        enabled: bool,
        api_key: str,
        credential_source: str = "environment",
        default_model: str,
        base_url: str,
        approved_models: frozenset[str],
        supports_tools: bool = True,
        supports_structured_output: bool = True,
        http_client: httpx.AsyncClient,
    ) -> None:
        self._enabled = enabled
        self._custom_caps = ModelCapabilities(
            supports_streaming=True,
            supports_structured_output=supports_structured_output,
            supports_tools=supports_tools,
            free_tier=True,
        )
        super().__init__(
            name="custom",
            api_key=api_key,
            credential_source=credential_source,
            default_model=default_model,
            base_url=base_url,
            approved_models=approved_models,
            http_client=http_client,
        )

    @property
    def is_configured(self) -> bool:
        return self._enabled and super().is_configured

    def get_model_capabilities(self, model: str) -> ModelCapabilities:
        return self._custom_caps

    def validate_model_policy(self, model: str, allow_paid_models: bool) -> None:
        if not self._enabled:
            raise ProviderNotConfiguredError("custom cloud provider is disabled.")
        if allow_paid_models:
            return
        if not self._approved_models:
            raise PaidModelBlockedError(
                "Custom cloud provider requires explicit CUSTOM_AI_APPROVED_FREE_MODELS "
                "under zero-budget policy."
            )
        super().validate_model_policy(model, allow_paid_models=False)
