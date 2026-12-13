"""Tests for the JARVIS Software Development Agent subsystem."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.ai.base import AIResponse, TokenUsage
from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.main import create_app
from backend.core.permissions import ApprovalRequiredError, PolicyViolationError
from backend.dev.agent import UnknownProjectError


def _init_sample_project(project_dir: Path, *, with_git: bool = True) -> None:
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "pyproject.toml").write_text(
        '[project]\nname = "sample-app"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (project_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "sample-web",
                "scripts": {"build": "vite build", "test": "vitest run"},
                "dependencies": {"react": "^18.3.0"},
                "devDependencies": {"typescript": "^5.5.0", "vite": "^5.4.0"},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (project_dir / "src").mkdir(exist_ok=True)
    (project_dir / "src" / "calculator.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b  # intentional bug\n",
        encoding="utf-8",
    )
    (project_dir / "src" / "unsafe.py").write_text(
        "import subprocess\n"
        'API_SECRET = "gsk_demo1234567890abcdef123456"\n'
        "def run_cmd(x: str) -> None:\n"
        "    subprocess.run(x, shell=True)\n"
        "    eval(x)\n",
        encoding="utf-8",
    )
    (project_dir / "src" / "App.tsx").write_text(
        "export function App() {\n"
        '  return <div dangerouslySetInnerHTML={{ __html: "<b/>" }} />;\n'
        "}\n",
        encoding="utf-8",
    )
    (project_dir / ".env").write_text(
        "DATABASE_URL=postgres://user:pass@localhost/db\n",
        encoding="utf-8",
    )
    (project_dir / "tests").mkdir(exist_ok=True)
    (project_dir / "tests" / "test_calc.py").write_text(
        "from src.calculator import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    if with_git:
        subprocess.run(["git", "init"], cwd=project_dir, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "jarvis-test@example.com"],
            cwd=project_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "JARVIS Test"],
            cwd=project_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "add", "src", "tests", "pyproject.toml", "package.json"],
            cwd=project_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "Initial commit"],
            cwd=project_dir,
            check=True,
            capture_output=True,
        )


async def _build_container(tmp_path: Path) -> AppContainer:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "dev_agent.db",
        jarvis_workspace_root=tmp_path,
        jarvis_allowed_read_roots=str(tmp_path),
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        telegram_enabled=False,
        hermes_integration_mode="disabled",
    )
    container = AppContainer.build(settings)
    await container.startup()
    return container


@pytest.mark.asyncio
async def test_unknown_project_and_protected_file_blocking(tmp_path: Path) -> None:
    container = await _build_container(tmp_path)
    try:
        with pytest.raises(UnknownProjectError):
            await container.dev_agent.analyze_project("nonexistent")

        project_dir = tmp_path / "sample_proj"
        _init_sample_project(project_dir, with_git=True)
        proj = await container.dev_agent.register_project(
            name="sample-proj",
            root_path=str(project_dir),
        )

        # .env must be blocked from reading
        with pytest.raises(PolicyViolationError):
            await container.dev_agent.read_source_file(proj.id, ".env")

        # Path traversal outside project root must fail
        with pytest.raises((PolicyViolationError, ValueError)):
            await container.dev_agent.read_source_file(
                proj.id, "../../Windows/System32/drivers/etc/hosts"
            )
    finally:
        await container.shutdown()


@pytest.mark.asyncio
async def test_analyze_branch_modify_diff_and_verification_cycle(tmp_path: Path) -> None:
    container = await _build_container(tmp_path)
    events: list[str] = []

    try:
        async with container.event_bus.subscribe() as sub:
            project_dir = tmp_path / "sample_git_proj"
            _init_sample_project(project_dir, with_git=True)

            proj = await container.dev_agent.register_project(
                name="sample-git",
                root_path=str(project_dir),
                allowed_commands={
                    "test": [sys.executable, "-m", "pytest", "-q"],
                },
            )

            # Analyze multi-stack repository and verify security findings
            analysis = await container.dev_agent.analyze_project(proj.id)
            assert "python" in analysis.stack
            assert "react" in analysis.stack
            assert "typescript" in analysis.stack
            assert "vite" in analysis.stack
            rules = {f.rule_id for f in analysis.security_findings}
            assert "hardcoded_secret" in rules
            assert "shell_injection_risk" in rules
            assert "dynamic_code_exec" in rules
            assert "xss_dom_sink" in rules

            # Project summary is stored in FTS5 memory
            mem_hits = await container.memory.search("sample-git", namespace="projects")
            assert mem_hits

            # Running verification before fixing bug must report failure truthfully
            fail_report = await container.dev_agent.run_verification_suite(proj.id)
            assert fail_report.all_verified is False
            assert fail_report.verification_results[0].passed is False
            assert fail_report.unresolved_errors

            # Create isolated jarvis/* branch
            branch_res = await container.dev_agent.create_isolated_branch(proj.id, "fix-add")
            assert branch_res["mode"] == "git_branch"
            assert branch_res["branch"] == "jarvis/fix-add"

            # Editing source file requires approval first
            fixed_code = "def add(a: int, b: int) -> int:\n    return a + b\n"
            with pytest.raises(ApprovalRequiredError) as exc_info:
                await container.dev_agent.modify_source_file(
                    project_id=proj.id,
                    rel_path="src/calculator.py",
                    new_content=fixed_code,
                )
            approval = exc_info.value.approval
            assert approval.tool_name == "dev.modify_file"

            # Approve and apply edit
            await container.permissions.decide(approval.id, approve=True, decision_by="owner")
            mod_res = await container.dev_agent.modify_source_file(
                project_id=proj.id,
                rel_path="src/calculator.py",
                new_content=fixed_code,
                approval_id=approval.id,
            )
            assert mod_res["modified"] is True
            assert mod_res["isolated_branch"] is True
            assert mod_res["backup_path"] is None
            assert "+    return a + b" in mod_res["diff"]

            # Inspect Git diff
            diff_res = await container.dev_agent.get_git_diff(proj.id)
            assert diff_res["is_git_repo"] is True
            assert diff_res["branch"] == "jarvis/fix-add"
            assert "src/calculator.py" in diff_res["diff"]

            # Re-run verification suite: now passes with real pytest output
            pass_report = await container.dev_agent.run_verification_suite(
                proj.id, modified_files=["src/calculator.py"]
            )
            assert pass_report.all_verified is True
            assert pass_report.unresolved_errors == []

            # Verification history saved to memory
            dev_mem = await container.memory.search("verification", namespace="dev_history")
            assert dev_mem
            assert dev_mem[0].metadata["all_verified"] is True

            # Collect emitted WebSocket/event bus event topics
            while not sub.empty():
                events.append(sub.get_nowait().topic)
        assert "dev.project_registered" in events
        assert "dev.branch_created" in events
        assert "dev.file_modified" in events
        assert "dev.verification_completed" in events
    finally:
        await container.shutdown()


@pytest.mark.asyncio
async def test_backup_without_git_allowlist_and_sensitive_approvals(tmp_path: Path) -> None:
    container = await _build_container(tmp_path)
    try:
        project_dir = tmp_path / "nongit_proj"
        _init_sample_project(project_dir, with_git=False)

        proj = await container.dev_agent.register_project(
            name="nongit-proj",
            root_path=str(project_dir),
            allowed_commands={"lint": [sys.executable, "-m", "py_compile", "src/calculator.py"]},
        )

        # Without git, create_isolated_branch produces a backup snapshot
        snap = await container.dev_agent.create_isolated_branch(proj.id, "backup-demo")
        assert snap["mode"] == "backup_snapshot"
        assert await asyncio.to_thread(Path(snap["backup_dir"]).exists)

        # Modifying without an active jarvis/* branch creates a .bak file inside backups
        with pytest.raises(ApprovalRequiredError) as mod_exc:
            await container.dev_agent.modify_source_file(
                project_id=proj.id,
                rel_path="src/calculator.py",
                new_content="def add(a: int, b: int) -> int:\n    return a + b\n",
            )
        await container.permissions.decide(
            mod_exc.value.approval.id, approve=True, decision_by="owner"
        )
        mod_res = await container.dev_agent.modify_source_file(
            project_id=proj.id,
            rel_path="src/calculator.py",
            new_content="def add(a: int, b: int) -> int:\n    return a + b\n",
            approval_id=mod_exc.value.approval.id,
        )
        assert mod_res["backup_path"] is not None
        assert await asyncio.to_thread(Path(mod_res["backup_path"]).exists)

        # Disallowed command key must be rejected
        with pytest.raises(PolicyViolationError):
            await container.dev_agent.run_project_command(proj.id, "rm_rf")

        # Sensitive operations require approval (git_push, db_migration, production_deploy)
        for op in ("git_push", "db_migration", "production_deploy"):
            with pytest.raises(ApprovalRequiredError) as sens_exc:
                await container.dev_agent.run_sensitive_operation(
                    project_id=proj.id,
                    operation=op,  # type: ignore[arg-type]
                    target="origin",
                )
            assert sens_exc.value.approval.tool_name == f"dev.sensitive:{op}"
    finally:
        await container.shutdown()


@pytest.mark.asyncio
async def test_planning_docs_secret_egress_and_deploy_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container = await _build_container(tmp_path)
    server: HTTPServer | None = None
    try:
        # Spin up a tiny local HTTP server for deploy health check
        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"healthy")

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        project_dir = tmp_path / "plan_proj"
        _init_sample_project(project_dir, with_git=True)
        proj = await container.dev_agent.register_project(
            name="plan-proj",
            root_path=str(project_dir),
            deploy_url=f"http://127.0.0.1:{port}/health",
        )

        # Monitor deployed URL
        mon = await container.dev_agent.monitor_deployed_app(proj.id)
        assert mon["available"] is True
        assert mon["status_code"] == 200

        # Docs generation
        docs = await container.dev_agent.generate_docs(proj.id)
        assert "# plan-proj" in docs["markdown"]
        assert "Detected Stack" in docs["markdown"]

        # Stub Cloud AI manager to return valid JSON steps and verify egress guard runs
        captured_prompts: list[str] = []

        async def _fake_complete(request: Any, **kwargs: Any) -> AIResponse:
            for m in request.messages:
                if isinstance(m.content, str):
                    captured_prompts.append(m.content)
            payload = {
                "steps": [
                    {
                        "title": "Inspect add function",
                        "description": "Read src/calculator.py and verify logic.",
                    },
                    {
                        "title": "Run pytest suite",
                        "description": "Verify all tests pass after fix.",
                    },
                ]
            }
            return AIResponse(
                provider="gemini",
                model="gemini-2.5-flash",
                content=json.dumps(payload),
                parsed_json=payload,
                usage=TokenUsage(prompt_tokens=10, completion_tokens=20, total_tokens=30),
                latency_ms=15.0,
            )

        monkeypatch.setattr(container.ai_manager, "any_configured", lambda: True)
        monkeypatch.setattr(container.ai_manager, "complete", _fake_complete)
        task = await container.dev_agent.generate_implementation_plan(proj.id, "Fix bug in add()")
        assert task.steps
        assert len(task.steps) == 2
        assert captured_prompts and "plan-proj" in captured_prompts[0]

        # If a secret appears in goal context, egress guard blocks AI call & falls back cleanly
        captured_prompts.clear()
        task_secret = await container.dev_agent.generate_implementation_plan(
            proj.id, "Rotate leaked key gsk_abcdefghijklmnopqrstuvwxyz123456"
        )
        assert captured_prompts == []
        assert len(task_secret.steps) >= 2
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        await container.shutdown()


def test_dev_rest_api_routes_and_approval_202(tmp_path: Path) -> None:
    project_dir = tmp_path / "rest_proj"
    _init_sample_project(project_dir, with_git=True)

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "dev_rest.db",
        jarvis_workspace_root=tmp_path,
        jarvis_allowed_read_roots=str(tmp_path),
        jarvis_api_token="dev-secret-token",
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        telegram_enabled=False,
        hermes_integration_mode="disabled",
    )
    app = create_app(settings)
    headers = {"Authorization": "Bearer dev-secret-token"}

    with TestClient(app) as client:
        # Register project
        reg = client.post(
            "/api/v1/dev/projects",
            headers=headers,
            json={
                "name": "rest-proj",
                "root_path": str(project_dir),
                "allowed_commands": {"test": [sys.executable, "-m", "pytest", "-q"]},
            },
        )
        assert reg.status_code == 201
        project_id = reg.json()["id"]

        # List & analyze
        assert len(client.get("/api/v1/dev/projects", headers=headers).json()) == 1
        analyze = client.get(f"/api/v1/dev/projects/{project_id}/analyze", headers=headers)
        assert analyze.status_code == 200
        assert "python" in analyze.json()["stack"]

        # Source read blocks .env with 403
        blocked = client.get(
            f"/api/v1/dev/projects/{project_id}/source",
            headers=headers,
            params={"rel_path": ".env"},
        )
        assert blocked.status_code == 403

        # Modify returns HTTP 202 when approval required
        mod_pending = client.post(
            f"/api/v1/dev/projects/{project_id}/modify",
            headers=headers,
            json={
                "rel_path": "src/calculator.py",
                "new_content": "def add(a: int, b: int) -> int:\n    return a + b\n",
            },
        )
        assert mod_pending.status_code == 202
        approval_id = mod_pending.json()["approval"]["id"]

        # Approve via approvals endpoint, then re-submit modification
        dec = client.post(
            f"/api/v1/approvals/{approval_id}/decision",
            headers=headers,
            json={"approve": True, "note": "Approved in test"},
        )
        assert dec.status_code == 200

        mod_done = client.post(
            f"/api/v1/dev/projects/{project_id}/modify",
            headers=headers,
            json={
                "rel_path": "src/calculator.py",
                "new_content": "def add(a: int, b: int) -> int:\n    return a + b\n",
                "approval_id": approval_id,
            },
        )
        assert mod_done.status_code == 200
        assert mod_done.json()["modified"] is True

        # Verify suite passes after fix
        ver = client.post(f"/api/v1/dev/projects/{project_id}/verify", headers=headers, json={})
        assert ver.status_code == 200
        assert ver.json()["all_verified"] is True

        # Docs endpoint
        docs = client.get(f"/api/v1/dev/projects/{project_id}/docs", headers=headers)
        assert docs.status_code == 200
        assert "# rest-proj" in docs.json()["markdown"]
