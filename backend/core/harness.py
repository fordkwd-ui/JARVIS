"""Central Autonomous Agent Harness coordinating Hermes Agent and JARVIS TaskPlanner."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.app.events import EventBus
from backend.core.permissions import PermissionEngine, RiskLevel
from backend.core.planner import (
    PlannedStepInput,
    TaskPlanner,
    TaskRecord,
    TaskStatus,
    TaskVerificationReport,
)
from backend.core.tools import ToolContext, ToolRegistry
from backend.integrations.hermes import (
    HermesAdapter,
    HermesRunRequest,
    HermesUnavailableError,
)
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager
from backend.storage.memory import MemoryStore


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class HarnessCommandRequest(BaseModel):
    command: str = Field(min_length=1)
    session_id: str = "default"
    harness: Literal["auto", "hermes", "jarvis"] = "auto"
    steps: list[PlannedStepInput] | None = None
    use_ai: bool = True
    approval_id: str | None = None
    verify_file_path: str | None = None
    verify_pytest_target: str | None = None
    actor: str = "user"


class AgentHarness:
    """Central autonomous harness delegating to Hermes API Server or JARVIS TaskPlanner."""

    def __init__(
        self,
        *,
        db: DatabaseManager,
        planner: TaskPlanner,
        hermes: HermesAdapter,
        memory: MemoryStore,
        tools: ToolRegistry,
        permissions: PermissionEngine,
        audit: AuditMonitor,
        event_bus: EventBus,
    ) -> None:
        self._db = db
        self._planner = planner
        self._hermes = hermes
        self._memory = memory
        self._tools = tools
        self._permissions = permissions
        self._audit = audit
        self._event_bus = event_bus

    async def _execute_local_planner(self, req: HarnessCommandRequest) -> TaskRecord:
        task = await self._planner.create_task(
            req.command,
            session_id=req.session_id,
            steps=req.steps,
            use_ai=req.use_ai,
            actor=req.actor,
            harness="jarvis",
        )
        if task.status != TaskStatus.QUEUED:
            return task
        result = await self._planner.execute_task(
            task.id,
            actor=req.actor,
            approval_id=req.approval_id,
        )
        if result.status == TaskStatus.COMPLETED and (
            req.verify_file_path or req.verify_pytest_target
        ):
            extra = await self._verify_hermes_outcome(req, final_output=result.result_summary or "")
            existing = result.verification
            combined_outcomes = (existing.step_outcomes if existing else []) + extra.step_outcomes
            passed = (existing.checks_passed if existing else 0) + extra.checks_passed
            total = (existing.checks_total if existing else 0) + extra.checks_total
            verified = bool(existing.verified if existing else True) and extra.verified
            report = TaskVerificationReport(
                verified=verified,
                checks_passed=passed,
                checks_total=total,
                summary=f"Verified {passed}/{total} independent check(s).",
                step_outcomes=combined_outcomes,
            )
            if not verified:
                now = _utc_now_iso()
                await self._db.execute(
                    "UPDATE tasks SET status = ?, error = ?, verification_json = ?, "
                    "updated_at = ? WHERE id = ?",
                    (
                        TaskStatus.FAILED.value,
                        f"Independent verification failed: {extra.summary}",
                        report.model_dump_json(),
                        now,
                        result.id,
                    ),
                )
            else:
                await self._db.execute(
                    "UPDATE tasks SET verification_json = ?, updated_at = ? WHERE id = ?",
                    (report.model_dump_json(), _utc_now_iso(), result.id),
                )
            refreshed = await self._planner.get_task(result.id)
            assert refreshed is not None
            return refreshed
        return result

    async def execute_command(self, req: HarnessCommandRequest) -> TaskRecord:
        if req.steps or req.harness == "jarvis":
            return await self._execute_local_planner(req)

        hermes_status = await self._hermes.get_status()
        if hermes_status.active_transport == "api_server":
            return await self._run_via_hermes_api(req)

        if req.harness == "hermes":
            raise HermesUnavailableError(
                "Hermes API Server is not active or authenticated "
                f"(active_transport={hermes_status.active_transport})."
            )

        # Default fallback to JARVIS TaskPlanner when Hermes API Server is offline
        return await self._execute_local_planner(req)

    async def cancel_task(self, task_id: str, *, actor: str = "user") -> TaskRecord:
        task = await self._planner.get_task(task_id)
        if task is None:
            raise KeyError(f"Task '{task_id}' not found.")
        if task.harness == "hermes_api" and task.hermes_run_id:
            try:
                await self._hermes.stop_run(task.hermes_run_id)
            except HermesUnavailableError:
                pass
        return await self._planner.cancel_task(task_id, actor=actor)

    async def _run_via_hermes_api(self, req: HarnessCommandRequest) -> TaskRecord:
        now = _utc_now_iso()
        task_id = f"tsk_{uuid.uuid4().hex[:16]}"
        memories = await self._memory.search(req.command, for_cloud=True, limit=5)
        recalled_ids = [m.id for m in memories]

        await self._db.execute(
            """
            INSERT INTO tasks (
                id, goal, objective, session_id, status, harness, plan_source,
                recalled_memory_ids_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                req.command,
                req.command.strip(),
                req.session_id,
                TaskStatus.QUEUED.value,
                "hermes_api",
                "hermes_agent",
                json.dumps(recalled_ids),
                now,
                now,
            ),
        )
        await self._event_bus.publish(
            topic="task.state_changed",
            source="agent_harness",
            payload={"task_id": task_id, "status": TaskStatus.PLANNING.value},
        )
        await self._db.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
            (TaskStatus.PLANNING.value, _utc_now_iso(), task_id),
        )

        instructions = None
        if memories:
            mem_lines = "\n".join(f"- {m.content}" for m in memories)
            instructions = f"Relevant JARVIS memories:\n{mem_lines}"

        try:
            run_info = await self._hermes.submit_run(
                HermesRunRequest(
                    input=req.command,
                    session_id=req.session_id,
                    instructions=instructions,
                    idempotency_key=f"jarvis-{task_id}",
                )
            )
        except HermesUnavailableError as exc:
            await self._db.execute(
                "UPDATE tasks SET status = ?, error = ?, updated_at = ?, completed_at = ? "
                "WHERE id = ?",
                (TaskStatus.FAILED.value, str(exc), _utc_now_iso(), _utc_now_iso(), task_id),
            )
            task = await self._planner.get_task(task_id)
            assert task is not None
            return task

        run_id = str(run_info.get("run_id") or "")
        await self._db.execute(
            "UPDATE tasks SET status = ?, hermes_run_id = ?, updated_at = ? WHERE id = ?",
            (TaskStatus.EXECUTING.value, run_id, _utc_now_iso(), task_id),
        )
        await self._event_bus.publish(
            topic="task.state_changed",
            source="agent_harness",
            payload={
                "task_id": task_id,
                "status": TaskStatus.EXECUTING.value,
                "hermes_run_id": run_id,
            },
        )

        final_output = ""
        hermes_status = "running"
        hermes_error: str | None = None

        async for frame in self._hermes.stream_run_events(run_id):
            ev_name = frame.get("event") or ""
            ev_data = frame.get("data") or {}
            await self._event_bus.publish(
                topic=f"hermes.{ev_name}",
                source="agent_harness",
                payload={"task_id": task_id, "run_id": run_id, **ev_data},
            )
            if ev_name == "approval.request":
                await self._permissions.request_approval(
                    action=f"Hermes run {run_id} tool approval",
                    tool_name=str(ev_data.get("tool") or "hermes.tool"),
                    risk_level=RiskLevel.HIGH,
                    arguments=ev_data,
                    reason="Hermes API run requested human approval.",
                    requested_by=req.actor,
                )
                await self._db.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                    (TaskStatus.AWAITING_APPROVAL.value, _utc_now_iso(), task_id),
                )
            elif ev_name == "run.completed":
                hermes_status = "completed"
                final_output = str(ev_data.get("output") or "")
                break
            elif ev_name in {"run.failed", "run.cancelled", "run.interrupted"}:
                hermes_status = ev_name.split(".", 1)[1]
                hermes_error = str(ev_data.get("error") or ev_name)
                break

        if hermes_status == "running":
            run_snapshot = await self._hermes.get_run(run_id)
            hermes_status = str(run_snapshot.get("status") or "failed")
            final_output = str(run_snapshot.get("output") or final_output)
            hermes_error = run_snapshot.get("error") or hermes_error

        if hermes_status == "cancelled":
            await self._db.execute(
                "UPDATE tasks SET status = ?, result_summary = ?, updated_at = ?, completed_at = ? "
                "WHERE id = ?",
                (
                    TaskStatus.CANCELLED.value,
                    "Hermes run cancelled.",
                    _utc_now_iso(),
                    _utc_now_iso(),
                    task_id,
                ),
            )
            task = await self._planner.get_task(task_id)
            assert task is not None
            return task

        if hermes_status == "interrupted":
            await self._db.execute(
                "UPDATE tasks SET status = ?, error = ?, updated_at = ? WHERE id = ?",
                (
                    TaskStatus.INTERRUPTED.value,
                    hermes_error or "Hermes run interrupted.",
                    _utc_now_iso(),
                    task_id,
                ),
            )
            task = await self._planner.get_task(task_id)
            assert task is not None
            return task

        if hermes_status != "completed":
            await self._db.execute(
                "UPDATE tasks SET status = ?, error = ?, updated_at = ?, completed_at = ? "
                "WHERE id = ?",
                (
                    TaskStatus.FAILED.value,
                    hermes_error or f"Hermes run ended with status={hermes_status}",
                    _utc_now_iso(),
                    _utc_now_iso(),
                    task_id,
                ),
            )
            task = await self._planner.get_task(task_id)
            assert task is not None
            return task

        # Stage 11: Independent verification stage (never trust Hermes self-report alone)
        await self._db.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
            (TaskStatus.VERIFYING.value, _utc_now_iso(), task_id),
        )
        await self._event_bus.publish(
            topic="task.state_changed",
            source="agent_harness",
            payload={"task_id": task_id, "status": TaskStatus.VERIFYING.value},
        )

        report = await self._verify_hermes_outcome(req, final_output)
        done_at = _utc_now_iso()
        if not report.verified:
            await self._db.execute(
                "UPDATE tasks SET status = ?, error = ?, verification_json = ?, "
                "updated_at = ?, completed_at = ? WHERE id = ?",
                (
                    TaskStatus.FAILED.value,
                    f"Independent verification failed: {report.summary}",
                    report.model_dump_json(),
                    done_at,
                    done_at,
                    task_id,
                ),
            )
        else:
            await self._db.execute(
                "UPDATE tasks SET status = ?, result_summary = ?, verification_json = ?, "
                "updated_at = ?, completed_at = ? WHERE id = ?",
                (
                    TaskStatus.COMPLETED.value,
                    final_output[:2000] or "Hermes run verified.",
                    report.model_dump_json(),
                    done_at,
                    done_at,
                    task_id,
                ),
            )
            await self._memory.store(
                f"Hermes task '{req.command}' verified: {final_output[:500]}",
                key=f"task.{task_id}",
                namespace="task_history",
                tags=["task_history", "hermes_api"],
                metadata={"task_id": task_id, "hermes_run_id": run_id},
                source_type="task_result",
                source_ref=task_id,
                confidence=0.95,
            )

        await self._audit.record(
            event_type="harness.hermes_completed" if report.verified else "harness.hermes_failed",
            subsystem="agent_harness",
            actor=req.actor,
            severity="info" if report.verified else "error",
            summary=f"Hermes task {task_id} verification={report.verified}",
            details={"hermes_run_id": run_id, **report.model_dump()},
        )
        task = await self._planner.get_task(task_id)
        assert task is not None
        return task

    async def _verify_hermes_outcome(
        self, req: HarnessCommandRequest, final_output: str
    ) -> TaskVerificationReport:
        checks: list[dict[str, Any]] = []
        if req.verify_file_path:
            file_res = await self._tools.execute(
                "fs.read_text",
                {"path": req.verify_file_path, "max_chars": 500},
                context=ToolContext(actor="verifier", session_id=req.session_id),
            )
            checks.append(
                {
                    "check": "file_exists",
                    "verified": file_res.success,
                    "evidence": file_res.verification.evidence
                    if file_res.verification
                    else file_res.error,
                }
            )
        if req.verify_pytest_target:
            pytest_res = await self._tools.execute(
                "dev.run_pytest",
                {"target": req.verify_pytest_target},
                context=ToolContext(actor="verifier", session_id=req.session_id),
            )
            checks.append(
                {
                    "check": "pytest",
                    "verified": pytest_res.success,
                    "evidence": pytest_res.verification.evidence
                    if pytest_res.verification
                    else pytest_res.error,
                }
            )
        if not checks:
            has_output = bool(final_output.strip())
            checks.append(
                {
                    "check": "non_empty_hermes_output",
                    "verified": has_output,
                    "evidence": f"output_chars={len(final_output.strip())}",
                }
            )

        passed = sum(1 for c in checks if c["verified"])
        total = len(checks)
        return TaskVerificationReport(
            verified=total > 0 and passed == total,
            checks_passed=passed,
            checks_total=total,
            summary=f"Verified {passed}/{total} independent check(s).",
            step_outcomes=checks,
        )
