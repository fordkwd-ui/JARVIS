"""Subsystem 3: Hermes Agent integration adapter (official API Server + CLI process adapter)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import structlog
from pydantic import BaseModel, Field

from backend.app.config import Settings
from backend.app.events import EventBus

logger = structlog.get_logger(__name__)


class HermesUnavailableError(RuntimeError):
    """Raised when Hermes Agent is disabled, unconfigured, or unreachable."""


class HermesRunRequest(BaseModel):
    input: str
    session_id: str | None = None
    instructions: str | None = None
    model: str | None = None
    provider: str | None = None
    idempotency_key: str | None = None


class HermesStatus(BaseModel):
    mode: str
    api_base_url: str
    api_key_configured: bool
    api_reachable: bool = False
    api_authenticated: bool = False
    capabilities: dict[str, Any] = Field(default_factory=dict)
    cli_path: str | None = None
    cli_available: bool = False
    cli_version: str | None = None
    active_transport: str = "none"
    detail: str = ""


class HermesAdapter:
    """Integrates with NousResearch Hermes Agent via its supported API Server or CLI.

    Does not import private Hermes Python internals; communicates strictly through:
      1. Hermes HTTP + SSE API Server (gateway/platforms/api_server.py)
      2. Hermes CLI subprocess (`hermes --version`, `hermes chat -q ...`)
    """

    def __init__(
        self,
        settings: Settings,
        event_bus: EventBus,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._event_bus = event_bus
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=settings.hermes_request_timeout_seconds
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._settings.hermes_api_key.strip():
            headers["Authorization"] = f"Bearer {self._settings.hermes_api_key.strip()}"
        return headers

    def resolve_cli_path(self) -> str | None:
        """Locate the installed Hermes CLI executable if present."""
        if self._settings.hermes_cli_path.strip():
            p = Path(self._settings.hermes_cli_path.strip())
            if p.exists():
                return str(p)
        from_path = shutil.which("hermes")
        if from_path:
            return from_path
        default_win = Path.home() / "AppData" / "Local" / "hermes" / "bin" / "hermes.cmd"
        if default_win.exists():
            return str(default_win)
        return None

    async def probe_cli(self) -> tuple[bool, str | None]:
        """Run `hermes --version` to verify the CLI harness is runnable."""
        cli_path = self.resolve_cli_path()
        if not cli_path:
            return False, None
        env = os.environ.copy()
        if self._settings.hermes_home.strip():
            env["HERMES_HOME"] = self._settings.hermes_home.strip()
        try:
            proc = await asyncio.create_subprocess_exec(
                cli_path,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10.0)
            if proc.returncode == 0:
                version = stdout.decode("utf-8", errors="replace").strip() or "unknown"
                return True, version
            logger.debug(
                "hermes.cli_probe_failed", code=proc.returncode, err=stderr.decode(errors="replace")
            )
            return False, None
        except Exception as exc:
            logger.debug("hermes.cli_probe_error", error=str(exc))
            return False, None

    async def get_status(self) -> HermesStatus:
        """Inspect live Hermes API server and CLI availability without fabricating state."""
        mode = self._settings.hermes_integration_mode
        base = self._settings.hermes_api_base_url.rstrip("/")
        key_set = bool(self._settings.hermes_api_key.strip())
        cli_path = self.resolve_cli_path()

        if mode == "disabled":
            return HermesStatus(
                mode=mode,
                api_base_url=base,
                api_key_configured=key_set,
                cli_path=cli_path,
                active_transport="disabled",
                detail="Hermes integration disabled by configuration.",
            )

        api_reachable = False
        api_authenticated = False
        capabilities: dict[str, Any] = {}
        detail_parts: list[str] = []

        if mode in {"auto", "api_server"}:
            try:
                health_resp = await self._http.get(f"{base}/health", timeout=3.0)
                if health_resp.status_code == 200:
                    api_reachable = True
                    if key_set:
                        cap_resp = await self._http.get(
                            f"{base}/v1/capabilities",
                            headers=self._auth_headers(),
                            timeout=4.0,
                        )
                        if cap_resp.status_code == 200:
                            api_authenticated = True
                            capabilities = cap_resp.json()
                        else:
                            detail_parts.append(
                                f"API server capabilities returned HTTP {cap_resp.status_code}"
                            )
                    else:
                        detail_parts.append(
                            "HERMES_API_KEY not configured for authenticated routes"
                        )
            except httpx.HTTPError as exc:
                detail_parts.append(f"API server unreachable at {base}: {exc}")

        cli_available = False
        cli_version: str | None = None
        if mode in {"auto", "cli"} and (not api_authenticated or mode == "cli"):
            cli_available, cli_version = await self.probe_cli()

        active_transport = "none"
        if api_reachable and api_authenticated and mode in {"auto", "api_server"}:
            active_transport = "api_server"
        elif cli_available and mode in {"auto", "cli"}:
            active_transport = "cli"

        return HermesStatus(
            mode=mode,
            api_base_url=base,
            api_key_configured=key_set,
            api_reachable=api_reachable,
            api_authenticated=api_authenticated,
            capabilities=capabilities,
            cli_path=cli_path,
            cli_available=cli_available,
            cli_version=cli_version,
            active_transport=active_transport,
            detail="; ".join(detail_parts) if detail_parts else "OK",
        )

    def _require_api_config(self) -> str:
        if self._settings.hermes_integration_mode in {"disabled", "cli"}:
            raise HermesUnavailableError(
                f"Hermes API server disabled under mode='{self._settings.hermes_integration_mode}'."
            )
        if not self._settings.hermes_api_key.strip():
            raise HermesUnavailableError("HERMES_API_KEY is required for Hermes API Server calls.")
        return self._settings.hermes_api_base_url.rstrip("/")

    async def submit_run(self, request: HermesRunRequest) -> dict[str, Any]:
        """Submit an asynchronous agent run via POST /v1/runs."""
        base = self._require_api_config()
        headers = self._auth_headers()
        if request.idempotency_key:
            headers["Idempotency-Key"] = request.idempotency_key

        payload: dict[str, Any] = {"input": request.input}
        if request.session_id:
            payload["session_id"] = request.session_id
        if request.instructions:
            payload["instructions"] = request.instructions
        if request.model:
            payload["model"] = request.model
        if request.provider:
            payload["provider"] = request.provider

        try:
            resp = await self._http.post(f"{base}/v1/runs", headers=headers, json=payload)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise HermesUnavailableError(f"Hermes POST /v1/runs failed: {exc}") from exc

        data = resp.json()
        await self._event_bus.publish(
            topic="hermes.run_submitted",
            source="hermes_adapter",
            payload={"run_id": data.get("run_id"), "status": data.get("status")},
        )
        return data

    async def get_run(self, run_id: str) -> dict[str, Any]:
        """Fetch run state via GET /v1/runs/{run_id}."""
        base = self._require_api_config()
        try:
            resp = await self._http.get(f"{base}/v1/runs/{run_id}", headers=self._auth_headers())
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            raise HermesUnavailableError(f"Hermes GET /v1/runs/{run_id} failed: {exc}") from exc

    async def stop_run(self, run_id: str) -> dict[str, Any]:
        """Interrupt a running Hermes turn via POST /v1/runs/{run_id}/stop."""
        base = self._require_api_config()
        try:
            resp = await self._http.post(
                f"{base}/v1/runs/{run_id}/stop", headers=self._auth_headers()
            )
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            raise HermesUnavailableError(
                f"Hermes POST /v1/runs/{run_id}/stop failed: {exc}"
            ) from exc

    async def resolve_run_approval(self, run_id: str, choice: str) -> dict[str, Any]:
        """Resolve a pending approval via POST /v1/runs/{run_id}/approval."""
        base = self._require_api_config()
        try:
            resp = await self._http.post(
                f"{base}/v1/runs/{run_id}/approval",
                headers=self._auth_headers(),
                json={"choice": choice},
            )
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            raise HermesUnavailableError(
                f"Hermes POST /v1/runs/{run_id}/approval failed: {exc}"
            ) from exc

    async def list_toolsets(self) -> list[dict[str, Any]]:
        """Discover Hermes toolsets via GET /v1/toolsets."""
        base = self._require_api_config()
        try:
            resp = await self._http.get(f"{base}/v1/toolsets", headers=self._auth_headers())
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            raise HermesUnavailableError(f"Hermes GET /v1/toolsets failed: {exc}") from exc

    async def list_skills(self) -> list[dict[str, Any]]:
        """Discover Hermes skills via GET /v1/skills."""
        base = self._require_api_config()
        try:
            resp = await self._http.get(f"{base}/v1/skills", headers=self._auth_headers())
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            raise HermesUnavailableError(f"Hermes GET /v1/skills failed: {exc}") from exc

    async def stream_run_events(self, run_id: str) -> AsyncIterator[dict[str, Any]]:
        """Stream SSE events from GET /v1/runs/{run_id}/events, skipping keepalive comments."""
        base = self._require_api_config()
        event_name = "message"
        data_lines: list[str] = []

        async with self._http.stream(
            "GET", f"{base}/v1/runs/{run_id}/events", headers=self._auth_headers()
        ) as resp:
            resp.raise_for_status()
            async for raw_line in resp.aiter_lines():
                line = raw_line.rstrip("\r")
                if line.startswith(":"):
                    continue
                if line == "":
                    if data_lines:
                        raw_data = "\n".join(data_lines)
                        try:
                            parsed = json.loads(raw_data)
                        except json.JSONDecodeError:
                            parsed = {"raw": raw_data}
                        yield {"event": event_name, "data": parsed}
                        event_name = "message"
                        data_lines.clear()
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())

    async def run_cli_query(
        self,
        prompt: str,
        *,
        model: str | None = None,
        provider: str | None = None,
        timeout_seconds: float | None = None,
    ) -> str:
        """Execute a single-turn query via `hermes chat -q <prompt>`."""
        if self._settings.hermes_integration_mode == "disabled":
            raise HermesUnavailableError("Hermes integration is disabled.")
        cli_path = self.resolve_cli_path()
        if not cli_path:
            raise HermesUnavailableError("Hermes CLI executable not found.")

        args = [cli_path, "chat", "-q", prompt]
        if model:
            args.extend(["-m", model])
        if provider:
            args.extend(["--provider", provider])

        env = os.environ.copy()
        if self._settings.hermes_home.strip():
            env["HERMES_HOME"] = self._settings.hermes_home.strip()

        timeout = timeout_seconds or self._settings.hermes_request_timeout_seconds
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise HermesUnavailableError(f"Hermes CLI timed out after {timeout}s.") from exc

        if proc.returncode != 0:
            err_text = stderr.decode("utf-8", errors="replace").strip()
            raise HermesUnavailableError(
                f"Hermes CLI exited with code {proc.returncode}: {err_text}"
            )
        return stdout.decode("utf-8", errors="replace").strip()
