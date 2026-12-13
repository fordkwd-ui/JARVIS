"""Privacy and confidentiality guard blocking sensitive records from Cloud AI."""

from __future__ import annotations

import re

from backend.core.permissions import ApprovalRequiredError, PermissionEngine, RiskLevel
from backend.security.egress import CloudEgressGuard

_CONFIDENTIAL_RECORD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "government_classification",
        re.compile(
            r"\b(?:TOP\s+SECRET|CONFIDENTIAL\s+RECORD|OFFICIAL[\s\-]+SENSITIVE|"
            r"FOR\s+OFFICIAL\s+USE\s+ONLY|FOUO|CLASSIFIED\s+DOCUMENT)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "national_tax_or_ssn",
        re.compile(
            r"\b(?:SSN|Social\s+Security\s+Number|Passport\s+(?:No|Number|#)|"
            r"Aadhaar\s+(?:No|Number|#)|Taxpayer\s+ID|National\s+ID\s+(?:No|Number))\b"
            r"|\b\d{3}-\d{2}-\d{4}\b",
            re.IGNORECASE,
        ),
    ),
    (
        "financial_or_tax_filing",
        re.compile(
            r"\b(?:Form\s+W-2|Form\s+1099|Tax\s+Return|Bank\s+Account\s+(?:No|Number)|"
            r"Routing\s+Number|IBAN\s*[:#]?|Credit\s+Card\s+Number)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "medical_or_health_record",
        re.compile(
            r"\b(?:HIPAA|Patient\s+ID|Medical\s+Record\s+Number|Diagnosis\s*:|"
            r"Clinical\s+Chart|Prescription\s+Rx)\b",
            re.IGNORECASE,
        ),
    ),
)


class ConfidentialRecordGuard:
    """Detects confidential government, medical, financial, and ID records before Cloud AI calls."""

    def __init__(
        self,
        *,
        permissions: PermissionEngine,
        egress_guard: CloudEgressGuard,
    ) -> None:
        self._permissions = permissions
        self._egress_guard = egress_guard

    def inspect(self, text: str, *, source_name: str = "") -> list[str]:
        """Return confidentiality and egress findings for a document or draft payload."""
        combined = f"{source_name}\n{text}" if source_name else text
        findings = list(self._egress_guard.inspect_text(combined))
        for label, pat in _CONFIDENTIAL_RECORD_PATTERNS:
            if pat.search(combined):
                findings.append(label)
        return list(dict.fromkeys(findings))

    async def authorize_cloud_processing(
        self,
        *,
        text: str,
        source_name: str,
        operation: str,
        approval_id: str | None = None,
        actor: str = "office_agent",
    ) -> list[str]:
        """Require explicit owner approval before sending confidential records to free Cloud AI."""
        findings = self.inspect(text, source_name=source_name)
        if not findings:
            return []

        if "active_runtime_secret" in findings:
            raise PermissionError("Blocked sending active runtime secret material to Cloud AI.")

        tool_key = "office.cloud_ai_confidential"
        if approval_id:
            await self._permissions.verify_approved(approval_id, tool_key)
            return findings

        approval = await self._permissions.request_approval(
            action=f"Send sensitive/confidential document '{source_name or operation}' to Cloud AI",
            tool_name=tool_key,
            risk_level=RiskLevel.HIGH,
            arguments={"source_name": source_name, "operation": operation, "findings": findings},
            reason=(
                "Document contains confidential government, tax, financial, medical, "
                f"or personal identifiers ({', '.join(findings)})."
            ),
            requested_by=actor,
        )
        raise ApprovalRequiredError(approval)
