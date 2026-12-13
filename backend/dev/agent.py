"""Software Development Agent: project registry, safe edits, git branches, and verification."""

from __future__ import annotations

import asyncio
import difflib
import json
import re
import shutil
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from backend.ai.base import AIRequest, ChatMessage
from backend.ai.manager import CloudAIManager
from backend.app.config import Settings
from backend.app.events import EventBus
from backend.core.permissions import (
    ApprovalRequiredError,
    PermissionEngine,
    PolicyViolationError,
    RiskLevel,
)
from backend.core.planner import PlannedStepInput, TaskPlanner, TaskRecord
from backend.dev.analyzer import (
    CommandExecutionReport,
    DevSummaryReport,
    RepoAnalysis,
    detect_project_stack,
    extract_error_diagnostics,
    parse_json_safe,
    scan_files_for_issues,
    summarize_language_counts,
    walk_project_files,
)
from backend.security.credentials import SecretRegistry
from backend.security.egress import CloudEgressGuard
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager
from backend.storage.memory import MemoryStore


class UnknownProjectError(KeyError):
    """Raised when an operation targets a project that has not been registered."""


class ProjectRecord(BaseModel):
    id: str
    name: str
    root_path: str
    stack: list[str] = Field(default_factory=list)
    allowed_commands: dict[str, list[str]] = Field(default_factory=dict)
    deploy_url: str | None = None
    created_at: str
    updated_at: str


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _sanitize_branch_slug(raw: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip()).strip("-.").lower()
    if not slug:
        raise ValueError("Branch name cannot be empty.")
    return slug if slug.startswith("jarvis/") else f"jarvis/{slug}"


