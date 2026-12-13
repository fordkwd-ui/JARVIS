"""Orchestrated chat, SSE streaming, cancellation, and session history routes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse

from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.core.orchestrator import OrchestrationRequest, OrchestrationResponse
from backend.storage.memory import ConversationTurn

router = APIRouter(prefix="/api/v1", tags=["chat"], dependencies=[Depends(verify_api_auth)])


@router.post("/chat", response_model=OrchestrationResponse)
async def chat(
    req: OrchestrationRequest,
    container: AppContainer = Depends(get_container),
) -> OrchestrationResponse:
    return await container.orchestrator.handle_chat(req)


@router.post("/chat/stream")
async def chat_stream(
    req: OrchestrationRequest,
    container: AppContainer = Depends(get_container),
) -> StreamingResponse:
    async def event_generator() -> AsyncIterator[str]:
        async for frame in container.orchestrator.stream_chat(req):
            event_name = frame["event"]
            data_json = json.dumps(frame["data"], default=str)
            yield f"event: {event_name}\ndata: {data_json}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/chat/cancel/{request_id}")
async def cancel_chat(
    request_id: str,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    cancelled = container.ai_manager.cancel_request(request_id)
    return {"request_id": request_id, "cancelled": cancelled}


@router.get("/sessions/{session_id}/history", response_model=list[ConversationTurn])
async def session_history(
    session_id: str,
    limit: int = Query(default=20, ge=1, le=200),
    container: AppContainer = Depends(get_container),
) -> list[ConversationTurn]:
    return await container.memory.get_history(session_id, limit=limit)
