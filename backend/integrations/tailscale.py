"""Tailscale private remote access manager (Tailscale Serve only; Funnel prohibited)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from contextlib import suppress
from pathlib import Path
from typing import Any

import structlog

from backend.app.config import Settings
from backend.app.events import EventBus
from backend.storage.audit import AuditMonitor

logger = structlog.get_logger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _contains_truthy_funnel(obj: Any) -> bool:
    """Recursively inspect `tailscale serve status --json` payload for active Funnel flags."""
    if isinstance(obj, dict):
        for key, val in obj.items():
            if str(key).lower() == "allowfunnel" and isinstance(val, dict):
                if any(bool(v) for v in val.values()):
                    return True
            if str(key).lower() in {"funnel", "allow_funnel"} and bool(val):
                return True
            if _contains_truthy_funnel(val):
                return True
    elif isinstance(obj, list):
        return any(_contains_truthy_funnel(item) for item in obj)
    return False


def _has_serve_handler(obj: Any) -> bool:
    """Check whether Tailscale Serve has at least one active private Web/TCP proxy handler."""
    if isinstance(obj, dict):
        if "Web" in obj and isinstance(obj["Web"], dict) and obj["Web"]:
            return True
        if "TCP" in obj and isinstance(obj["TCP"], dict) and obj["TCP"]:
            return True
    return False


class TailscaleRemoteManager:
    """Inspects and validates private Tailscale Serve exposure for the JARVIS dashboard."""

    def __init__(
        self,
        settings: Settings,
        audit: AuditMonitor | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        self._settings = settings
        self._audit = audit
        self._event_bus = event_bus

    def is_localhost_bound(self) -> bool:
        return self._settings.jarvis_host.strip().lower() in _LOOPBACK_HOSTS

    def is_app_auth_configured(self) -> bool:
        return bool(self._settings.jarvis_api_token.strip())

    @staticmethod
    def find_tailscale_binary() -> str | None:
        found = shutil.which("tailscale")
        if found:
            return found
        candidates = (
            Path(r"C:\Program Files\Tailscale\tailscale.exe"),
            Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
            Path("/usr/bin/tailscale"),
            Path("/usr/local/bin/tailscale"),
        )
        for cand in candidates:
            if cand.exists() and os.access(cand, os.R_OK):
                return str(cand)
        return None

    async def _run_cli_json(self, binary: str, *args: str) -> dict[str, Any] | None:
        try:
            proc = await asyncio.create_subprocess_exec(
                binary,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=3.0)
            if proc.returncode != 0 or not stdout:
                return None
            parsed = json.loads(stdout.decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    async def get_status(self) -> dict[str, Any]:
        binary = self.find_tailscale_binary()
        backend_state = "not_installed" if binary is None else "unknown"
        dns_name: str | None = None
        tailscale_ips: list[str] = []
        serve_configured = False
        funnel_detected = False

        if binary is not None:
            status_json = await self._run_cli_json(binary, "status", "--json")
            if status_json is not None:
                backend_state = str(status_json.get("BackendState") or "unknown")
                self_node = status_json.get("Self") or {}
                raw_dns = str(self_node.get("DNSName") or "").rstrip(".")
                dns_name = raw_dns or None
                raw_ips = self_node.get("TailscaleIPs") or []
                tailscale_ips = [str(ip) for ip in raw_ips if ip]

            serve_json = await self._run_cli_json(binary, "serve", "status", "--json")
            if serve_json is not None:
                serve_configured = _has_serve_handler(serve_json)
                funnel_detected = _contains_truthy_funnel(serve_json)

        localhost_bound = self.is_localhost_bound()
        app_auth_configured = self.is_app_auth_configured()
        computer_control_exposed = self._settings.tailscale_allow_computer_control
        security_compliant = (
            localhost_bound
            and not funnel_detected
            and not self._settings.tailscale_allow_funnel
            and not computer_control_exposed
            and (not self._settings.tailscale_enabled or app_auth_configured)
        )

        port = self._settings.jarvis_port
        serve_port = self._settings.tailscale_serve_port
        serve_flag = f"--https={serve_port} " if serve_port != 443 else ""
        dashboard_url = (
            f"https://{dns_name}:{serve_port}/dashboard"
            if dns_name and serve_port != 443
            else (f"https://{dns_name}/dashboard" if dns_name else None)
        )

        return {
            "enabled": self._settings.tailscale_enabled,
            "cli_available": binary is not None,
            "backend_state": backend_state,
            "dns_name": dns_name,
            "tailscale_ips": tailscale_ips,
            "serve_configured": serve_configured,
            "funnel_detected": funnel_detected,
            "funnel_prohibited": True,
            "localhost_bound": localhost_bound,
            "bind_host": self._settings.jarvis_host,
            "bind_port": port,
            "app_auth_required": self._settings.tailscale_require_app_auth,
            "app_auth_configured": app_auth_configured,
            "computer_control_exposed": computer_control_exposed,
            "allowed_users_count": len(self._settings.tailscale_allowed_user_logins),
            "dashboard_url": dashboard_url,
            "security_compliant": security_compliant,
            "recommended_serve_command": (
                f"tailscale serve --bg {serve_flag}http://127.0.0.1:{port}".strip()
            ),
        }

    async def validate_startup_security(self) -> dict[str, Any]:
        status = await self.get_status()
        if status["funnel_detected"]:
            msg = (
                "SECURITY VIOLATION: Tailscale Funnel appears active. "
                "Disable Funnel immediately (`tailscale funnel off`) to keep JARVIS private."
            )
            logger.error("tailscale.funnel_detected")
            if self._audit is not None:
                with suppress(Exception):
                    await self._audit.record(
                        event_type="security.tailscale_funnel_detected",
                        subsystem="tailscale",
                        severity="error",
                        summary=msg,
                        details=status,
                    )
        if self._settings.tailscale_enabled and not status["app_auth_configured"]:
            msg = (
                "Tailscale remote access is enabled without JARVIS_API_TOKEN; "
                "remote requests will be rejected fail-closed until a token is configured."
            )
            logger.warning("tailscale.missing_api_token")
            if self._audit is not None:
                with suppress(Exception):
                    await self._audit.record(
                        event_type="security.tailscale_missing_token",
                        subsystem="tailscale",
                        severity="warning",
                        summary=msg,
                    )
        return status
