"""Security middleware protecting Tailscale/remote proxy boundaries."""

from __future__ import annotations

import re
import time
from collections import deque
from contextlib import suppress

from fastapi import Request, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from backend.api.dependencies import is_remote_or_proxied_request
from backend.app.config import Settings

_RESTRICTED_TOOL_RE = re.compile(r"^/api/v1/tools/([^/]+)/(?:execute|validate)$", re.IGNORECASE)
_COMPUTER_CONTROL_PREFIXES = ("/api/v1/windows", "/api/v1/browser", "/api/v1/dev")
_COMPUTER_CONTROL_TOOL_PREFIXES = ("windows.", "fs.", "browser.", "dev.")


def _is_computer_control_path(path: str) -> bool:
    lower = path.lower()
    if any(lower == p or lower.startswith(f"{p}/") for p in _COMPUTER_CONTROL_PREFIXES):
        return True
    match = _RESTRICTED_TOOL_RE.match(lower)
    if match:
        tool_name = match.group(1)
        return any(tool_name.startswith(pref) for pref in _COMPUTER_CONTROL_TOOL_PREFIXES)
    return False


class RemoteAccessGuardMiddleware(BaseHTTPMiddleware):
    """Blocks Tailscale Funnel, enforces API rate limits, and keeps computer-control local."""

    def __init__(self, app, settings: Settings) -> None:  # type: ignore[no-untyped-def]
        super().__init__(app)
        self._settings = settings
        self._rate_buckets: dict[str, deque[float]] = {}

    def _check_rate_limit(self, client_key: str, settings: Settings) -> tuple[bool, int]:
        now = time.monotonic()
        window = settings.jarvis_api_rate_limit_window_seconds
        limit = settings.jarvis_api_rate_limit_max_requests
        bucket = self._rate_buckets.setdefault(client_key, deque())
        while bucket and (now - bucket[0]) > window:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(window - (now - bucket[0])) + 1)
            return False, retry_after
        bucket.append(now)
        return True, 0

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        container = getattr(request.app.state, "container", None)
        settings = container.settings if container is not None else self._settings

        if request.url.path.startswith("/api/v1/"):
            fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            client_key = fwd or (request.client.host if request.client else "unknown")
            allowed, retry_after = self._check_rate_limit(client_key, settings)
            if not allowed:
                if container is not None:
                    with suppress(Exception):
                        await container.audit.record(
                            event_type="security.api_rate_limited",
                            subsystem="api_gateway",
                            severity="warning",
                            summary=f"API rate limit exceeded for {client_key}",
                            details={"path": request.url.path, "retry_after": retry_after},
                        )
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={"Retry-After": str(retry_after)},
                    content={"detail": "API request rate limit exceeded. Please slow down."},
                )

        # Reject any explicit Tailscale Funnel indicators immediately
        funnel_hdr = (
            request.headers.get("tailscale-funnel-request")
            or request.headers.get("x-tailscale-funnel")
            or ""
        ).strip()
        if funnel_hdr:
            if container is not None:
                with suppress(Exception):
                    await container.audit.record(
                        event_type="security.tailscale_funnel_blocked",
                        subsystem="tailscale",
                        severity="warning",
                        summary="Blocked request carrying Tailscale Funnel header",
                        details={"path": request.url.path},
                    )
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={
                    "detail": "Tailscale Funnel public exposure is prohibited by JARVIS policy."
                },
            )

        remote = is_remote_or_proxied_request(
            request.headers,
            request.client.host if request.client else None,
            settings,
        )
        is_tailscale_proxy = "tailscale-user-login" in {
            k.lower() for k in request.headers
        } or settings.tailscale_enabled
        computer_control_allowed_remote = (
            settings.netbird_enabled
            and settings.netbird_allow_computer_control
            and not is_tailscale_proxy
        ) or settings.tailscale_allow_computer_control
        if (
            remote
            and not computer_control_allowed_remote
            and _is_computer_control_path(request.url.path)
        ):
            if container is not None:
                with suppress(Exception):
                    await container.audit.record(
                        event_type="remote.computer_control_blocked",
                        subsystem="tailscale",
                        severity="warning",
                        summary=f"Blocked remote computer-control request to {request.url.path}",
                        details={
                            "path": request.url.path,
                            "client_host": request.client.host if request.client else None,
                        },
                    )
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={
                    "detail": (
                        "Computer-control and local automation endpoints are "
                        "restricted to localhost."
                    )
                },
            )

        return await call_next(request)
