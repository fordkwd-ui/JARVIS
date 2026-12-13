"""Subsystem 4: Structured Tool Registry with schemas, timeouts, side-effects, and verifiers."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil
from pydantic import BaseModel, Field

from backend.app.events import EventBus
from backend.core.permissions import (
    ApprovalRequiredError,
    PermissionEngine,
    PermissionLevel,
    PolicyViolationError,
    RiskLevel,
)
from backend.storage.audit import AuditMonitor
from backend.storage.memory import MemoryStore, SourceType

if TYPE_CHECKING:
    from backend.security.credentials import SecretRegistry
    from backend.storage.database import DatabaseManager


class ToolExecutionError(RuntimeError):
    """Raised when a tool invocation fails validation or execution."""


class SideEffectClass(StrEnum):
    READ_ONLY = "read_only"
    IDEMPOTENT_WRITE = "idempotent_write"
    EXTERNAL_SIDE_EFFECT = "external_side_effect"


class VerificationOutcome(BaseModel):
    verified: bool
    method: str
    evidence: str


class ToolContext(BaseModel):
    actor: str = "system"
    session_id: str = "default"
    approval_id: str | None = None
    task_id: str | None = None
    owner_id: str | None = None
    consume_approval: bool = True
    ai_generated: bool = False


class GenericToolOutput(BaseModel):
    """Fallback output schema for simple test tools that do not specify a custom model."""

    model_config = {"extra": "allow"}


ToolVerifier = Callable[[Any, dict[str, Any], ToolContext], Awaitable[VerificationOutcome]]


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    category: str
    risk_level: RiskLevel
    requires_approval: bool
    input_model: type[BaseModel]
    handler: Callable[[Any, ToolContext], Awaitable[dict[str, Any]]]
    output_model: type[BaseModel] = GenericToolOutput
    timeout_seconds: float = 30.0
    side_effect: SideEffectClass = SideEffectClass.READ_ONLY
    verification_method: str = "schema_validation"
    verifier: ToolVerifier | None = None
    permission_level: PermissionLevel | None = None


class ToolSummary(BaseModel):
    name: str
    description: str
    category: str
    risk_level: RiskLevel
    permission_level: PermissionLevel = PermissionLevel.LEVEL_1_READ_ONLY
    requires_approval: bool
    timeout_seconds: float
    side_effect: SideEffectClass
    verification_method: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]


class ToolExecutionResult(BaseModel):
    tool_name: str
    success: bool
    duration_ms: float
    side_effect: SideEffectClass = SideEffectClass.READ_ONLY
    output: dict[str, Any] = Field(default_factory=dict)
    verification: VerificationOutcome | None = None
    timed_out: bool = False
    error: str | None = None


class ToolRegistry:
    """Central typed registry of deterministic & automation tools."""

    def __init__(
        self,
        permissions: PermissionEngine,
        event_bus: EventBus,
        audit: AuditMonitor,
        *,
        db: DatabaseManager | None = None,
        secrets: SecretRegistry | None = None,
    ) -> None:
        self._permissions = permissions
        self._event_bus = event_bus
        self._audit = audit
        self._db = db
        self._secrets = secrets
        self._tools: dict[str, ToolDefinition] = {}

    async def _persist_execution(
        self,
        *,
        tool: ToolDefinition,
        ctx: ToolContext,
        arguments: dict[str, Any],
        success: bool,
        duration_ms: float,
        timed_out: bool,
        verification: VerificationOutcome | None = None,
        error: str | None = None,
    ) -> None:
        if self._db is None:
            return
        args_str = json.dumps(arguments, default=str)
        if self._secrets is not None:
            args_str = self._secrets.redact(args_str)
        ver_str = json.dumps(verification.model_dump()) if verification is not None else None
        try:
            await self._db.execute(
                """
                INSERT INTO tool_executions (
                    id, session_id, actor, tool_name, arguments_json,
                    success, duration_ms, timed_out, side_effect,
                    verification_json, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"texec_{uuid.uuid4().hex[:16]}",
                    ctx.session_id,
                    ctx.actor,
                    tool.name,
                    args_str[:4000],
                    1 if success else 0,
                    duration_ms,
                    1 if timed_out else 0,
                    tool.side_effect.value,
                    ver_str,
                    error,
                    datetime.now(UTC).isoformat(),
                ),
            )
        except RuntimeError:
            # Database may not be initialized in standalone unit tests
            return

    def register(self, definition: ToolDefinition) -> None:
        if definition.name in self._tools:
            raise ValueError(f"Tool '{definition.name}' is already registered.")
        self._tools[definition.name] = definition

    def has_tool(self, name: str) -> bool:
        return name in self._tools

    def get(self, name: str) -> ToolDefinition:
        if name not in self._tools:
            raise KeyError(f"Tool '{name}' is not registered.")
        return self._tools[name]

    def list_tools(self) -> list[ToolSummary]:
        return [
            ToolSummary(
                name=tool.name,
                description=tool.description,
                category=tool.category,
                risk_level=tool.risk_level,
                permission_level=(
                    tool.permission_level
                    or self._permissions.resolve_permission_level(
                        risk_level=tool.risk_level,
                        requires_approval=tool.requires_approval,
                        side_effect=tool.side_effect.value,
                        tool_name=tool.name,
                    )
                ),
                requires_approval=tool.requires_approval,
                timeout_seconds=tool.timeout_seconds,
                side_effect=tool.side_effect,
                verification_method=tool.verification_method,
                input_schema=tool.input_model.model_json_schema(),
                output_schema=tool.output_model.model_json_schema(),
            )
            for tool in sorted(self._tools.values(), key=lambda t: t.name)
        ]

    def validate_call(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        actor: str = "system",
        ai_generated: bool = False,
    ) -> BaseModel:
        """Validate tool existence, parameter schema, and permission policy without executing."""
        tool = self.get(name)
        raw_input = dict(arguments or {})
        validated = tool.input_model.model_validate(raw_input)
        merged_args = {**raw_input, **validated.model_dump()}
        self._permissions.evaluate(
            tool_name=tool.name,
            risk_level=tool.risk_level,
            requires_approval=tool.requires_approval,
            arguments=merged_args,
            side_effect=tool.side_effect.value,
            actor=actor,
            ai_generated=ai_generated,
        )
        return validated

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        context: ToolContext | None = None,
        timeout_override: float | None = None,
    ) -> ToolExecutionResult:
        ctx = context or ToolContext()
        tool = self.get(name)
        raw_input = dict(arguments or {})
        validated_args = tool.input_model.model_validate(raw_input)
        raw_dict = validated_args.model_dump()
        eval_dict = {**raw_input, **raw_dict}

        decision = self._permissions.evaluate(
            tool_name=tool.name,
            risk_level=tool.risk_level,
            requires_approval=tool.requires_approval,
            arguments=eval_dict,
            side_effect=tool.side_effect.value,
            actor=ctx.actor,
            ai_generated=ctx.ai_generated,
        )

        if decision.requires_approval:
            if ctx.ai_generated and not ctx.task_id:
                # AI-generated direct tool calls can never self-supply an approval_id
                approval = await self._permissions.request_approval(
                    action=f"Execute Level-3 tool {tool.name}",
                    tool_name=tool.name,
                    risk_level=tool.risk_level,
                    arguments=raw_dict,
                    reason=decision.reason,
                    requested_by=ctx.actor,
                    task_id=ctx.task_id,
                    owner_id=ctx.owner_id,
                )
                raise ApprovalRequiredError(approval)
            if ctx.approval_id:
                await self._permissions.verify_approved(
                    ctx.approval_id,
                    tool.name,
                    task_id=ctx.task_id,
                    arguments=raw_dict,
                    owner_id=ctx.owner_id,
                    consume=ctx.consume_approval,
                )
            else:
                approval = await self._permissions.request_approval(
                    action=f"Execute Level-3 tool {tool.name}",
                    tool_name=tool.name,
                    risk_level=tool.risk_level,
                    arguments=raw_dict,
                    reason=decision.reason,
                    requested_by=ctx.actor,
                    task_id=ctx.task_id,
                    owner_id=ctx.owner_id,
                )
                raise ApprovalRequiredError(approval)

        await self._event_bus.publish(
            topic="tool.started",
            source="tool_registry",
            payload={
                "tool_name": tool.name,
                "actor": ctx.actor,
                "side_effect": tool.side_effect.value,
            },
        )
        effective_timeout = timeout_override or tool.timeout_seconds
        started = time.perf_counter()
        try:
            raw_output = await asyncio.wait_for(
                tool.handler(validated_args, ctx),
                timeout=effective_timeout,
            )
            validated_out = tool.output_model.model_validate(raw_output)
            out_dict = validated_out.model_dump()

            if tool.verifier is not None:
                verification = await tool.verifier(validated_args, out_dict, ctx)
            else:
                verification = VerificationOutcome(
                    verified=True,
                    method=tool.verification_method,
                    evidence="Output validated against Pydantic schema.",
                )

            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            await self._audit.record(
                event_type="tool.executed",
                subsystem="tools",
                actor=ctx.actor,
                severity="info" if verification.verified else "warning",
                summary=f"Executed tool {tool.name} (verified={verification.verified})",
                details={
                    "duration_ms": duration_ms,
                    "session_id": ctx.session_id,
                    "side_effect": tool.side_effect.value,
                    "verified": verification.verified,
                },
            )
            await self._event_bus.publish(
                topic="tool.completed",
                source="tool_registry",
                payload={
                    "tool_name": tool.name,
                    "duration_ms": duration_ms,
                    "verified": verification.verified,
                },
            )
            await self._persist_execution(
                tool=tool,
                ctx=ctx,
                arguments=raw_dict,
                success=verification.verified,
                duration_ms=duration_ms,
                timed_out=False,
                verification=verification,
                error=None
                if verification.verified
                else f"Verification failed: {verification.evidence}",
            )
            return ToolExecutionResult(
                tool_name=tool.name,
                success=verification.verified,
                duration_ms=duration_ms,
                side_effect=tool.side_effect,
                output=out_dict,
                verification=verification,
                error=None
                if verification.verified
                else f"Verification failed: {verification.evidence}",
            )
        except TimeoutError:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            err = f"Tool '{tool.name}' timed out after {effective_timeout}s."
            await self._audit.record(
                event_type="tool.timed_out",
                subsystem="tools",
                actor=ctx.actor,
                severity="error",
                summary=err,
                details={"duration_ms": duration_ms, "side_effect": tool.side_effect.value},
            )
            await self._event_bus.publish(
                topic="tool.failed",
                source="tool_registry",
                payload={"tool_name": tool.name, "error": err, "timed_out": True},
            )
            await self._persist_execution(
                tool=tool,
                ctx=ctx,
                arguments=raw_dict,
                success=False,
                duration_ms=duration_ms,
                timed_out=True,
                error=err,
            )
            return ToolExecutionResult(
                tool_name=tool.name,
                success=False,
                duration_ms=duration_ms,
                side_effect=tool.side_effect,
                timed_out=True,
                error=err,
            )
        except Exception as exc:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            await self._audit.record(
                event_type="tool.failed",
                subsystem="tools",
                actor=ctx.actor,
                severity="error",
                summary=f"Tool {tool.name} failed: {exc}",
                details={"duration_ms": duration_ms},
            )
            await self._event_bus.publish(
                topic="tool.failed",
                source="tool_registry",
                payload={"tool_name": tool.name, "error": str(exc)},
            )
            await self._persist_execution(
                tool=tool,
                ctx=ctx,
                arguments=raw_dict,
                success=False,
                duration_ms=duration_ms,
                timed_out=False,
                error=str(exc),
            )
            return ToolExecutionResult(
                tool_name=tool.name,
                success=False,
                duration_ms=duration_ms,
                side_effect=tool.side_effect,
                error=str(exc),
            )


