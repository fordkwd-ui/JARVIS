"""Unified cloud AI provider interface, capability contracts, and OpenAI-compatible client."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, Field


class ProviderError(Exception):
    """Base exception for cloud AI provider errors."""


class ProviderNotConfiguredError(ProviderError):
    """Raised when a provider has no API key or required endpoint configured."""


class ProviderAuthenticationError(ProviderError):
    """Raised on HTTP 401/403 authentication failure (non-retryable on same key)."""


class PaidModelBlockedError(ProviderError):
    """Raised when an unapproved or paid model is requested under zero-budget policy."""


class ProviderCapabilityError(ProviderError):
    """Raised when a selected model does not support required capabilities (tools/JSON)."""


class StructuredOutputError(ProviderError):
    """Raised when structured JSON output fails parsing or schema validation."""


class RequestCancelledError(ProviderError):
    """Raised when an in-flight AI request is cancelled by the caller."""


class ProviderRateLimitError(ProviderError):
    """Raised on HTTP 429 or quota exhaustion from a cloud provider."""

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message)


class AllProvidersFailedError(ProviderError):
    """Raised when no configured cloud provider succeeds."""


class ModelCapabilities(BaseModel):
    supports_streaming: bool = True
    supports_structured_output: bool = True
    supports_tools: bool = True
    free_tier: bool = True
    context_window: int = 32768


class AIToolDefinition(BaseModel):
    name: str = Field(min_length=1)
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})


class AIToolCall(BaseModel):
    id: str = Field(default_factory=lambda: f"call_{uuid.uuid4().hex[:12]}")
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[AIToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None


class AIRequest(BaseModel):
    request_id: str = Field(default_factory=lambda: f"req_{uuid.uuid4().hex[:16]}")
    messages: list[ChatMessage]
    system_prompt: str | None = None
    model: str | None = None
    preferred_provider: str | None = None
    temperature: float = Field(default=0.3, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=1, le=16384)
    json_mode: bool = False
    response_schema: dict[str, Any] | None = None
    tools: list[AIToolDefinition] = Field(default_factory=list)
    require_tools: bool = False
    egress_approval_id: str | None = None


class TokenUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class AIResponse(BaseModel):
    request_id: str = ""
    provider: str
    model: str
    content: str = ""
    tool_calls: list[AIToolCall] = Field(default_factory=list)
    parsed_json: dict[str, Any] | list[Any] | None = None
    usage: TokenUsage = Field(default_factory=TokenUsage)
    latency_ms: float
    finish_reason: str | None = None


class AIStreamChunk(BaseModel):
    request_id: str = ""
    provider: str
    model: str
    delta_text: str = ""
    tool_calls: list[AIToolCall] = Field(default_factory=list)
    done: bool = False
    finish_reason: str | None = None
    usage: TokenUsage | None = None


class ProviderStatus(BaseModel):
    name: str
    configured: bool
    credential_source: str = "unconfigured"
    default_model: str
    allow_paid_models: bool
    healthy: bool
    consecutive_failures: int = 0
    cooldown_until_epoch: float | None = None
    last_error: str | None = None


class CloudProvider(Protocol):
    name: str
    default_model: str
    credential_source: str

    @property
    def is_configured(self) -> bool: ...

    def list_approved_models(self) -> list[str]: ...

    def get_model_capabilities(self, model: str) -> ModelCapabilities: ...

    def validate_model_policy(self, model: str, allow_paid_models: bool) -> None: ...

    async def complete(
        self,
        request: AIRequest,
        *,
        allow_paid_models: bool,
        cancel_event: asyncio.Event | None = None,
    ) -> AIResponse: ...

    def stream(
        self,
        request: AIRequest,
        *,
        allow_paid_models: bool,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[AIStreamChunk]: ...

    async def health_check(self) -> dict[str, Any]: ...


def parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        val = float(raw.strip())
        return max(0.0, val)
    except ValueError:
        return None


def validate_structured_json(
    content: str,
    *,
    json_mode: bool,
    response_schema: dict[str, Any] | None,
) -> dict[str, Any] | list[Any] | None:
    """Parse and validate structured JSON output when requested."""
    if not json_mode and response_schema is None:
        return None
    stripped = content.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            stripped = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise StructuredOutputError(f"Model output is not valid JSON: {exc}") from exc

    if response_schema:
        expected_type = response_schema.get("type")
        if expected_type == "object" and not isinstance(parsed, dict):
            raise StructuredOutputError("Structured output JSON must be an object.")
        if expected_type == "array" and not isinstance(parsed, list):
            raise StructuredOutputError("Structured output JSON must be an array.")
        if isinstance(parsed, dict):
            required = response_schema.get("required") or []
            missing = [k for k in required if k not in parsed]
            if missing:
                raise StructuredOutputError(
                    f"Structured output missing required keys: {', '.join(missing)}"
                )
    return parsed


def check_cancelled(cancel_event: asyncio.Event | None, request_id: str) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise RequestCancelledError(f"AI request '{request_id}' was cancelled.")


def raise_for_http_error(provider_name: str, resp: httpx.Response) -> None:
    """Map HTTP status codes consistently across cloud providers."""
    if resp.status_code in {401, 403}:
        raise ProviderAuthenticationError(
            f"{provider_name} authentication failed (HTTP {resp.status_code})."
        )
    if resp.status_code == 429:
        raise ProviderRateLimitError(
            f"{provider_name} rate limit exceeded (HTTP 429).",
            retry_after_seconds=parse_retry_after(resp.headers),
        )
    if resp.status_code >= 400:
        raise ProviderError(f"{provider_name} HTTP {resp.status_code}: {resp.text[:300]}")


class OpenAICompatibleCloudProvider:
    """Shared async client for OpenAI-compatible cloud APIs (Groq, OpenRouter, Mistral, custom)."""

    def __init__(
        self,
        *,
        name: str,
        api_key: str,
        credential_source: str = "environment",
        default_model: str,
        base_url: str,
        http_client: httpx.AsyncClient,
        approved_models: frozenset[str] = frozenset(),
        capabilities_map: dict[str, ModelCapabilities] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self._api_key = api_key.strip()
        self.credential_source = credential_source
        self.default_model = default_model.strip()
        self._base_url = base_url.rstrip("/")
        self._http = http_client
        self._approved_models = frozenset(m.lower() for m in approved_models)
        self._capabilities_map = {k.lower(): v for k, v in (capabilities_map or {}).items()}
        self._extra_headers = extra_headers or {}

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key) and bool(self._base_url) and bool(self.default_model)

    def list_approved_models(self) -> list[str]:
        return sorted(self._approved_models)

    def get_model_capabilities(self, model: str) -> ModelCapabilities:
        return self._capabilities_map.get(model.strip().lower(), ModelCapabilities())

    def validate_model_policy(self, model: str, allow_paid_models: bool) -> None:
        cleaned = model.strip()
        if not cleaned:
            raise ProviderError(f"{self.name}: model identifier cannot be empty.")
        if allow_paid_models:
            return
        if self._approved_models and cleaned.lower() not in self._approved_models:
            raise PaidModelBlockedError(
                f"{self.name} model '{model}' is not in the approved free-tier allowlist."
            )

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            **self._extra_headers,
        }

    def _build_payload(self, request: AIRequest, model: str, *, stream: bool) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        system_blocks: list[str] = []
        if request.system_prompt:
            system_blocks.append(request.system_prompt)
        if request.response_schema:
            system_blocks.append(
                "Respond with valid JSON matching this schema: "
                + json.dumps(request.response_schema)
            )
        if system_blocks:
            messages.append({"role": "system", "content": "\n\n".join(system_blocks)})

        for msg in request.messages:
            entry: dict[str, Any] = {"role": msg.role, "content": msg.content}
            if msg.role == "assistant" and msg.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments),
                        },
                    }
                    for tc in msg.tool_calls
                ]
            if msg.role == "tool":
                if msg.tool_call_id:
                    entry["tool_call_id"] = msg.tool_call_id
                if msg.name:
                    entry["name"] = msg.name
            messages.append(entry)

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "stream": stream,
        }
        if request.json_mode or request.response_schema is not None:
            payload["response_format"] = {"type": "json_object"}
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in request.tools
            ]
            payload["tool_choice"] = "auto"
        return payload

    def _validate_request_ready(
        self, request: AIRequest, allow_paid_models: bool, *, streaming: bool = False
    ) -> str:
        if not self.is_configured:
            raise ProviderNotConfiguredError(f"{self.name} is not configured.")
        model = (request.model or self.default_model).strip()
        self.validate_model_policy(model, allow_paid_models)
        caps = self.get_model_capabilities(model)
        if streaming and not caps.supports_streaming:
            raise ProviderCapabilityError(f"{self.name}/{model} does not support streaming.")
        if (request.require_tools or request.tools) and not caps.supports_tools:
            raise ProviderCapabilityError(
                f"{self.name}/{model} does not support native tool calling."
            )
        if (
            request.json_mode or request.response_schema is not None
        ) and not caps.supports_structured_output:
            raise ProviderCapabilityError(
                f"{self.name}/{model} does not support structured JSON outputs."
            )
        return model

    @staticmethod
    def _parse_tool_calls(raw_calls: list[dict[str, Any]]) -> list[AIToolCall]:
        parsed: list[AIToolCall] = []
        for item in raw_calls:
            fn = item.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                args = {"_raw": str(raw_args)}
            parsed.append(
                AIToolCall(
                    id=str(item.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                    name=str(fn.get("name") or ""),
                    arguments=args if isinstance(args, dict) else {"value": args},
                )
            )
        return parsed

    async def complete(
        self,
        request: AIRequest,
        *,
        allow_paid_models: bool,
        cancel_event: asyncio.Event | None = None,
    ) -> AIResponse:
        check_cancelled(cancel_event, request.request_id)
        model = self._validate_request_ready(request, allow_paid_models, streaming=False)
        payload = self._build_payload(request, model, stream=False)

        started = time.perf_counter()
        try:
            resp = await self._http.post(
                f"{self._base_url}/chat/completions",
                headers=self._headers(),
                json=payload,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"{self.name} network error: {exc}") from exc

        check_cancelled(cancel_event, request.request_id)
        raise_for_http_error(self.name, resp)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(f"{self.name} returned no choices.")

        first = choices[0]
        message = first.get("message") or {}
        content = str(message.get("content") or "")
        tool_calls = self._parse_tool_calls(message.get("tool_calls") or [])
        parsed_json = None
        if not tool_calls:
            parsed_json = validate_structured_json(
                content,
                json_mode=request.json_mode,
                response_schema=request.response_schema,
            )

        usage_raw = data.get("usage") or {}
        usage = TokenUsage(
            prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
            completion_tokens=int(usage_raw.get("completion_tokens") or 0),
            total_tokens=int(usage_raw.get("total_tokens") or 0),
        )
        return AIResponse(
            request_id=request.request_id,
            provider=self.name,
            model=str(data.get("model") or model),
            content=content,
            tool_calls=tool_calls,
            parsed_json=parsed_json,
            usage=usage,
            latency_ms=elapsed_ms,
            finish_reason=first.get("finish_reason"),
        )

    async def stream(
        self,
        request: AIRequest,
        *,
        allow_paid_models: bool,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[AIStreamChunk]:
        check_cancelled(cancel_event, request.request_id)
        model = self._validate_request_ready(request, allow_paid_models, streaming=True)
        payload = self._build_payload(request, model, stream=True)

        tool_accum: dict[int, dict[str, str]] = {}
        final_usage: TokenUsage | None = None
        finish_reason: str | None = None

        try:
            async with self._http.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                headers=self._headers(),
                json=payload,
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise_for_http_error(self.name, resp)

                async for raw_line in resp.aiter_lines():
                    check_cancelled(cancel_event, request.request_id)
                    line = raw_line.strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk_json = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

                    if isinstance(chunk_json.get("usage"), dict):
                        u = chunk_json["usage"]
                        final_usage = TokenUsage(
                            prompt_tokens=int(u.get("prompt_tokens") or 0),
                            completion_tokens=int(u.get("completion_tokens") or 0),
                            total_tokens=int(u.get("total_tokens") or 0),
                        )

                    choices = chunk_json.get("choices") or []
                    if not choices:
                        continue
                    c0 = choices[0]
                    if c0.get("finish_reason"):
                        finish_reason = str(c0["finish_reason"])
                    delta = c0.get("delta") or {}

                    for tc_delta in delta.get("tool_calls") or []:
                        idx = int(tc_delta.get("index") or 0)
                        bucket = tool_accum.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                        if tc_delta.get("id"):
                            bucket["id"] = str(tc_delta["id"])
                        fn = tc_delta.get("function") or {}
                        if fn.get("name"):
                            bucket["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            bucket["arguments"] += str(fn["arguments"])

                    text_delta = str(delta.get("content") or "")
                    if text_delta:
                        yield AIStreamChunk(
                            request_id=request.request_id,
                            provider=self.name,
                            model=str(chunk_json.get("model") or model),
                            delta_text=text_delta,
                            done=False,
                        )
        except httpx.HTTPError as exc:
            raise ProviderError(f"{self.name} stream network error: {exc}") from exc

        final_tools = [
            AIToolCall(
                id=bucket["id"] or f"call_{uuid.uuid4().hex[:12]}",
                name=bucket["name"],
                arguments=json.loads(bucket["arguments"])
                if bucket["arguments"].strip().startswith("{")
                else {},
            )
            for _, bucket in sorted(tool_accum.items())
            if bucket["name"]
        ]
        yield AIStreamChunk(
            request_id=request.request_id,
            provider=self.name,
            model=model,
            delta_text="",
            tool_calls=final_tools,
            done=True,
            finish_reason=finish_reason or "stop",
            usage=final_usage or TokenUsage(),
        )

    async def health_check(self) -> dict[str, Any]:
        if not self.is_configured:
            return {
                "configured": False,
                "credential_source": self.credential_source,
                "reachable": False,
                "reason": "API key or endpoint not configured",
            }
        try:
            resp = await self._http.get(
                f"{self._base_url}/models",
                headers={"Authorization": f"Bearer {self._api_key}", **self._extra_headers},
                timeout=10.0,
            )
            return {
                "configured": True,
                "credential_source": self.credential_source,
                "reachable": resp.status_code == 200,
                "status_code": resp.status_code,
            }
        except httpx.HTTPError as exc:
            return {
                "configured": True,
                "credential_source": self.credential_source,
                "reachable": False,
                "error": str(exc),
            }
