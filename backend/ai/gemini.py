"""Google Gemini cloud AI provider (unified completion, SSE streaming, tools, JSON)."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from backend.ai.base import (
    AIRequest,
    AIResponse,
    AIStreamChunk,
    AIToolCall,
    ModelCapabilities,
    PaidModelBlockedError,
    ProviderCapabilityError,
    ProviderError,
    ProviderNotConfiguredError,
    TokenUsage,
    check_cancelled,
    raise_for_http_error,
    validate_structured_json,
)

DEFAULT_GEMINI_FREE_MODELS = frozenset(
    {
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
        "gemini-1.5-flash",
        "gemini-1.5-flash-8b",
        "gemma-3-27b-it",
        "gemma-3-12b-it",
    }
)


class GeminiProvider:
    """Async REST + SSE client for Google Gemini Generative Language API."""

    name = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        credential_source: str = "environment",
        default_model: str = "gemini-2.5-flash",
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        approved_models: frozenset[str] = DEFAULT_GEMINI_FREE_MODELS,
        http_client: httpx.AsyncClient,
    ) -> None:
        self._api_key = api_key.strip()
        self.credential_source = credential_source
        self.default_model = default_model.strip()
        self._base_url = base_url.rstrip("/")
        self._approved_models = frozenset(m.lower() for m in approved_models)
        self._http = http_client

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key)

    def list_approved_models(self) -> list[str]:
        return sorted(self._approved_models)

    def get_model_capabilities(self, model: str) -> ModelCapabilities:
        normalized = model.strip().lower().removeprefix("models/")
        if normalized.startswith("gemma-"):
            return ModelCapabilities(
                supports_streaming=True,
                supports_structured_output=False,
                supports_tools=False,
                free_tier=True,
                context_window=128000,
            )
        return ModelCapabilities(
            supports_streaming=True,
            supports_structured_output=True,
            supports_tools=True,
            free_tier=True,
            context_window=1048576,
        )

    def validate_model_policy(self, model: str, allow_paid_models: bool) -> None:
        normalized = model.strip().lower().removeprefix("models/")
        if not normalized:
            raise ProviderError("gemini: model identifier cannot be empty.")
        if allow_paid_models:
            return
        if normalized not in self._approved_models:
            raise PaidModelBlockedError(
                f"Gemini model '{model}' is blocked under zero-budget policy "
                "(only approved free-tier Flash/Gemma models are allowed)."
            )

    def _validate_request_ready(
        self, request: AIRequest, allow_paid_models: bool, *, streaming: bool = False
    ) -> str:
        if not self.is_configured:
            raise ProviderNotConfiguredError("Gemini API key is not configured.")
        model = (request.model or self.default_model).strip().removeprefix("models/")
        self.validate_model_policy(model, allow_paid_models)
        caps = self.get_model_capabilities(model)
        if streaming and not caps.supports_streaming:
            raise ProviderCapabilityError(f"gemini/{model} does not support streaming.")
        if (request.require_tools or request.tools) and not caps.supports_tools:
            raise ProviderCapabilityError(f"gemini/{model} does not support native tool calling.")
        if (
            request.json_mode or request.response_schema is not None
        ) and not caps.supports_structured_output:
            raise ProviderCapabilityError(
                f"gemini/{model} does not support structured JSON outputs."
            )
        return model

    def _build_payload(self, request: AIRequest) -> dict[str, Any]:
        contents: list[dict[str, Any]] = []
        system_parts: list[str] = []
        if request.system_prompt:
            system_parts.append(request.system_prompt)

        for msg in request.messages:
            if msg.role == "system":
                system_parts.append(msg.content)
            elif msg.role == "tool":
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": msg.name or "tool",
                                    "response": {"content": msg.content},
                                }
                            }
                        ],
                    }
                )
            else:
                role = "model" if msg.role == "assistant" else "user"
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"text": msg.content})
                for tc in msg.tool_calls:
                    parts.append({"functionCall": {"name": tc.name, "args": tc.arguments}})
                if not parts:
                    parts.append({"text": ""})
                contents.append({"role": role, "parts": parts})

        if not contents:
            contents.append({"role": "user", "parts": [{"text": ""}]})

        generation_config: dict[str, Any] = {
            "temperature": request.temperature,
            "maxOutputTokens": request.max_tokens,
        }
        if request.json_mode or request.response_schema is not None:
            generation_config["responseMimeType"] = "application/json"
            if request.response_schema is not None:
                generation_config["responseSchema"] = request.response_schema

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if request.tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.parameters,
                        }
                        for t in request.tools
                    ]
                }
            ]
        return payload

    @staticmethod
    def _extract_parts(candidate: dict[str, Any]) -> tuple[str, list[AIToolCall]]:
        parts = ((candidate.get("content") or {}).get("parts")) or []
        text_chunks: list[str] = []
        tool_calls: list[AIToolCall] = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            if "text" in p and p["text"]:
                text_chunks.append(str(p["text"]))
            if "functionCall" in p and isinstance(p["functionCall"], dict):
                fc = p["functionCall"]
                args = fc.get("args") or {}
                tool_calls.append(
                    AIToolCall(
                        id=f"call_{uuid.uuid4().hex[:12]}",
                        name=str(fc.get("name") or ""),
                        arguments=args if isinstance(args, dict) else {"value": args},
                    )
                )
        return "".join(text_chunks), tool_calls

    async def complete(
        self,
        request: AIRequest,
        *,
        allow_paid_models: bool,
        cancel_event: asyncio.Event | None = None,
    ) -> AIResponse:
        check_cancelled(cancel_event, request.request_id)
        model = self._validate_request_ready(request, allow_paid_models, streaming=False)
        payload = self._build_payload(request)

        started = time.perf_counter()
        try:
            resp = await self._http.post(
                f"{self._base_url}/models/{model}:generateContent",
                headers={"x-goog-api-key": self._api_key, "Content-Type": "application/json"},
                json=payload,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"gemini network error: {exc}") from exc

        check_cancelled(cancel_event, request.request_id)
        raise_for_http_error("gemini", resp)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)

        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderError("gemini returned no candidates.")

        first = candidates[0]
        text, tool_calls = self._extract_parts(first)
        parsed_json = None
        if not tool_calls:
            parsed_json = validate_structured_json(
                text,
                json_mode=request.json_mode,
                response_schema=request.response_schema,
            )

        usage_meta = data.get("usageMetadata") or {}
        usage = TokenUsage(
            prompt_tokens=int(usage_meta.get("promptTokenCount") or 0),
            completion_tokens=int(usage_meta.get("candidatesTokenCount") or 0),
            total_tokens=int(usage_meta.get("totalTokenCount") or 0),
        )
        return AIResponse(
            request_id=request.request_id,
            provider=self.name,
            model=model,
            content=text,
            tool_calls=tool_calls,
            parsed_json=parsed_json,
            usage=usage,
            latency_ms=elapsed_ms,
            finish_reason=first.get("finishReason"),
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
        payload = self._build_payload(request)

        collected_tools: list[AIToolCall] = []
        last_usage = TokenUsage()
        finish_reason: str | None = None

        try:
            async with self._http.stream(
                "POST",
                f"{self._base_url}/models/{model}:streamGenerateContent?alt=sse",
                headers={"x-goog-api-key": self._api_key, "Content-Type": "application/json"},
                json=payload,
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise_for_http_error("gemini", resp)

                async for raw_line in resp.aiter_lines():
                    check_cancelled(cancel_event, request.request_id)
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        chunk_json = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

                    usage_meta = chunk_json.get("usageMetadata")
                    if isinstance(usage_meta, dict):
                        last_usage = TokenUsage(
                            prompt_tokens=int(usage_meta.get("promptTokenCount") or 0),
                            completion_tokens=int(usage_meta.get("candidatesTokenCount") or 0),
                            total_tokens=int(usage_meta.get("totalTokenCount") or 0),
                        )

                    candidates = chunk_json.get("candidates") or []
                    if not candidates:
                        continue
                    c0 = candidates[0]
                    if c0.get("finishReason"):
                        finish_reason = str(c0["finishReason"])
                    delta_text, tool_calls = self._extract_parts(c0)
                    collected_tools.extend(tool_calls)
                    if delta_text:
                        yield AIStreamChunk(
                            request_id=request.request_id,
                            provider=self.name,
                            model=model,
                            delta_text=delta_text,
                            done=False,
                        )
        except httpx.HTTPError as exc:
            raise ProviderError(f"gemini stream network error: {exc}") from exc

        yield AIStreamChunk(
            request_id=request.request_id,
            provider=self.name,
            model=model,
            delta_text="",
            tool_calls=collected_tools,
            done=True,
            finish_reason=finish_reason or "STOP",
            usage=last_usage,
        )

    async def health_check(self) -> dict[str, Any]:
        if not self.is_configured:
            return {
                "configured": False,
                "credential_source": self.credential_source,
                "reachable": False,
                "reason": "API key not set",
            }
        try:
            resp = await self._http.get(
                f"{self._base_url}/models",
                headers={"x-goog-api-key": self._api_key},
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
