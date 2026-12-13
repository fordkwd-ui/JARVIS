"""Tests for PermissionEngine, approval lifecycle, and ToolRegistry execution."""

from __future__ import annotations

import pytest

from backend.app.container import AppContainer
from backend.core.permissions import (
    ApprovalRequiredError,
    ApprovalStatus,
    PolicyViolationError,
)
from backend.core.tools import ToolContext


async def test_deterministic_tools_execute_without_approval(container: AppContainer) -> None:
    time_res = await container.tools.execute("time.now", {})
    assert time_res.success is True
    assert "utc_iso" in time_res.output

    tel_res = await container.tools.execute("system.telemetry", {})
    assert tel_res.success is True
    assert tel_res.output["cpu_count_logical"] >= 1
    assert tel_res.output["memory_total_mb"] > 0

    dir_res = await container.tools.execute("fs.list_dir", {"path": "."})
    assert dir_res.success is True
    names = {e["name"] for e in dir_res.output["entries"]}
    assert "pyproject.toml" in names


async def test_blocks_path_traversal_and_destructive_patterns(container: AppContainer) -> None:
    with pytest.raises(PolicyViolationError):
        await container.tools.execute(
            "fs.read_text", {"path": r"C:\Windows\System32\drivers\etc\hosts"}
        )

    with pytest.raises(PolicyViolationError):
        await container.tools.execute(
            "windows.launch_app",
            {"executable": "cmd.exe", "arguments": ["/c", "format C:"]},
        )


async def test_high_risk_tool_requires_and_consumes_approval(container: AppContainer) -> None:
    with pytest.raises(ApprovalRequiredError) as exc_info:
        await container.tools.execute(
            "windows.launch_app",
            {"executable": "notepad.exe", "arguments": []},
            context=ToolContext(actor="tester"),
        )

    approval = exc_info.value.approval
    assert approval.status == ApprovalStatus.PENDING

    # Re-trying with unapproved id must fail closed
    with pytest.raises(PolicyViolationError):
        await container.tools.execute(
            "windows.launch_app",
            {"executable": "notepad.exe", "arguments": []},
            context=ToolContext(actor="tester", approval_id=approval.id),
        )

    # Approve and verify state update
    decided = await container.permissions.decide(
        approval.id, approve=True, decision_by="owner", note="Verified safe"
    )
    assert decided.status == ApprovalStatus.APPROVED

    # Wrong tool bound to approval id is rejected
    with pytest.raises(PolicyViolationError):
        await container.permissions.verify_approved(approval.id, "fs.read_text")
