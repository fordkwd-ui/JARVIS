"""Subsystem 6: Central 4-Level Permission and Approval Engine with fail-closed enforcement."""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import ipaddress
import json
import os
import platform
import re
import uuid
from datetime import UTC, datetime, timedelta
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from backend.app.config import Settings
from backend.app.events import EventBus
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager


class PermissionLevel(IntEnum):
    """Explicit 4-level security model enforced centrally across all JARVIS tools."""

    LEVEL_1_READ_ONLY = 1
    LEVEL_2_WORKSPACE_WRITE = 2
    LEVEL_3_APPROVAL_REQUIRED = 3
    LEVEL_4_PROHIBITED = 4


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"


class PolicyViolationError(PermissionError):
    """Raised when an operation violates a hard Level-4 or boundary security policy."""


class ApprovalRequiredError(PermissionError):
    """Raised when a Level-3 tool execution requires explicit human approval first."""

    def __init__(self, approval: ApprovalRequestRecord) -> None:
        self.approval = approval
        super().__init__(
            f"Approval required ({approval.id}) for tool "
            f"'{approval.tool_name}' [{approval.risk_level}]."
        )


class ApprovalRequestRecord(BaseModel):
    id: str
    action: str
    tool_name: str
    risk_level: RiskLevel
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str
    requested_by: str
    status: ApprovalStatus
    task_id: str | None = None
    action_hash: str = ""
    owner_id: str | None = None
    nonce: str = ""
    consumed_at: str | None = None
    decision_by: str | None = None
    decision_note: str | None = None
    expires_at: str
    created_at: str
    resolved_at: str | None = None


