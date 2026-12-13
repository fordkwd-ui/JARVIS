"""Windows system monitoring, network connectivity, allowlisted services, volume, and display."""

from __future__ import annotations

import asyncio
import ctypes
import platform
import socket
import time
from datetime import UTC, datetime
from typing import Any

import psutil

from backend.app.config import Settings
from backend.core.permissions import PermissionEngine


class _DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", ctypes.c_uint16),
        ("dmDriverVersion", ctypes.c_uint16),
        ("dmSize", ctypes.c_uint16),
        ("dmDriverExtra", ctypes.c_uint16),
        ("dmFields", ctypes.c_uint32),
        ("dmPositionX", ctypes.c_long),
        ("dmPositionY", ctypes.c_long),
        ("dmDisplayOrientation", ctypes.c_uint32),
        ("dmDisplayFixedOutput", ctypes.c_uint32),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", ctypes.c_wchar * 32),
        ("dmLogPixels", ctypes.c_uint16),
        ("dmBitsPerPel", ctypes.c_uint32),
        ("dmPelsWidth", ctypes.c_uint32),
        ("dmPelsHeight", ctypes.c_uint32),
        ("dmDisplayFlags", ctypes.c_uint32),
        ("dmDisplayFrequency", ctypes.c_uint32),
        ("dmICMMethod", ctypes.c_uint32),
        ("dmICMIntent", ctypes.c_uint32),
        ("dmMediaType", ctypes.c_uint32),
        ("dmDitherType", ctypes.c_uint32),
        ("dmReserved1", ctypes.c_uint32),
        ("dmReserved2", ctypes.c_uint32),
        ("dmPanningWidth", ctypes.c_uint32),
        ("dmPanningHeight", ctypes.c_uint32),
    ]


