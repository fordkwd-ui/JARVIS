"""NetBird private mesh networking manager for secure remote JARVIS access."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from backend.app.config import Settings
from backend.app.events import EventBus
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager

logger = structlog.get_logger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _parse_latency_ms(raw: Any) -> float | None:
    """Convert NetBird latency representations ('12.4ms', '850us', int ns) to milliseconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return None
        # Go time.Duration nanoseconds when large
        return round(val / 1_000_000.0, 2) if val > 10_000 else round(val, 2)
    text = str(raw).strip().lower()
    if not text or text in {"-", "n/a", "0s"}:
        return None
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*(ns|us|µs|ms|s)?$", text)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or "ms"
    if unit == "ns":
        return round(num / 1_000_000.0, 2)
    if unit in {"us", "µs"}:
        return round(num / 1000.0, 2)
    if unit == "s":
        return round(num * 1000.0, 2)
    return round(num, 2)


class NetBirdRemoteManager:
    """Monitors NetBird daemon, peers, latency, HTTPS URLs, and auto-reconnection."""

    def __init__(
        self,
        settings: Settings,
        *,
        db: DatabaseManager | None = None,
        audit: AuditMonitor | None = None,
        event_bus: EventBus | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._audit = audit
        self._event_bus = event_bus
        self._monitor_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_connected: bool | None = None
        self._reconnect_attempts = 0
        self._last_health_check_at: str | None = None
        self._last_status: dict[str, Any] | None = None

    def is_localhost_bound(self) -> bool:
        return self._settings.jarvis_host.strip().lower() in _LOOPBACK_HOSTS

    def is_app_auth_configured(self) -> bool:
        return bool(self._settings.jarvis_api_token.strip())

    @staticmethod
    def find_netbird_binary() -> str | None:
        found = shutil.which("netbird")
        if found:
            return found
        for cand in (
            Path(r"C:\Program Files\NetBird\netbird.exe"),
            Path("/usr/local/bin/netbird"),
            Path("/usr/bin/netbird"),
            Path("/opt/homebrew/bin/netbird"),
            Path("/Applications/NetBird.app/Contents/MacOS/netbird"),
        ):
            if cand.exists() and os.access(cand, os.R_OK):
                return str(cand)
        return None

    async def _run_cli(
        self, binary: str, *args: str, timeout_seconds: float = 4.0
    ) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                binary,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_seconds
            )
            return (
                int(proc.returncode or 0),
                stdout.decode("utf-8", errors="replace"),
                stderr.decode("utf-8", errors="replace"),
            )
        except Exception as exc:
            return 1, "", str(exc)

    def _parse_status_json(
        self, raw_json: dict[str, Any], *, cli_available: bool
    ) -> dict[str, Any]:
        mgmt = raw_json.get("management") or {}
        sig = raw_json.get("signal") or {}
        relays = raw_json.get("relays") or {}
        peers_block = raw_json.get("peers") or {}
        raw_details = peers_block.get("details") or []

        raw_ip = str(raw_json.get("netbirdIp") or "").strip()
        private_ip = raw_ip.split("/")[0] if raw_ip else None
        fqdn = str(raw_json.get("fqdn") or "").strip().rstrip(".") or None
        daemon_status = str(raw_json.get("daemonStatus") or "unknown")
        mgmt_connected = bool(mgmt.get("connected"))
        sig_connected = bool(sig.get("connected"))

        parsed_peers: list[dict[str, Any]] = []
        latencies: list[float] = []
        for p in raw_details if isinstance(raw_details, list) else []:
            if not isinstance(p, dict):
                continue
            p_ip = str(p.get("netbirdIp") or p.get("ip") or "").split("/")[0]
            p_lat = _parse_latency_ms(p.get("latency"))
            if p_lat is not None:
                latencies.append(p_lat)
            parsed_peers.append(
                {
                    "fqdn": str(p.get("fqdn") or p.get("hostname") or "").rstrip("."),
                    "ip": p_ip,
                    "status": str(p.get("status") or "unknown"),
                    "connection_type": str(
                        p.get("connectionType") or p.get("connType") or "unknown"
                    ),
                    "latency_ms": p_lat,
                    "transfer_rx": p.get("transferReceived"),
                    "transfer_tx": p.get("transferSent"),
                    "last_handshake": p.get("lastWireguardHandshake"),
                }
            )

        total_peers = int(peers_block.get("total") or len(parsed_peers))
        connected_peers = int(
            peers_block.get("connected")
            or sum(1 for pr in parsed_peers if pr["status"].lower() == "connected")
        )
        avg_latency = round(sum(latencies) / len(latencies), 2) if latencies else None
        is_connected = bool(
            cli_available
            and daemon_status.lower() == "connected"
            and (mgmt_connected or bool(private_ip))
        )
        if not is_connected and mgmt_connected and bool(private_ip):
            is_connected = True

        host_part = fqdn or private_ip
        proxy_port = self._settings.netbird_reverse_proxy_port
        if host_part:
            if self._settings.netbird_https_enabled:
                port_suffix = f":{proxy_port}" if proxy_port != 443 else ""
                dashboard_url = f"https://{host_part}{port_suffix}/dashboard"
                ws_url = f"wss://{host_part}{port_suffix}/ws/events"
                voice_ws_url = f"wss://{host_part}{port_suffix}/ws/voice"
            else:
                port = self._settings.jarvis_port
                dashboard_url = f"http://{host_part}:{port}/dashboard"
                ws_url = f"ws://{host_part}:{port}/ws/events"
                voice_ws_url = f"ws://{host_part}:{port}/ws/voice"
        else:
            dashboard_url = None
            ws_url = None
            voice_ws_url = None

        localhost_bound = self.is_localhost_bound()
        app_auth_configured = self.is_app_auth_configured()
        security_compliant = bool(
            localhost_bound
            and (not self._settings.netbird_enabled or app_auth_configured)
            and not self._settings.tailscale_allow_funnel
        )

        self._last_health_check_at = datetime.now(UTC).isoformat()
        return {
            "provider": "netbird",
            "enabled": self._settings.netbird_enabled,
            "cli_available": cli_available,
            "cli_version": raw_json.get("cliVersion"),
            "daemon_version": raw_json.get("daemonVersion"),
            "daemon_status": daemon_status if cli_available else "not_installed",
            "connected": is_connected,
            "management_connected": mgmt_connected,
            "management_url": mgmt.get("url") or self._settings.netbird_management_url,
            "management_error": mgmt.get("error") or None,
            "error": mgmt.get("error") or None,
            "signal_connected": sig_connected,
            "relays_available": int(relays.get("available") or 0),
            "relays_total": int(relays.get("total") or 0),
            "private_ip": private_ip,
            "private_cidr": raw_ip or None,
            "hostname": fqdn,
            "fqdn": fqdn,
            "peers_total": total_peers,
            "peers_connected": connected_peers,
            "peers": parsed_peers,
            "avg_latency_ms": avg_latency,
            "https_enabled": self._settings.netbird_https_enabled,
            "dashboard_url": dashboard_url,
            "access_url": dashboard_url,
            "ws_url": ws_url,
            "voice_ws_url": voice_ws_url,
            "localhost_bound": localhost_bound,
            "bind_host": self._settings.jarvis_host,
            "bind_port": self._settings.jarvis_port,
            "app_auth_required": self._settings.netbird_require_app_auth,
            "app_auth_configured": app_auth_configured,
            "computer_control_enabled": self._settings.netbird_allow_computer_control,
            "security_compliant": security_compliant,
            "reconnect_attempts": self._reconnect_attempts,
            "last_health_check_at": self._last_health_check_at,
            "last_checked_at": self._last_health_check_at,
            "events": list(raw_json.get("events") or [])[-8:],
        }

    async def get_status(
        self, *, refresh: bool = True, record_history: bool = False
    ) -> dict[str, Any]:
        if not refresh and self._last_status is not None:
            return self._last_status
        binary = self.find_netbird_binary()
        parsed_json: dict[str, Any] = {}
        if binary is not None:
            rc, out, err = await self._run_cli(binary, "status", "--json")
            if rc == 0 and out.strip():
                with suppress(json.JSONDecodeError):
                    loaded = json.loads(out)
                    if isinstance(loaded, dict):
                        parsed_json = loaded
            elif err.strip():
                parsed_json = {
                    "daemonStatus": "error",
                    "management": {"connected": False, "error": err.strip()[:240]},
                }
        status = self._parse_status_json(parsed_json, cli_available=(binary is not None))
        self._last_status = status

        connected = bool(status.get("connected"))
        transition_note = ""
        if self._last_connected is True and not connected:
            transition_note = "connection_lost"
            if self._event_bus is not None:
                await self._event_bus.publish(
                    topic="network.netbird_disconnected",
                    source="netbird",
                    payload={
                        "daemon_status": status.get("daemon_status"),
                        "error": status.get("management_error"),
                    },
                )
        elif self._last_connected is False and connected:
            transition_note = "reconnected"
            if self._event_bus is not None:
                await self._event_bus.publish(
                    topic="network.netbird_reconnected",
                    source="netbird",
                    payload={
                        "private_ip": status.get("private_ip"),
                        "hostname": status.get("hostname"),
                    },
                )
        self._last_connected = connected

        if (record_history or transition_note) and self._db is not None:
            with suppress(Exception):
                await self._record_history(status, detail=transition_note)
        return status

    async def _record_history(self, status: dict[str, Any], detail: str = "") -> None:
        if self._db is None:
            return
        await self._db.execute(
            """
            INSERT INTO network_history (
                id, provider, connected, private_ip, hostname,
                peer_count, connected_peers, avg_latency_ms, detail, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"net_{uuid.uuid4().hex[:14]}",
                "netbird",
                1 if status.get("connected") else 0,
                status.get("private_ip"),
                status.get("hostname"),
                int(status.get("peers_total") or 0),
                int(status.get("peers_connected") or 0),
                status.get("avg_latency_ms"),
                detail or str(status.get("daemon_status") or ""),
                datetime.now(UTC).isoformat(),
            ),
        )

    async def list_history(self, limit: int = 30) -> list[dict[str, Any]]:
        if self._db is None:
            return []
        rows = await self._db.fetch_all(
            "SELECT * FROM network_history ORDER BY recorded_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        )
        return [dict(r) for r in rows]

    async def reconnect(self) -> dict[str, Any]:
        """Attempt non-interactive NetBird daemon reconnect (`netbird up`)."""
        binary = self.find_netbird_binary()
        if binary is None:
            return {"attempted": False, "error": "NetBird CLI not found on host."}
        args = ["up"]
        if self._settings.netbird_management_url.strip():
            args.extend(["--management-url", self._settings.netbird_management_url.strip()])
        if self._settings.netbird_setup_key.strip():
            args.extend(["--setup-key", self._settings.netbird_setup_key.strip()])
        self._reconnect_attempts += 1
        rc, out, err = await self._run_cli(binary, *args, timeout_seconds=12.0)
        status = await self.get_status(record_history=True)
        if self._audit is not None:
            await self._audit.record(
                event_type="network.netbird_reconnect",
                subsystem="netbird",
                severity="info" if rc == 0 else "warning",
                summary=f"NetBird reconnect attempt #{self._reconnect_attempts} (rc={rc})",
                details={"connected": status.get("connected"), "stderr": err.strip()[:200]},
            )
        return {
            "attempted": True,
            "return_code": rc,
            "stdout": out.strip()[:400],
            "stderr": err.strip()[:400],
            "status": status,
        }

    async def validate_startup_security(self) -> dict[str, Any]:
        status = await self.get_status(record_history=True)
        self._last_connected = bool(status.get("connected"))
        if self._settings.netbird_enabled and not status.get("app_auth_configured"):
            msg = (
                "NetBird remote access is enabled without JARVIS_API_TOKEN; "
                "remote API/WebSocket requests will fail closed until a token is set."
            )
            logger.warning("netbird.missing_api_token")
            if self._audit is not None:
                with suppress(Exception):
                    await self._audit.record(
                        event_type="security.netbird_missing_token",
                        subsystem="netbird",
                        severity="warning",
                        summary=msg,
                    )
        return status

    async def start_monitor(self) -> None:
        if not self._settings.netbird_enabled:
            return
        if self._monitor_task is not None and not self._monitor_task.done():
            return
        self._stop_event.clear()
        self._monitor_task = asyncio.create_task(
            self._monitor_loop(), name="jarvis-netbird-monitor"
        )

    async def stop_monitor(self) -> None:
        self._stop_event.set()
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._monitor_task
            self._monitor_task = None

    async def _monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                status = await self.get_status()
                if not bool(status.get("connected")) and self._settings.netbird_auto_reconnect:
                    await self.reconnect()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("netbird.monitor_error", error=str(exc))
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._settings.netbird_reconnect_interval_seconds,
                )
