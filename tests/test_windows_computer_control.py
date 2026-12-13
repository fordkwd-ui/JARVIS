"""Integration & safety tests for the Windows computer-control subsystem."""

from __future__ import annotations

import asyncio
import platform
import zipfile
from pathlib import Path

import psutil
import pytest

from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.core.permissions import ApprovalRequiredError, PolicyViolationError
from backend.core.tools import ToolContext
from backend.security.credentials import InMemoryCredentialStore


async def _make_windows_container(tmp_path: Path) -> AppContainer:
    work_dir = tmp_path / "workspace"
    work_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "win_ctrl.db",
        jarvis_workspace_root=work_dir,
        jarvis_allowed_read_roots=str(work_dir),
        jarvis_allowed_write_roots=str(work_dir),
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        hermes_integration_mode="disabled",
    )
    c = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c.startup()
    return c


async def test_safety_blocks_protected_paths_credentials_and_unapproved_apps(
    tmp_path: Path,
) -> None:
    c = await _make_windows_container(tmp_path)
    try:
        # Protected Windows / credential / browser password store paths blocked
        for bad_path in (
            r"C:\Windows\System32\cmd.exe",
            r"C:\Users\DELL\AppData\Local\Google\Chrome\User Data\Default\Login Data",
            r"C:\Users\DELL\AppData\Local\hermes\.env",
            str(tmp_path / "workspace" / "secret.pem"),
            str(tmp_path / "workspace" / ".env.local"),
        ):
            with pytest.raises(PolicyViolationError):
                await c.tools.execute("fs.read_document", {"path": bad_path})

        # Unapproved apps and unrestricted shell executables blocked
        for bad_exe in ("powershell.exe", "cmd.exe", "regedit.exe", "unknown_installer.exe"):
            with pytest.raises(PolicyViolationError):
                await c.tools.execute("windows.launch_app", {"executable": bad_exe})

        # Unapproved Windows service blocked
        with pytest.raises(PolicyViolationError):
            await c.tools.execute("windows.service_status", {"service_name": "LSM"})
    finally:
        await c.shutdown()


async def test_file_management_lifecycle_docx_and_overwrite_approval(tmp_path: Path) -> None:
    c = await _make_windows_container(tmp_path)
    try:
        ws = tmp_path / "workspace"
        # Create folder & file
        dir_res = await c.tools.execute("fs.create", {"path": "docs", "is_dir": True})
        assert dir_res.success is True

        file_res = await c.tools.execute(
            "fs.create",
            {"path": "docs/notes.txt", "content": "JARVIS file verification test"},
        )
        assert file_res.success is True
        assert file_res.verification and file_res.verification.verified is True

        # Overwriting an existing file requires approval
        with pytest.raises(ApprovalRequiredError) as exc_info:
            await c.tools.execute(
                "fs.create",
                {"path": "docs/notes.txt", "content": "overwritten", "overwrite": True},
            )
        assert exc_info.value.approval.tool_name == "fs.create"

        # Create a real .docx document and read it back via fs.read_document
        docx_path = ws / "docs" / "sample.docx"
        doc_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Hello Word Document</w:t></w:r></w:p></w:body>"
            "</w:document>"
        )
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr("word/document.xml", doc_xml)

        read_doc = await c.tools.execute("fs.read_document", {"path": "docs/sample.docx"})
        assert read_doc.success is True
        assert "Hello Word Document" in read_doc.output["content"]

        # Search and copy
        search_res = await c.tools.execute("fs.search", {"directory": "docs", "pattern": "*.txt"})
        assert search_res.success is True
        assert len(search_res.output["matches"]) == 1

        copy_res = await c.tools.execute(
            "fs.copy", {"src_path": "docs/notes.txt", "dst_path": "docs/notes_copy.txt"}
        )
        assert copy_res.success is True
        assert (ws / "docs" / "notes_copy.txt").exists()

        # Rename requires approval, then verifies destination on disk
        with pytest.raises(ApprovalRequiredError) as ren_exc:
            await c.tools.execute(
                "fs.rename",
                {"src_path": "docs/notes_copy.txt", "dst_path": "docs/notes_renamed.txt"},
            )
        apr = await c.permissions.decide(
            ren_exc.value.approval.id, approve=True, decision_by="owner"
        )
        ren_res = await c.tools.execute(
            "fs.rename",
            {"src_path": "docs/notes_copy.txt", "dst_path": "docs/notes_renamed.txt"},
            context=ToolContext(approval_id=apr.id),
        )
        assert ren_res.success is True
        assert (ws / "docs" / "notes_renamed.txt").exists()
        assert not (ws / "docs" / "notes_copy.txt").exists()
    finally:
        await c.shutdown()


