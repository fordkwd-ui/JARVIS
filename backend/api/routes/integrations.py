"""Voice, Windows automation, browser automation, and remote channel routes."""

from __future__ import annotations

import base64
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.automation.windows import ActiveWindowInfo
from backend.core.permissions import PolicyViolationError
from backend.integrations.voice import (
    AudioDevicesResponse,
    VoiceSensitivityUpdate,
    VoiceStatus,
    VoiceTurnResult,
    VoiceUnavailableError,
)

router = APIRouter(prefix="/api/v1", tags=["integrations"], dependencies=[Depends(verify_api_auth)])


class SpeakBody(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class DeviceSelectionBody(BaseModel):
    input_device: str | None = None
    output_device: str | None = None


class CalibrateBody(BaseModel):
    duration_seconds: float = Field(default=1.2, ge=0.3, le=5.0)


class VoiceTranscribeBody(BaseModel):
    pcm16_base64: str = Field(min_length=4)
    session_id: str = "voice-main"
    speak_reply: bool = False
    return_audio: bool = False


class RemoteVoiceTurnBody(BaseModel):
    pcm16_base64: str | None = None
    audio_base64: str | None = None
    audio_ext: str = ".webm"
    session_id: str = "remote_voice"
    return_audio: bool = True


class NotificationPrefsBody(BaseModel):
    quiet_start_hour: int | None = None
    quiet_end_hour: int | None = None
    muted_categories: list[str] | None = None


class GatewayDispatchBody(BaseModel):
    channel: str = "rest"
    session_id: str = "dashboard"
    message: str = Field(min_length=1)
    idempotency_key: str | None = None
    shared_context_session: str = "owner_primary"
    enable_tools: bool = True
    route: str = "auto"


@router.get("/voice/status", response_model=VoiceStatus)
async def voice_status(container: AppContainer = Depends(get_container)) -> VoiceStatus:
    return await container.voice.get_status()


@router.post("/voice/start", response_model=VoiceStatus)
async def voice_start(container: AppContainer = Depends(get_container)) -> VoiceStatus:
    try:
        return await container.voice.start_listening()
    except VoiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.post("/voice/stop", response_model=VoiceStatus)
async def voice_stop(container: AppContainer = Depends(get_container)) -> VoiceStatus:
    return await container.voice.stop_listening()


@router.post("/voice/push-to-talk")
async def voice_push_to_talk(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    try:
        return await container.voice.push_to_talk()
    except VoiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.post("/voice/stop-speaking")
async def voice_stop_speaking(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    container.voice.stop_speaking()
    return {"stopped": True}


@router.post("/voice/calibrate")
async def voice_calibrate(
    body: CalibrateBody | None = None,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    payload = body or CalibrateBody()
    try:
        rms = await container.voice.calibrate_noise(duration_seconds=payload.duration_seconds)
        return {"noise_floor_rms": rms, "duration_seconds": payload.duration_seconds}
    except VoiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.get("/voice/devices", response_model=AudioDevicesResponse)
async def voice_devices(container: AppContainer = Depends(get_container)) -> AudioDevicesResponse:
    return container.voice.list_devices()


@router.put("/voice/devices", response_model=AudioDevicesResponse)
async def voice_select_devices(
    body: DeviceSelectionBody,
    container: AppContainer = Depends(get_container),
) -> AudioDevicesResponse:
    try:
        return container.voice.select_devices(
            input_device=body.input_device,
            output_device=body.output_device,
        )
    except VoiceUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch("/voice/sensitivity", response_model=VoiceStatus)
async def voice_sensitivity(
    body: VoiceSensitivityUpdate,
    container: AppContainer = Depends(get_container),
) -> VoiceStatus:
    return container.voice.update_sensitivity(body)


@router.post("/voice/speak")
async def voice_speak(
    body: SpeakBody,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.voice.speak(body.text)
    except VoiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.post("/voice/transcribe", response_model=VoiceTurnResult)
async def voice_transcribe(
    body: VoiceTranscribeBody,
    container: AppContainer = Depends(get_container),
) -> VoiceTurnResult:
    try:
        raw = base64.b64decode(body.pcm16_base64)
        pcm = np.frombuffer(raw, dtype=np.int16).copy()
        return await container.voice.process_pcm_utterance(
            pcm,
            session_id=body.session_id,
            speak_reply=body.speak_reply,
            return_audio=body.return_audio,
        )
    except VoiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.post("/voice/remote-turn", response_model=VoiceTurnResult)
async def voice_remote_turn(
    body: RemoteVoiceTurnBody,
    container: AppContainer = Depends(get_container),
) -> VoiceTurnResult:
    """Process remote MacBook/iPhone voice audio without using the Windows PC microphone."""
    import asyncio

    from backend.voice.audio import decode_audio_bytes_to_pcm16

    try:
        if body.pcm16_base64:
            raw = base64.b64decode(body.pcm16_base64)
            pcm = np.frombuffer(raw, dtype=np.int16).copy()
        elif body.audio_base64:
            raw = base64.b64decode(body.audio_base64)
            pcm = await asyncio.to_thread(decode_audio_bytes_to_pcm16, raw, ext=body.audio_ext)
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Provide either pcm16_base64 or audio_base64.",
            )
        return await container.voice.process_pcm_utterance(
            pcm,
            session_id=body.session_id,
            speak_reply=False,
            return_audio=body.return_audio,
        )
    except HTTPException:
        raise
    except VoiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/windows/status")
async def windows_status(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return container.windows.get_status()


@router.get("/windows/active-window", response_model=ActiveWindowInfo)
async def windows_active_window(
    container: AppContainer = Depends(get_container),
) -> ActiveWindowInfo:
    return container.windows.get_active_window()


@router.get("/browser/status")
async def browser_status(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return container.browser.get_status()


class TelegramSendDocumentBody(BaseModel):
    chat_id: int
    file_path: str = Field(min_length=1)
    caption: str = ""


@router.get("/remote/telegram/status")
async def telegram_status(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return container.telegram.get_status()


@router.post("/remote/telegram/send-document")
async def telegram_send_document(
    body: TelegramSendDocumentBody,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    if body.chat_id not in container.settings.telegram_allowed_ids:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Target chat_id is not an authorized owner Telegram ID.",
        )
    try:
        return await container.telegram.send_document(
            body.chat_id, body.file_path, caption=body.caption
        )
    except PolicyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/remote/netbird/status")
async def netbird_status(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return await container.netbird.get_status()


@router.post("/remote/netbird/refresh")
async def netbird_refresh(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return await container.netbird.get_status(record_history=True)


@router.post("/remote/netbird/reconnect")
async def netbird_reconnect(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return await container.netbird.reconnect()


@router.get("/remote/netbird/history")
async def netbird_history(container: AppContainer = Depends(get_container)) -> list[dict[str, Any]]:
    return await container.netbird.list_history(limit=30)


@router.get("/remote/tailscale/status")
async def tailscale_status(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return await container.tailscale.get_status()


@router.get("/remote/devices")
async def list_remote_devices(
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return await container.gateway.list_device_sessions(include_revoked=True, limit=50)


@router.post("/remote/devices/{session_id}/revoke")
async def revoke_remote_device(
    session_id: str,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    revoked = await container.gateway.revoke_device_session(session_id, actor="dashboard_owner")
    return {"session_id": session_id, "revoked": revoked}


@router.get("/remote/commands")
async def list_remote_commands(
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return await container.gateway.list_recent_commands(limit=40)


@router.post("/gateway/dispatch")
async def gateway_dispatch(
    body: GatewayDispatchBody,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.gateway.dispatch_command(
        channel=body.channel,
        session_id=body.session_id,
        actor="api_gateway",
        message=body.message,
        idempotency_key=body.idempotency_key,
        shared_context_session=body.shared_context_session,
        enable_tools=body.enable_tools,
        route=body.route,
    )


@router.get("/notifications")
async def list_notifications(
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return await container.notifications.list_notifications(limit=50)


@router.post("/notifications/{notification_id}/ack")
async def ack_notification(
    notification_id: str,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    acked = await container.notifications.acknowledge(notification_id)
    return {"id": notification_id, "acknowledged": acked}


@router.get("/notifications/preferences")
async def get_notification_prefs(
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return container.notifications.get_preferences()


@router.put("/notifications/preferences")
async def update_notification_prefs(
    body: NotificationPrefsBody,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.notifications.update_preferences(
        quiet_start_hour=body.quiet_start_hour,
        quiet_end_hour=body.quiet_end_hour,
        muted_categories=body.muted_categories,
    )


@router.get("/remote/status")
async def remote_status(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return {
        "netbird": await container.netbird.get_status(),
        "telegram": container.telegram.get_status(),
        "tailscale": await container.tailscale.get_status(),
    }


@router.get("/remote/overview")
async def remote_overview(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    """Unified live Network, Device, Command, Approval & Notification snapshot."""
    from backend.core.permissions import ApprovalStatus

    nb = await container.netbird.get_status()
    ts = await container.tailscale.get_status()
    voice_st = await container.voice.get_status()
    devices = await container.gateway.list_device_sessions(include_revoked=True, limit=40)
    commands = await container.gateway.list_recent_commands(limit=25)
    history = await container.netbird.list_history(limit=20)
    pending_approvals = await container.permissions.list_approvals(
        status=ApprovalStatus.PENDING, limit=25
    )
    return {
        "netbird": nb,
        "tailscale": ts,
        "telegram": container.telegram.get_status(),
        "voice": voice_st.model_dump(),
        "devices": devices,
        "recent_commands": commands,
        "pending_approvals": [a.model_dump(mode="json") for a in pending_approvals],
        "network_history": history,
        "notifications": await container.notifications.list_notifications(limit=25),
        "notification_preferences": container.notifications.get_preferences(),
    }