class SoftwareDevAgent:
    """Autonomous software development & maintenance agent integrated with JARVIS."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        memory: MemoryStore,
        permissions: PermissionEngine,
        ai_manager: CloudAIManager,
        egress_guard: CloudEgressGuard,
        secrets: SecretRegistry,
        planner: TaskPlanner,
        audit: AuditMonitor,
        event_bus: EventBus,
    ) -> None:
        self._settings = settings
        self._db = db
        self._memory = memory
        self._permissions = permissions
        self._ai = ai_manager
        self._egress = egress_guard
        self._secrets = secrets
        self._planner = planner
        self._audit = audit
        self._event_bus = event_bus

    @staticmethod
    def _row_to_project(row: dict[str, Any]) -> ProjectRecord:
        return ProjectRecord(
            id=row["id"],
            name=row["name"],
            root_path=row["root_path"],
            stack=parse_json_safe(row["stack_json"], []),
            allowed_commands=parse_json_safe(row["allowed_commands_json"], {}),
            deploy_url=row["deploy_url"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def register_project(
        self,
        *,
        name: str,
        root_path: str,
        allowed_commands: dict[str, list[str]] | None = None,
        deploy_url: str | None = None,
        actor: str = "owner",
    ) -> ProjectRecord:
        resolved = await asyncio.to_thread(lambda: Path(root_path).resolve())
        self._permissions._assert_not_protected_path(resolved)
        if not await asyncio.to_thread(resolved.is_dir):
            raise FileNotFoundError(f"Project directory does not exist: {resolved}")

        stack, _scripts, inferred_cmds = await asyncio.to_thread(detect_project_stack, resolved)
        final_commands = allowed_commands if allowed_commands is not None else inferred_cmds
        for _cmd_key, argv in final_commands.items():
            self._permissions.validate_safe_command_argv(list(argv))

        existing = await self._db.fetch_one(
            "SELECT * FROM dev_projects WHERE root_path = ?", (str(resolved),)
        )
        now = _utc_now_iso()
        if existing:
            project_id = existing["id"]
            await self._db.execute(
                """
                UPDATE dev_projects
                SET name = ?, stack_json = ?, allowed_commands_json = ?,
                    deploy_url = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name.strip(),
                    json.dumps(stack),
                    json.dumps(final_commands),
                    deploy_url,
                    now,
                    project_id,
                ),
            )
        else:
            project_id = f"prj_{uuid.uuid4().hex[:14]}"
            await self._db.execute(
                """
                INSERT INTO dev_projects (
                    id, name, root_path, stack_json, allowed_commands_json,
                    deploy_url, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    name.strip(),
                    str(resolved),
                    json.dumps(stack),
                    json.dumps(final_commands),
                    deploy_url,
                    now,
                    now,
                ),
            )

        record = await self.require_project(project_id)
        await self._memory.store(
            f"Registered project '{record.name}' ({record.id}) at {record.root_path} "
            f"with stack {record.stack}.",
            key=f"project.{record.id}",
            namespace="projects",
            tags=["project", *record.stack],
            metadata={"project_id": record.id, "root_path": record.root_path},
            source_type="project_scan",
            source_ref=record.root_path,
            user_confirmed=True,
            project_id=record.id,
        )
        await self._audit.record(
            event_type="dev.project_registered",
            subsystem="dev_agent",
            actor=actor,
            summary=f"Registered project '{record.name}' at {record.root_path}",
            details={"project_id": record.id, "stack": record.stack},
        )
        await self._event_bus.publish(
            topic="dev.project_registered",
            source="dev_agent",
            payload=record.model_dump(),
        )
        return record

    async def list_projects(self) -> list[ProjectRecord]:
        rows = await self._db.fetch_all("SELECT * FROM dev_projects ORDER BY updated_at DESC")
        return [self._row_to_project(r) for r in rows]

    async def require_project(self, project_id: str) -> ProjectRecord:
        row = await self._db.fetch_one("SELECT * FROM dev_projects WHERE id = ?", (project_id,))
        if row is None:
            raise UnknownProjectError(
                f"Unknown or unregistered project '{project_id}'. "
                "Register its root directory first."
            )
        return self._row_to_project(row)

    def _resolve_project_file(self, project: ProjectRecord, rel_path: str) -> Path:
        root = Path(project.root_path).resolve()
        candidate = (root / rel_path).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise PolicyViolationError(f"Path '{rel_path}' escapes project root '{root}'.") from exc
        self._permissions._assert_not_protected_path(candidate)
        return candidate

    async def _run_argv(
        self, argv: list[str], cwd: Path, *, timeout_seconds: float = 60.0
    ) -> tuple[int, str, str, float]:
        self._permissions.validate_safe_command_argv(list(argv))
        resolved_argv = list(argv)
        if resolved_argv and resolved_argv[0].lower() in {"python", "python3"}:
            resolved_argv[0] = sys.executable
        elif resolved_argv and resolved_argv[0].lower() in {"npm", "npx"}:
            resolved_bin = shutil.which(resolved_argv[0]) or shutil.which(f"{resolved_argv[0]}.cmd")
            if resolved_bin:
                resolved_argv[0] = resolved_bin

        t0 = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            *resolved_argv,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise TimeoutError(
                f"Command {resolved_argv} timed out after {timeout_seconds}s."
            ) from exc

        duration_ms = round((time.perf_counter() - t0) * 1000, 2)
        return (
            int(proc.returncode or 0),
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
            duration_ms,
        )

    async def analyze_project(self, project_id: str) -> RepoAnalysis:
        project = await self.require_project(project_id)
        root = Path(project.root_path)

        stack, scripts, _ = await asyncio.to_thread(detect_project_stack, root)
        files = await asyncio.to_thread(walk_project_files, root)
        lang_counts = summarize_language_counts(files)
        findings = await asyncio.to_thread(scan_files_for_issues, root, files)
        key_files = [str(f.relative_to(root)) for f in files[:25]]

        git_branch: str | None = None
        git_dirty = False
        if (root / ".git").exists():
            rc, out, _, _ = await self._run_argv(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
            if rc == 0:
                git_branch = out.strip()
            rc_st, out_st, _, _ = await self._run_argv(["git", "status", "--short"], root)
            if rc_st == 0 and out_st.strip():
                git_dirty = True

        analysis = RepoAnalysis(
            project_id=project.id,
            name=project.name,
            root_path=project.root_path,
            stack=stack,
            total_files=len(files),
            language_counts=lang_counts,
            key_files=key_files,
            package_scripts=scripts,
            git_branch=git_branch,
            git_dirty=git_dirty,
            security_findings=findings,
        )
        await self._event_bus.publish(
            topic="dev.project_analyzed",
            source="dev_agent",
            payload={
                "project_id": project.id,
                "total_files": analysis.total_files,
                "security_findings": len(findings),
            },
        )
        return analysis

    async def read_source_file(
        self, project_id: str, rel_path: str, *, start_line: int = 1, end_line: int = 250
    ) -> dict[str, Any]:
        project = await self.require_project(project_id)
        target = self._resolve_project_file(project, rel_path)
        if not await asyncio.to_thread(target.is_file):
            raise FileNotFoundError(f"Source file not found: {rel_path}")
        raw = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")
        lines = raw.splitlines()
        s_idx = max(0, start_line - 1)
        e_idx = min(len(lines), max(start_line, end_line))
        excerpt = "\n".join(f"{i + 1}: {lines[i]}" for i in range(s_idx, e_idx))
        return {
            "project_id": project.id,
            "file": rel_path,
            "total_lines": len(lines),
            "start_line": s_idx + 1,
            "end_line": e_idx,
            "content": self._secrets.redact(excerpt),
        }

    async def get_git_diff(self, project_id: str, *, staged: bool = False) -> dict[str, Any]:
        project = await self.require_project(project_id)
        root = Path(project.root_path)
        if not (root / ".git").exists():
            return {"project_id": project.id, "is_git_repo": False, "diff": "", "status": ""}

        _, status_out, _, _ = await self._run_argv(["git", "status", "--short"], root)
        cmd = ["git", "diff", "--cached"] if staged else ["git", "diff"]
        _, diff_out, _, _ = await self._run_argv(cmd, root)
        _, branch_out, _, _ = await self._run_argv(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], root
        )
        return {
            "project_id": project.id,
            "is_git_repo": True,
            "branch": branch_out.strip(),
            "status": status_out.strip(),
            "diff": self._secrets.redact(diff_out[:20000]),
            "truncated": len(diff_out) > 20000,
        }

    async def create_isolated_branch(
        self, project_id: str, branch_name: str, *, actor: str = "dev_agent"
    ) -> dict[str, Any]:
        project = await self.require_project(project_id)
        root = Path(project.root_path)
        safe_branch = _sanitize_branch_slug(branch_name)

        if (root / ".git").exists():
            rc, out, err, _ = await self._run_argv(["git", "checkout", "-b", safe_branch], root)
            if rc != 0:
                # If branch already exists, switch to it cleanly
                rc2, out2, err2, _ = await self._run_argv(["git", "checkout", safe_branch], root)
                if rc2 != 0:
                    raise RuntimeError(f"Git branch creation failed: {err or err2}")
                out = out2
            await self._event_bus.publish(
                topic="dev.branch_created",
                source="dev_agent",
                payload={"project_id": project.id, "branch": safe_branch},
            )
            await self._audit.record(
                event_type="dev.branch_created",
                subsystem="dev_agent",
                actor=actor,
                summary=f"Switched {project.name} to isolated branch '{safe_branch}'",
            )
            return {
                "project_id": project.id,
                "mode": "git_branch",
                "branch": safe_branch,
                "detail": out.strip(),
            }

        # Fallback backup directory when project has no .git repository
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        backup_dir = (self._settings.jarvis_data_dir / "dev_backups" / project.id / stamp).resolve()
        await asyncio.to_thread(
            shutil.copytree,
            root,
            backup_dir,
            ignore=shutil.ignore_patterns(".venv", "node_modules", ".git", "__pycache__", "dist"),
        )
        return {"project_id": project.id, "mode": "backup_snapshot", "backup_dir": str(backup_dir)}

    async def modify_source_file(
        self,
        *,
        project_id: str,
        rel_path: str,
        new_content: str,
        approval_id: str | None = None,
        actor: str = "dev_agent",
    ) -> dict[str, Any]:
        project = await self.require_project(project_id)
        target = self._resolve_project_file(project, rel_path)
        root = Path(project.root_path)

        if approval_id:
            await self._permissions.verify_approved(approval_id, "dev.modify_file")
        else:
            apr = await self._permissions.request_approval(
                action=f"Modify source file '{rel_path}' in project '{project.name}'",
                tool_name="dev.modify_file",
                risk_level=RiskLevel.HIGH,
                arguments={"project_id": project.id, "rel_path": rel_path},
                reason="Modifying project source files requires owner approval.",
                requested_by=actor,
            )
            raise ApprovalRequiredError(apr)

        # Ensure backup snapshot exists before modifying file if not on an isolated jarvis/* branch
        on_isolated_branch = False
        if (root / ".git").exists():
            rc, branch_out, _, _ = await self._run_argv(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], root
            )
            on_isolated_branch = rc == 0 and branch_out.strip().startswith("jarvis/")

        old_content = ""
        backup_path: str | None = None
        if await asyncio.to_thread(target.exists):
            old_content = await asyncio.to_thread(
                target.read_text, encoding="utf-8", errors="replace"
            )
            if not on_isolated_branch:
                stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
                bk = (
                    self._settings.jarvis_data_dir
                    / "dev_backups"
                    / project.id
                    / f"{stamp}_{target.name}.bak"
                ).resolve()
                bk.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(bk.write_text, old_content, encoding="utf-8")
                backup_path = str(bk)

        await asyncio.to_thread(lambda: target.parent.mkdir(parents=True, exist_ok=True))
        await asyncio.to_thread(target.write_text, new_content, encoding="utf-8")

        diff_text = "".join(
            difflib.unified_diff(
                old_content.splitlines(keepends=True),
                new_content.splitlines(keepends=True),
                fromfile=f"a/{rel_path}",
                tofile=f"b/{rel_path}",
            )
        )
        await self._event_bus.publish(
            topic="dev.file_modified",
            source="dev_agent",
            payload={"project_id": project.id, "rel_path": rel_path, "backup_path": backup_path},
        )
        await self._audit.record(
            event_type="dev.file_modified",
            subsystem="dev_agent",
            actor=actor,
            summary=f"Modified {rel_path} in {project.name}",
            details={"project_id": project.id, "backup_path": backup_path},
        )
        return {
            "project_id": project.id,
            "file": rel_path,
            "modified": True,
            "isolated_branch": on_isolated_branch,
            "backup_path": backup_path,
            "bytes_written": len(new_content.encode("utf-8")),
            "diff": diff_text[:10000],
        }

    async def run_project_command(
        self, project_id: str, command_key: str, *, actor: str = "dev_agent"
    ) -> CommandExecutionReport:
        project = await self.require_project(project_id)
        if command_key not in project.allowed_commands:
            allowed = sorted(project.allowed_commands.keys())
            raise PolicyViolationError(
                f"Command key '{command_key}' is not in project '{project.name}' "
                f"allowlisted commands: {allowed}"
            )
        argv = project.allowed_commands[command_key]
        rc, stdout, stderr, duration_ms = await self._run_argv(argv, Path(project.root_path))
        combined = f"{stdout}\n{stderr}"
        report = CommandExecutionReport(
            command_key=command_key,
            argv=argv,
            exit_code=rc,
            passed=(rc == 0),
            duration_ms=duration_ms,
            stdout_tail="\n".join(stdout.splitlines()[-30:]),
            stderr_tail="\n".join(stderr.splitlines()[-30:]),
            diagnostics=extract_error_diagnostics(combined) if rc != 0 else [],
        )
        await self._audit.record(
            event_type="dev.command_executed",
            subsystem="dev_agent",
            actor=actor,
            severity="info" if report.passed else "warning",
            summary=f"Ran '{command_key}' in {project.name} -> exit_code={rc}",
            details={"project_id": project.id, "duration_ms": duration_ms},
        )
        return report

    async def run_verification_suite(
        self,
        project_id: str,
        *,
        modified_files: list[str] | None = None,
        actor: str = "dev_agent",
    ) -> DevSummaryReport:
        project = await self.require_project(project_id)
        order = [k for k in ("lint", "typecheck", "build", "test") if k in project.allowed_commands]
        if not order:
            order = list(project.allowed_commands.keys())

        results: list[CommandExecutionReport] = []
        unresolved: list[str] = []
        for key in order:
            res = await self.run_project_command(project_id, key, actor=actor)
            results.append(res)
            if not res.passed:
                unresolved.append(f"{key} exited with code {res.exit_code}")
                unresolved.extend(res.diagnostics[:5])

        all_verified = len(results) > 0 and all(r.passed for r in results)
        risks: list[str] = []
        if not results:
            risks.append("No allowlisted verification commands configured for this project.")
        if not all_verified:
            risks.append("One or more lint/typecheck/build/test checks failed.")

        next_steps = (
            ["Review diff and commit changes on isolated branch."]
            if all_verified
            else ["Inspect unresolved errors above before claiming any fix."]
        )
        summary = DevSummaryReport(
            project_id=project.id,
            modified_files=list(modified_files or []),
            verification_results=results,
            all_verified=all_verified,
            unresolved_errors=unresolved,
            risks=risks,
            recommended_next_steps=next_steps,
        )
        await self._memory.store(
            f"Dev verification for '{project.name}': all_verified={all_verified}, "
            f"checks={[f'{r.command_key}:{r.passed}' for r in results]}",
            key=f"dev_verify.{project.id}",
            namespace="dev_history",
            tags=["dev_verification", project.name],
            metadata={"project_id": project.id, "all_verified": all_verified},
            source_type="task_result",
            source_ref=project.root_path,
            project_id=project.id,
        )
        await self._event_bus.publish(
            topic="dev.verification_completed",
            source="dev_agent",
            payload=summary.model_dump(),
        )
        return summary

    async def generate_implementation_plan(
        self, project_id: str, goal: str, *, actor: str = "dev_agent"
    ) -> TaskRecord:
        project = await self.require_project(project_id)
        analysis = await self.analyze_project(project_id)
        recalled = await self._memory.search(
            f"{project.name} {goal}",
            project_id=project.id,
            for_cloud=True,
            limit=5,
        )

        steps: list[PlannedStepInput] = []
        if self._ai.any_configured():
            context_payload = json.dumps(
                {
                    "project": analysis.model_dump(exclude={"security_findings"}),
                    "security_findings_count": len(analysis.security_findings),
                    "recalled_memories": [m.content for m in recalled],
                    "goal": goal,
                }
            )
            # Scan outbound code/repo context for secrets before calling Cloud AI
            findings = self._egress.inspect_text(context_payload)
            if not findings:
                try:
                    ai_resp = await self._ai.complete(
                        AIRequest(
                            system_prompt=(
                                "Produce a concise JSON object with 'steps' "
                                "(each having 'title' and 'description') for the maintenance goal. "
                                "Never invent tool names."
                            ),
                            messages=[ChatMessage(role="user", content=context_payload)],
                            temperature=0.2,
                            json_mode=True,
                        )
                    )
                    if isinstance(ai_resp.parsed_json, dict):
                        for raw in ai_resp.parsed_json.get("steps") or []:
                            steps.append(
                                PlannedStepInput(
                                    title=str(raw.get("title") or "Implementation step"),
                                    description=str(raw.get("description") or ""),
                                )
                            )
                except Exception:
                    steps = []

        if not steps:
            steps = [
                PlannedStepInput(
                    title=f"Analyze repository '{project.name}'",
                    description="Inspect structure, git state, and static security findings.",
                    tool_name="dev.analyze_project",
                    tool_args={"project_id": project.id},
                ),
                PlannedStepInput(
                    title="Verify baseline test and lint suite",
                    description="Run configured allowlisted verification commands.",
                    tool_name="dev.verify_project",
                    tool_args={"project_id": project.id},
                ),
            ]

        return await self._planner.create_task(
            f"[{project.name}] {goal}",
            session_id=f"dev:{project.id}",
            steps=steps,
            use_ai=False,
            actor=actor,
        )

    async def generate_docs(self, project_id: str) -> dict[str, Any]:
        analysis = await self.analyze_project(project_id)
        doc_lines = [
            f"# {analysis.name} — Technical Overview",
            "",
            f"- **Root**: `{analysis.root_path}`",
            f"- **Detected Stack**: {', '.join(analysis.stack) or 'unknown'}",
            f"- **Files Indexed**: {analysis.total_files}",
            f"- **Git Branch**: {analysis.git_branch or 'none'} (dirty={analysis.git_dirty})",
            f"- **Static Findings**: {len(analysis.security_findings)}",
            "",
            "## Key Files",
            *[f"- `{f}`" for f in analysis.key_files[:15]],
        ]
        if analysis.package_scripts:
            doc_lines.append("")
            doc_lines.append("## Package Scripts")
            for k, v in analysis.package_scripts.items():
                doc_lines.append(f"- `{k}`: `{v}`")
        return {
            "project_id": analysis.project_id,
            "markdown": "\n".join(doc_lines),
            "generated_at_utc": _utc_now_iso(),
        }

    async def run_sensitive_operation(
        self,
        *,
        project_id: str,
        operation: Literal["git_push", "git_reset_hard", "db_migration", "production_deploy"],
        target: str = "",
        approval_id: str | None = None,
        actor: str = "dev_agent",
    ) -> dict[str, Any]:
        """Gate Git push, hard reset, DB migrations, and prod deployments behind approval."""
        project = await self.require_project(project_id)
        if approval_id:
            await self._permissions.verify_approved(approval_id, f"dev.sensitive:{operation}")
        else:
            apr = await self._permissions.request_approval(
                action=f"Execute sensitive dev operation '{operation}' on {project.name}",
                tool_name=f"dev.sensitive:{operation}",
                risk_level=RiskLevel.CRITICAL,
                arguments={"project_id": project.id, "operation": operation, "target": target},
                reason=f"Operation '{operation}' requires explicit owner approval.",
                requested_by=actor,
            )
            raise ApprovalRequiredError(apr)

        root = Path(project.root_path)
        if operation == "git_push":
            branch = target.strip() or "HEAD"
            rc, out, err, dur = await self._run_argv(["git", "push", "origin", branch], root)
            return {
                "operation": operation,
                "exit_code": rc,
                "output": out or err,
                "duration_ms": dur,
            }
        if operation == "git_reset_hard":
            ref = target.strip() or "HEAD"
            rc, out, err, dur = await self._run_argv(["git", "reset", "--hard", ref], root)
            return {
                "operation": operation,
                "exit_code": rc,
                "output": out or err,
                "duration_ms": dur,
            }
        if operation in {"db_migration", "production_deploy"}:
            if operation not in project.allowed_commands:
                raise PolicyViolationError(
                    f"Project '{project.name}' has no allowlisted '{operation}' command."
                )
            rep = await self.run_project_command(project_id, operation, actor=actor)
            return rep.model_dump()
        raise ValueError(f"Unsupported sensitive dev operation '{operation}'.")

    async def monitor_deployed_app(
        self, project_id: str, *, url: str | None = None, timeout_seconds: float = 5.0
    ) -> dict[str, Any]:
        project = await self.require_project(project_id)
        target_url = (url or project.deploy_url or "").strip()
        if not target_url:
            raise ValueError(f"No deploy URL configured or provided for project '{project.name}'.")
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=True) as client:
                resp = await client.get(target_url)
            available = resp.status_code < 400
            payload = {
                "project_id": project.id,
                "url": str(resp.url),
                "available": available,
                "status_code": resp.status_code,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "checked_at_utc": _utc_now_iso(),
            }
        except httpx.HTTPError as exc:
            payload = {
                "project_id": project.id,
                "url": target_url,
                "available": False,
                "status_code": None,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "error": str(exc),
                "checked_at_utc": _utc_now_iso(),
            }
        await self._event_bus.publish(
            topic="dev.deploy_checked",
            source="dev_agent",
            payload=payload,
        )
        return payload
