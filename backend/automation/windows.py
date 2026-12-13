"""Subsystem 9: Unified Windows Computer-Control Subsystem & Typed Tool Registration."""

from __future__ import annotations

import asyncio
import ctypes
import platform
import re
import shutil
from ctypes import wintypes
from pathlib import Path
from typing import Any, Literal

import psutil
from pydantic import BaseModel, Field

from backend.app.config import Settings
from backend.automation.windows_desktop import WindowsDesktopManager
from backend.automation.windows_files import WindowsFileManager
from backend.automation.windows_system import WindowsSystemManager
from backend.core.permissions import PermissionEngine, RiskLevel
from backend.core.tools import (
    EmptyInput,
    GenericToolOutput,
    SideEffectClass,
    ToolContext,
    ToolDefinition,
    ToolRegistry,
    VerificationOutcome,
)


class ActiveWindowInfo(BaseModel):
    supported: bool
    title: str | None = None
    pid: int | None = None
    process_name: str | None = None
    detail: str = ""


class LaunchAppInput(BaseModel):
    executable: str = Field(min_length=1)
    arguments: list[str] = Field(default_factory=list)


class LaunchAppOutput(BaseModel):
    executable: str
    pid: int
    launched: bool


class ClipboardOutput(BaseModel):
    length: int
    text: str


class FindAppsInput(BaseModel):
    name_filter: str = ""


class WindowTargetInput(BaseModel):
    title_contains: str | None = None
    pid: int | None = None


class WindowStateInput(BaseModel):
    action: Literal["minimize", "maximize", "restore"]
    title_contains: str | None = None
    pid: int | None = None


class UIInspectInput(BaseModel):
    window_title: str = Field(min_length=1)
    control_type: str | None = None
    max_elements: int = Field(default=40, ge=1, le=200)


class UIClickInput(BaseModel):
    window_title: str = Field(min_length=1)
    element_name: str | None = None
    automation_id: str | None = None
    control_type: str | None = None
    fallback_x: int | None = None
    fallback_y: int | None = None


class UIEnterTextInput(BaseModel):
    window_title: str = Field(min_length=1)
    text: str
    element_name: str | None = None
    automation_id: str | None = None


class UIMenuInput(BaseModel):
    window_title: str = Field(min_length=1)
    menu_path: str = Field(min_length=1)


class ScreenshotInput(BaseModel):
    output_path: str | None = None
    window_title: str | None = None


class FileSearchInput(BaseModel):
    directory: str = "."
    pattern: str = "*"
    recursive: bool = True
    limit: int = Field(default=100, ge=1, le=500)


class DocumentReadInput(BaseModel):
    path: str = Field(min_length=1)
    max_chars: int = Field(default=12000, ge=100, le=100000)


class FileCreateInput(BaseModel):
    path: str = Field(min_length=1)
    is_dir: bool = False
    content: str = ""
    overwrite: bool = False


class FileRenameInput(BaseModel):
    src_path: str = Field(min_length=1)
    dst_path: str = Field(min_length=1)


class FileCopyMoveInput(BaseModel):
    src_path: str = Field(min_length=1)
    dst_path: str = Field(min_length=1)
    overwrite: bool = False


class NetworkCheckInput(BaseModel):
    host: str = "1.1.1.1"
    port: int = Field(default=443, ge=1, le=65535)
    timeout_seconds: float = Field(default=3.0, ge=0.5, le=15.0)


class ServiceStatusInput(BaseModel):
    service_name: str = Field(min_length=1)


class VolumeSetInput(BaseModel):
    volume_percent: int | None = Field(default=None, ge=0, le=100)
    mute: bool | None = None


class BrightnessSetInput(BaseModel):
    brightness_percent: int = Field(ge=0, le=100)


