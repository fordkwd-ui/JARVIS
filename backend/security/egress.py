"""Cloud egress guard blocking sensitive local documents and secrets unless approved."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from backend.core.permissions import ApprovalRequestRecord, PermissionEngine, RiskLevel
from backend.security.credentials import SecretRegistry

if TYPE_CHECKING:
    from backend.ai.base import AIRequest


class SensitiveEgressBlockedError(PermissionError):
    """Raised when outbound cloud AI payload contains sensitive local files or secrets."""

    def __init__(self, reason: str, approval: ApprovalRequestRecord | None = None) -> None:
        self.approval = approval
        super().__init__(reason)


_SENSITIVE_PATH_PATTERNS = (
    re.compile(r"(?:^|[\s\"'/\\])\.env(?:\.[A-Za-z0-9_-]+)?(?=$|[\s\"'])", re.IGNORECASE),
    re.compile(r"\.(?:pem|key|pfx|p12|kdbx|ppk)\b", re.IGNORECASE),
    re.compile(r"\b(?:id_rsa|id_ed25519|id_ecdsa|ntds\.dit|sam\.save)\b", re.IGNORECASE),
    re.compile(
        r"(?:AppData\\Local\\hermes\\\.env|\\Windows\\System32\\config\\SAM)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:secrets?\.(?:json|ya?ml|toml|txt)|credentials\.(?:json|txt|xml))\b",
        re.IGNORECASE,
    ),
)

_SENSITIVE_CONTENT_PATTERNS = (
    (
        "private_key_material",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
    (
        "google_api_key",
        re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    ),
    (
        "groq_api_key",
        re.compile(r"\bgsk_[0-9A-Za-z]{20,}\b"),
    ),
    (
        "openrouter_api_key",
        re.compile(r"\bsk-or-v1-[0-9A-Za-z]{20,}\b"),
    ),
    (
        "openai_like_secret_key",
        re.compile(r"\bsk-(?:proj-|live-)?[0-9A-Za-z]{20,}\b"),
    ),
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
)


class CloudEgressGuard:
    """Inspects outbound cloud AI requests for sensitive local documents or secret tokens."""

    def __init__(
        self,
        *,
        enabled: bool,
        permissions: PermissionEngine,
        secrets: SecretRegistry,
    ) -> None:
        self._enabled = enabled
        self._permissions = permissions
        self._secrets = secrets

    def inspect_text(self, text: str) -> list[str]:
        """Return a list of detected sensitive egress findings."""
        findings: list[str] = []
        redacted_probe = self._secrets.redact(text)
        if redacted_probe != text:
            findings.append("active_runtime_secret")

        for label, pattern in _SENSITIVE_CONTENT_PATTERNS:
            if pattern.search(text):
                findings.append(label)

        for path_pat in _SENSITIVE_PATH_PATTERNS:
            if path_pat.search(text):
                findings.append(f"sensitive_document_ref:{path_pat.pattern[:32]}")

        return list(dict.fromkeys(findings))

    async def enforce(self, request: AIRequest, *, actor: str = "orchestrator") -> None:
        """Block outbound cloud transmission if sensitive material lacks owner approval."""
        if not self._enabled:
            return

        segments: list[str] = []
        if request.system_prompt:
            segments.append(request.system_prompt)
        for msg in request.messages:
            if msg.content:
                segments.append(msg.content)

        combined = "\n".join(segments)
        findings = self.inspect_text(combined)
        if not findings:
            return

        # Hard-block live runtime secrets regardless of approval to guarantee keys never leave host
        if "active_runtime_secret" in findings:
            raise SensitiveEgressBlockedError(
                "Blocked outbound cloud AI payload containing an active JARVIS secret/API key."
            )

        if request.egress_approval_id:
            await self._permissions.verify_approved(request.egress_approval_id, "cloud.egress")
            return

        reason = (
            "Blocked outbound cloud AI request due to sensitive local document or "
            f"credential indicators: {', '.join(findings)}."
        )
        approval = await self._permissions.request_approval(
            action="Send sensitive local document/data to cloud AI provider",
            tool_name="cloud.egress",
            risk_level=RiskLevel.HIGH,
            arguments={"findings": findings, "request_id": request.request_id},
            reason=reason,
            requested_by=actor,
        )
        raise SensitiveEgressBlockedError(
            f"{reason} Approval requested: {approval.id}.",
            approval=approval,
        )
