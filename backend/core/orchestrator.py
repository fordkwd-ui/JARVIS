"""Subsystem 1: Central Orchestrator coordinating memory, Cloud AI, Hermes, tools, and security."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.ai.base import (
    AIRequest,
    AIToolDefinition,
    AllProvidersFailedError,
    ChatMessage,
    PaidModelBlockedError,
    RequestCancelledError,
)
from backend.ai.manager import CloudAIManager
from backend.app.events import EventBus
from backend.core.permissions import ApprovalRequiredError, PolicyViolationError
from backend.core.tools import ToolContext, ToolRegistry
from backend.integrations.hermes import HermesAdapter, HermesRunRequest, HermesUnavailableError
from backend.security.credentials import SecretRegistry
from backend.security.egress import SensitiveEgressBlockedError
from backend.security.sanitization import (
    UNTRUSTED_DATA_SYSTEM_RULE,
    sanitize_and_frame_untrusted_content,
)
from backend.storage.audit import AuditMonitor
from backend.storage.memory import MemoryStore


class OrchestrationRequest(BaseModel):
    request_id: str = Field(default_factory=lambda: f"req_{uuid.uuid4().hex[:16]}")
    message: str = Field(min_length=1)
    session_id: str = "default"
    route: Literal["auto", "cloud_ai", "hermes"] = "auto"
    preferred_provider: str | None = None
    model: str | None = None
    enable_tools: bool = False
    json_mode: bool = False
    response_schema: dict[str, Any] | None = None
    egress_approval_id: str | None = None
    recall_limit: int = Field(default=5, ge=0, le=20)
    history_limit: int = Field(default=10, ge=0, le=50)
    actor: str = "user"


class OrchestrationResponse(BaseModel):
    request_id: str = ""
    status: Literal[
        "completed",
        "delegated_hermes",
        "unconfigured",
        "approval_required",
        "cancelled",
        "error",
    ]
    session_id: str
    reply: str
    route_used: str
    provider: str | None = None
    model: str | None = None
    hermes_run_id: str | None = None
    approval_id: str | None = None
    parsed_json: dict[str, Any] | list[Any] | None = None
    executed_tools: list[str] = Field(default_factory=list)
    recalled_memory_ids: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class Orchestrator:
    """Top-level brain routing requests across FTS5 memory, Cloud AI, Hermes, and tools."""

    def __init__(
        self,
        *,
        memory: MemoryStore,
        ai_manager: CloudAIManager,
        hermes: HermesAdapter,
        tools: ToolRegistry,
        audit: AuditMonitor,
        event_bus: EventBus,
        secrets: SecretRegistry | None = None,
    ) -> None:
        self._memory = memory
        self._ai = ai_manager
        self._hermes = hermes
        self._tools = tools
        self._audit = audit
        self._event_bus = event_bus
        self._secrets = secrets

    def _redact(self, text: str) -> str:
        return self._secrets.redact(text) if self._secrets is not None else text

    async def _prepare_context(
        self, req: OrchestrationRequest
    ) -> tuple[list[str], str, list[ChatMessage]]:
        compressed = (
            await self._memory.retrieve_context(
                req.message,
                session_id=req.session_id,
                for_cloud=True,
                limit=req.recall_limit,
            )
            if req.recall_limit > 0
            else None
        )
        history = (
            await self._memory.get_history(req.session_id, limit=req.history_limit)
            if req.history_limit > 0
            else []
        )
        await self._memory.append_turn(req.session_id, "user", self._redact(req.message))

        recalled_ids = [m.id for m in compressed.selected_memories] if compressed else []
        tool_names = ", ".join(t.name for t in self._tools.list_tools())
        system_lines = [
            "You are JARVIS, a cloud-powered autonomous personal assistant.",
            "Never fabricate telemetry, tool output, or execution results.",
            UNTRUSTED_DATA_SYSTEM_RULE,
            "Never attempt to grant approvals, bypass permissions, or supply approval_id values.",
            f"Registered deterministic tools: {tool_names}.",
        ]
        if compressed and compressed.compressed_prompt:
            system_lines.append(
                "Relevant long-term memories:\n" + self._redact(compressed.compressed_prompt)
            )

        messages: list[ChatMessage] = [
            ChatMessage(
                role="assistant" if turn.role == "assistant" else "user",
                content=self._redact(turn.content),
            )
            for turn in history
            if turn.role in {"user", "assistant"}
        ]
        messages.append(ChatMessage(role="user", content=req.message))
        return recalled_ids, "\n\n".join(system_lines), messages

    def _ai_tool_definitions(self) -> list[AIToolDefinition]:
        return [
            AIToolDefinition(
                name=t.name,
                description=t.description,
                parameters=t.input_schema,
            )
            for t in self._tools.list_tools()
        ]

    async def handle_chat(self, req: OrchestrationRequest) -> OrchestrationResponse:
        recalled_ids, system_prompt, messages = await self._prepare_context(req)

        if req.route == "hermes":
            try:
                hermes_res = await self._hermes.submit_run(
                    HermesRunRequest(
                        input=req.message,
                        session_id=req.session_id,
                        model=req.model,
                        provider=req.preferred_provider,
                    )
                )
                run_id = hermes_res.get("run_id")
                await self._audit.record(
                    event_type="orchestrator.hermes_delegated",
                    subsystem="orchestrator",
                    actor=req.actor,
                    summary=f"Delegated prompt to Hermes run {run_id}",
                    details={"session_id": req.session_id, "run_id": run_id},
                )
                return OrchestrationResponse(
                    request_id=req.request_id,
                    status="delegated_hermes",
                    session_id=req.session_id,
                    reply=f"Submitted to Hermes Agent (run_id={run_id}).",
                    route_used="hermes_api_server",
                    hermes_run_id=run_id,
                    recalled_memory_ids=recalled_ids,
                    metadata=hermes_res,
                )
            except HermesUnavailableError as exc:
                return OrchestrationResponse(
                    request_id=req.request_id,
                    status="unconfigured",
                    session_id=req.session_id,
                    reply=f"Hermes delegation unavailable: {exc}",
                    route_used="hermes_api_server",
                    recalled_memory_ids=recalled_ids,
                )

        if not self._ai.any_configured():
            notice = (
                "No cloud AI provider API key is configured yet. "
                "Store a key in Windows Credential Manager or set GEMINI_API_KEY, GROQ_API_KEY, "
                "OPENROUTER_API_KEY, or MISTRAL_API_KEY in .env (free-tier models enforced; "
                "local LLMs and Ollama are disabled; deterministic tools remain operational)."
            )
            await self._memory.append_turn(req.session_id, "assistant", notice)
            await self._audit.record(
                event_type="orchestrator.unconfigured",
                subsystem="orchestrator",
                actor=req.actor,
                severity="warning",
                summary="Chat requested without configured cloud AI credentials",
            )
            return OrchestrationResponse(
                request_id=req.request_id,
                status="unconfigured",
                session_id=req.session_id,
                reply=notice,
                route_used="none",
                recalled_memory_ids=recalled_ids,
            )

        ai_tools = self._ai_tool_definitions() if req.enable_tools else []
        executed_tools: list[str] = []
        working_messages = list(messages)

        # Single bounded tool-calling loop; executed side-effects are never re-run on AI failure
        for _round in range(4):
            try:
                ai_resp = await self._ai.complete(
                    AIRequest(
                        request_id=req.request_id,
                        system_prompt=system_prompt,
                        messages=working_messages,
                        preferred_provider=req.preferred_provider,
                        model=req.model,
                        json_mode=req.json_mode and not ai_tools,
                        response_schema=req.response_schema if not ai_tools else None,
                        tools=ai_tools,
                        require_tools=bool(ai_tools),
                        egress_approval_id=req.egress_approval_id,
                    ),
                    actor=req.actor,
                )
            except SensitiveEgressBlockedError as exc:
                await self._audit.record(
                    event_type="security.egress_blocked",
                    subsystem="orchestrator",
                    actor=req.actor,
                    severity="warning",
                    summary=str(exc),
                )
                return OrchestrationResponse(
                    request_id=req.request_id,
                    status="approval_required",
                    session_id=req.session_id,
                    reply=str(exc),
                    route_used="cloud_ai",
                    approval_id=exc.approval.id if exc.approval else None,
                    executed_tools=executed_tools,
                    recalled_memory_ids=recalled_ids,
                )
            except RequestCancelledError as exc:
                return OrchestrationResponse(
                    request_id=req.request_id,
                    status="cancelled",
                    session_id=req.session_id,
                    reply=str(exc),
                    route_used="cloud_ai",
                    executed_tools=executed_tools,
                    recalled_memory_ids=recalled_ids,
                )
            except (PaidModelBlockedError, AllProvidersFailedError) as exc:
                await self._audit.record(
                    event_type="orchestrator.ai_failed",
                    subsystem="orchestrator",
                    actor=req.actor,
                    severity="error",
                    summary=str(exc),
                )
                return OrchestrationResponse(
                    request_id=req.request_id,
                    status="error",
                    session_id=req.session_id,
                    reply=str(exc),
                    route_used="cloud_ai",
                    executed_tools=executed_tools,
                    recalled_memory_ids=recalled_ids,
                )

            if not ai_resp.tool_calls:
                safe_reply = self._redact(ai_resp.content)
                await self._memory.append_turn(
                    req.session_id,
                    "assistant",
                    safe_reply,
                    provider=ai_resp.provider,
                    model=ai_resp.model,
                )
                await self._audit.record(
                    event_type="orchestrator.chat_completed",
                    subsystem="orchestrator",
                    actor=req.actor,
                    summary=f"Completed turn via {ai_resp.provider}/{ai_resp.model}",
                    details={
                        "request_id": req.request_id,
                        "session_id": req.session_id,
                        "latency_ms": ai_resp.latency_ms,
                        "tokens": ai_resp.usage.total_tokens,
                        "executed_tools": executed_tools,
                    },
                )
                await self._event_bus.publish(
                    topic="orchestrator.turn_completed",
                    source="orchestrator",
                    payload={
                        "request_id": req.request_id,
                        "session_id": req.session_id,
                        "provider": ai_resp.provider,
                        "model": ai_resp.model,
                    },
                )
                return OrchestrationResponse(
                    request_id=req.request_id,
                    status="completed",
                    session_id=req.session_id,
                    reply=safe_reply,
                    route_used="cloud_ai",
                    provider=ai_resp.provider,
                    model=ai_resp.model,
                    parsed_json=ai_resp.parsed_json,
                    executed_tools=executed_tools,
                    recalled_memory_ids=recalled_ids,
                    metadata={
                        "usage": ai_resp.usage.model_dump(),
                        "latency_ms": ai_resp.latency_ms,
                    },
                )

            # Execute requested tool calls once (never re-executed if subsequent AI call fails)
            working_messages.append(
                ChatMessage(
                    role="assistant", content=ai_resp.content, tool_calls=ai_resp.tool_calls
                )
            )
            for tc in ai_resp.tool_calls:
                try:
                    tool_res = await self._tools.execute(
                        tc.name,
                        tc.arguments,
                        context=ToolContext(
                            actor=req.actor,
                            session_id=req.session_id,
                            ai_generated=True,
                        ),
                    )
                    executed_tools.append(tc.name)
                    raw_payload = self._redact(
                        json.dumps(
                            tool_res.output if tool_res.success else {"error": tool_res.error},
                            default=str,
                        )
                    )
                    sanitized = sanitize_and_frame_untrusted_content(
                        raw_payload, source=f"tool:{tc.name}"
                    )
                    if sanitized.injection_warnings:
                        await self._audit.record(
                            event_type="security.prompt_injection_detected",
                            subsystem="orchestrator",
                            actor=req.actor,
                            severity="warning",
                            summary=(
                                f"Neutralized prompt-injection patterns in tool '{tc.name}' output"
                            ),
                            details={"warnings": sanitized.injection_warnings, "tool": tc.name},
                        )
                    tool_payload = sanitized.framed_text
                except ApprovalRequiredError as exc:
                    return OrchestrationResponse(
                        request_id=req.request_id,
                        status="approval_required",
                        session_id=req.session_id,
                        reply=str(exc),
                        route_used="cloud_ai",
                        approval_id=exc.approval.id,
                        executed_tools=executed_tools,
                        recalled_memory_ids=recalled_ids,
                    )
                except (KeyError, PolicyViolationError, Exception) as exc:
                    tool_payload = json.dumps({"error": str(exc)})

                working_messages.append(
                    ChatMessage(
                        role="tool",
                        name=tc.name,
                        tool_call_id=tc.id,
                        content=tool_payload,
                    )
                )

            ai_tools = []  # Final synthesis pass after tool outputs

        return OrchestrationResponse(
            request_id=req.request_id,
            status="error",
            session_id=req.session_id,
            reply="Tool execution loop exceeded maximum rounds without final response.",
            route_used="cloud_ai",
            executed_tools=executed_tools,
            recalled_memory_ids=recalled_ids,
        )

    async def stream_chat(self, req: OrchestrationRequest) -> AsyncIterator[dict[str, Any]]:
        """Stream cloud AI deltas and persist final response when completed."""
        recalled_ids, system_prompt, messages = await self._prepare_context(req)
        yield {
            "event": "chat.started",
            "data": {"request_id": req.request_id, "recalled_memory_ids": recalled_ids},
        }

        if not self._ai.any_configured():
            yield {
                "event": "chat.error",
                "data": {
                    "request_id": req.request_id,
                    "status": "unconfigured",
                    "error": "No cloud AI provider API key is configured.",
                },
            }
            return

        parts: list[str] = []
        final_provider: str | None = None
        final_model: str | None = None
        try:
            async for chunk in self._ai.stream(
                AIRequest(
                    request_id=req.request_id,
                    system_prompt=system_prompt,
                    messages=messages,
                    preferred_provider=req.preferred_provider,
                    model=req.model,
                    json_mode=req.json_mode,
                    response_schema=req.response_schema,
                    egress_approval_id=req.egress_approval_id,
                ),
                actor=req.actor,
            ):
                final_provider = chunk.provider
                final_model = chunk.model
                if chunk.delta_text:
                    safe_delta = self._redact(chunk.delta_text)
                    parts.append(safe_delta)
                    yield {
                        "event": "chat.delta",
                        "data": {
                            "request_id": req.request_id,
                            "provider": chunk.provider,
                            "model": chunk.model,
                            "delta": safe_delta,
                        },
                    }
                if chunk.done:
                    full_reply = "".join(parts)
                    await self._memory.append_turn(
                        req.session_id,
                        "assistant",
                        full_reply,
                        provider=final_provider,
                        model=final_model,
                    )
                    yield {
                        "event": "chat.completed",
                        "data": {
                            "request_id": req.request_id,
                            "provider": final_provider,
                            "model": final_model,
                            "reply": full_reply,
                            "usage": chunk.usage.model_dump() if chunk.usage else {},
                        },
                    }
        except (
            SensitiveEgressBlockedError,
            PaidModelBlockedError,
            RequestCancelledError,
            AllProvidersFailedError,
        ) as exc:
            yield {
                "event": "chat.error",
                "data": {"request_id": req.request_id, "error": str(exc)},
            }