class WindowsAutomation:
    """Facade composing Windows desktop/UIA, safe file management, and system control."""

    def __init__(self, settings: Settings, permissions: PermissionEngine) -> None:
        self._settings = settings
        self._permissions = permissions
        self._is_windows = platform.system().lower() == "windows"
        self.desktop = WindowsDesktopManager(settings, permissions)
        self.files = WindowsFileManager(permissions)
        self.system = WindowsSystemManager(settings, permissions)

    @property
    def enabled(self) -> bool:
        return self._settings.jarvis_enable_windows_automation and self._is_windows

    def get_status(self) -> dict[str, Any]:
        desktop_ok, desktop_detail = self.desktop.check_interactive_desktop()
        return {
            "enabled": self._settings.jarvis_enable_windows_automation,
            "platform_supported": self._is_windows,
            "active": self.enabled,
            "interactive_desktop_available": desktop_ok,
            "interactive_desktop_detail": desktop_detail,
            "schtasks_available": bool(shutil.which("schtasks")) if self._is_windows else False,
            "allowed_apps_count": len(self._settings.allowed_apps),
            "allowed_services_count": len(self._settings.allowed_services),
        }

    def get_active_window(self) -> ActiveWindowInfo:
        """Inspect the foreground window title and owning process via Win32 user32 API."""
        if not self.enabled:
            return ActiveWindowInfo(
                supported=False,
                detail="Windows automation disabled or non-Windows host.",
            )
        ok, reason = self.desktop.check_interactive_desktop()
        if not ok:
            return ActiveWindowInfo(supported=False, detail=reason)

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ActiveWindowInfo(supported=True, title="", detail="No foreground window.")

        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name: str | None = None
        if pid.value:
            try:
                proc_name = psutil.Process(pid.value).name()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                proc_name = None

        return ActiveWindowInfo(
            supported=True,
            title=buf.value,
            pid=int(pid.value) if pid.value else None,
            process_name=proc_name,
        )

    async def read_clipboard(self) -> str:
        """Read current Windows clipboard text via fixed PowerShell Get-Clipboard."""
        if not self.enabled:
            raise RuntimeError("Windows automation is disabled or unavailable.")
        self.desktop.require_interactive_desktop()
        proc = await asyncio.create_subprocess_exec(
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-Clipboard -Raw",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        if proc.returncode != 0:
            raise RuntimeError(
                stderr.decode("utf-8", errors="replace").strip() or "Clipboard read failed."
            )
        return stdout.decode("utf-8", errors="replace")

    async def launch_application(
        self, executable: str, arguments: list[str] | None = None
    ) -> dict[str, Any]:
        return await self.desktop.launch_application(executable, arguments)

    async def query_scheduled_task(self, task_name: str = "JARVIS_Backend") -> dict[str, Any]:
        """Query Windows Task Scheduler status for a named task via `schtasks`."""
        if not re.fullmatch(r"[A-Za-z0-9_\\/-]{1,120}", task_name.strip()):
            raise ValueError("Invalid scheduled task name characters.")
        if not self._is_windows:
            return {"supported": False, "exists": False}
        proc = await asyncio.create_subprocess_exec(
            "schtasks",
            "/Query",
            "/TN",
            task_name,
            "/FO",
            "LIST",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        if proc.returncode != 0:
            return {
                "supported": True,
                "exists": False,
                "task_name": task_name,
                "detail": stderr.decode("utf-8", errors="replace").strip(),
            }
        return {
            "supported": True,
            "exists": True,
            "task_name": task_name,
            "raw_output": stdout.decode("utf-8", errors="replace").strip(),
        }


def register_windows_tools(registry: ToolRegistry, windows: WindowsAutomation) -> None:
    """Register all Windows application, file, system, and UIA desktop tools."""

    async def verify_file_exists(
        path_str: str, expect_dir: bool | None = None
    ) -> VerificationOutcome:
        exists = await windows.files.verify_path_exists(path_str, expect_dir=expect_dir)
        size = await asyncio.to_thread(
            lambda: Path(path_str).stat().st_size if Path(path_str).is_file() else 0
        )
        return VerificationOutcome(
            verified=exists,
            method="filesystem_verification",
            evidence=f"path={path_str}, exists={exists}, size_bytes={size}",
        )

    # --- Application & Window Management ---
    async def handle_active_window(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        return windows.get_active_window().model_dump()

    async def handle_find_apps(args: FindAppsInput, _ctx: ToolContext) -> dict[str, Any]:
        items = await asyncio.to_thread(windows.desktop.find_running_apps, args.name_filter)
        return {"count": len(items), "windows": items}

    async def handle_launch_app(args: LaunchAppInput, _ctx: ToolContext) -> dict[str, Any]:
        return await windows.launch_application(args.executable, args.arguments)

    async def verify_launch_app(
        _args: LaunchAppInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        pid = int(output.get("pid") or 0)
        alive = pid > 0 and psutil.pid_exists(pid)
        return VerificationOutcome(
            verified=bool(output.get("launched")) and pid > 0,
            method="process_pid_check",
            evidence=f"launched={output.get('launched')}, pid={pid}, pid_exists={alive}",
        )

    async def handle_switch_window(args: WindowTargetInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.desktop.switch_window,
            title_contains=args.title_contains,
            pid=args.pid,
        )

    async def handle_window_state(args: WindowStateInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.desktop.set_window_state,
            args.action,
            title_contains=args.title_contains,
            pid=args.pid,
        )

    async def handle_close_app(args: WindowTargetInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.desktop.close_application,
            title_contains=args.title_contains,
            pid=args.pid,
        )

    async def handle_clipboard_read(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        text = await windows.read_clipboard()
        return {"length": len(text), "text": text[:4000]}

    # --- Desktop UI Automation & Screenshots ---
    async def handle_inspect_ui(args: UIInspectInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.desktop.inspect_ui_elements,
            args.window_title,
            control_type=args.control_type,
            max_elements=args.max_elements,
        )

    async def handle_click_ui(args: UIClickInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.desktop.click_ui_element,
            args.window_title,
            element_name=args.element_name,
            automation_id=args.automation_id,
            control_type=args.control_type,
            fallback_x=args.fallback_x,
            fallback_y=args.fallback_y,
        )

    async def handle_enter_text(args: UIEnterTextInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.desktop.enter_text,
            args.window_title,
            args.text,
            element_name=args.element_name,
            automation_id=args.automation_id,
        )

    async def handle_navigate_menu(args: UIMenuInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.desktop.navigate_menu, args.window_title, args.menu_path
        )

    async def handle_screenshot(args: ScreenshotInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.desktop.capture_screenshot,
            output_path=args.output_path,
            window_title=args.window_title,
        )

    async def verify_screenshot(
        _args: ScreenshotInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        return await verify_file_exists(str(output["path"]), expect_dir=False)

    # --- Safe File Management ---
    async def handle_file_search(args: FileSearchInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.files.search_files,
            args.directory,
            args.pattern,
            recursive=args.recursive,
            limit=args.limit,
        )

    async def handle_read_document(args: DocumentReadInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.files.read_document, args.path, max_chars=args.max_chars
        )

    async def handle_file_create(args: FileCreateInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.files.create_file_or_folder,
            args.path,
            is_dir=args.is_dir,
            content=args.content,
            overwrite=args.overwrite,
        )

    async def verify_file_create(
        args: FileCreateInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        return await verify_file_exists(str(output["path"]), expect_dir=args.is_dir)

    async def handle_file_rename(args: FileRenameInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(windows.files.rename_path, args.src_path, args.dst_path)

    async def verify_file_rename(
        _args: FileRenameInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        return await verify_file_exists(str(output["dst_path"]))

    async def handle_file_copy(args: FileCopyMoveInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.files.copy_or_move,
            args.src_path,
            args.dst_path,
            move=False,
            overwrite=args.overwrite,
        )

    async def handle_file_move(args: FileCopyMoveInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.files.copy_or_move,
            args.src_path,
            args.dst_path,
            move=True,
            overwrite=args.overwrite,
        )

    async def verify_copy_move(
        _args: FileCopyMoveInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        return await verify_file_exists(str(output["dst_path"]))

    # --- System & Hardware Management ---
    async def handle_sys_metrics(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(windows.system.get_system_metrics)

    async def handle_net_check(args: NetworkCheckInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.system.check_network_connectivity,
            host=args.host,
            port=args.port,
            timeout_seconds=args.timeout_seconds,
        )

    async def handle_service_status(args: ServiceStatusInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(windows.system.get_service_status, args.service_name)

    async def handle_volume_get(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(windows.system.get_audio_volume)

    async def handle_volume_set(args: VolumeSetInput, _ctx: ToolContext) -> dict[str, Any]:
        return await asyncio.to_thread(
            windows.system.set_audio_volume,
            volume_percent=args.volume_percent,
            mute=args.mute,
        )

    async def handle_display_get(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        return await windows.system.get_display_settings()

    async def handle_brightness_set(args: BrightnessSetInput, _ctx: ToolContext) -> dict[str, Any]:
        return await windows.system.set_display_brightness(args.brightness_percent)

    tools_to_register: tuple[ToolDefinition, ...] = (
        ToolDefinition(
            name="windows.active_window",
            description="Inspect the currently focused Windows desktop window and process.",
            category="windows",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            output_model=ActiveWindowInfo,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            verification_method="win32_foreground_window_check",
            handler=handle_active_window,
        ),
        ToolDefinition(
            name="windows.find_apps",
            description="Find visible running desktop applications and windows.",
            category="windows",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=FindAppsInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_find_apps,
        ),
        ToolDefinition(
            name="windows.launch_app",
            description="Launch an allowlisted Windows application executable (requires approval).",
            category="windows",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=LaunchAppInput,
            output_model=LaunchAppOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            verification_method="process_pid_check",
            verifier=verify_launch_app,
            handler=handle_launch_app,
        ),
        ToolDefinition(
            name="windows.switch_window",
            description="Restore and focus a running Windows application window.",
            category="windows",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=WindowTargetInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.IDEMPOTENT_WRITE,
            handler=handle_switch_window,
        ),
        ToolDefinition(
            name="windows.window_state",
            description="Minimize, maximize, or restore a running Windows application window.",
            category="windows",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=WindowStateInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.IDEMPOTENT_WRITE,
            handler=handle_window_state,
        ),
        ToolDefinition(
            name="windows.close_app",
            description=(
                "Gracefully close an allowlisted Windows application via WM_CLOSE "
                "(requires approval)."
            ),
            category="windows",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=WindowTargetInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handler=handle_close_app,
        ),
        ToolDefinition(
            name="windows.clipboard_read",
            description="Read current plain-text content from the Windows clipboard.",
            category="windows",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=True,
            input_model=EmptyInput,
            output_model=ClipboardOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_clipboard_read,
        ),
        ToolDefinition(
            name="windows.inspect_ui",
            description="Inspect accessible UI Automation controls of a desktop window.",
            category="windows_ui",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=UIInspectInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_inspect_ui,
        ),
        ToolDefinition(
            name="windows.click_ui",
            description=(
                "Click a UI control via Windows UI Automation "
                "(PyAutoGUI fallback only if specified)."
            ),
            category="windows_ui",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=UIClickInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handler=handle_click_ui,
        ),
        ToolDefinition(
            name="windows.enter_text",
            description="Enter text into an allowlisted desktop application via UI Automation.",
            category="windows_ui",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=UIEnterTextInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handler=handle_enter_text,
        ),
        ToolDefinition(
            name="windows.navigate_menu",
            description="Navigate an allowlisted desktop application menu via UI Automation.",
            category="windows_ui",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=UIMenuInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handler=handle_navigate_menu,
        ),
        ToolDefinition(
            name="windows.screenshot",
            description=(
                "Capture a PNG screenshot of the active desktop or window into an allowed folder."
            ),
            category="windows_ui",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=ScreenshotInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.IDEMPOTENT_WRITE,
            verification_method="filesystem_verification",
            verifier=verify_screenshot,
            handler=handle_screenshot,
        ),
        ToolDefinition(
            name="fs.search",
            description="Search permitted directories using a glob pattern.",
            category="filesystem",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=FileSearchInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_file_search,
        ),
        ToolDefinition(
            name="fs.read_document",
            description=(
                "Read supported text, config, code, or .docx documents inside permitted folders."
            ),
            category="filesystem",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=DocumentReadInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_read_document,
        ),
        ToolDefinition(
            name="fs.create",
            description="Create a new file or folder inside permitted write directories.",
            category="filesystem",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=FileCreateInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.IDEMPOTENT_WRITE,
            verification_method="filesystem_verification",
            verifier=verify_file_create,
            handler=handle_file_create,
        ),
        ToolDefinition(
            name="fs.rename",
            description=(
                "Rename or reorganize a file/folder inside permitted write directories "
                "(requires approval)."
            ),
            category="filesystem",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=FileRenameInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            verification_method="filesystem_verification",
            verifier=verify_file_rename,
            handler=handle_file_rename,
        ),
        ToolDefinition(
            name="fs.copy",
            description="Copy a file or folder inside permitted directories.",
            category="filesystem",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=FileCopyMoveInput,
            output_model=GenericToolOutput,
            timeout_seconds=20.0,
            side_effect=SideEffectClass.IDEMPOTENT_WRITE,
            verification_method="filesystem_verification",
            verifier=verify_copy_move,
            handler=handle_file_copy,
        ),
        ToolDefinition(
            name="fs.move",
            description="Move a file or folder inside permitted directories (requires approval).",
            category="filesystem",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=FileCopyMoveInput,
            output_model=GenericToolOutput,
            timeout_seconds=20.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            verification_method="filesystem_verification",
            verifier=verify_copy_move,
            handler=handle_file_move,
        ),
        ToolDefinition(
            name="windows.system_metrics",
            description="Report CPU, RAM, disk, network I/O counters, and system uptime.",
            category="windows_system",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_sys_metrics,
        ),
        ToolDefinition(
            name="windows.network_check",
            description="Inspect network interfaces and test TCP connectivity to a target host.",
            category="windows_system",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=NetworkCheckInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_net_check,
        ),
        ToolDefinition(
            name="windows.service_status",
            description="Inspect availability and state of an allowlisted Windows service.",
            category="windows_system",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=ServiceStatusInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_service_status,
        ),
        ToolDefinition(
            name="windows.volume_get",
            description="Read current Windows master speaker volume and mute state.",
            category="windows_system",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_volume_get,
        ),
        ToolDefinition(
            name="windows.volume_set",
            description="Adjust Windows master speaker volume or mute state (requires approval).",
            category="windows_system",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=VolumeSetInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handler=handle_volume_set,
        ),
        ToolDefinition(
            name="windows.display_get",
            description=(
                "Inspect current Windows display resolution, refresh rate, and brightness."
            ),
            category="windows_system",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_display_get,
        ),
        ToolDefinition(
            name="windows.brightness_set",
            description="Adjust supported internal display brightness via WMI (requires approval).",
            category="windows_system",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=BrightnessSetInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handler=handle_brightness_set,
        ),
    )

    for definition in tools_to_register:
        registry.register(definition)
