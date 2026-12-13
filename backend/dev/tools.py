"""Typed ToolRegistry definitions for the JARVIS Software Development Agent."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.core.permissions import RiskLevel
from backend.core.tools import (
    GenericToolOutput,
    SideEffectClass,
    ToolContext,
    ToolDefinition,
    ToolRegistry,
    VerificationOutcome,
)
from backend.dev.agent import SoftwareDevAgent


class RegisterProjectInput(BaseModel):
    name: str = Field(min_length=1)
    root_path: str = Field(min_length=1)
    allowed_commands: dict[str, list[str]] | None = None
    deploy_url: str | None = None


class ProjectIdInput(BaseModel):
    project_id: str = Field(min_length=1)


class ReadSourceInput(BaseModel):
    project_id: str = Field(min_length=1)
    rel_path: str = Field(min_length=1)
    start_line: int = Field(default=1, ge=1)
    end_line: int = Field(default=250, ge=1, le=2000)


class GitDiffInput(BaseModel):
    project_id: str = Field(min_length=1)
    staged: bool = False


class CreateBranchInput(BaseModel):
    project_id: str = Field(min_length=1)
    branch_name: str = Field(min_length=1)


class ModifyFileInput(BaseModel):
    project_id: str = Field(min_length=1)
    rel_path: str = Field(min_length=1)
    new_content: str


class RunDevCommandInput(BaseModel):
    project_id: str = Field(min_length=1)
    command_key: str = Field(min_length=1)


class VerifyProjectInput(BaseModel):
    project_id: str = Field(min_length=1)
    modified_files: list[str] = Field(default_factory=list)


class SensitiveDevOpInput(BaseModel):
    project_id: str = Field(min_length=1)
    operation: Literal["git_push", "git_reset_hard", "db_migration", "production_deploy"]
    target: str = ""


class MonitorDeployInput(BaseModel):
    project_id: str = Field(min_length=1)
    url: str | None = None


def register_dev_tools(registry: ToolRegistry, dev_agent: SoftwareDevAgent) -> None:
    """Register software development and maintenance tools into ToolRegistry."""

    async def handle_register(args: RegisterProjectInput, ctx: ToolContext) -> dict[str, Any]:
        rec = await dev_agent.register_project(
            name=args.name,
            root_path=args.root_path,
            allowed_commands=args.allowed_commands,
            deploy_url=args.deploy_url,
            actor=ctx.actor,
        )
        return rec.model_dump()

    async def handle_analyze(args: ProjectIdInput, _ctx: ToolContext) -> dict[str, Any]:
        return (await dev_agent.analyze_project(args.project_id)).model_dump()

    async def handle_read_source(args: ReadSourceInput, _ctx: ToolContext) -> dict[str, Any]:
        return await dev_agent.read_source_file(
            args.project_id, args.rel_path, start_line=args.start_line, end_line=args.end_line
        )

    async def handle_git_diff(args: GitDiffInput, _ctx: ToolContext) -> dict[str, Any]:
        return await dev_agent.get_git_diff(args.project_id, staged=args.staged)

    async def handle_create_branch(args: CreateBranchInput, ctx: ToolContext) -> dict[str, Any]:
        return await dev_agent.create_isolated_branch(
            args.project_id, args.branch_name, actor=ctx.actor
        )

    async def handle_modify_file(args: ModifyFileInput, ctx: ToolContext) -> dict[str, Any]:
        return await dev_agent.modify_source_file(
            project_id=args.project_id,
            rel_path=args.rel_path,
            new_content=args.new_content,
            approval_id=ctx.approval_id,
            actor=ctx.actor,
        )

    async def handle_run_command(args: RunDevCommandInput, ctx: ToolContext) -> dict[str, Any]:
        rep = await dev_agent.run_project_command(
            args.project_id, args.command_key, actor=ctx.actor
        )
        return rep.model_dump()

    async def verify_command(
        _args: RunDevCommandInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        return VerificationOutcome(
            verified=bool(output.get("passed")),
            method="process_exit_code_check",
            evidence=f"command={output.get('command_key')}, exit_code={output.get('exit_code')}",
        )

    async def handle_verify_project(args: VerifyProjectInput, ctx: ToolContext) -> dict[str, Any]:
        rep = await dev_agent.run_verification_suite(
            args.project_id, modified_files=args.modified_files, actor=ctx.actor
        )
        return rep.model_dump()

    async def verify_suite(
        _args: VerifyProjectInput, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        return VerificationOutcome(
            verified=bool(output.get("all_verified")),
            method="multi_command_verification_suite",
            evidence=(
                f"all_verified={output.get('all_verified')}, "
                f"errors={output.get('unresolved_errors')}"
            ),
        )

    async def handle_generate_docs(args: ProjectIdInput, _ctx: ToolContext) -> dict[str, Any]:
        return await dev_agent.generate_docs(args.project_id)

    async def handle_sensitive_op(args: SensitiveDevOpInput, ctx: ToolContext) -> dict[str, Any]:
        return await dev_agent.run_sensitive_operation(
            project_id=args.project_id,
            operation=args.operation,
            target=args.target,
            approval_id=ctx.approval_id,
            actor=ctx.actor,
        )

    async def handle_monitor_deploy(args: MonitorDeployInput, _ctx: ToolContext) -> dict[str, Any]:
        return await dev_agent.monitor_deployed_app(args.project_id, url=args.url)

    for definition in (
        ToolDefinition(
            name="dev.register_project",
            description="Register an approved software project directory and infer stack commands.",
            category="dev",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=RegisterProjectInput,
            output_model=GenericToolOutput,
            timeout_seconds=20.0,
            side_effect=SideEffectClass.IDEMPOTENT_WRITE,
            handler=handle_register,
        ),
        ToolDefinition(
            name="dev.analyze_project",
            description="Analyze registered project stack, structure, and security issues.",
            category="dev",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=ProjectIdInput,
            output_model=GenericToolOutput,
            timeout_seconds=30.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_analyze,
        ),
        ToolDefinition(
            name="dev.read_source",
            description="Read bounded lines from a registered source file (blocks secrets).",
            category="dev",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=ReadSourceInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_read_source,
        ),
        ToolDefinition(
            name="dev.git_diff",
            description="Inspect Git status and unified diff inside a registered project.",
            category="dev",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=GitDiffInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_git_diff,
        ),
        ToolDefinition(
            name="dev.create_branch",
            description="Create/switch to an isolated jarvis/* Git branch or snapshot backup.",
            category="dev",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=CreateBranchInput,
            output_model=GenericToolOutput,
            timeout_seconds=20.0,
            side_effect=SideEffectClass.IDEMPOTENT_WRITE,
            handler=handle_create_branch,
        ),
        ToolDefinition(
            name="dev.modify_file",
            description="Modify an approved source file with isolation and diff output.",
            category="dev",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=ModifyFileInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handler=handle_modify_file,
        ),
        ToolDefinition(
            name="dev.run_command",
            description="Execute an allowlisted project command (lint, typecheck, build, test).",
            category="dev",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=RunDevCommandInput,
            output_model=GenericToolOutput,
            timeout_seconds=120.0,
            side_effect=SideEffectClass.READ_ONLY,
            verification_method="process_exit_code_check",
            verifier=verify_command,
            handler=handle_run_command,
        ),
        ToolDefinition(
            name="dev.verify_project",
            description="Run all allowlisted lint/typecheck/build/test checks and return evidence.",
            category="dev",
            risk_level=RiskLevel.MEDIUM,
            requires_approval=False,
            input_model=VerifyProjectInput,
            output_model=GenericToolOutput,
            timeout_seconds=180.0,
            side_effect=SideEffectClass.READ_ONLY,
            verification_method="multi_command_verification_suite",
            verifier=verify_suite,
            handler=handle_verify_project,
        ),
        ToolDefinition(
            name="dev.generate_docs",
            description="Generate technical Markdown overview from verified repository inspection.",
            category="dev",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=ProjectIdInput,
            output_model=GenericToolOutput,
            timeout_seconds=20.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_generate_docs,
        ),
        ToolDefinition(
            name="dev.sensitive_op",
            description="Approval-gated git push, reset, DB migration, or production deploy.",
            category="dev",
            risk_level=RiskLevel.CRITICAL,
            requires_approval=True,
            input_model=SensitiveDevOpInput,
            output_model=GenericToolOutput,
            timeout_seconds=120.0,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handler=handle_sensitive_op,
        ),
        ToolDefinition(
            name="dev.monitor_deploy",
            description="Check HTTP availability and latency of a project's deployed URL.",
            category="dev",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=MonitorDeployInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_monitor_deploy,
        ),
    ):
        registry.register(definition)
