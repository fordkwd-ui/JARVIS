"""FastAPI dependency injection, remote/Tailscale auth guards, and session cookie helpers."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import Mapping

from fastapi import Depends, HTTPException, Request, WebSocket, status

from backend.app.config import Settings
from backend.app.container import AppContainer

SESSION_COOKIE_NAME = "jarvis_session"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient", "testserver", ""})
_PROXY_HEADERS = (
    "tailscale-user-login",
    "tailscale-user-name",
    "tailscale-user-display-name",
    "x-netbird-peer",
    "x-netbird-user",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-real-ip",
    "forwarded",
)


def _extract_hostname(host_header: str) -> str:
    raw = host_header.strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end != -1 else raw
    return raw.split(":", 1)[0]


def is_remote_or_proxied_request(
    headers: Mapping[str, str],
    client_host: str | None,
    settings: Settings,
) -> bool:
    """Return True when request arrives via NetBird/Tailscale/proxy or non-loopback client/Host."""
    if settings.netbird_enabled or settings.tailscale_enabled:
        return True
    lower_keys = {k.lower() for k in headers}
    if any(h in lower_keys for h in _PROXY_HEADERS):
        return True
    chost = (client_host or "").strip().lower()
    if chost and chost not in _LOOPBACK_HOSTS:
        return True
    host_name = _extract_hostname(headers.get("host", ""))
    if host_name and host_name not in _LOOPBACK_HOSTS:
        return True
    return False


def _derive_session_key(api_token: str) -> bytes:
    return hmac.new(
        api_token.encode("utf-8"),
        b"jarvis-dashboard-session-v1",
        hashlib.sha256,
    ).digest()


def create_session_cookie(
    api_token: str, ttl_seconds: int, *, session_id: str | None = None
) -> str:
    """Issue a signed, expiring session cookie optionally bound to a tracked device session ID."""
    cleaned = api_token.strip()
    if not cleaned:
        raise ValueError("Cannot issue session cookie without JARVIS_API_TOKEN.")
    now = int(time.time())
    exp = now + max(60, ttl_seconds)
    nonce = secrets.token_hex(12)
    sid = (session_id or f"dev_{secrets.token_hex(8)}").replace(".", "_")
    payload = f"{now}.{exp}.{nonce}.{sid}"
    sig = hmac.new(
        _derive_session_key(cleaned), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{payload}.{sig}"


def extract_session_id(cookie_value: str) -> str | None:
    """Return the bound device session ID from a 5-part session cookie if present."""
    parts = (cookie_value or "").strip().split(".")
    if len(parts) == 5 and parts[3]:
        return parts[3]
    return None


def verify_session_cookie(cookie_value: str, api_token: str) -> bool:
    """Validate HMAC signature and expiry of a 4-part or 5-part dashboard session cookie."""
    cleaned_token = api_token.strip()
    if not cleaned_token or not cookie_value:
        return False
    parts = cookie_value.strip().split(".")
    if len(parts) == 4:
        issued_s, exp_s, nonce, provided_sig = parts
        payload = f"{issued_s}.{exp_s}.{nonce}"
    elif len(parts) == 5:
        issued_s, exp_s, nonce, sid, provided_sig = parts
        if not sid:
            return False
        payload = f"{issued_s}.{exp_s}.{nonce}.{sid}"
    else:
        return False
    if not issued_s.isdigit() or not exp_s.isdigit() or not nonce:
        return False
    if int(time.time()) >= int(exp_s):
        return False
    expected_sig = hmac.new(
        _derive_session_key(cleaned_token), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(provided_sig, expected_sig)


def get_container(request: Request) -> AppContainer:
    container = getattr(request.app.state, "container", None)
    if container is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Application container is not initialized.",
        )
    return container


def _check_remote_peer_headers(headers: Mapping[str, str], settings: Settings) -> None:
    allowed_ts = settings.tailscale_allowed_user_logins
    ts_user = headers.get("tailscale-user-login", "").strip().lower()
    if allowed_ts and ts_user and ts_user not in allowed_ts:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tailscale user identity is not in TAILSCALE_ALLOWED_USERS allowlist.",
        )
    allowed_nb = settings.netbird_allowed_peer_names
    nb_peer = headers.get("x-netbird-peer", "").strip().lower()
    if allowed_nb and nb_peer and nb_peer not in allowed_nb:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="NetBird peer identity is not in NETBIRD_ALLOWED_PEERS allowlist.",
        )


def _is_cookie_valid_and_active(cookie_val: str, expected: str, container: AppContainer) -> bool:
    if not cookie_val or not verify_session_cookie(cookie_val, expected):
        return False
    sid = extract_session_id(cookie_val)
    gateway = getattr(container, "gateway", None)
    if sid and gateway is not None and gateway.is_session_revoked(sid):
        return False
    return True


def is_request_authenticated(request: Request, container: AppContainer) -> bool:
    """Return True if the request satisfies Bearer token or active signed session cookie auth."""
    expected = container.settings.jarvis_api_token.strip()
    remote = is_remote_or_proxied_request(
        request.headers,
        request.client.host if request.client else None,
        container.settings,
    )
    if not expected:
        return not remote

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        provided = auth_header[7:].strip()
        if provided and hmac.compare_digest(provided, expected):
            return True

    cookie_val = request.cookies.get(SESSION_COOKIE_NAME, "")
    return _is_cookie_valid_and_active(cookie_val, expected, container)


def verify_api_auth(
    request: Request,
    container: AppContainer = Depends(get_container),
) -> None:
    expected = container.settings.jarvis_api_token.strip()
    remote = is_remote_or_proxied_request(
        request.headers,
        request.client.host if request.client else None,
        container.settings,
    )

    if remote:
        _check_remote_peer_headers(request.headers, container.settings)
        require_auth = container.settings.netbird_require_app_auth or (
            container.settings.tailscale_require_app_auth
        )
        if not expected and require_auth:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=(
                    "Application-level authentication (JARVIS_API_TOKEN) is required "
                    "for remote access."
                ),
            )

    if not expected:
        return

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        provided = auth_header[7:].strip()
        if provided and hmac.compare_digest(provided, expected):
            return
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Bearer token.",
        )

    cookie_val = request.cookies.get(SESSION_COOKIE_NAME, "")
    if _is_cookie_valid_and_active(cookie_val, expected, container):
        return

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing Bearer token or authenticated dashboard session (or session revoked).",
    )


def verify_ws_auth(websocket: WebSocket, container: AppContainer) -> bool:
    expected = container.settings.jarvis_api_token.strip()
    remote = is_remote_or_proxied_request(
        websocket.headers,
        websocket.client.host if websocket.client else None,
        container.settings,
    )
    if remote:
        allowed = container.settings.tailscale_allowed_user_logins
        ts_user = websocket.headers.get("tailscale-user-login", "").strip().lower()
        if allowed and ts_user and ts_user not in allowed:
            return False
        nb_allowed = container.settings.netbird_allowed_peer_names
        nb_peer = websocket.headers.get("x-netbird-peer", "").strip().lower()
        if nb_allowed and nb_peer and nb_peer not in nb_allowed:
            return False
        require_auth = container.settings.netbird_require_app_auth or (
            container.settings.tailscale_require_app_auth
        )
        if not expected and require_auth:
            return False

    if not expected:
        return True

    auth_header = websocket.headers.get("authorization", "")
    token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
    if not token:
        token = websocket.query_params.get("token", "").strip()
    if token and hmac.compare_digest(token, expected):
        return True

    cookie_val = websocket.cookies.get(SESSION_COOKIE_NAME, "")
    return _is_cookie_valid_and_active(cookie_val, expected, container)