# --- Built-in deterministic tool input/output schemas ---


class EmptyInput(BaseModel):
    pass


class TimeNowOutput(BaseModel):
    utc_iso: str
    local_iso: str


class ProcessListInput(BaseModel):
    limit: int = Field(default=15, ge=1, le=50)


class ProcessListOutput(BaseModel):
    processes: list[dict[str, Any]]


class DirListInput(BaseModel):
    path: str = "."
    limit: int = Field(default=50, ge=1, le=200)


class DirListOutput(BaseModel):
    directory: str
    entries: list[dict[str, Any]]


class FileReadInput(BaseModel):
    path: str
    max_chars: int = Field(default=8000, ge=100, le=50000)


class FileReadOutput(BaseModel):
    path: str
    truncated: bool
    content: str


class MemorySearchInput(BaseModel):
    query: str
    namespace: str | None = None
    limit: int = Field(default=5, ge=1, le=25)


class MemorySearchOutput(BaseModel):
    matches: list[dict[str, Any]]


class MemoryStoreInput(BaseModel):
    content: str = Field(min_length=1)
    key: str = ""
    namespace: str = "default"
    tags: list[str] = Field(default_factory=list)
    importance: float = Field(default=0.5, ge=0.0, le=1.0)
    source_type: SourceType = "user_confirmed"
    user_confirmed: bool = True
    project_id: str | None = None
    restricted: bool = False


