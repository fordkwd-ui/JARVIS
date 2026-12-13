"""Application-level authentication routes for remote/Tailscale dashboard sessions."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections import deque
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from backend.api.dependencies import (
    SESSION_COOKIE_NAME,
    create_session_cookie,
    extract_session_id,
    get_container,
    is_remote_or_proxied_request,
    is_request_authenticated,
)
from backend.app.container import AppContainer

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

_FAILED_LOGINS: dict[str, deque[float]] = {}
_LOCKED_UNTIL: dict[str, float] = {}


class LoginBody(BaseModel):
    token: str = Field(min_length=1, max_length=2048)


def _client_key(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.client.host if request.client else "unknown"


@router.get("/session")
async def get_session_status(
    request: Request,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    remote = is_remote_or_proxied_request(
        request.headers,
        request.client.host if request.client else None,
        container.settings,
    )
    token_configured = bool(container.settings.jarvis_api_token.strip())
    authenticated = is_request_authenticated(request, container)
    return {
        "authenticated": authenticated,
        "remote": remote,
        "auth_required": token_configured or remote,
        "token_configured": token_configured,
        "tailscale_user": request.headers.get("tailscale-user-login") or None,
    }


@router.post("/login")
async def login(
    body: LoginBody,
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    expected = container.settings.jarvis_api_token.strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="JARVIS_API_TOKEN is not configured; remote dashboard login is disabled.",
        )

    client_ip = _client_key(request)
    now = time.monotonic()
    locked_until = _LOCKED_UNTIL.get(client_ip, 0.0)
    if now < locked_until:
        retry_after = int(locked_until - now) + 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed login attempts. Retry after {retry_after}s.",
        )

    if not hmac.compare_digest(body.token.strip(), expected):
        attempts = _FAILED_LOGINS.setdefault(client_ip, deque())
        window = float(container.settings.jarvis_auth_lockout_seconds)
        while attempts and (now - attempts[0]) > window:
            attempts.popleft()
        attempts.append(now)
        if len(attempts) >= container.settings.jarvis_auth_max_failed_attempts:
            _LOCKED_UNTIL[client_ip] = now + window
            attempts.clear()
        await container.audit.record(
            event_type="auth.login_failed",
            subsystem="auth",
            severity="warning",
            summary="Failed JARVIS dashboard login attempt",
            details={
                "client": client_ip,
                "tailscale_user": request.headers.get("tailscale-user-login"),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid application token.",
        )

    _FAILED_LOGINS.pop(client_ip, None)
    _LOCKED_UNTIL.pop(client_ip, None)

    sid = (
        "dev_"
        + hmac.new(
            expected.encode("utf-8"),
            f"{client_ip}:{now}".encode(),
            hashlib.sha256,
        ).hexdigest()[:16]
    )
    cookie_val = create_session_cookie(
        expected, container.settings.jarvis_session_ttl_seconds, session_id=sid
    )
    gateway = getattr(container, "gateway", None)
    if gateway is not None:
        ua = request.headers.get("user-agent", "")
        nb_ip = request.headers.get("x-netbird-ip") or None
        dev_name = request.headers.get("x-device-name") or (
            "iPhone Browser"
            if "iphone" in ua.lower()
            else ("MacBook Browser" if "macintosh" in ua.lower() else "Remote Browser")
        )
        dev_type = (
            "iphone_browser"
            if "iphone" in ua.lower()
            else ("macbook_browser" if "macintosh" in ua.lower() else "browser")
        )
        await gateway.register_device_session(
            session_id=sid,
            device_name=dev_name,
            device_type=dev_type,
            channel="netbird_web" if container.settings.netbird_enabled else "web",
            client_ip=client_ip,
            netbird_ip=nb_ip,
            user_agent=ua[:240],
            ttl_seconds=container.settings.jarvis_session_ttl_seconds,
        )
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").lower() == "https"
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=cookie_val,
        max_age=container.settings.jarvis_session_ttl_seconds,
        httponly=True,
        samesite="strict",
        secure=is_https,
        path="/",
    )
    await container.audit.record(
        event_type="auth.login_succeeded",
        subsystem="auth",
        summary="Authenticated dashboard session issued",
        details={
            "client": client_ip,
            "tailscale_user": request.headers.get("tailscale-user-login"),
        },
    )
    return {
        "authenticated": True,
        "session_id": sid,
        "expires_in_seconds": container.settings.jarvis_session_ttl_seconds,
    }


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    cookie_val = request.cookies.get(SESSION_COOKIE_NAME, "")
    sid = extract_session_id(cookie_val)
    gateway = getattr(container, "gateway", None)
    if sid and gateway is not None:
        await gateway.revoke_device_session(sid, actor="owner_logout")
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"authenticated": False}