class WindowsSystemManager:
    """Hardware/network/service inspection and Core Audio / display controls."""

    def __init__(self, settings: Settings, permissions: PermissionEngine) -> None:
        self._settings = settings
        self._permissions = permissions
        self._is_windows = platform.system().lower() == "windows"

    def get_system_metrics(self) -> dict[str, Any]:
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(str(self._settings.jarvis_workspace_root.resolve()))
        net = psutil.net_io_counters()
        boot_ts = psutil.boot_time()
        uptime_seconds = max(0.0, round(time.time() - boot_ts, 2))
        return {
            "cpu_percent": float(psutil.cpu_percent(interval=None)),
            "cpu_count_logical": psutil.cpu_count(logical=True) or 1,
            "memory_total_mb": round(vm.total / (1024 * 1024), 2),
            "memory_available_mb": round(vm.available / (1024 * 1024), 2),
            "memory_percent": float(vm.percent),
            "disk_total_gb": round(disk.total / (1024 * 1024 * 1024), 2),
            "disk_free_gb": round(disk.free / (1024 * 1024 * 1024), 2),
            "disk_percent": float(disk.percent),
            "net_bytes_sent": int(net.bytes_sent),
            "net_bytes_recv": int(net.bytes_recv),
            "net_packets_sent": int(net.packets_sent),
            "net_packets_recv": int(net.packets_recv),
            "uptime_seconds": uptime_seconds,
            "boot_time_utc": datetime.fromtimestamp(boot_ts, tz=UTC).isoformat(),
        }

    def check_network_connectivity(
        self, *, host: str = "1.1.1.1", port: int = 443, timeout_seconds: float = 3.0
    ) -> dict[str, Any]:
        if_stats = {
            name: {"is_up": bool(st.isup), "speed_mbps": int(st.speed)}
            for name, st in psutil.net_if_stats().items()
        }
        started = time.perf_counter()
        reachable = False
        error: str | None = None
        try:
            with socket.create_connection((host, port), timeout=timeout_seconds):
                reachable = True
        except OSError as exc:
            error = str(exc)

        return {
            "host": host,
            "port": port,
            "reachable": reachable,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "interfaces": if_stats,
            "error": error,
        }

    def get_service_status(self, service_name: str) -> dict[str, Any]:
        if not self._is_windows:
            raise RuntimeError("Windows service inspection is only supported on Windows.")
        validated = self._permissions.validate_allowed_service(service_name)
        svc = psutil.win_service_get(validated)
        info = svc.as_dict()
        return {
            "name": info.get("name"),
            "display_name": info.get("display_name"),
            "status": info.get("status"),
            "start_type": info.get("start_type"),
            "pid": info.get("pid"),
        }

    def get_audio_volume(self) -> dict[str, Any]:
        if not self._is_windows:
            raise RuntimeError("Windows Core Audio control is only supported on Windows.")
        import comtypes  # type: ignore[import-untyped]
        from pycaw.pycaw import AudioUtilities  # type: ignore[import-untyped]

        comtypes.CoInitialize()
        try:
            dev = AudioUtilities.GetSpeakers()
            ep = dev.EndpointVolume
            scalar = float(ep.GetMasterVolumeLevelScalar())
            muted = bool(ep.GetMute())
            return {
                "device_name": str(getattr(dev, "FriendlyName", "Default Speakers")),
                "volume_percent": round(scalar * 100.0, 1),
                "muted": muted,
            }
        finally:
            comtypes.CoUninitialize()

    def set_audio_volume(
        self, *, volume_percent: int | None = None, mute: bool | None = None
    ) -> dict[str, Any]:
        if not self._is_windows:
            raise RuntimeError("Windows Core Audio control is only supported on Windows.")
        import comtypes  # type: ignore[import-untyped]
        from pycaw.pycaw import AudioUtilities  # type: ignore[import-untyped]

        comtypes.CoInitialize()
        try:
            dev = AudioUtilities.GetSpeakers()
            ep = dev.EndpointVolume
            if volume_percent is not None:
                scalar = max(0.0, min(1.0, volume_percent / 100.0))
                ep.SetMasterVolumeLevelScalar(scalar, None)
            if mute is not None:
                ep.SetMute(1 if mute else 0, None)
            return {
                "device_name": str(getattr(dev, "FriendlyName", "Default Speakers")),
                "volume_percent": round(float(ep.GetMasterVolumeLevelScalar()) * 100.0, 1),
                "muted": bool(ep.GetMute()),
            }
        finally:
            comtypes.CoUninitialize()

    async def get_display_settings(self) -> dict[str, Any]:
        if not self._is_windows:
            raise RuntimeError("Windows display settings are only supported on Windows.")
        dm = _DEVMODEW()
        dm.dmSize = ctypes.sizeof(_DEVMODEW)
        ok = bool(ctypes.windll.user32.EnumDisplaySettingsW(None, -1, ctypes.byref(dm)))
        if not ok:
            raise RuntimeError("Failed to query Win32 EnumDisplaySettingsW.")

        brightness: int | None = None
        brightness_supported = False
        # Approved fixed read-only PowerShell CIM query for laptop/internal display brightness
        ps_query = (
            "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness "
            "-ErrorAction SilentlyContinue | Select-Object -First 1 "
            "-ExpandProperty CurrentBrightness)"
        )
        proc = await asyncio.create_subprocess_exec(
            "powershell",
            "-NoProfile",
            "-Command",
            ps_query,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        raw = stdout.decode("utf-8", errors="replace").strip()
        if raw.isdigit():
            brightness = int(raw)
            brightness_supported = True

        return {
            "width": int(dm.dmPelsWidth),
            "height": int(dm.dmPelsHeight),
            "bits_per_pixel": int(dm.dmBitsPerPel),
            "refresh_hz": int(dm.dmDisplayFrequency),
            "brightness_supported": brightness_supported,
            "brightness_percent": brightness,
        }

    async def set_display_brightness(self, brightness_percent: int) -> dict[str, Any]:
        if not self._is_windows:
            raise RuntimeError("Windows display brightness is only supported on Windows.")
        clamped = max(0, min(100, int(brightness_percent)))
        # Fixed parameterized PowerShell CIM invocation (no user string interpolation)
        ps_script = (
            "$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods "
            "-ErrorAction Stop | Select-Object -First 1; "
            "Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness "
            f"-Arguments @{{Timeout=1;Brightness={clamped}}} | Out-Null"
        )
        proc = await asyncio.create_subprocess_exec(
            "powershell",
            "-NoProfile",
            "-Command",
            ps_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        if proc.returncode != 0:
            raise RuntimeError(
                stderr.decode("utf-8", errors="replace").strip()
                or "Display brightness control unsupported on this monitor."
            )
        return {"brightness_percent": clamped, "updated": True}
