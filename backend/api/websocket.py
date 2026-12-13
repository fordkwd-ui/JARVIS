"""Subsystem 14b: Real-time WebSocket gateway streaming EventBus notifications."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status

from backend.api.dependencies import verify_ws_auth
from backend.app.container import AppContainer

router = APIRouter(tags=["websocket"])


@router.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    container: AppContainer = websocket.app.state.container
    if not verify_ws_auth(websocket, container):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    raw_topics = websocket.query_params.get("topics", "").strip()
    topic_prefixes = {t.strip() for t in raw_topics.split(",") if t.strip()} if raw_topics else None

    await websocket.accept()
    await websocket.send_json(
        {
            "topic": "gateway.connected",
            "source": "websocket_gateway",
            "timestamp": datetime.now(UTC).isoformat(),
            "payload": {
                "topics": sorted(topic_prefixes) if topic_prefixes else ["*"],
                "subscribers": container.event_bus.subscriber_count + 1,
            },
        }
    )

    async with container.event_bus.subscribe(topic_prefixes) as queue:

        async def _sender() -> None:
            while True:
                envelope = await queue.get()
                await websocket.send_json(envelope.model_dump(mode="json"))

        async def _receiver() -> None:
            while True:
                msg = await websocket.receive_text()
                if msg.strip().lower() == "ping":
                    await websocket.send_json(
                        {
                            "topic": "gateway.pong",
                            "source": "websocket_gateway",
                            "timestamp": datetime.now(UTC).isoformat(),
                            "payload": {},
                        }
                    )

        send_task = asyncio.create_task(_sender())
        recv_task = asyncio.create_task(_receiver())
        try:
            _done, pending = await asyncio.wait(
                {send_task, recv_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        except WebSocketDisconnect:
            for task in (send_task, recv_task):
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


@router.websocket("/ws/voice")
async def websocket_remote_voice(websocket: WebSocket) -> None:
    """Full-duplex authenticated remote live voice assistant channel for NetBird browsers."""
    import base64
    import json

    import numpy as np

    from backend.voice.audio import decode_audio_bytes_to_pcm16

    container: AppContainer = websocket.app.state.container
    if not verify_ws_auth(websocket, container):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    session_id = websocket.query_params.get("session_id", "").strip() or "remote_voice"
    await websocket.accept()
    await websocket.send_json(
        {
            "type": "voice.connected",
            "session_id": session_id,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    )

    active_turn: asyncio.Task[None] | None = None
    try:
        while True:
            raw_msg = await websocket.receive_text()
            try:
                msg = json.loads(raw_msg)
            except json.JSONDecodeError:
                continue
            kind = str(msg.get("type") or "")

            if kind == "ping":
                await websocket.send_json(
                    {"type": "pong", "timestamp": datetime.now(UTC).isoformat()}
                )
                continue

            if kind in {"interrupt", "cancel"}:
                if active_turn is not None and not active_turn.done():
                    active_turn.cancel()
                container.voice.stop_speaking()
                await websocket.send_json({"type": "voice.state", "state": "STANDBY"})
                continue

            if kind == "audio_turn":
                if active_turn is not None and not active_turn.done():
                    active_turn.cancel()
                pcm16_b64 = str(msg.get("pcm16_base64") or "").strip()
                audio_b64 = str(msg.get("audio_base64") or "").strip()
                audio_ext = str(msg.get("audio_ext") or ".webm").strip() or ".webm"
                return_audio = bool(msg.get("return_audio", True))

                async def _process_turn(
                    raw_pcm_b64: str = pcm16_b64,
                    raw_audio_b64: str = audio_b64,
                    ext: str = audio_ext,
                    want_audio: bool = return_audio,
                ) -> None:
                    try:
                        await websocket.send_json({"type": "voice.state", "state": "TRANSCRIBING"})
                        if raw_pcm_b64:
                            raw = base64.b64decode(raw_pcm_b64)
                            pcm = np.frombuffer(raw, dtype=np.int16).copy()
                        elif raw_audio_b64:
                            raw = base64.b64decode(raw_audio_b64)
                            pcm = await asyncio.to_thread(
                                decode_audio_bytes_to_pcm16, raw, ext=ext
                            )
                        else:
                            await websocket.send_json(
                                {"type": "voice.error", "error": "Missing audio payload."}
                            )
                            return

                        res = await container.voice.process_pcm_utterance(
                            pcm,
                            session_id=session_id,
                            speak_reply=False,
                            return_audio=want_audio,
                        )
                        await websocket.send_json(
                            {"type": "voice.result", "data": res.model_dump(mode="json")}
                        )
                    except asyncio.CancelledError:
                        await websocket.send_json(
                            {"type": "voice.cancelled", "state": "STANDBY"}
                        )
                        raise
                    except Exception as exc:
                        await websocket.send_json({"type": "voice.error", "error": str(exc)})

                active_turn = asyncio.create_task(_process_turn())
    except WebSocketDisconnect:
        if active_turn is not None and not active_turn.done():
            active_turn.cancel()