async def test_locked_desktop_returns_clear_error_instead_of_faking_gui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = await _make_windows_container(tmp_path)
    try:
        monkeypatch.setattr(
            c.windows.desktop,
            "check_interactive_desktop",
            lambda: (False, "Interactive Windows desktop is locked or inaccessible."),
        )
        status = c.windows.get_status()
        assert status["interactive_desktop_available"] is False

        active = c.windows.get_active_window()
        assert active.supported is False
        assert "locked" in active.detail.lower()

        find_res = await c.tools.execute("windows.find_apps", {})
        assert find_res.success is False
        assert "locked" in (find_res.error or "").lower()

        shot_res = await c.tools.execute("windows.screenshot", {})
        assert shot_res.success is False
        assert "locked" in (shot_res.error or "").lower()
    finally:
        await c.shutdown()


async def test_live_windows_system_and_ui_automation(tmp_path: Path) -> None:
    if platform.system().lower() != "windows":
        pytest.skip("Windows computer-control integration test requires Windows.")

    c = await _make_windows_container(tmp_path)
    launched_pid: int | None = None
    try:
        # 1. Real system metrics, network, service, audio volume, display settings
        metrics = await c.tools.execute("windows.system_metrics", {})
        assert metrics.success is True
        assert metrics.output["uptime_seconds"] > 0
        assert metrics.output["memory_total_mb"] > 0

        svc = await c.tools.execute("windows.service_status", {"service_name": "Schedule"})
        assert svc.success is True
        assert svc.output["name"] == "Schedule"

        vol = await c.tools.execute("windows.volume_get", {})
        assert vol.success is True
        assert 0.0 <= vol.output["volume_percent"] <= 100.0

        disp = await c.tools.execute("windows.display_get", {})
        assert disp.success is True
        assert disp.output["width"] > 0 and disp.output["height"] > 0

        net = await c.tools.execute(
            "windows.network_check", {"host": "127.0.0.1", "port": 80, "timeout_seconds": 0.5}
        )
        assert net.success is True
        assert "interfaces" in net.output

        desktop_ok, _ = c.windows.desktop.check_interactive_desktop()
        if not desktop_ok:
            pytest.skip("Interactive Windows desktop is locked; skipping live UIA steps.")

        # 2. Real screenshot captured & verified on disk
        shot = await c.tools.execute(
            "windows.screenshot", {"output_path": "screenshots/desktop.png"}
        )
        assert shot.success is True
        assert shot.output["size_bytes"] > 0
        assert shot.verification and shot.verification.verified is True

        # 3. Real Notepad launch (approved), window state, UIA inspection, and graceful close
        with pytest.raises(ApprovalRequiredError) as launch_exc:
            await c.tools.execute("windows.launch_app", {"executable": "notepad.exe"})
        apr = await c.permissions.decide(
            launch_exc.value.approval.id, approve=True, decision_by="owner"
        )
        launched = await c.tools.execute(
            "windows.launch_app",
            {"executable": "notepad.exe"},
            context=ToolContext(approval_id=apr.id),
        )
        assert launched.success is True
        launched_pid = int(launched.output["pid"])

        # Wait briefly for Notepad window to appear (Windows 11 Notepad may delegate PID)
        found_win = None
        for _ in range(15):
            await asyncio.sleep(0.3)
            apps = await c.tools.execute("windows.find_apps", {"name_filter": "Notepad"})
            if apps.success and apps.output["count"] > 0:
                found_win = apps.output["windows"][0]
                break
        if found_win is not None:
            target_pid = found_win["pid"]
            sw = await c.tools.execute("windows.switch_window", {"pid": target_pid})
            assert sw.success is True

            min_res = await c.tools.execute(
                "windows.window_state", {"action": "minimize", "pid": target_pid}
            )
            assert min_res.success is True

            rest_res = await c.tools.execute(
                "windows.window_state", {"action": "restore", "pid": target_pid}
            )
            assert rest_res.success is True

            ui = await c.tools.execute(
                "windows.inspect_ui", {"window_title": "Notepad", "max_elements": 20}
            )
            assert ui.success is True
            assert ui.output["count"] > 0

            with pytest.raises(ApprovalRequiredError) as close_exc:
                await c.tools.execute("windows.close_app", {"pid": target_pid})
            close_apr = await c.permissions.decide(
                close_exc.value.approval.id, approve=True, decision_by="owner"
            )
            closed = await c.tools.execute(
                "windows.close_app",
                {"pid": target_pid},
                context=ToolContext(approval_id=close_apr.id),
            )
            assert closed.success is True
    finally:
        if launched_pid and psutil.pid_exists(launched_pid):
            try:
                psutil.Process(launched_pid).terminate()
            except Exception:
                pass
        await c.shutdown()
