"""Windows desktop lock detection, app/window control, UI Automation, and screenshots."""

from __future__ import annotations

import asyncio
import ctypes
import platform
import shutil
import subprocess
from ctypes import wintypes
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psutil

from backend.app.config import Settings
from backend.core.permissions import PermissionEngine, PolicyViolationError

_WM_CLOSE = 0x0010
_SW_MINIMIZE = 6
_SW_MAXIMIZE = 3
_SW_RESTORE = 9
_DESKTOP_SWITCHDESKTOP = 0x0100
_UOI_NAME = 2


class DesktopUnavailableError(RuntimeError):
    """Raised when the Windows desktop is locked, secure (UAC), or non-interactive."""


class WindowsDesktopManager:
    """App/window control, pywinauto UIA automation, PyAutoGUI fallback, and screenshots."""

    def __init__(self, settings: Settings, permissions: PermissionEngine) -> None:
        self._settings = settings
        self._permissions = permissions
        self._is_windows = platform.system().lower() == "windows"

    @property
    def enabled(self) -> bool:
        return self._settings.jarvis_enable_windows_automation and self._is_windows

    def check_interactive_desktop(self) -> tuple[bool, str]:
        """Verify an unlocked interactive Windows desktop ('Default') is accessible."""
        if not self._is_windows:
            return False, "Non-Windows platform."
        if not self._settings.jarvis_enable_windows_automation:
            return False, "Windows automation disabled in settings."

        user32 = ctypes.windll.user32
        hdesk = user32.OpenInputDesktop(0, False, _DESKTOP_SWITCHDESKTOP)
        if not hdesk:
            return False, "Interactive Windows desktop is locked or inaccessible."
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = ctypes.c_uint(0)
            ok = user32.GetUserObjectInformationW(hdesk, _UOI_NAME, buf, 512, ctypes.byref(needed))
            if not ok:
                return False, "Unable to query active Windows desktop object."
            name = buf.value.strip()
            if name.lower() != "default":
                return False, f"Interactive desktop unavailable (active desktop: '{name}')."
            return True, "Default"
        finally:
            user32.CloseDesktop(hdesk)

    def require_interactive_desktop(self) -> None:
        ok, reason = self.check_interactive_desktop()
        if not ok:
            raise DesktopUnavailableError(reason)

    def _enumerate_windows(self) -> list[dict[str, Any]]:
        if not self._is_windows:
            return []
        user32 = ctypes.windll.user32
        results: list[dict[str, Any]] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _callback(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proc_name: str | None = None
            if pid.value:
                try:
                    proc_name = psutil.Process(pid.value).name()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    proc_name = None
            results.append(
                {
                    "hwnd": int(hwnd),
                    "title": title,
                    "pid": int(pid.value) if pid.value else None,
                    "process_name": proc_name,
                }
            )
            return True

        user32.EnumWindows(_callback, 0)
        return results

    def find_running_apps(self, name_filter: str = "") -> list[dict[str, Any]]:
        self.require_interactive_desktop()
        windows = self._enumerate_windows()
        needle = name_filter.strip().lower()
        if not needle:
            return windows
        return [
            w
            for w in windows
            if needle in w["title"].lower()
            or (w["process_name"] and needle in w["process_name"].lower())
        ]

    def _find_target_window(
        self, *, title_contains: str | None = None, pid: int | None = None
    ) -> dict[str, Any]:
        self.require_interactive_desktop()
        windows = self._enumerate_windows()
        for w in windows:
            if pid is not None and w["pid"] != pid:
                continue
            if title_contains and title_contains.lower() not in w["title"].lower():
                continue
            return w
        raise LookupError(
            f"No visible window matched title_contains={title_contains!r}, pid={pid!r}."
        )

    def _assert_window_process_allowed(self, window: dict[str, Any]) -> None:
        proc_name = str(window.get("process_name") or "").lower()
        if not proc_name or proc_name not in self._settings.allowed_apps:
            raise PolicyViolationError(
                f"Target window process '{proc_name or 'unknown'}' is not in JARVIS_ALLOWED_APPS."
            )

    def switch_window(
        self, *, title_contains: str | None = None, pid: int | None = None
    ) -> dict[str, Any]:
        target = self._find_target_window(title_contains=title_contains, pid=pid)
        user32 = ctypes.windll.user32
        hwnd = target["hwnd"]
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, _SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        return {"switched": True, "window": target}

    def set_window_state(
        self, action: str, *, title_contains: str | None = None, pid: int | None = None
    ) -> dict[str, Any]:
        target = self._find_target_window(title_contains=title_contains, pid=pid)
        action_map = {
            "minimize": _SW_MINIMIZE,
            "maximize": _SW_MAXIMIZE,
            "restore": _SW_RESTORE,
        }
        cmd = action_map.get(action.strip().lower())
        if cmd is None:
            raise ValueError(f"Unsupported window state action '{action}'.")
        user32 = ctypes.windll.user32
        user32.ShowWindow(target["hwnd"], cmd)
        return {"action": action.lower(), "window": target}

    def close_application(
        self, *, title_contains: str | None = None, pid: int | None = None
    ) -> dict[str, Any]:
        target = self._find_target_window(title_contains=title_contains, pid=pid)
        self._assert_window_process_allowed(target)
        user32 = ctypes.windll.user32
        posted = bool(user32.PostMessageW(target["hwnd"], _WM_CLOSE, 0, 0))
        return {"close_posted": posted, "window": target}

    async def launch_application(
        self, executable: str, arguments: list[str] | None = None
    ) -> dict[str, Any]:
        if not self.enabled:
            raise DesktopUnavailableError("Windows automation is disabled.")
        self._permissions.validate_allowed_app(executable, arguments)
        resolved = shutil.which(executable) or executable
        self._permissions._assert_not_protected_path(Path(resolved))
        proc = await asyncio.create_subprocess_exec(
            resolved,
            *(arguments or []),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
        )
        return {"executable": resolved, "pid": proc.pid, "launched": True}

    def _connect_uia_window(self, title_contains: str, *, require_allowed: bool = True) -> Any:
        target = self._find_target_window(title_contains=title_contains)
        if require_allowed:
            self._assert_window_process_allowed(target)

        from pywinauto import Desktop  # type: ignore[import-untyped]

        desktop = Desktop(backend="uia")
        win = desktop.window(handle=target["hwnd"])
        win.wait("exists", timeout=5.0)
        return win, target

    def inspect_ui_elements(
        self, window_title: str, *, control_type: str | None = None, max_elements: int = 40
    ) -> dict[str, Any]:
        def _inspect_sync() -> dict[str, Any]:
            win, target = self._connect_uia_window(window_title, require_allowed=False)
            elements: list[dict[str, Any]] = []
            for ctrl in win.descendants():
                if len(elements) >= max_elements:
                    break
                info = ctrl.element_info
                ctype = str(info.control_type or "")
                if control_type and control_type.lower() != ctype.lower():
                    continue
                rect = info.rectangle
                elements.append(
                    {
                        "name": str(info.name or ""),
                        "control_type": ctype,
                        "automation_id": str(info.automation_id or ""),
                        "enabled": bool(info.enabled),
                        "rect": {
                            "left": rect.left,
                            "top": rect.top,
                            "right": rect.right,
                            "bottom": rect.bottom,
                        }
                        if rect
                        else None,
                    }
                )
            return {"window": target, "count": len(elements), "elements": elements}

        return _inspect_sync()

    def click_ui_element(
        self,
        window_title: str,
        *,
        element_name: str | None = None,
        automation_id: str | None = None,
        control_type: str | None = None,
        fallback_x: int | None = None,
        fallback_y: int | None = None,
    ) -> dict[str, Any]:
        win, target = self._connect_uia_window(window_title, require_allowed=True)
        criteria: dict[str, Any] = {}
        if element_name:
            criteria["title"] = element_name
        if automation_id:
            criteria["auto_id"] = automation_id
        if control_type:
            criteria["control_type"] = control_type

        if criteria:
            try:
                ctrl = win.child_window(**criteria)
                ctrl.wait("ready", timeout=3.0)
                try:
                    ctrl.invoke()
                    method = "uia_invoke"
                except Exception:
                    ctrl.click_input()
                    method = "uia_click_input"
                return {"clicked": True, "method": method, "window": target, "criteria": criteria}
            except Exception as uia_exc:
                if fallback_x is None or fallback_y is None:
                    raise RuntimeError(f"UIA element click failed: {uia_exc}") from uia_exc

        if fallback_x is not None and fallback_y is not None:
            import pyautogui  # type: ignore[import-untyped]

            pyautogui.FAILSAFE = True
            pyautogui.click(x=fallback_x, y=fallback_y)
            return {
                "clicked": True,
                "method": "pyautogui_fallback",
                "window": target,
                "coordinates": {"x": fallback_x, "y": fallback_y},
            }

        raise ValueError(
            "Provide UIA criteria (element_name/automation_id) or fallback coordinates."
        )

    def enter_text(
        self,
        window_title: str,
        text: str,
        *,
        element_name: str | None = None,
        automation_id: str | None = None,
    ) -> dict[str, Any]:
        win, target = self._connect_uia_window(window_title, require_allowed=True)
        criteria: dict[str, Any] = {}
        if element_name:
            criteria["title"] = element_name
        if automation_id:
            criteria["auto_id"] = automation_id

        if criteria:
            ctrl = win.child_window(**criteria)
            ctrl.wait("ready", timeout=3.0)
            try:
                ctrl.set_edit_text(text)
                method = "uia_set_edit_text"
            except Exception:
                ctrl.type_keys(text, with_spaces=True)
                method = "uia_type_keys"
        else:
            win.set_focus()
            win.type_keys(text, with_spaces=True)
            method = "uia_window_type_keys"

        return {"entered": True, "chars": len(text), "method": method, "window": target}

    def navigate_menu(self, window_title: str, menu_path: str) -> dict[str, Any]:
        win, target = self._connect_uia_window(window_title, require_allowed=True)
        win.set_focus()
        win.menu_select(menu_path)
        return {"navigated": True, "menu_path": menu_path, "window": target}

    def capture_screenshot(
        self, *, output_path: str | None = None, window_title: str | None = None
    ) -> dict[str, Any]:
        self.require_interactive_desktop()
        default_rel = f"data/screenshots/shot_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S_%f')}.png"
        resolved = self._permissions.validate_write_path(output_path or default_rel)
        resolved.parent.mkdir(parents=True, exist_ok=True)

        from PIL import ImageGrab  # type: ignore[import-untyped]

        bbox = None
        if window_title:
            target = self._find_target_window(title_contains=window_title)
            rect = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(target["hwnd"], ctypes.byref(rect))
            bbox = (rect.left, rect.top, rect.right, rect.bottom)

        image = ImageGrab.grab(bbox=bbox)
        image.save(str(resolved), format="PNG")
        return {
            "path": str(resolved),
            "width": image.width,
            "height": image.height,
            "size_bytes": resolved.stat().st_size,
        }
