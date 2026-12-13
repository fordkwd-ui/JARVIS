"""Subsystem 5: Persistent 9-state Task Planning, Execution, Adaptation, and Verification Engine."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from backend.ai.base import AIRequest, ChatMessage
from backend.ai.manager import CloudAIManager
from backend.app.events import EventBus
from backend.core.permissions import ApprovalRequiredError, PolicyViolationError
from backend.core.tools import (
    SideEffectClass,
    ToolContext,
    ToolRegistry,
    VerificationOutcome,
)
from backend.security.sanitization import UNTRUSTED_DATA_SYSTEM_RULE
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager
from backend.storage.memory import MemoryStore


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class TaskStatus(StrEnum):
    QUEUED = "QUEUED"
    PLANNING = "PLANNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    EXECUTING = "EXECUTING"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    INTERRUPTED = "INTERRUPTED"


class StepStatus(StrEnum):
    PENDING = "PENDING"
    EXECUTING = "EXECUTING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    INTERRUPTED = "INTERRUPTED"
    SKIPPED = "SKIPPED"


class PlannedStepInput(BaseModel):
    title: str = Field(min_length=1)
    description: str = ""
    tool_name: str | None = None
    tool_args: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: float | None = Field(default=None, ge=0.05, le=600.0)
    max_retries: int = Field(default=1, ge=0, le=3)


class TaskVerificationReport(BaseModel):
    verified: bool
    checks_passed: int
    checks_total: int
    summary: str
    step_outcomes: list[dict[str, Any]] = Field(default_factory=list)


class TaskStepRecord(BaseModel):
    id: str
    task_id: str
    step_index: int
    title: str
    description: str
    tool_name: str | None = None
    tool_args: dict[str, Any] = Field(default_factory=dict)
    side_effect: SideEffectClass = SideEffectClass.READ_ONLY
    timeout_seconds: float = 30.0
    max_retries: int = 1
    attempt_count: int = 0
    status: StepStatus
    approval_id: str | None = None
    output: dict[str, Any] | None = None
    verification: VerificationOutcome | None = None
    error: str | None = None
    started_at: str | None = None
    completed_at: str | None = None


class TaskRecord(BaseModel):
    id: str
    goal: str
    objective: str = ""
    session_id: str
    status: TaskStatus
    harness: str = "jarvis"
    hermes_run_id: str | None = None
    plan_source: str
    clarification_needed: bool = False
    clarification_question: str | None = None
    recalled_memory_ids: list[str] = Field(default_factory=list)
    verification: TaskVerificationReport | None = None
    result_summary: str | None = None
    error: str | None = None
    cancel_requested: bool = False
    steps: list[TaskStepRecord] = Field(default_factory=list)
    created_at: str
    updated_at: str
    completed_at: str | None = None


class TaskPlanner:
    """Manages persistent 9-state task planning, execution, adaptation, and verification."""

    def __init__(
        self,
        db: DatabaseManager,
        ai_manager: CloudAIManager,
        tools: ToolRegistry,
        event_bus: EventBus,
        audit: AuditMonitor,
        memory: MemoryStore | None = None,
        *,
        max_concurrent_tasks: int = 1,
    ) -> None:
        self._db = db
        self._ai = ai_manager
        self._tools = tools
        self._event_bus = event_bus
        self._audit = audit
        self._memory = memory
        self._active_cancel_flags: set[str] = set()
        self._execution_semaphore = asyncio.Semaphore(max(1, max_concurrent_tasks))

    async def recover_interrupted_tasks(self) -> int:
        """Mark any tasks/steps left mid-flight during an unclean shutdown as INTERRUPTED."""
        now = _utc_now_iso()
        mid_states = (
            TaskStatus.PLANNING.value,
            TaskStatus.EXECUTING.value,
            TaskStatus.VERIFYING.value,
        )
        rows = await self._db.fetch_all(
            "SELECT id FROM tasks WHERE status IN (?, ?, ?)",
            mid_states,
        )
        for row in rows:
            tid = row["id"]
            await self._db.execute(
                "UPDATE task_steps SET status = ? WHERE task_id = ? AND status = ?",
                (StepStatus.INTERRUPTED.value, tid, StepStatus.EXECUTING.value),
            )
            await self._db.execute(
                "UPDATE tasks SET status = ?, error = ?, updated_at = ? WHERE id = ?",
                (
                    TaskStatus.INTERRUPTED.value,
                    "Process restarted while task was in progress.",
                    now,
                    tid,
                ),
            )
            await self._audit.record(
                event_type="task.interrupted",
                subsystem="planner",
                severity="warning",
                summary=f"Marked interrupted task {tid} on startup",
            )
        return len(rows)

    async def _transition_task(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        error: str | None = None,
        result_summary: str | None = None,
        verification: TaskVerificationReport | None = None,
        completed_at: str | None = None,
    ) -> None:
        now = _utc_now_iso()
        await self._db.execute(
            """
            UPDATE tasks
            SET status = ?,
                error = COALESCE(?, error),
                result_summary = COALESCE(?, result_summary),
                verification_json = COALESCE(?, verification_json),
                completed_at = COALESCE(?, completed_at),
                updated_at = ?
            WHERE id = ?
            """,
            (
                status.value,
                error,
                result_summary,
                verification.model_dump_json() if verification else None,
                completed_at,
                now,
                task_id,
            ),
        )
        await self._event_bus.publish(
            topic="task.state_changed",
            source="planner",
            payload={"task_id": task_id, "status": status.value, "error": error},
        )

    async def create_task(
        self,
        goal: str,
        *,
        session_id: str = "default",
        steps: list[PlannedStepInput] | None = None,
        use_ai: bool = True,
        actor: str = "user",
        harness: str = "jarvis",
    ) -> TaskRecord:
        now = _utc_now_iso()
        task_id = f"tsk_{uuid.uuid4().hex[:16]}"
        await self._db.execute(
            """
            INSERT INTO tasks (
                id, goal, objective, session_id, status, harness, plan_source,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                goal,
                goal.strip(),
                session_id,
                TaskStatus.QUEUED.value,
                harness,
                "pending",
                now,
                now,
            ),
        )
        await self._transition_task(task_id, TaskStatus.PLANNING)

        recalled_ids: list[str] = []
        if self._memory is not None:
            memories = await self._memory.search(goal, for_cloud=True, limit=5)
            recalled_ids = [m.id for m in memories]

        clarification_needed = False
        clarification_question: str | None = None
        objective = goal.strip()
        plan_source = "manual"
        planned_steps = list(steps or [])

        if not planned_steps:
            if len(objective) < 3:
                clarification_needed = True
                clarification_question = "Please specify a clear goal or action for JARVIS."
                plan_source = "clarification"
            elif use_ai and self._ai.any_configured():
                ai_plan = await self._generate_ai_plan(goal, recalled_ids)
                objective = ai_plan.get("objective") or objective
                clarification_needed = bool(ai_plan.get("clarification_needed", False))
                clarification_question = ai_plan.get("clarification_question")
                raw_steps = ai_plan.get("steps") or []
                planned_steps = [PlannedStepInput.model_validate(item) for item in raw_steps]
                plan_source = "cloud_ai"
            else:
                planned_steps = self._build_deterministic_plan(goal)
                plan_source = "deterministic"

        # Validate every selected tool and argument schema against the registered tool boundary
        validated_steps: list[tuple[PlannedStepInput, SideEffectClass, float]] = []
        is_ai_plan = plan_source == "cloud_ai"
        try:
            for step in planned_steps:
                if step.tool_name:
                    tool_def = self._tools.get(step.tool_name)
                    self._tools.validate_call(
                        step.tool_name,
                        step.tool_args,
                        actor=actor,
                        ai_generated=is_ai_plan,
                    )
                    validated_steps.append(
                        (
                            step,
                            tool_def.side_effect,
                            step.timeout_seconds or tool_def.timeout_seconds,
                        )
                    )
                else:
                    validated_steps.append(
                        (step, SideEffectClass.READ_ONLY, step.timeout_seconds or 30.0)
                    )
        except (KeyError, PolicyViolationError, Exception) as exc:
            await self._db.execute(
                """
                UPDATE tasks
                SET objective = ?, plan_source = ?, recalled_memory_ids_json = ?,
                    status = ?, error = ?, updated_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (
                    objective,
                    plan_source,
                    json.dumps(recalled_ids),
                    TaskStatus.FAILED.value,
                    f"Plan validation rejected invalid/unregistered tool call: {exc}",
                    _utc_now_iso(),
                    _utc_now_iso(),
                    task_id,
                ),
            )
            failed = await self.get_task(task_id)
            assert failed is not None
            return failed

        for idx, (step, side_effect, timeout_s) in enumerate(validated_steps):
            step_id = f"stp_{uuid.uuid4().hex[:16]}"
            await self._db.execute(
                """
                INSERT INTO task_steps (
                    id, task_id, step_index, title, description, tool_name, tool_args_json,
                    side_effect, timeout_seconds, max_retries, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    step_id,
                    task_id,
                    idx,
                    step.title,
                    step.description,
                    step.tool_name,
                    json.dumps(step.tool_args),
                    side_effect.value,
                    timeout_s,
                    0 if side_effect == SideEffectClass.EXTERNAL_SIDE_EFFECT else step.max_retries,
                    StepStatus.PENDING.value,
                ),
            )

        final_create_status = (
            TaskStatus.AWAITING_APPROVAL if clarification_needed else TaskStatus.QUEUED
        )
        await self._db.execute(
            """
            UPDATE tasks
            SET objective = ?, plan_source = ?, clarification_needed = ?,
                clarification_question = ?, recalled_memory_ids_json = ?,
                status = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                objective,
                plan_source,
                1 if clarification_needed else 0,
                clarification_question,
                json.dumps(recalled_ids),
                final_create_status.value,
                _utc_now_iso(),
                task_id,
            ),
        )
        task = await self.get_task(task_id)
        assert task is not None
        await self._audit.record(
            event_type="task.created",
            subsystem="planner",
            actor=actor,
            summary=f"Planned task {task_id} ({plan_source}, {len(validated_steps)} steps)",
            details={"task_id": task_id, "status": final_create_status.value},
        )
        await self._event_bus.publish(
            topic="task.created",
            source="planner",
            payload=task.model_dump(mode="json"),
        )
        return task

    async def _generate_ai_plan(self, goal: str, recalled_ids: list[str]) -> dict[str, Any]:
        tool_list = [
            {
                "name": t.name,
                "description": t.description,
                "side_effect": t.side_effect.value,
                "schema": t.input_schema,
            }
            for t in self._tools.list_tools()
        ]
        prompt = (
            "Identify the objective, determine if clarification is required, and decompose "
            "the goal into a JSON object with keys: "
            "'objective' (str), 'clarification_needed' (bool), "
            "'clarification_question' (str|null), and 'steps' (array of objects with "
            "title, description, tool_name, tool_args). "
            "Use ONLY registered tool_name values from the catalog or null.\n"
            f"Recalled memory count: {len(recalled_ids)}\n"
            f"Registered tools: {json.dumps(tool_list)}\n"
            f"User command: {goal}"
        )
        resp = await self._ai.complete(
            AIRequest(
                system_prompt=(
                    "You are JARVIS task planner. Return valid JSON only. "
                    f"{UNTRUSTED_DATA_SYSTEM_RULE}"
                ),
                messages=[ChatMessage(role="user", content=prompt)],
                temperature=0.1,
                json_mode=True,
            )
        )
        return json.loads(resp.content)

    def _build_deterministic_plan(self, goal: str) -> list[PlannedStepInput]:
        lower = goal.lower()
        steps: list[PlannedStepInput] = []
        if any(k in lower for k in ("telemetry", "cpu", "ram", "memory usage", "health", "system")):
            steps.append(
                PlannedStepInput(
                    title="Collect live system telemetry",
                    description="Gather real CPU, memory, disk, and process metrics.",
                    tool_name="system.telemetry",
                    tool_args={},
                )
            )
        if any(k in lower for k in ("process", "processes")):
            steps.append(
                PlannedStepInput(
                    title="Inspect top processes",
                    description="List highest-memory running processes.",
                    tool_name="system.list_processes",
                    tool_args={"limit": 10},
                )
            )
        if any(k in lower for k in ("window", "active")):
            steps.append(
                PlannedStepInput(
                    title="Inspect active Windows foreground window",
                    description="Query active window title and process via Win32 API.",
                    tool_name="windows.active_window",
                    tool_args={},
                )
            )
        if any(k in lower for k in ("test", "pytest")):
            steps.append(
                PlannedStepInput(
                    title="Run workspace test verification",
                    description="Execute pytest inside the workspace.",
                    tool_name="dev.run_pytest",
                    tool_args={"target": "tests"},
                )
            )
        if not steps:
            steps.append(
                PlannedStepInput(
                    title="Search persistent memory for context",
                    description="Recall relevant memories via SQLite FTS5.",
                    tool_name="memory.search",
                    tool_args={"query": goal, "limit": 5},
                )
            )
        return steps

    async def get_task(self, task_id: str) -> TaskRecord | None:
        row = await self._db.fetch_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if not row:
            return None
        step_rows = await self._db.fetch_all(
            "SELECT * FROM task_steps WHERE task_id = ? ORDER BY step_index ASC",
            (task_id,),
        )
        steps = [
            TaskStepRecord(
                id=s["id"],
                task_id=s["task_id"],
                step_index=int(s["step_index"]),
                title=s["title"],
                description=s["description"],
                tool_name=s["tool_name"],
                tool_args=json.loads(s["tool_args_json"] or "{}"),
                side_effect=SideEffectClass(s["side_effect"] or "read_only"),
                timeout_seconds=float(s["timeout_seconds"] or 30.0),
                max_retries=int(s["max_retries"] or 0),
                attempt_count=int(s["attempt_count"] or 0),
                status=StepStatus(s["status"]),
                approval_id=s["approval_id"],
                output=json.loads(s["output_json"]) if s["output_json"] else None,
                verification=(
                    VerificationOutcome.model_validate_json(s["verification_json"])
                    if s["verification_json"]
                    else None
                ),
                error=s["error"],
                started_at=s["started_at"],
                completed_at=s["completed_at"],
            )
            for s in step_rows
        ]
        return TaskRecord(
            id=row["id"],
            goal=row["goal"],
            objective=row["objective"] or row["goal"],
            session_id=row["session_id"],
            status=TaskStatus(row["status"]),
            harness=row["harness"] or "jarvis",
            hermes_run_id=row["hermes_run_id"],
            plan_source=row["plan_source"],
            clarification_needed=bool(row["clarification_needed"]),
            clarification_question=row["clarification_question"],
            recalled_memory_ids=json.loads(row["recalled_memory_ids_json"] or "[]"),
            verification=(
                TaskVerificationReport.model_validate_json(row["verification_json"])
                if row["verification_json"]
                else None
            ),
            result_summary=row["result_summary"],
            error=row["error"],
            cancel_requested=bool(row["cancel_requested"]),
            steps=steps,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
        )

    async def list_tasks(self, limit: int = 30) -> list[TaskRecord]:
        rows = await self._db.fetch_all(
            "SELECT id FROM tasks ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        )
        tasks: list[TaskRecord] = []
        for r in rows:
            t = await self.get_task(r["id"])
            if t is not None:
                tasks.append(t)
        return tasks

    async def cancel_task(self, task_id: str, *, actor: str = "user") -> TaskRecord:
        task = await self.get_task(task_id)
        if task is None:
            raise KeyError(f"Task '{task_id}' not found.")
        if task.status in {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}:
            return task

        self._active_cancel_flags.add(task_id)
        now = _utc_now_iso()
        await self._db.execute(
            "UPDATE tasks SET cancel_requested = 1, updated_at = ? WHERE id = ?",
            (now, task_id),
        )
        if task.status in {
            TaskStatus.QUEUED,
            TaskStatus.PLANNING,
            TaskStatus.AWAITING_APPROVAL,
            TaskStatus.INTERRUPTED,
        }:
            await self._db.execute(
                "UPDATE task_steps SET status = ? WHERE task_id = ? AND status IN (?, ?, ?)",
                (
                    StepStatus.CANCELLED.value,
                    task_id,
                    StepStatus.PENDING.value,
                    StepStatus.AWAITING_APPROVAL.value,
                    StepStatus.INTERRUPTED.value,
                ),
            )
            await self._transition_task(
                task_id,
                TaskStatus.CANCELLED,
                result_summary=f"Task cancelled by {actor}.",
                completed_at=now,
            )
        await self._audit.record(
            event_type="task.cancel_requested",
            subsystem="planner",
            actor=actor,
            summary=f"Cancellation requested for task {task_id}",
        )
        updated = await self.get_task(task_id)
        assert updated is not None
        return updated

    async def _is_cancelled(self, task_id: str) -> bool:
        if task_id in self._active_cancel_flags:
            return True
        row = await self._db.fetch_one(
            "SELECT cancel_requested FROM tasks WHERE id = ?", (task_id,)
        )
        return bool(row and row["cancel_requested"])

    async def execute_task(
        self,
        task_id: str,
        *,
        actor: str = "planner",
        approval_id: str | None = None,
        allow_external_retry: bool = False,
        adapt_on_failure: bool = True,
    ) -> TaskRecord:
        async with self._execution_semaphore:
            return await self._execute_task_locked(
                task_id,
                actor=actor,
                approval_id=approval_id,
                allow_external_retry=allow_external_retry,
                adapt_on_failure=adapt_on_failure,
            )

    async def _execute_task_locked(
        self,
        task_id: str,
        *,
        actor: str = "planner",
        approval_id: str | None = None,
        allow_external_retry: bool = False,
        adapt_on_failure: bool = True,
    ) -> TaskRecord:
        task = await self.get_task(task_id)
        if task is None:
            raise KeyError(f"Task '{task_id}' not found.")
        if task.status == TaskStatus.CANCELLED:
            return task
        if task.clarification_needed and not approval_id:
            return task

        await self._transition_task(task_id, TaskStatus.EXECUTING)
        adapted_once = False

        idx = 0
        while True:
            task = await self.get_task(task_id)
            assert task is not None
            if idx >= len(task.steps):
                break
            step = task.steps[idx]

            if await self._is_cancelled(task_id):
                return await self._cancel_remaining_steps(task_id)

            if step.status == StepStatus.COMPLETED:
                idx += 1
                continue

            # Interruption safety: never blindly re-run external side-effect steps
            if (
                step.status == StepStatus.INTERRUPTED
                and step.side_effect == SideEffectClass.EXTERNAL_SIDE_EFFECT
                and not allow_external_retry
            ):
                err = (
                    f"Interrupted external side-effect step '{step.title}' cannot be "
                    "automatically retried without verification or explicit allow_external_retry."
                )
                await self._db.execute(
                    "UPDATE tasks SET status = ?, error = ?, updated_at = ? WHERE id = ?",
                    (TaskStatus.INTERRUPTED.value, err, _utc_now_iso(), task_id),
                )
                refreshed = await self.get_task(task_id)
                assert refreshed is not None
                return refreshed

            started_at = _utc_now_iso()
            await self._db.execute(
                "UPDATE task_steps SET status = ?, started_at = ? WHERE id = ?",
                (StepStatus.EXECUTING.value, started_at, step.id),
            )
            await self._event_bus.publish(
                topic="task.step_started",
                source="planner",
                payload={"task_id": task_id, "step_id": step.id, "title": step.title},
            )

            if not step.tool_name:
                output = {"note": step.description or step.title}
                ver = VerificationOutcome(
                    verified=True,
                    method="reasoning_step_recorded",
                    evidence="Non-tool step recorded.",
                )
                await self._db.execute(
                    "UPDATE task_steps SET status = ?, output_json = ?, verification_json = ?, "
                    "completed_at = ? WHERE id = ?",
                    (
                        StepStatus.COMPLETED.value,
                        json.dumps(output),
                        ver.model_dump_json(),
                        _utc_now_iso(),
                        step.id,
                    ),
                )
                idx += 1
                continue

            step_approval = approval_id or step.approval_id
            owner_binding = actor if actor.startswith("telegram:") else None
            max_attempts = (
                1
                if step.side_effect == SideEffectClass.EXTERNAL_SIDE_EFFECT
                else step.max_retries + 1
            )
            last_error = "Step execution failed."
            step_succeeded = False

            for attempt in range(1, max_attempts + 1):
                if await self._is_cancelled(task_id):
                    return await self._cancel_remaining_steps(task_id)

                await self._db.execute(
                    "UPDATE task_steps SET attempt_count = ? WHERE id = ?",
                    (attempt, step.id),
                )
                try:
                    consume_now = bool(
                        step_approval
                        and (
                            step.side_effect == SideEffectClass.EXTERNAL_SIDE_EFFECT
                            or attempt == max_attempts
                        )
                    )
                    result = await self._tools.execute(
                        step.tool_name,
                        step.tool_args,
                        context=ToolContext(
                            actor=actor,
                            session_id=task.session_id,
                            approval_id=step_approval,
                            task_id=task_id,
                            owner_id=owner_binding,
                            consume_approval=consume_now,
                        ),
                        timeout_override=step.timeout_seconds,
                    )
                    if result.success and step_approval and not consume_now:
                        await self._tools._permissions.consume_approval(step_approval)
                    approval_id = None
                    step_approval = None
                except ApprovalRequiredError as exc:
                    await self._db.execute(
                        "UPDATE task_steps SET status = ?, approval_id = ? WHERE id = ?",
                        (StepStatus.AWAITING_APPROVAL.value, exc.approval.id, step.id),
                    )
                    await self._transition_task(task_id, TaskStatus.AWAITING_APPROVAL)
                    await self._event_bus.publish(
                        topic="task.awaiting_approval",
                        source="planner",
                        payload={
                            "task_id": task_id,
                            "step_id": step.id,
                            "approval_id": exc.approval.id,
                        },
                    )
                    refreshed = await self.get_task(task_id)
                    assert refreshed is not None
                    return refreshed
                except Exception as exc:
                    last_error = str(exc)
                    break

                if result.success:
                    ver_json = (
                        result.verification.model_dump_json() if result.verification else None
                    )
                    await self._db.execute(
                        "UPDATE task_steps SET status = ?, output_json = ?, "
                        "verification_json = ?, completed_at = ? WHERE id = ?",
                        (
                            StepStatus.COMPLETED.value,
                            json.dumps(result.output, default=str),
                            ver_json,
                            _utc_now_iso(),
                            step.id,
                        ),
                    )
                    await self._event_bus.publish(
                        topic="task.step_completed",
                        source="planner",
                        payload={
                            "task_id": task_id,
                            "step_id": step.id,
                            "title": step.title,
                            "verified": bool(result.verification and result.verification.verified),
                        },
                    )
                    step_succeeded = True
                    break

                last_error = result.error or "Step execution failed."
                # Never retry external side-effect steps on timeout/failure
                if step.side_effect == SideEffectClass.EXTERNAL_SIDE_EFFECT:
                    break
                if attempt < max_attempts:
                    await self._event_bus.publish(
                        topic="task.step_retrying",
                        source="planner",
                        payload={
                            "task_id": task_id,
                            "step_id": step.id,
                            "attempt": attempt,
                            "error": last_error,
                        },
                    )
                    await asyncio.sleep(0.05 * attempt)

            if not step_succeeded:
                if adapt_on_failure and not adapted_once:
                    adapted = await self._try_adapt_failed_step(task_id, step, last_error)
                    if adapted:
                        adapted_once = True
                        idx += 1
                        continue
                return await self._fail_step_and_task(task_id, step.id, last_error)

            idx += 1

        # Stage 11: Independent verification stage
        return await self._verify_and_finalize(task_id, actor=actor)

    async def _try_adapt_failed_step(
        self, task_id: str, failed_step: TaskStepRecord, error: str
    ) -> bool:
        """Adapt plan once when a non-critical read/inspection step fails."""
        if failed_step.side_effect == SideEffectClass.EXTERNAL_SIDE_EFFECT:
            return False
        if failed_step.tool_name in {"fs.read_text", "fs.list_dir"}:
            # Substitute safe workspace directory listing fallback
            await self._db.execute(
                "UPDATE task_steps SET status = ?, error = ? WHERE id = ?",
                (StepStatus.SKIPPED.value, f"Adapted after error: {error}", failed_step.id),
            )
            fallback_id = f"stp_{uuid.uuid4().hex[:16]}"
            await self._db.execute(
                """
                INSERT INTO task_steps (
                    id, task_id, step_index, title, description, tool_name, tool_args_json,
                    side_effect, timeout_seconds, max_retries, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fallback_id,
                    task_id,
                    failed_step.step_index + 1,
                    "Fallback workspace memory search",
                    f"Search memory after '{failed_step.tool_name}' failed.",
                    "memory.search",
                    json.dumps({"query": failed_step.title, "limit": 5}),
                    SideEffectClass.READ_ONLY.value,
                    10.0,
                    0,
                    StepStatus.PENDING.value,
                ),
            )
            # Re-index subsequent steps cleanly so newly inserted step runs next
            later_steps = await self._db.fetch_all(
                "SELECT id, step_index FROM task_steps WHERE task_id = ? AND id != ? "
                "AND step_index > ? ORDER BY step_index ASC",
                (task_id, fallback_id, failed_step.step_index),
            )
            for row in later_steps:
                await self._db.execute(
                    "UPDATE task_steps SET step_index = ? WHERE id = ?",
                    (int(row["step_index"]) + 1, row["id"]),
                )
            await self._event_bus.publish(
                topic="task.adapted",
                source="planner",
                payload={
                    "task_id": task_id,
                    "skipped_step_id": failed_step.id,
                    "fallback_step_id": fallback_id,
                },
            )
            return True
        return False

    async def _verify_and_finalize(self, task_id: str, *, actor: str) -> TaskRecord:
        await self._transition_task(task_id, TaskStatus.VERIFYING)
        task = await self.get_task(task_id)
        assert task is not None

        outcomes: list[dict[str, Any]] = []
        passed = 0
        total = 0
        for step in task.steps:
            if step.status == StepStatus.SKIPPED:
                continue
            total += 1
            verified = bool(step.verification and step.verification.verified)
            if verified:
                passed += 1
            outcomes.append(
                {
                    "step_id": step.id,
                    "title": step.title,
                    "tool_name": step.tool_name,
                    "verified": verified,
                    "method": step.verification.method if step.verification else "none",
                    "evidence": step.verification.evidence if step.verification else "missing",
                }
            )

        all_verified = total > 0 and passed == total
        report = TaskVerificationReport(
            verified=all_verified,
            checks_passed=passed,
            checks_total=total,
            summary=f"Verified {passed}/{total} executed step(s).",
            step_outcomes=outcomes,
        )
        now = _utc_now_iso()
        if not all_verified:
            await self._transition_task(
                task_id,
                TaskStatus.FAILED,
                error=f"Verification failed: {report.summary}",
                verification=report,
                completed_at=now,
            )
        else:
            summary = f"Completed and verified {passed} step(s)."
            await self._transition_task(
                task_id,
                TaskStatus.COMPLETED,
                result_summary=summary,
                verification=report,
                completed_at=now,
            )
            if self._memory is not None:
                step_titles = ", ".join(s.title for s in task.steps)
                await self._memory.store(
                    f"Task '{task.objective}' completed ({step_titles}): {summary}",
                    key=f"task.{task_id}",
                    namespace="task_history",
                    tags=["task_history", task.harness],
                    metadata={"task_id": task_id},
                    source_type="task_result",
                    source_ref=task_id,
                    confidence=0.95,
                )

        self._active_cancel_flags.discard(task_id)
        outcome_label = TaskStatus.COMPLETED.value if all_verified else TaskStatus.FAILED.value
        await self._audit.record(
            event_type="task.completed" if all_verified else "task.verification_failed",
            subsystem="planner",
            actor=actor,
            severity="info" if all_verified else "error",
            summary=f"Task {task_id} -> {outcome_label}",
            details=report.model_dump(),
        )
        refreshed = await self.get_task(task_id)
        assert refreshed is not None
        return refreshed

    async def _cancel_remaining_steps(self, task_id: str) -> TaskRecord:
        now = _utc_now_iso()
        await self._db.execute(
            "UPDATE task_steps SET status = ? WHERE task_id = ? AND status IN (?, ?, ?)",
            (
                StepStatus.CANCELLED.value,
                task_id,
                StepStatus.PENDING.value,
                StepStatus.EXECUTING.value,
                StepStatus.AWAITING_APPROVAL.value,
            ),
        )
        await self._transition_task(
            task_id,
            TaskStatus.CANCELLED,
            result_summary="Task cancelled during execution.",
            completed_at=now,
        )
        self._active_cancel_flags.discard(task_id)
        refreshed = await self.get_task(task_id)
        assert refreshed is not None
        return refreshed

    async def _fail_step_and_task(
        self, task_id: str, step_id: str, error_message: str
    ) -> TaskRecord:
        now = _utc_now_iso()
        await self._db.execute(
            "UPDATE task_steps SET status = ?, error = ?, completed_at = ? WHERE id = ?",
            (StepStatus.FAILED.value, error_message, now, step_id),
        )
        await self._transition_task(
            task_id,
            TaskStatus.FAILED,
            error=error_message,
            completed_at=now,
        )
        self._active_cancel_flags.discard(task_id)
        await self._audit.record(
            event_type="task.failed",
            subsystem="planner",
            severity="error",
            summary=f"Task {task_id} failed on step {step_id}: {error_message}",
        )
        refreshed = await self.get_task(task_id)
        assert refreshed is not None
        return refreshed