class MemoryStoreOutput(BaseModel):
    stored: dict[str, Any]


class PytestRunInput(BaseModel):
    target: str = "tests"
    keyword: str = ""


class PytestRunOutput(BaseModel):
    target: str
    exit_code: int
    passed: int
    failed: int
    skipped: int
    summary: str


def register_core_tools(
    registry: ToolRegistry,
    *,
    permissions: PermissionEngine,
    memory: MemoryStore,
    audit: AuditMonitor,
) -> None:
    """Register JARVIS built-in deterministic system, filesystem, memory, and test tools."""

    async def handle_time_now(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        return {
            "utc_iso": datetime.now(UTC).isoformat(),
            "local_iso": datetime.now().astimezone().isoformat(),
        }

    async def handle_telemetry(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        return audit.collect_system_telemetry().model_dump()

    async def handle_list_processes(args: ProcessListInput, _ctx: ToolContext) -> dict[str, Any]:
        procs: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                info = proc.info
                rss_mb = round(
                    (info["memory_info"].rss if info["memory_info"] else 0) / (1024 * 1024), 2
                )
                procs.append({"pid": info["pid"], "name": info["name"], "rss_mb": rss_mb})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        procs.sort(key=lambda item: item["rss_mb"], reverse=True)
        return {"processes": procs[: args.limit]}

    async def handle_list_dir(args: DirListInput, _ctx: ToolContext) -> dict[str, Any]:
        resolved = permissions.validate_read_path(args.path)
        if not resolved.is_dir():
            raise ToolExecutionError(f"'{resolved}' is not a directory.")
        entries = []
        for entry in sorted(resolved.iterdir(), key=lambda p: p.name.lower())[: args.limit]:
            entries.append(
                {
                    "name": entry.name,
                    "is_dir": entry.is_dir(),
                    "size_bytes": entry.stat().st_size if entry.is_file() else None,
                }
            )
        return {"directory": str(resolved), "entries": entries}

    async def verify_dir_list(
        _args: DirListInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        path = Path(output["directory"])
        exists = await asyncio.to_thread(lambda: path.exists() and path.is_dir())
        return VerificationOutcome(
            verified=exists,
            method="filesystem_dir_check",
            evidence=f"Directory exists={exists}: {path}",
        )

    async def handle_read_text(args: FileReadInput, _ctx: ToolContext) -> dict[str, Any]:
        resolved = permissions.validate_read_path(args.path)
        if not resolved.is_file():
            raise ToolExecutionError(f"'{resolved}' is not a file.")
        content = resolved.read_text(encoding="utf-8", errors="replace")
        truncated = len(content) > args.max_chars
        return {
            "path": str(resolved),
            "truncated": truncated,
            "content": content[: args.max_chars],
        }

    async def verify_file_read(
        _args: FileReadInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        path = Path(output["path"])
        exists, size_bytes = await asyncio.to_thread(
            lambda: (path.exists() and path.is_file(), path.stat().st_size if path.exists() else 0)
        )
        return VerificationOutcome(
            verified=exists,
            method="filesystem_file_check",
            evidence=f"File exists={exists}, bytes={size_bytes}",
        )

    async def handle_memory_search(args: MemorySearchInput, _ctx: ToolContext) -> dict[str, Any]:
        results = await memory.search(args.query, namespace=args.namespace, limit=args.limit)
        return {"matches": [r.model_dump() for r in results]}

    async def handle_memory_store(args: MemoryStoreInput, ctx: ToolContext) -> dict[str, Any]:
        record = await memory.store(
            args.content,
            key=args.key,
            namespace=args.namespace,
            tags=args.tags,
            importance=args.importance,
            source_type=args.source_type,
            source_ref=f"tool:{ctx.actor}:{ctx.session_id}",
            user_confirmed=args.user_confirmed,
            project_id=args.project_id,
            restricted=args.restricted,
        )
        return {"stored": record.model_dump()}

    async def verify_memory_store(
        _args: MemoryStoreInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        mem_id = str((output.get("stored") or {}).get("id") or "")
        found = await memory.get(mem_id) if mem_id else None
        return VerificationOutcome(
            verified=found is not None,
            method="sqlite_memory_readback",
            evidence=f"Persisted memory id={mem_id} readable={found is not None}",
        )

    async def handle_run_pytest(args: PytestRunInput, _ctx: ToolContext) -> dict[str, Any]:
        if any(ch in args.target for ch in (";", "&", "|", "`", "$", "..")):
            raise PolicyViolationError("Invalid characters in pytest target.")
        resolved_target = permissions.validate_read_path(args.target)
        if not resolved_target.exists():
            raise ToolExecutionError(f"Pytest target '{resolved_target}' does not exist.")
        cmd = [sys.executable, "-m", "pytest", str(resolved_target), "-q"]
        if args.keyword.strip():
            if not re.fullmatch(r"[A-Za-z0-9_ .-]{1,80}", args.keyword.strip()):
                raise PolicyViolationError("Invalid pytest -k keyword filter.")
            cmd.extend(["-k", args.keyword.strip()])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(permissions._settings.jarvis_workspace_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await proc.communicate()
        text = stdout.decode("utf-8", errors="replace").strip()
        last_line = text.splitlines()[-1] if text else ""
        passed = int(m.group(1)) if (m := re.search(r"(\d+)\s+passed", text)) else 0
        failed = int(m.group(1)) if (m := re.search(r"(\d+)\s+failed", text)) else 0
        skipped = int(m.group(1)) if (m := re.search(r"(\d+)\s+skipped", text)) else 0
        return {
            "target": str(resolved_target),
            "exit_code": int(proc.returncode or 0),
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "summary": last_line[:400],
        }

    async def verify_pytest_run(
        _args: PytestRunInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        ok = int(output.get("exit_code", 1)) == 0 and int(output.get("failed", 0)) == 0
        return VerificationOutcome(
            verified=ok,
            method="pytest_exit_code_and_counts",
            evidence=(
                f"exit_code={output.get('exit_code')}, "
                f"passed={output.get('passed')}, failed={output.get('failed')}"
            ),
        )

    for definition in (
        ToolDefinition(
            name="time.now",
            description="Return current UTC and local ISO-8601 timestamps.",
            category="system",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            output_model=TimeNowOutput,
            timeout_seconds=5.0,
            side_effect=SideEffectClass.READ_ONLY,
            verification_method="schema_validation",
            handler=handle_time_now,
        ),
        ToolDefinition(
            name="system.telemetry",
            description="Collect real-time OS CPU, memory, disk, and process metrics.",
            category="system",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            verification_method="psutil_non_empty_metrics",
            handler=handle_telemetry,
        ),
        ToolDefinition(
            name="system.list_processes",
            description="List top running processes sorted by resident memory usage.",
            category="system",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=ProcessListInput,
            output_model=ProcessListOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            verification_method="schema_validation",
            handler=handle_list_processes,
        ),
        ToolDefinition(
            name="fs.list_dir",
            description="List files and subdirectories inside an allowlisted directory.",
            category="filesystem",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=DirListInput,
            output_model=DirListOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            verification_method="filesystem_dir_check",
            verifier=verify_dir_list,
            handler=handle_list_dir,
        ),
        ToolDefinition(
            name="fs.read_text",
            description="Read UTF-8 text from an allowlisted file path.",
            category="filesystem",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=FileReadInput,
            output_model=FileReadOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            verification_method="filesystem_file_check",
            verifier=verify_file_read,
            handler=handle_read_text,
        ),
        ToolDefinition(
            name="memory.search",
            description="Search persistent long-term memory using SQLite FTS5.",
            category="memory",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=MemorySearchInput,
            output_model=MemorySearchOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            verification_method="schema_validation",
            handler=handle_memory_search,
        ),
        ToolDefinition(
            name="memory.store",
            description="Persist a fact or note into SQLite FTS5 memory.",
            category="memory",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=MemoryStoreInput,
            output_model=MemoryStoreOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.IDEMPOTENT_WRITE,
            verification_method="sqlite_memory_readback",
            verifier=verify_memory_store,
            handler=handle_memory_store,
        ),
        ToolDefinition(
            name="dev.run_pytest",
            description="Run pytest on an allowlisted test file or directory inside the workspace.",
            category="coding",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=PytestRunInput,
            output_model=PytestRunOutput,
            timeout_seconds=60.0,
            side_effect=SideEffectClass.READ_ONLY,
            verification_method="pytest_exit_code_and_counts",
            verifier=verify_pytest_run,
            handler=handle_run_pytest,
        ),
    ):
        registry.register(definition)
