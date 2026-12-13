"""Subsystem 2: Cloud AI Provider Manager with routing, backoff, capabilities, and security."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from backend.ai.base import (
    AIRequest,
    AIResponse,
    AIStreamChunk,
    AllProvidersFailedError,
    CloudProvider,
    PaidModelBlockedError,
    ProviderAuthenticationError,
    ProviderCapabilityError,
    ProviderError,
    ProviderNotConfiguredError,
    ProviderRateLimitError,
    ProviderStatus,
    RequestCancelledError,
    StructuredOutputError,
)
from backend.ai.custom import CustomOpenAICompatibleProvider
from backend.ai.gemini import GeminiProvider
from backend.ai.groq import GroqProvider
from backend.ai.mistral import MistralProvider
from backend.ai.openrouter import OpenRouterProvider
from backend.ai.usage import AIUsageTracker
from backend.app.config import Settings
from backend.app.events import EventBus
from backend.security.credentials import SecretRegistry
from backend.security.egress import CloudEgressGuard

logger = structlog.get_logger(__name__)


@dataclass
class _ProviderCircuitState:
    consecutive_failures: int = 0
    cooldown_until: float | None = None
    last_error: str | None = None


class CloudAIManager:
    """Routes reasoning and streaming requests across zero-budget cloud AI providers."""

    def __init__(
        self,
        settings: Settings,
        event_bus: EventBus,
        *,
        http_client: httpx.AsyncClient | None = None,
        secrets: SecretRegistry | None = None,
        egress_guard: CloudEgressGuard | None = None,
        usage_tracker: AIUsageTracker | None = None,
    ) -> None:
        self._settings = settings
        self._event_bus = event_bus
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=settings.jarvis_request_timeout_seconds
        )
        self._secrets = secrets
        self._egress_guard = egress_guard
        self._usage = usage_tracker
        self._active_cancels: dict[str, asyncio.Event] = {}
        self._providers: dict[str, CloudProvider] = {}
        self._state: dict[str, _ProviderCircuitState] = {}
        self._build_providers()

    def _resolve_key(self, key_name: str, env_fallback: str) -> tuple[str, str]:
        if self._secrets is not None:
            return self._secrets.resolve(key_name, env_fallback)
        cleaned = env_fallback.strip()
        return (cleaned, "environment") if cleaned else ("", "unconfigured")

    def _build_providers(self) -> None:
        gem_key, gem_src = self._resolve_key("gemini_api_key", self._settings.gemini_api_key)
        groq_key, groq_src = self._resolve_key("groq_api_key", self._settings.groq_api_key)
        or_key, or_src = self._resolve_key("openrouter_api_key", self._settings.openrouter_api_key)
        mis_key, mis_src = self._resolve_key("mistral_api_key", self._settings.mistral_api_key)
        cust_key, cust_src = self._resolve_key(
            "custom_ai_api_key", self._settings.custom_ai_api_key
        )

        self._providers = {
            "gemini": GeminiProvider(
                api_key=gem_key,
                credential_source=gem_src,
                default_model=self._settings.gemini_default_model,
                base_url=self._settings.gemini_base_url,
                approved_models=Settings.parse_csv_set(self._settings.gemini_approved_free_models),
                http_client=self._http,
            ),
            "groq": GroqProvider(
                api_key=groq_key,
                credential_source=groq_src,
                default_model=self._settings.groq_default_model,
                base_url=self._settings.groq_base_url,
                approved_models=Settings.parse_csv_set(self._settings.groq_approved_free_models),
                http_client=self._http,
            ),
            "openrouter": OpenRouterProvider(
                api_key=or_key,
                credential_source=or_src,
                default_model=self._settings.openrouter_default_model,
                base_url=self._settings.openrouter_base_url,
                http_client=self._http,
            ),
            "mistral": MistralProvider(
                api_key=mis_key,
                credential_source=mis_src,
                default_model=self._settings.mistral_default_model,
                base_url=self._settings.mistral_base_url,
                approved_models=Settings.parse_csv_set(self._settings.mistral_approved_free_models),
                http_client=self._http,
            ),
            "custom": CustomOpenAICompatibleProvider(
                enabled=self._settings.custom_ai_enabled,
                api_key=cust_key,
                credential_source=cust_src,
                default_model=self._settings.custom_ai_default_model,
                base_url=self._settings.custom_ai_base_url,
                approved_models=Settings.parse_csv_set(
                    self._settings.custom_ai_approved_free_models
                ),
                supports_tools=self._settings.custom_ai_supports_tools,
                supports_structured_output=self._settings.custom_ai_supports_structured_output,
                http_client=self._http,
            ),
        }
        for name in self._providers:
            self._state.setdefault(name, _ProviderCircuitState())

    def reload_credentials(self) -> None:
        """Rebuild built-in providers after OS credential store updates."""
        custom_overrides = {
            k: v
            for k, v in self._providers.items()
            if k not in {"gemini", "groq", "openrouter", "mistral", "custom"}
        }
        self._build_providers()
        self._providers.update(custom_overrides)

    async def close(self) -> None:
        for ev in self._active_cancels.values():
            ev.set()
        self._active_cancels.clear()
        if self._owns_client:
            await self._http.aclose()

    def register_provider(self, provider: CloudProvider) -> None:
        """Allow dependency-injected provider overrides (e.g., for testing)."""
        self._providers[provider.name] = provider
        self._state.setdefault(provider.name, _ProviderCircuitState())

    def cancel_request(self, request_id: str) -> bool:
        ev = self._active_cancels.get(request_id)
        if ev is None:
            return False
        ev.set()
        return True

    def active_request_ids(self) -> list[str]:
        return list(self._active_cancels.keys())

    def get_statuses(self) -> list[ProviderStatus]:
        now = time.time()
        statuses: list[ProviderStatus] = []
        for name in self._ordered_provider_names():
            provider = self._providers[name]
            st = self._state[name]
            in_cooldown = st.cooldown_until is not None and st.cooldown_until > now
            statuses.append(
                ProviderStatus(
                    name=name,
                    configured=provider.is_configured,
                    credential_source=getattr(provider, "credential_source", "environment"),
                    default_model=provider.default_model,
                    allow_paid_models=self._settings.jarvis_allow_paid_models,
                    healthy=provider.is_configured
                    and not in_cooldown
                    and st.consecutive_failures < 3,
                    consecutive_failures=st.consecutive_failures,
                    cooldown_until_epoch=st.cooldown_until if in_cooldown else None,
                    last_error=st.last_error,
                )
            )
        return statuses

    def get_model_catalog(self) -> dict[str, Any]:
        catalog: dict[str, Any] = {}
        for name in self._ordered_provider_names():
            provider = self._providers[name]
            models = list(provider.list_approved_models())
            if provider.default_model and provider.default_model.lower() not in {
                m.lower() for m in models
            }:
                models.insert(0, provider.default_model)
            catalog[name] = {
                "configured": provider.is_configured,
                "default_model": provider.default_model,
                "approved_models": [
                    {
                        "model": m,
                        "capabilities": provider.get_model_capabilities(m).model_dump(),
                    }
                    for m in models
                ],
            }
        return catalog

    def _ordered_provider_names(self, preferred: str | None = None) -> list[str]:
        names = [n for n in self._settings.provider_priority if n in self._providers]
        for extra in self._providers:
            if extra not in names:
                names.append(extra)
        if preferred and preferred.lower() in names:
            pref = preferred.lower()
            names = [pref] + [n for n in names if n != pref]
        return names

    def any_configured(self) -> bool:
        return any(p.is_configured for p in self._providers.values())

    def _scope_request(self, request: AIRequest, provider_name: str) -> AIRequest:
        if (
            request.model
            and request.preferred_provider
            and provider_name != request.preferred_provider.lower()
        ):
            return request.model_copy(update={"model": None})
        return request

    def _backoff_seconds(self, attempt: int, retry_after: float | None = None) -> float:
        exp = self._settings.jarvis_ai_retry_base_seconds * (2**attempt)
        delay = retry_after if retry_after is not None else exp
        return min(self._settings.jarvis_ai_retry_max_seconds, max(0.0, delay))

    async def _record_usage(
        self,
        *,
        request_id: str,
        provider: str,
        model: str,
        status: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: float = 0.0,
        error: str | None = None,
    ) -> None:
        if self._usage is None:
            return
        try:
            await self._usage.record(
                request_id=request_id,
                provider=provider,
                model=model,
                status=status,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                latency_ms=latency_ms,
                error=error,
            )
        except Exception as exc:
            logger.debug("ai.usage_record_failed", error=str(exc))

    async def complete(self, request: AIRequest, *, actor: str = "orchestrator") -> AIResponse:
        """Execute a cloud reasoning request with capability check, backoff, and failover."""
        if self._egress_guard is not None:
            await self._egress_guard.enforce(request, actor=actor)

        cancel_event = asyncio.Event()
        self._active_cancels[request.request_id] = cancel_event
        ordered = self._ordered_provider_names(request.preferred_provider)
        errors: list[str] = []
        max_retries = self._settings.jarvis_ai_max_retries

        try:
            for name in ordered:
                provider = self._providers[name]
                st = self._state[name]
                now = time.time()

                if not provider.is_configured:
                    errors.append(f"{name}: not configured")
                    continue
                if st.cooldown_until is not None and st.cooldown_until > now:
                    errors.append(f"{name}: in cooldown")
                    continue

                scoped = self._scope_request(request, name)
                target_model = (scoped.model or provider.default_model).strip()

                for attempt in range(max_retries + 1):
                    if cancel_event.is_set():
                        await self._record_usage(
                            request_id=request.request_id,
                            provider=name,
                            model=target_model,
                            status="cancelled",
                        )
                        raise RequestCancelledError(f"AI request '{request.request_id}' cancelled.")
                    try:
                        response = await provider.complete(
                            scoped,
                            allow_paid_models=self._settings.jarvis_allow_paid_models,
                            cancel_event=cancel_event,
                        )
                        st.consecutive_failures = 0
                        st.cooldown_until = None
                        st.last_error = None
                        await self._record_usage(
                            request_id=request.request_id,
                            provider=response.provider,
                            model=response.model,
                            status="completed",
                            prompt_tokens=response.usage.prompt_tokens,
                            completion_tokens=response.usage.completion_tokens,
                            total_tokens=response.usage.total_tokens,
                            latency_ms=response.latency_ms,
                        )
                        await self._event_bus.publish(
                            topic="ai.completion",
                            source="cloud_ai_manager",
                            payload={
                                "request_id": request.request_id,
                                "provider": response.provider,
                                "model": response.model,
                                "latency_ms": response.latency_ms,
                                "total_tokens": response.usage.total_tokens,
                            },
                        )
                        return response

                    except (PaidModelBlockedError, RequestCancelledError):
                        raise
                    except ProviderAuthenticationError as exc:
                        st.consecutive_failures += 1
                        st.cooldown_until = time.time() + 120.0
                        st.last_error = str(exc)
                        errors.append(str(exc))
                        await self._record_usage(
                            request_id=request.request_id,
                            provider=name,
                            model=target_model,
                            status="failed",
                            error=str(exc),
                        )
                        logger.warning("ai.provider_auth_failed", provider=name, error=str(exc))
                        break
                    except (ProviderCapabilityError, StructuredOutputError) as exc:
                        st.last_error = str(exc)
                        errors.append(str(exc))
                        await self._record_usage(
                            request_id=request.request_id,
                            provider=name,
                            model=target_model,
                            status="failed",
                            error=str(exc),
                        )
                        logger.warning(
                            "ai.provider_capability_or_schema", provider=name, error=str(exc)
                        )
                        break
                    except ProviderRateLimitError as exc:
                        st.consecutive_failures += 1
                        st.last_error = str(exc)
                        await self._record_usage(
                            request_id=request.request_id,
                            provider=name,
                            model=target_model,
                            status="rate_limited",
                            error=str(exc),
                        )
                        if attempt < max_retries:
                            delay = self._backoff_seconds(attempt, exc.retry_after_seconds)
                            logger.warning(
                                "ai.rate_limited_retrying",
                                provider=name,
                                attempt=attempt + 1,
                                delay_seconds=delay,
                            )
                            await asyncio.sleep(delay)
                            continue
                        st.cooldown_until = time.time() + max(30.0, exc.retry_after_seconds or 60.0)
                        errors.append(str(exc))
                        break
                    except (ProviderNotConfiguredError, ProviderError) as exc:
                        st.consecutive_failures += 1
                        st.last_error = str(exc)
                        if attempt < max_retries:
                            delay = self._backoff_seconds(attempt)
                            logger.warning(
                                "ai.transient_retrying",
                                provider=name,
                                attempt=attempt + 1,
                                delay_seconds=delay,
                                error=str(exc),
                            )
                            await asyncio.sleep(delay)
                            continue
                        if st.consecutive_failures >= 3:
                            st.cooldown_until = time.time() + 30.0
                        await self._record_usage(
                            request_id=request.request_id,
                            provider=name,
                            model=target_model,
                            status="failed",
                            error=str(exc),
                        )
                        errors.append(str(exc))
                        break

            raise AllProvidersFailedError(
                "All cloud AI providers failed or are unconfigured: " + "; ".join(errors)
            )
        finally:
            self._active_cancels.pop(request.request_id, None)

    async def stream(
        self, request: AIRequest, *, actor: str = "orchestrator"
    ) -> AsyncIterator[AIStreamChunk]:
        """Stream response chunks with pre-stream failover and cancellation."""
        if self._egress_guard is not None:
            await self._egress_guard.enforce(request, actor=actor)

        cancel_event = asyncio.Event()
        self._active_cancels[request.request_id] = cancel_event
        ordered = self._ordered_provider_names(request.preferred_provider)
        errors: list[str] = []

        try:
            for name in ordered:
                provider = self._providers[name]
                st = self._state[name]
                now = time.time()

                if not provider.is_configured:
                    errors.append(f"{name}: not configured")
                    continue
                if st.cooldown_until is not None and st.cooldown_until > now:
                    errors.append(f"{name}: in cooldown")
                    continue

                scoped = self._scope_request(request, name)
                target_model = (scoped.model or provider.default_model).strip()
                emitted_any = False

                try:
                    async for chunk in provider.stream(
                        scoped,
                        allow_paid_models=self._settings.jarvis_allow_paid_models,
                        cancel_event=cancel_event,
                    ):
                        emitted_any = True
                        yield chunk
                        if chunk.done:
                            st.consecutive_failures = 0
                            st.cooldown_until = None
                            st.last_error = None
                            u = chunk.usage
                            await self._record_usage(
                                request_id=request.request_id,
                                provider=name,
                                model=chunk.model,
                                status="streamed",
                                prompt_tokens=u.prompt_tokens if u else 0,
                                completion_tokens=u.completion_tokens if u else 0,
                                total_tokens=u.total_tokens if u else 0,
                            )
                            return
                    return
                except (PaidModelBlockedError, RequestCancelledError) as exc:
                    if isinstance(exc, RequestCancelledError):
                        await self._record_usage(
                            request_id=request.request_id,
                            provider=name,
                            model=target_model,
                            status="cancelled",
                        )
                    raise
                except (
                    ProviderAuthenticationError,
                    ProviderCapabilityError,
                    ProviderRateLimitError,
                    ProviderError,
                ) as exc:
                    st.consecutive_failures += 1
                    st.last_error = str(exc)
                    if isinstance(exc, ProviderRateLimitError):
                        st.cooldown_until = time.time() + 60.0
                    errors.append(str(exc))
                    await self._record_usage(
                        request_id=request.request_id,
                        provider=name,
                        model=target_model,
                        status="rate_limited"
                        if isinstance(exc, ProviderRateLimitError)
                        else "failed",
                        error=str(exc),
                    )
                    if emitted_any:
                        raise
                    continue

            raise AllProvidersFailedError(
                "All cloud AI providers failed or are unconfigured: " + "; ".join(errors)
            )
        finally:
            self._active_cancels.pop(request.request_id, None)

    async def probe_all(self) -> dict[str, Any]:
        """Run non-destructive health probes against configured providers."""
        results: dict[str, Any] = {}
        for name, provider in self._providers.items():
            results[name] = await provider.health_check()
        return results