def compute_action_hash(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    task_id: str | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest binding tool, canonical arguments, and task."""
    payload = {
        "tool_name": tool_name,
        "arguments": arguments,
        "task_id": task_id,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PolicyDecision(BaseModel):
    allowed: bool
    permission_level: PermissionLevel = PermissionLevel.LEVEL_1_READ_ONLY
    requires_approval: bool
    reason: str


def is_privileged_process() -> bool:
    """Return True if JARVIS is running with Administrator/root privileges."""
    if platform.system().lower() == "windows":
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
        except Exception:
            return False
    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid is not None and geteuid() == 0)


_DANGEROUS_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("destructive_format", re.compile(r"\bformat\s+[a-z]:", re.IGNORECASE)),
    ("destructive_diskpart", re.compile(r"\bdiskpart\b", re.IGNORECASE)),
    ("destructive_rm_rf", re.compile(r"\brm\s+-[a-z]*[rf][a-z]*\s+[/\\]", re.IGNORECASE)),
    ("destructive_del", re.compile(r"\bdel\s+/[sqf]+\s+[a-z]:\\", re.IGNORECASE)),
    ("registry_hklm_delete", re.compile(r"\breg\s+delete\s+hklm", re.IGNORECASE)),
    # Security software disabling
    (
        "disable_security_software",
        re.compile(
            r"\b(?:Set-MpPreference|Add-MpPreference.*Exclusion|DisableRealtimeMonitoring|"
            r"DisableIOAVProtection|WinDefend|MsMpEng|"
            r"netsh\s+advfirewall\s+.*state\s+off|"
            r"ufw\s+disable|pfctl\s+-d|csrutil\s+disable|"
            r"Stop-Service\s+.*(?:Defender|Firewall|MpsSvc))\b",
            re.IGNORECASE,
        ),
    ),
    # Credential extraction / dumping
    (
        "credential_extraction",
        re.compile(
            r"\b(?:mimikatz|sekurlsa|lsass\.dmp|procdump.*lsass|"
            r"reg\s+save\s+hklm\\(?:sam|system|security)|"
            r"cmdkey\s+/list|vaultcmd|security\s+find-(?:generic|internet)-password|"
            r"CredentialBlob|dpapi\s+decrypt)\b",
            re.IGNORECASE,
        ),
    ),
    # Privilege escalation / persistence tampering
    (
        "privilege_escalation",
        re.compile(
            r"\b(?:sudo\s+|doas\s+|runas\s+/user|takeown\s+/f|icacls\s+.*\/grant|"
            r"chmod\s+777\s+/|Invoke-Expression|iex\s*\(|-EncodedCommand\b)",
            re.IGNORECASE,
        ),
    ),
    # Shell pipe execution
    (
        "remote_shell_pipe",
        re.compile(r"(?:curl|wget|irm)\s+[^\n|]+\|\s*(?:sh|bash|zsh|iex|pwsh|powershell)", re.I),
    ),
)

_PROTECTED_PATH_FRAGMENTS = (
    "/windows/",
    "/program files/",
    "/program files (x86)/",
    "/programdata/microsoft/",
    "/recovery/",
    "/system volume information/",
    "/google/chrome/user data",
    "/microsoft/edge/user data",
    "/brave-browser/user data",
    "/mozilla/firefox/profiles",
    "/microsoft/vault",
    "/microsoft/credentials",
    "/hermes/vault",
    "/hermes/.env",
    "/.ssh/",
    "/.aws/",
    "/.gnupg/",
    "/etc/",
    "/system/library/",
    "/library/keychains/",
    "/var/root/",
    "/gov_systems/",
    "/government_dept/",
    "/classified_records/",
    "/data/backups/",
    "/data/browser_profile/",
)

_PROTECTED_FILENAMES = frozenset(
    {
        ".env",
        "login data",
        "web data",
        "key4.db",
        "logins.json",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "sam",
        "ntds.dit",
        "shadow",
        "sudoers",
        "jarvis.db",
        "jarvis_apscheduler.db",
        "secrets.json",
        "credentials.json",
    }
)

_PROTECTED_SUFFIXES = frozenset(
    {".pem", ".key", ".pfx", ".p12", ".kdbx", ".ppk", ".jks", ".keystore"}
)

_BLOCKED_SHELL_EXECUTABLES = frozenset(
    {
        "powershell.exe",
        "powershell",
        "pwsh.exe",
        "pwsh",
        "cmd.exe",
        "cmd",
        "bash",
        "sh",
        "zsh",
        "fish",
        "dash",
        "wscript.exe",
        "cscript.exe",
        "mshta.exe",
        "rundll32.exe",
        "regsvr32.exe",
        "wmic.exe",
        "reg.exe",
        "regedit.exe",
        "diskpart.exe",
        "msiexec.exe",
        "bcdedit.exe",
        "sc.exe",
        "net.exe",
        "netsh.exe",
        "runas.exe",
        "sudo",
        "su",
        "doas",
        "schtasks.exe",
        "takeown.exe",
        "icacls.exe",
        "chmod",
        "chown",
    }
)

_ALLOWED_DEV_COMMAND_BINARIES = frozenset(
    {
        "pytest",
        "pytest.exe",
        "ruff",
        "ruff.exe",
        "mypy",
        "mypy.exe",
        "flake8",
        "black",
        "isort",
        "python",
        "python3",
        "python.exe",
        "uv",
        "uv.exe",
        "npm",
        "npm.cmd",
        "npx",
        "npx.cmd",
        "pnpm",
        "yarn",
        "node",
        "node.exe",
        "tsc",
        "eslint",
        "vitest",
        "jest",
        "git",
        "git.exe",
        "cargo",
        "go",
        "dotnet",
    }
)

_DANGEROUS_APP_ARG_FRAGMENTS = (
    "--gpu-launcher",
    "--utility-cmd-prefix",
    "--renderer-cmd-prefix",
    "--no-sandbox",
    "--remote-debugging-port",
    "--inspect",
    "-EncodedCommand",
)

# Actors that may NEVER grant or decide an approval (AI & unauthenticated voice/wakeword)
_FORBIDDEN_DECISION_ACTORS = frozenset(
    {
        "",
        "ai",
        "cloud_ai",
        "llm",
        "model",
        "assistant",
        "orchestrator",
        "planner",
        "hermes",
        "agent",
        "tool",
        "bot",
        "system",
        "auto",
        "voice",
        "wakeword",
        "stt",
        "audio",
        "unauthenticated",
    }
)
_FORBIDDEN_DECISION_PREFIXES = ("ai:", "voice:", "wakeword:", "tool:", "model:", "hermes:", "bot:")

_AI_INITIATED_ACTORS = frozenset({"ai", "cloud_ai", "model", "assistant", "orchestrator", "hermes"})


_PYTHON_BINARY_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)


def _is_python_binary(exe_name: str) -> bool:
    return bool(_PYTHON_BINARY_RE.match(exe_name))


class PermissionEngine:
    """Central 4-level policy evaluation, path/command enforcement, and approval engine."""

    def __init__(
        self,
        settings: Settings,
        db: DatabaseManager,
        event_bus: EventBus,
        audit: AuditMonitor,
    ) -> None:
        self._settings = settings
        self._db = db
        self._event_bus = event_bus
        self._audit = audit

    @staticmethod
    def _assert_not_protected_path(candidate: Path) -> None:
        normalized = str(candidate).replace("\\", "/").lower()
        padded = f"{normalized}/"
        for frag in _PROTECTED_PATH_FRAGMENTS:
            if frag in padded:
                raise PolicyViolationError(
                    f"Access to protected system, credential, or isolated path "
                    f"'{candidate}' is prohibited (Level 4)."
                )
        name_lower = candidate.name.lower()
        if (
            name_lower in _PROTECTED_FILENAMES
            or name_lower.startswith(".env.")
            or candidate.suffix.lower() in _PROTECTED_SUFFIXES
        ):
            raise PolicyViolationError(
                f"Access to sensitive credential/key/DB file '{candidate.name}' "
                "is prohibited (Level 4)."
            )

    def _resolve_in_roots(self, target: str, roots: list[Path], label: str) -> Path:
        raw = target.strip()
        if not raw:
            raise PolicyViolationError(f"Empty {label} path is prohibited.")
        if "\x00" in raw:
            raise PolicyViolationError("Null byte in path is prohibited.")

        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = (self._settings.jarvis_workspace_root / candidate).resolve()
        else:
            candidate = candidate.resolve()

        self._assert_not_protected_path(candidate)

        # Explicitly protect JARVIS's own runtime DB, backups, and browser profile
        for internal_protected in (
            self._settings.jarvis_db_path.resolve(),
            self._settings.jarvis_backup_dir.resolve(),
            self._settings.jarvis_browser_profile_dir.resolve(),
        ):
            try:
                candidate.relative_to(internal_protected)
                raise PolicyViolationError(
                    f"Access to JARVIS internal protected store '{candidate}' is prohibited."
                )
            except ValueError:
                pass

        for root in roots:
            try:
                candidate.relative_to(root)
                return candidate
            except ValueError:
                continue

        raise PolicyViolationError(f"Path '{candidate}' is outside allowed {label} roots.")

    def validate_read_path(self, target: str) -> Path:
        """Resolve a path and ensure it stays within configured allowed read roots."""
        return self._resolve_in_roots(target, self._settings.allowed_read_roots, "read")

    def validate_write_path(self, target: str) -> Path:
        """Resolve a path and ensure it stays within configured allowed write roots."""
        return self._resolve_in_roots(target, self._settings.allowed_write_roots, "write")

    def validate_allowed_app(self, executable: str, arguments: list[str] | None = None) -> str:
        """Ensure requested application is allowlisted, not path-spoofed, and safe."""
        raw = executable.strip()
        if not raw:
            raise PolicyViolationError("Executable name cannot be empty.")
        if "/" in raw or "\\" in raw:
            raise PolicyViolationError(
                "Path-qualified executable names are prohibited; specify allowlisted basename only."
            )
        exe_name = Path(raw).name.lower()
        if exe_name in _BLOCKED_SHELL_EXECUTABLES:
            raise PolicyViolationError(
                f"Unrestricted shell/admin executable '{exe_name}' is blocked by policy (Level 4)."
            )
        if exe_name not in self._settings.allowed_apps:
            raise PolicyViolationError(
                f"Application '{exe_name}' is not in JARVIS_ALLOWED_APPS allowlist."
            )
        for arg in arguments or []:
            low_arg = str(arg).lower()
            for bad in _DANGEROUS_APP_ARG_FRAGMENTS:
                if bad.lower() in low_arg:
                    raise PolicyViolationError(
                        f"Dangerous application argument '{bad}' is prohibited (Level 4)."
                    )
            for _label, pat in _DANGEROUS_COMMAND_PATTERNS:
                if pat.search(str(arg)):
                    raise PolicyViolationError(
                        "Prohibited destructive/escalation pattern in application arguments."
                    )
        return exe_name

    def validate_safe_command_argv(self, argv: list[str]) -> list[str]:
        """Validate project dev commands against shell bypass, inline code, and metacharacters."""
        if not argv or not str(argv[0]).strip():
            raise PolicyViolationError("Command argv cannot be empty.")
        exe_raw = str(argv[0]).strip()
        exe_name = Path(exe_raw).name.lower()
        if exe_name in _BLOCKED_SHELL_EXECUTABLES:
            raise PolicyViolationError(
                f"Shell or admin executable '{exe_name}' is prohibited "
                "in project commands (Level 4)."
            )
        if exe_name not in _ALLOWED_DEV_COMMAND_BINARIES and not _is_python_binary(exe_name):
            raise PolicyViolationError(
                f"Executable '{exe_name}' is not in the approved developer tool allowlist."
            )
        # Disallow inline arbitrary code execution flags (-c / -e / --eval)
        if _is_python_binary(exe_name) or exe_name in {"node", "node.exe"}:
            for arg in argv[1:]:
                low = str(arg).strip().lower()
                if low in {"-c", "-e", "--eval", "-p", "--print"}:
                    raise PolicyViolationError(
                        f"Inline code execution flag '{arg}' is prohibited for '{exe_name}'."
                    )
        for part in argv:
            text = str(part)
            if any(tok in text for tok in ("&&", "||", ";", "`", "$(", "\n", "\r")):
                raise PolicyViolationError(
                    f"Shell chaining/metacharacters prohibited in command argument '{text}'."
                )
            for label, pat in _DANGEROUS_COMMAND_PATTERNS:
                if pat.search(text):
                    raise PolicyViolationError(
                        f"Prohibited Level-4 pattern ({label}) in command arguments."
                    )
        return list(argv)

    def validate_external_url(self, url: str) -> str:
        """Enforce HTTP(S) only and block file://, metadata endpoints, and JARVIS SSRF."""
        cleaned = url.strip()
        parsed = urlparse(cleaned)
        scheme = (parsed.scheme or "").lower()
        if scheme not in {"http", "https"}:
            raise PolicyViolationError(
                f"URL scheme '{scheme or '<empty>'}' is prohibited; only http/https allowed."
            )
        host = (parsed.hostname or "").strip().lower()
        if not host:
            raise PolicyViolationError("URL must include a valid hostname.")
        if host in {"metadata.google.internal", "metadata"} or host.endswith(".internal"):
            raise PolicyViolationError(f"Access to internal metadata host '{host}' is prohibited.")

        port = parsed.port or (443 if scheme == "https" else 80)
        # Always block SSRF against JARVIS API or Hermes internal API server
        if host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"} and port in {
            self._settings.jarvis_port,
            8642,
        }:
            raise PolicyViolationError(
                f"SSRF target '{host}:{port}' (internal JARVIS/Hermes service) is prohibited."
            )

        try:
            ip = ipaddress.ip_address(host)
            if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
                raise PolicyViolationError(
                    f"Access to link-local/metadata IP '{host}' is prohibited."
                )
            if self._settings.jarvis_block_private_network_browser and (
                ip.is_private or ip.is_loopback or ip.is_reserved
            ):
                raise PolicyViolationError(
                    f"Access to private/loopback IP '{host}' is blocked by browser policy."
                )
        except ValueError:
            if self._settings.jarvis_block_private_network_browser and host in {
                "localhost",
                "localhost.localdomain",
            }:
                raise PolicyViolationError(
                    f"Access to loopback host '{host}' is blocked."
                ) from None
        return cleaned

    def validate_allowed_service(self, service_name: str) -> str:
        cleaned = service_name.strip()
        if cleaned.lower() not in self._settings.allowed_services:
            raise PolicyViolationError(
                f"Service '{service_name}' is not in JARVIS_ALLOWED_SERVICES allowlist."
            )
        return cleaned

    @staticmethod
    def resolve_permission_level(
        *,
        risk_level: RiskLevel,
        requires_approval: bool,
        side_effect: str = "read_only",
        tool_name: str = "",
        arguments: dict[str, Any] | None = None,
    ) -> PermissionLevel:
        """Map tool metadata and arguments onto the 4-level JARVIS permission model."""
        args = arguments or {}
        if requires_approval or risk_level in {RiskLevel.HIGH, RiskLevel.CRITICAL}:
            return PermissionLevel.LEVEL_3_APPROVAL_REQUIRED
        if tool_name in {"fs.create", "fs.copy"} and args.get("overwrite"):
            return PermissionLevel.LEVEL_3_APPROVAL_REQUIRED
        if side_effect != "read_only" or risk_level == RiskLevel.MEDIUM:
            return PermissionLevel.LEVEL_2_WORKSPACE_WRITE
        return PermissionLevel.LEVEL_1_READ_ONLY

    def evaluate(
        self,
        *,
        tool_name: str,
        risk_level: RiskLevel,
        requires_approval: bool,
        arguments: dict[str, Any],
        side_effect: str = "read_only",
        actor: str = "system",
        ai_generated: bool = False,
    ) -> PolicyDecision:
        """Central policy check across all 4 permission levels (fail-closed)."""
        serialized = json.dumps(arguments, default=str)
        for label, pattern in _DANGEROUS_COMMAND_PATTERNS:
            if pattern.search(serialized):
                raise PolicyViolationError(
                    f"Blocked Level-4 prohibited pattern ({label}) in arguments for '{tool_name}'."
                )

        # Prevent AI-generated instructions from injecting self-approval IDs in arguments
        if ai_generated or actor.lower() in _AI_INITIATED_ACTORS:
            for forbidden_arg in ("approval_id", "website_approval_id", "egress_approval_id"):
                if arguments.get(forbidden_arg):
                    raise PolicyViolationError(
                        "AI-generated instructions cannot supply or grant approval tokens."
                    )

        # Enforce path boundaries uniformly across fs.*, windows.*, office.*, dev.*
        if tool_name.startswith("fs."):
            if tool_name in {"fs.create", "fs.rename"}:
                for key in ("path", "src_path", "dst_path"):
                    if key in arguments and arguments[key]:
                        self.validate_write_path(str(arguments[key]))
            else:
                for key in ("path", "directory", "src_path"):
                    if key in arguments and arguments[key]:
                        self.validate_read_path(str(arguments[key]))
                if "dst_path" in arguments and arguments["dst_path"]:
                    self.validate_write_path(str(arguments["dst_path"]))

        if tool_name == "fs.search" and "pattern" in arguments:
            pat = str(arguments["pattern"])
            if ".." in pat or "/" in pat or "\\" in pat:
                raise PolicyViolationError(
                    "Path traversal characters prohibited in search pattern."
                )

        if tool_name == "windows.screenshot" and arguments.get("output_path"):
            self.validate_write_path(str(arguments["output_path"]))

        if tool_name == "windows.launch_app" and "executable" in arguments:
            self.validate_allowed_app(
                str(arguments["executable"]),
                list(arguments.get("arguments") or []),
            )

        if tool_name == "windows.service_status" and "service_name" in arguments:
            self.validate_allowed_service(str(arguments["service_name"]))

        if tool_name == "dev.register_project":
            if arguments.get("root_path"):
                self._assert_not_protected_path(Path(str(arguments["root_path"])).resolve())
            for _k, argv in (arguments.get("allowed_commands") or {}).items():
                self.validate_safe_command_argv(list(argv))

        if tool_name == "office.summarize_document" and arguments.get("file_path"):
            self.validate_read_path(str(arguments["file_path"]))

        if tool_name in {
            "browser.navigate",
            "browser.extract_page",
            "browser.monitor",
            "browser.download",
            "monitor.website_uptime",
        }:
            if arguments.get("url"):
                self.validate_external_url(str(arguments["url"]))

        if tool_name == "browser.interact" and arguments.get("url"):
            self.validate_external_url(str(arguments["url"]))

        if tool_name == "browser.research":
            for u in arguments.get("urls") or []:
                self.validate_external_url(str(u))

        level = self.resolve_permission_level(
            risk_level=risk_level,
            requires_approval=requires_approval,
            side_effect=side_effect,
            tool_name=tool_name,
            arguments=arguments,
        )
        if level == PermissionLevel.LEVEL_4_PROHIBITED:
            raise PolicyViolationError(f"Tool '{tool_name}' is prohibited by Level-4 policy.")

        needs_approval = level == PermissionLevel.LEVEL_3_APPROVAL_REQUIRED
        if needs_approval:
            return PolicyDecision(
                allowed=True,
                permission_level=level,
                requires_approval=True,
                reason=(
                    f"Level-3 action '{tool_name}' [{risk_level.value}] "
                    "requires authenticated human approval."
                ),
            )

        return PolicyDecision(
            allowed=True,
            permission_level=level,
            requires_approval=False,
            reason=f"Permitted under Level-{int(level)} policy.",
        )

    @staticmethod
    def _row_to_record(row: dict[str, Any]) -> ApprovalRequestRecord:
        return ApprovalRequestRecord(
            id=row["id"],
            action=row["action"],
            tool_name=row["tool_name"],
            risk_level=RiskLevel(row["risk_level"]),
            arguments=json.loads(row["arguments_json"] or "{}"),
            reason=row["reason"],
            requested_by=row["requested_by"],
            status=ApprovalStatus(row["status"]),
            task_id=row.get("task_id"),
            action_hash=str(row.get("action_hash") or ""),
            owner_id=row.get("owner_id"),
            nonce=str(row.get("nonce") or ""),
            consumed_at=row.get("consumed_at"),
            decision_by=row["decision_by"],
            decision_note=row["decision_note"],
            expires_at=row["expires_at"],
            created_at=row["created_at"],
            resolved_at=row["resolved_at"],
        )

    async def request_approval(
        self,
        *,
        action: str,
        tool_name: str,
        risk_level: RiskLevel,
        arguments: dict[str, Any],
        reason: str,
        requested_by: str = "orchestrator",
        task_id: str | None = None,
        owner_id: str | None = None,
    ) -> ApprovalRequestRecord:
        now_dt = datetime.now(UTC)
        expires_dt = now_dt + timedelta(seconds=self._settings.jarvis_approval_ttl_seconds)
        approval_id = f"apr_{uuid.uuid4().hex[:16]}"
        nonce = uuid.uuid4().hex[:16]
        if owner_id is None and requested_by.startswith("telegram:"):
            owner_id = requested_by
        action_hash = compute_action_hash(
            tool_name=tool_name,
            arguments=arguments,
            task_id=task_id,
        )
        record = ApprovalRequestRecord(
            id=approval_id,
            action=action,
            tool_name=tool_name,
            risk_level=risk_level,
            arguments=arguments,
            reason=reason,
            requested_by=requested_by,
            status=ApprovalStatus.PENDING,
            task_id=task_id,
            action_hash=action_hash,
            owner_id=owner_id,
            nonce=nonce,
            expires_at=expires_dt.isoformat(),
            created_at=now_dt.isoformat(),
        )
        await self._db.execute(
            """
            INSERT INTO approvals (
                id, action, tool_name, risk_level, arguments_json, reason,
                requested_by, status, task_id, action_hash, owner_id, nonce,
                expires_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.id,
                record.action,
                record.tool_name,
                record.risk_level.value,
                json.dumps(record.arguments, default=str),
                record.reason,
                record.requested_by,
                record.status.value,
                record.task_id,
                record.action_hash,
                record.owner_id,
                record.nonce,
                record.expires_at,
                record.created_at,
            ),
        )
        await self._audit.record(
            event_type="approval.requested",
            subsystem="permissions",
            actor=requested_by,
            severity="warning",
            summary=f"Approval requested for {tool_name} ({risk_level.value})",
            details={
                "approval_id": record.id,
                "tool_name": tool_name,
                "task_id": task_id,
                "owner_id": owner_id,
                "action_hash": action_hash,
            },
        )
        await self._event_bus.publish(
            topic="approval.requested",
            source="permissions",
            payload=record.model_dump(mode="json"),
        )
        return record

    async def get_approval(self, approval_id: str) -> ApprovalRequestRecord | None:
        row = await self._db.fetch_one("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        if not row:
            return None
        record = self._row_to_record(row)
        if record.status == ApprovalStatus.PENDING:
            exp = datetime.fromisoformat(record.expires_at)
            if datetime.now(UTC) >= exp:
                now_iso = datetime.now(UTC).isoformat()
                await self._db.execute(
                    "UPDATE approvals SET status = ?, resolved_at = ? WHERE id = ?",
                    (ApprovalStatus.EXPIRED.value, now_iso, record.id),
                )
                record = record.model_copy(
                    update={"status": ApprovalStatus.EXPIRED, "resolved_at": now_iso}
                )
        return record

    async def list_approvals(
        self, *, status: ApprovalStatus | None = None, limit: int = 50
    ) -> list[ApprovalRequestRecord]:
        clamped = max(1, min(limit, 200))
        if status is not None:
            rows = await self._db.fetch_all(
                "SELECT * FROM approvals WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status.value, clamped),
            )
        else:
            rows = await self._db.fetch_all(
                "SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?",
                (clamped,),
            )
        return [self._row_to_record(r) for r in rows]

    @staticmethod
    def assert_valid_human_decider(decision_by: str) -> str:
        cleaned = decision_by.strip()
        low = cleaned.lower()
        if low in _FORBIDDEN_DECISION_ACTORS or any(
            low.startswith(pref) for pref in _FORBIDDEN_DECISION_PREFIXES
        ):
            raise PolicyViolationError(
                f"Actor '{decision_by}' cannot approve or deny sensitive actions; "
                "authenticated human owner confirmation is required "
                "(AI and voice/wakeword rejected)."
            )
        return cleaned

    async def decide(
        self,
        approval_id: str,
        *,
        approve: bool,
        decision_by: str = "owner",
        note: str = "",
        expected_owner_id: str | None = None,
        expected_task_id: str | None = None,
        expected_nonce: str | None = None,
        expected_action_hash: str | None = None,
    ) -> ApprovalRequestRecord:
        self.assert_valid_human_decider(decision_by)
        existing = await self.get_approval(approval_id)
        if existing is None:
            raise KeyError(f"Approval '{approval_id}' not found.")
        if existing.status != ApprovalStatus.PENDING:
            raise ValueError(f"Approval '{approval_id}' is already '{existing.status.value}'.")
        if (
            expected_owner_id is not None
            and existing.owner_id is not None
            and existing.owner_id != expected_owner_id
        ):
            raise PolicyViolationError(
                f"Approval '{approval_id}' is bound to owner '{existing.owner_id}', "
                f"not '{expected_owner_id}'."
            )
        if expected_task_id is not None and existing.task_id != expected_task_id:
            raise PolicyViolationError(
                f"Approval '{approval_id}' is bound to task '{existing.task_id}', "
                f"not '{expected_task_id}'."
            )
        if expected_nonce is not None:
            if not existing.nonce or not hmac.compare_digest(existing.nonce, expected_nonce):
                raise PolicyViolationError(
                    f"Approval '{approval_id}' nonce mismatch (possible replay or forged callback)."
                )
        if expected_action_hash is not None and existing.action_hash:
            if not hmac.compare_digest(existing.action_hash, expected_action_hash):
                raise PolicyViolationError(f"Approval '{approval_id}' action hash mismatch.")

        new_status = ApprovalStatus.APPROVED if approve else ApprovalStatus.DENIED
        resolved_at = datetime.now(UTC).isoformat()
        updated_rows = await self._db.execute(
            """
            UPDATE approvals
            SET status = ?, decision_by = ?, decision_note = ?, resolved_at = ?
            WHERE id = ? AND status = ?
            """,
            (
                new_status.value,
                decision_by,
                note,
                resolved_at,
                approval_id,
                ApprovalStatus.PENDING.value,
            ),
        )
        if updated_rows == 0:
            raise ValueError(f"Approval '{approval_id}' was already resolved concurrently.")
        updated = existing.model_copy(
            update={
                "status": new_status,
                "decision_by": decision_by,
                "decision_note": note,
                "resolved_at": resolved_at,
            }
        )
        await self._audit.record(
            event_type=f"approval.{new_status.value}",
            subsystem="permissions",
            actor=decision_by,
            severity="info" if approve else "warning",
            summary=f"Approval {approval_id} {new_status.value} for {updated.tool_name}",
            details={
                "approval_id": approval_id,
                "task_id": updated.task_id,
                "action_hash": updated.action_hash,
                "note": note,
            },
        )
        await self._event_bus.publish(
            topic=f"approval.{new_status.value}",
            source="permissions",
            payload=updated.model_dump(mode="json"),
        )
        return updated

    async def deny_all_pending(self, *, actor: str, reason: str = "Emergency stop") -> int:
        """Immediately deny all pending approvals (used by emergency stop)."""
        now_iso = datetime.now(UTC).isoformat()
        updated_rows = await self._db.execute(
            """
            UPDATE approvals
            SET status = ?, decision_by = ?, decision_note = ?, resolved_at = ?
            WHERE status = ?
            """,
            (ApprovalStatus.DENIED.value, actor, reason, now_iso, ApprovalStatus.PENDING.value),
        )
        return updated_rows

    async def verify_approved(
        self,
        approval_id: str,
        tool_name: str,
        *,
        task_id: str | None = None,
        arguments: dict[str, Any] | None = None,
        owner_id: str | None = None,
        consume: bool = False,
    ) -> ApprovalRequestRecord:
        record = await self.get_approval(approval_id)
        if record is None:
            raise PolicyViolationError(f"Approval '{approval_id}' does not exist.")
        if record.tool_name != tool_name:
            raise PolicyViolationError(
                f"Approval '{approval_id}' is bound to '{record.tool_name}', not '{tool_name}'."
            )
        if record.status != ApprovalStatus.APPROVED:
            raise PolicyViolationError(
                f"Approval '{approval_id}' is '{record.status.value}', not approved."
            )
        if record.decision_by:
            self.assert_valid_human_decider(record.decision_by)
        exp = datetime.fromisoformat(record.expires_at)
        if datetime.now(UTC) >= exp:
            await self._db.execute(
                "UPDATE approvals SET status = ?, "
                "resolved_at = COALESCE(resolved_at, ?) WHERE id = ?",
                (ApprovalStatus.EXPIRED.value, datetime.now(UTC).isoformat(), record.id),
            )
            raise PolicyViolationError(f"Approval '{approval_id}' has expired.")
        if record.consumed_at is not None:
            raise PolicyViolationError(
                f"Approval '{approval_id}' has already been consumed (replay prevented)."
            )
        if record.task_id is not None and task_id != record.task_id:
            raise PolicyViolationError(
                f"Approval '{approval_id}' is bound to task '{record.task_id}', not '{task_id}'."
            )
        if record.owner_id is not None and owner_id is not None and owner_id != record.owner_id:
            raise PolicyViolationError(
                f"Approval '{approval_id}' is bound to owner '{record.owner_id}', "
                f"not '{owner_id}'."
            )
        if arguments is not None and record.action_hash:
            expected_hash = compute_action_hash(
                tool_name=tool_name,
                arguments=arguments,
                task_id=record.task_id,
            )
            if not hmac.compare_digest(record.action_hash, expected_hash):
                raise PolicyViolationError(
                    f"Approval '{approval_id}' action payload does not match approved action."
                )
        if consume:
            return await self.consume_approval(approval_id)
        return record

    async def consume_approval(self, approval_id: str) -> ApprovalRequestRecord:
        """Atomically mark an approved request as consumed to prevent replay."""
        now_iso = datetime.now(UTC).isoformat()
        updated_rows = await self._db.execute(
            """
            UPDATE approvals
            SET consumed_at = ?
            WHERE id = ? AND status = ? AND consumed_at IS NULL
            """,
            (now_iso, approval_id, ApprovalStatus.APPROVED.value),
        )
        if updated_rows == 0:
            raise PolicyViolationError(
                f"Approval '{approval_id}' could not be consumed "
                "(missing, unapproved, or already consumed)."
            )
        updated = await self.get_approval(approval_id)
        assert updated is not None
        return updated

    async def request_website_action_approval(
        self,
        *,
        action_category: str,
        url: str,
        details: dict[str, Any],
        requested_by: str = "browser_agent",
    ) -> ApprovalRequestRecord:
        """Separate approval lane for sensitive website mutations/submissions/downloads."""
        return await self.request_approval(
            action=f"Sensitive website action [{action_category}] on {url}",
            tool_name=f"browser.sensitive:{action_category}",
            risk_level=RiskLevel.HIGH,
            arguments={"url": url, "action_category": action_category, **details},
            reason=(
                f"Sensitive external website action '{action_category}' requires explicit "
                "owner approval before execution."
            ),
            requested_by=requested_by,
        )

    async def verify_website_action_approval(
        self, approval_id: str, *, action_category: str
    ) -> ApprovalRequestRecord:
        return await self.verify_approved(approval_id, f"browser.sensitive:{action_category}")
