"""Subsystem 7: Persistent Personal Memory backed by SQLite, FTS5, privacy, and compression."""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from backend.storage.database import DatabaseManager

if TYPE_CHECKING:
    from backend.security.credentials import SecretRegistry

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")

# Patterns matching passwords, API keys, auth tokens, or private keys that must NEVER enter memory
_FORBIDDEN_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_material", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b")),
    ("groq_api_key", re.compile(r"\bgsk_[0-9A-Za-z]{20,}\b")),
    ("openrouter_api_key", re.compile(r"\bsk-or-v1-[0-9A-Za-z]{20,}\b")),
    ("openai_like_key", re.compile(r"\bsk-(?:proj-|live-)?[0-9A-Za-z]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{12,}=*", re.IGNORECASE)),
    (
        "credential_assignment",
        re.compile(
            r"\b(?:password|passwd|pwd|api_key|apikey|secret_key|auth_token|access_token|"
            r"refresh_token|bot_token)\s*(?:=|:|is)\s*['\"]?[^\s'\"]{6,}['\"]?",
            re.IGNORECASE,
        ),
    ),
)

_SENSITIVE_LOCAL_REF_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[\s\"'/\\])\.env(?:\.[A-Za-z0-9_-]+)?(?=$|[\s\"'])", re.IGNORECASE),
    re.compile(r"\.(?:pem|key|pfx|p12|kdbx|ppk)\b", re.IGNORECASE),
    re.compile(r"\b(?:id_rsa|id_ed25519|id_ecdsa)\b", re.IGNORECASE),
)

_CONFIDENTIAL_GOV_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:TOP\s+SECRET|CONFIDENTIAL\s+RECORD|OFFICIAL[\s\-]+SENSITIVE|"
        r"FOR\s+OFFICIAL\s+USE\s+ONLY|FOUO|CLASSIFIED\s+DOCUMENT)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:SSN|Social\s+Security\s+Number|Passport\s+(?:No|Number|#)|"
        r"Aadhaar\s+(?:No|Number|#)|Taxpayer\s+ID|National\s+ID\s+(?:No|Number))\b"
        r"|\b\d{3}-\d{2}-\d{4}\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:gov_dept|government_dept|citizen_registry|ministry_of|"
        r"government_db|department_case_file)\b",
        re.IGNORECASE,
    ),
)

ISOLATED_CONFIDENTIAL_NAMESPACE = "confidential_isolated"


class SensitiveMemoryRejectedError(ValueError):
    """Raised when attempting to store passwords, API keys, or auth tokens in memory."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_hash(content: str) -> str:
    collapsed = " ".join(content.strip().lower().split())
    return hashlib.sha256(collapsed.encode("utf-8")).hexdigest()[:24]


def _estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4)) if text else 0


def _sanitize_fts_query(raw_query: str) -> str:
    """Convert arbitrary user text into a safe FTS5 OR-ranked query."""
    tokens = _TOKEN_RE.findall(raw_query)
    if not tokens:
        return ""
    parts = [f'"{tok}"*' if len(tok) >= 3 else f'"{tok}"' for tok in tokens[:16]]
    return " OR ".join(parts)


SourceType = Literal[
    "user_confirmed",
    "owner_edit",
    "model_inferred",
    "task_result",
    "project_scan",
    "workflow",
    "system",
]


class MemoryRecord(BaseModel):
    id: str
    namespace: str = "default"
    key: str = ""
    content: str
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    importance: float = 0.5
    source_type: SourceType = "system"
    source_ref: str = ""
    confidence: float = 0.8
    user_confirmed: bool = False
    project_id: str | None = None
    restricted: bool = False
    superseded_by: str | None = None
    created_at: str
    updated_at: str
    last_accessed_at: str | None = None


class MemorySearchResult(MemoryRecord):
    rank: float = 0.0
    relevance_score: float = 0.0


class UserPreference(BaseModel):
    key: str
    value: Any
    category: str = "general"
    confirmed: bool = True
    source_type: SourceType = "user_confirmed"
    source_ref: str = "owner"
    restricted: bool = False
    created_at: str
    updated_at: str


class ConversationTurn(BaseModel):
    id: str
    session_id: str
    role: str
    content: str
    provider: str | None = None
    model: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class ConversationSummaryRecord(BaseModel):
    id: str
    session_id: str
    summary: str
    turn_count: int
    start_turn_at: str | None = None
    end_turn_at: str | None = None
    source_type: str = "deterministic_rollup"
    confidence: float = 0.85
    created_at: str


class CompressedContextResult(BaseModel):
    query: str
    for_cloud: bool
    selected_memories: list[MemorySearchResult] = Field(default_factory=list)
    selected_preferences: list[UserPreference] = Field(default_factory=list)
    session_summary: str | None = None
    compressed_prompt: str = ""
    estimated_tokens: int = 0
    max_tokens: int = 600
    total_memories_in_db: int = 0
    excluded_restricted_count: int = 0


class MemoryStore:
    """SQLite + FTS5 persistent personal, preference, workflow, and conversational store."""

    def __init__(self, db: DatabaseManager, *, secrets: SecretRegistry | None = None) -> None:
        self._db = db
        self._secrets = secrets

    def attach_secrets(self, secrets: SecretRegistry) -> None:
        self._secrets = secrets

    def _find_secret_violations(self, text: str) -> list[str]:
        violations: list[str] = []
        if self._secrets is not None and self._secrets.redact(text) != text:
            violations.append("active_runtime_secret")
        for label, pat in _FORBIDDEN_SECRET_PATTERNS:
            if pat.search(text):
                violations.append(label)
        return list(dict.fromkeys(violations))

    def _redact_sensitive_text(self, text: str) -> tuple[str, bool]:
        cleaned = self._secrets.redact(text) if self._secrets is not None else text
        changed = cleaned != text
        for _label, pat in _FORBIDDEN_SECRET_PATTERNS:
            replaced = pat.sub("[REDACTED_SECRET]", cleaned)
            if replaced != cleaned:
                changed = True
                cleaned = replaced
        return cleaned, changed

    @staticmethod
    def _contains_sensitive_local_ref(text: str) -> bool:
        return any(pat.search(text) for pat in _SENSITIVE_LOCAL_REF_PATTERNS)

    @staticmethod
    def _contains_confidential_or_gov_record(text: str) -> bool:
        return any(pat.search(text) for pat in _CONFIDENTIAL_GOV_PATTERNS)

    @staticmethod
    def _row_to_record(row: dict[str, Any]) -> MemoryRecord:
        return MemoryRecord(
            id=row["id"],
            namespace=row["namespace"],
            key=row["key"],
            content=row["content"],
            tags=json.loads(row["tags_json"] or "[]"),
            metadata=json.loads(row["metadata_json"] or "{}"),
            importance=float(row["importance"]),
            source_type=row.get("source_type") or "system",
            source_ref=row.get("source_ref") or "",
            confidence=float(row.get("confidence") if row.get("confidence") is not None else 0.8),
            user_confirmed=bool(row.get("user_confirmed", 0)),
            project_id=row.get("project_id"),
            restricted=bool(row.get("restricted", 0)),
            superseded_by=row.get("superseded_by"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_accessed_at=row.get("last_accessed_at"),
        )

    @staticmethod
    def _row_to_preference(row: dict[str, Any]) -> UserPreference:
        return UserPreference(
            key=row["key"],
            value=json.loads(row["value_json"]),
            category=row.get("category") or "general",
            confirmed=bool(row.get("confirmed", 1)),
            source_type=row.get("source_type") or "user_confirmed",
            source_ref=row.get("source_ref") or "owner",
            restricted=bool(row.get("restricted", 0)),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def store(
        self,
        content: str,
        *,
        key: str = "",
        namespace: str = "default",
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        importance: float = 0.5,
        source_type: SourceType | None = None,
        source_ref: str = "",
        confidence: float | None = None,
        user_confirmed: bool = False,
        project_id: str | None = None,
        restricted: bool = False,
    ) -> MemoryRecord:
        violations = self._find_secret_violations(f"{key}\n{content}")
        if violations:
            raise SensitiveMemoryRejectedError(
                f"Refused to store sensitive secret/credential in memory ({', '.join(violations)})."
            )

        is_gov_or_conf = self._contains_confidential_or_gov_record(f"{key}\n{namespace}\n{content}")
        effective_restricted = bool(
            restricted or is_gov_or_conf or self._contains_sensitive_local_ref(content)
        )
        if is_gov_or_conf:
            namespace = ISOLATED_CONFIDENTIAL_NAMESPACE
        effective_source: SourceType = source_type or (
            "user_confirmed" if user_confirmed else "system"
        )
        if confidence is None:
            effective_conf = (
                1.0
                if user_confirmed or effective_source in {"user_confirmed", "owner_edit"}
                else (0.55 if effective_source == "model_inferred" else 0.8)
            )
        else:
            effective_conf = max(0.0, min(1.0, float(confidence)))

        effective_confirmed = bool(
            user_confirmed or effective_source in {"user_confirmed", "owner_edit"}
        )
        clamped_importance = max(0.0, min(1.0, float(importance)))
        tag_list = sorted({t.strip() for t in (tags or []) if t.strip()})
        digest = _normalize_hash(content)
        now = _utc_now_iso()

        # 1. Exact/near-duplicate check on active rows in (namespace, key, content_hash)
        dup = await self._db.fetch_one(
            """
            SELECT * FROM memories
            WHERE namespace = ? AND key = ? AND content_hash = ? AND superseded_by IS NULL
            LIMIT 1
            """,
            (namespace, key, digest),
        )
        if dup is not None:
            existing = self._row_to_record(dup)
            merged_tags = sorted(set(existing.tags).union(tag_list))
            merged_meta = {**existing.metadata, **(metadata or {})}
            new_imp = max(existing.importance, clamped_importance)
            new_conf = max(existing.confidence, effective_conf)
            new_confirmed = existing.user_confirmed or effective_confirmed
            new_src: SourceType = (
                "user_confirmed"
                if new_confirmed and not existing.user_confirmed
                else existing.source_type
            )
            new_restricted = existing.restricted or effective_restricted
            new_proj = project_id or existing.project_id
            await self._db.execute(
                """
                UPDATE memories
                SET tags_json = ?, tags_text = ?, metadata_json = ?,
                    importance = ?, confidence = ?, user_confirmed = ?,
                    source_type = ?, restricted = ?, project_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(merged_tags),
                    " ".join(merged_tags),
                    json.dumps(merged_meta),
                    new_imp,
                    new_conf,
                    1 if new_confirmed else 0,
                    new_src,
                    1 if new_restricted else 0,
                    new_proj,
                    now,
                    existing.id,
                ),
            )
            refreshed = await self.get(existing.id)
            assert refreshed is not None
            return refreshed

        # 2. Contradiction check on active rows sharing a non-empty semantic key
        contradicting_rows: list[dict[str, Any]] = []
        if key.strip():
            contradicting_rows = await self._db.fetch_all(
                """
                SELECT * FROM memories
                WHERE namespace = ? AND key = ? AND superseded_by IS NULL
                """,
                (namespace, key),
            )
            # Never let an unconfirmed model assumption overwrite an owner-confirmed fact
            if not effective_confirmed:
                confirmed_existing = next(
                    (r for r in contradicting_rows if bool(r.get("user_confirmed", 0))),
                    None,
                )
                if confirmed_existing is not None:
                    return self._row_to_record(confirmed_existing)

        record_id = f"mem_{uuid.uuid4().hex[:16]}"
        await self._db.execute(
            """
            INSERT INTO memories (
                id, namespace, key, content, tags_json, tags_text, metadata_json,
                importance, source_type, source_ref, confidence, user_confirmed,
                project_id, restricted, content_hash, superseded_by, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                record_id,
                namespace,
                key,
                content,
                json.dumps(tag_list),
                " ".join(tag_list),
                json.dumps(metadata or {}),
                clamped_importance,
                effective_source,
                source_ref,
                effective_conf,
                1 if effective_confirmed else 0,
                project_id,
                1 if effective_restricted else 0,
                digest,
                now,
                now,
            ),
        )
        # Supersede prior contradicting entries for the same non-empty key
        for old_row in contradicting_rows:
            await self._db.execute(
                "UPDATE memories SET superseded_by = ?, updated_at = ? WHERE id = ?",
                (record_id, now, old_row["id"]),
            )

        created = await self.get(record_id)
        assert created is not None
        return created

    async def get(self, memory_id: str) -> MemoryRecord | None:
        row = await self._db.fetch_one("SELECT * FROM memories WHERE id = ?", (memory_id,))
        return self._row_to_record(row) if row else None

    async def correct(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        key: str | None = None,
        tags: list[str] | None = None,
        importance: float | None = None,
        restricted: bool | None = None,
        confirm: bool = True,
        source_ref: str = "owner",
        note: str = "",
    ) -> MemoryRecord | None:
        existing = await self.get(memory_id)
        if existing is None:
            return None

        new_content = content if content is not None else existing.content
        new_key = key if key is not None else existing.key
        violations = self._find_secret_violations(f"{new_key}\n{new_content}")
        if violations:
            raise SensitiveMemoryRejectedError(
                f"Refused to store sensitive secret/credential in memory ({', '.join(violations)})."
            )

        new_tags = (
            sorted({t.strip() for t in tags if t.strip()}) if tags is not None else existing.tags
        )
        new_imp = (
            max(0.0, min(1.0, float(importance))) if importance is not None else existing.importance
        )
        new_restricted = (
            bool(restricted)
            if restricted is not None
            else (existing.restricted or self._contains_sensitive_local_ref(new_content))
        )
        new_meta = {**existing.metadata}
        if note:
            new_meta["correction_note"] = note
        new_confirmed = existing.user_confirmed or confirm
        new_source: SourceType = "owner_edit" if confirm else existing.source_type
        new_conf = 1.0 if confirm else existing.confidence
        now = _utc_now_iso()

        await self._db.execute(
            """
            UPDATE memories
            SET content = ?, key = ?, tags_json = ?, tags_text = ?,
                metadata_json = ?, importance = ?, restricted = ?,
                user_confirmed = ?, source_type = ?, source_ref = ?,
                confidence = ?, content_hash = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                new_content,
                new_key,
                json.dumps(new_tags),
                " ".join(new_tags),
                json.dumps(new_meta),
                new_imp,
                1 if new_restricted else 0,
                1 if new_confirmed else 0,
                new_source,
                source_ref,
                new_conf,
                _normalize_hash(new_content),
                now,
                memory_id,
            ),
        )
        return await self.get(memory_id)

    @staticmethod
    def _score_candidate(
        rec: MemoryRecord,
        *,
        fts_rank: float,
        project_id: str | None,
        now_dt: datetime,
    ) -> float:
        # FTS5 bm25() returns negative values where more negative = stronger match
        fts_strength = 1.0 / (1.0 + max(0.0, 2.0 + float(fts_rank))) if fts_rank != 0.0 else 0.15
        try:
            updated_dt = datetime.fromisoformat(rec.updated_at)
            if updated_dt.tzinfo is None:
                updated_dt = updated_dt.replace(tzinfo=UTC)
            age_hours = max(0.0, (now_dt - updated_dt).total_seconds() / 3600.0)
        except ValueError:
            age_hours = 168.0
        recency = math.exp(-age_hours / 168.0)  # 7-day smooth exponential decay
        confirmed_bonus = 0.25 if rec.user_confirmed else 0.0
        project_bonus = 0.35 if (project_id and rec.project_id == project_id) else 0.0
        return (
            fts_strength * 0.45
            + rec.importance * 0.25
            + recency * 0.15
            + rec.confidence * 0.10
            + confirmed_bonus
            + project_bonus
        )

    async def search(
        self,
        query: str,
        *,
        namespace: str | None = None,
        project_id: str | None = None,
        for_cloud: bool = False,
        include_superseded: bool = False,
        limit: int = 10,
    ) -> list[MemorySearchResult]:
        fts_query = _sanitize_fts_query(query)
        now_dt = datetime.now(UTC)

        if not fts_query:
            recent = await self.list_recent(
                namespace=namespace,
                project_id=project_id,
                for_cloud=for_cloud,
                include_superseded=include_superseded,
                limit=limit,
            )
            return [
                MemorySearchResult(
                    **rec.model_dump(),
                    rank=0.0,
                    relevance_score=round(
                        self._score_candidate(
                            rec, fts_rank=0.0, project_id=project_id, now_dt=now_dt
                        ),
                        4,
                    ),
                )
                for rec in recent
            ]

        filters = ["memories_fts MATCH ?"]
        params: list[Any] = [fts_query]
        if namespace:
            filters.append("m.namespace = ?")
            params.append(namespace)
        else:
            filters.append("m.namespace != ?")
            params.append(ISOLATED_CONFIDENTIAL_NAMESPACE)
        if not include_superseded:
            filters.append("m.superseded_by IS NULL")
        if for_cloud:
            filters.append("m.restricted = 0")
            filters.append("m.namespace != ?")
            params.append(ISOLATED_CONFIDENTIAL_NAMESPACE)

        candidate_limit = max(limit * 4, 20)
        params.append(min(candidate_limit, 200))
        where_sql = " AND ".join(filters)

        rows = await self._db.fetch_all(
            f"""
            SELECT m.*, bm25(memories_fts) AS fts_rank
            FROM memories_fts
            JOIN memories m ON m.rowid = memories_fts.rowid
            WHERE {where_sql}
            ORDER BY fts_rank ASC, m.importance DESC, m.updated_at DESC
            LIMIT ?
            """,
            tuple(params),
        )

        by_id: dict[str, MemorySearchResult] = {}
        for row in rows:
            rec = self._row_to_record(row)
            fts_rank = float(row["fts_rank"])
            rel = self._score_candidate(
                rec, fts_rank=fts_rank, project_id=project_id, now_dt=now_dt
            )
            by_id[rec.id] = MemorySearchResult(
                **rec.model_dump(), rank=fts_rank, relevance_score=round(rel, 4)
            )

        # Also blend project-scoped memories if project_id provided
        if project_id:
            proj_filters = ["project_id = ?", "superseded_by IS NULL"]
            proj_params: list[Any] = [project_id]
            if namespace:
                proj_filters.append("namespace = ?")
                proj_params.append(namespace)
            if for_cloud:
                proj_filters.append("restricted = 0")
            proj_params.append(max(1, min(limit, 50)))
            proj_rows = await self._db.fetch_all(
                f"""
                SELECT * FROM memories
                WHERE {" AND ".join(proj_filters)}
                ORDER BY user_confirmed DESC, importance DESC, updated_at DESC
                LIMIT ?
                """,
                tuple(proj_params),
            )
            for row in proj_rows:
                rec = self._row_to_record(row)
                if rec.id not in by_id:
                    rel = self._score_candidate(
                        rec, fts_rank=0.0, project_id=project_id, now_dt=now_dt
                    )
                    by_id[rec.id] = MemorySearchResult(
                        **rec.model_dump(), rank=0.0, relevance_score=round(rel, 4)
                    )

        ranked = sorted(
            by_id.values(),
            key=lambda item: (item.relevance_score, item.importance, item.updated_at),
            reverse=True,
        )
        return ranked[: max(1, min(limit, 100))]

    async def list_recent(
        self,
        *,
        namespace: str | None = None,
        project_id: str | None = None,
        for_cloud: bool = False,
        include_superseded: bool = False,
        limit: int = 20,
    ) -> list[MemoryRecord]:
        clamped = max(1, min(limit, 100))
        clauses: list[str] = []
        params: list[Any] = []
        if namespace:
            clauses.append("namespace = ?")
            params.append(namespace)
        else:
            clauses.append("namespace != ?")
            params.append(ISOLATED_CONFIDENTIAL_NAMESPACE)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if not include_superseded:
            clauses.append("superseded_by IS NULL")
        if for_cloud:
            clauses.append("restricted = 0")
            clauses.append("namespace != ?")
            params.append(ISOLATED_CONFIDENTIAL_NAMESPACE)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(clamped)
        rows = await self._db.fetch_all(
            f"SELECT * FROM memories {where_sql} ORDER BY updated_at DESC LIMIT ?",
            tuple(params),
        )
        return [self._row_to_record(r) for r in rows]

    async def retrieve_context(
        self,
        query: str,
        *,
        session_id: str | None = None,
        project_id: str | None = None,
        for_cloud: bool = True,
        limit: int = 8,
        max_tokens: int = 600,
    ) -> CompressedContextResult:
        """Select relevant memories, preferences & summary within a strict token budget."""
        total_row = await self._db.fetch_one(
            "SELECT COUNT(*) AS cnt FROM memories WHERE superseded_by IS NULL;"
        )
        total_memories = int(total_row["cnt"]) if total_row else 0

        candidates = await self.search(
            query,
            project_id=project_id,
            for_cloud=for_cloud,
            limit=limit,
        )
        # Count restricted hits that would have matched if unrestricted (privacy audit metric)
        excluded_restricted = 0
        if for_cloud:
            all_hits = await self.search(query, project_id=project_id, for_cloud=False, limit=limit)
            excluded_restricted = sum(1 for item in all_hits if item.restricted)

        prefs = await self.list_preferences(for_cloud=for_cloud, limit=8)
        query_tokens = {tok.lower() for tok in _TOKEN_RE.findall(query)}
        relevant_prefs = [
            p
            for p in prefs
            if p.confirmed
            or any(tok in p.key.lower() or tok in str(p.value).lower() for tok in query_tokens)
        ][:5]

        summary_text: str | None = None
        if session_id:
            latest_sum = await self.get_latest_summary(session_id)
            if latest_sum is not None:
                summary_text = latest_sum.summary

        # Pack sections under a hard character budget (~4 chars per token)
        char_budget = max(200, max_tokens * 4)
        used_chars = 0
        lines: list[str] = []

        if relevant_prefs:
            pref_parts: list[str] = []
            for p in relevant_prefs:
                chunk = f"{p.key}={p.value}"
                if len(chunk) > 120:
                    chunk = chunk[:117] + "..."
                if used_chars + len(chunk) + 24 <= char_budget:
                    pref_parts.append(chunk)
                    used_chars += len(chunk) + 2
            if pref_parts:
                header = "Confirmed preferences: " + "; ".join(pref_parts)
                lines.append(header)

        if summary_text:
            avail = char_budget - used_chars - 30
            if avail > 60:
                clipped_sum = (
                    summary_text
                    if len(summary_text) <= avail
                    else summary_text[: avail - 3] + "..."
                )
                line = f"Session summary: {clipped_sum}"
                lines.append(line)
                used_chars += len(line)

        selected_memories: list[MemorySearchResult] = []
        seen_content_norms: set[str] = set()
        now_iso = _utc_now_iso()
        for mem in candidates:
            norm = _normalize_hash(mem.content)
            if norm in seen_content_norms:
                continue
            seen_content_norms.add(norm)
            prov = "confirmed" if mem.user_confirmed else f"inferred:{mem.confidence:.2f}"
            proj_tag = f"|proj:{mem.project_id}" if mem.project_id else ""
            prefix = f"- [{mem.namespace}|{prov}{proj_tag}] "
            body = " ".join(mem.content.strip().split())
            remaining = char_budget - used_chars - len(prefix) - 4
            if remaining < 40:
                break
            if len(body) > min(remaining, 260):
                body = body[: min(remaining, 260) - 3] + "..."
            entry = f"{prefix}{body}"
            lines.append(entry)
            used_chars += len(entry) + 1
            selected_memories.append(mem)

        for mem in selected_memories:
            await self._db.execute(
                "UPDATE memories SET last_accessed_at = ? WHERE id = ?",
                (now_iso, mem.id),
            )

        compressed_prompt = "\n".join(lines)
        return CompressedContextResult(
            query=query,
            for_cloud=for_cloud,
            selected_memories=selected_memories,
            selected_preferences=relevant_prefs if relevant_prefs else [],
            session_summary=summary_text,
            compressed_prompt=compressed_prompt,
            estimated_tokens=_estimate_tokens(compressed_prompt),
            max_tokens=max_tokens,
            total_memories_in_db=total_memories,
            excluded_restricted_count=excluded_restricted,
        )

    async def delete(self, memory_id: str) -> bool:
        affected = await self._db.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        return affected > 0

    # --- User Preferences ---

    async def set_preference(
        self,
        key: str,
        value: Any,
        *,
        category: str = "general",
        confirmed: bool = True,
        source_ref: str = "owner",
        restricted: bool = False,
    ) -> UserPreference:
        serialized = json.dumps(value)
        violations = self._find_secret_violations(f"{key}\n{serialized}")
        if violations:
            raise SensitiveMemoryRejectedError(
                f"Refused to store sensitive credential in preferences ({', '.join(violations)})."
            )
        now = _utc_now_iso()
        existing = await self._db.fetch_one("SELECT * FROM user_preferences WHERE key = ?", (key,))
        created_at = existing["created_at"] if existing else now
        src_type: SourceType = "user_confirmed" if confirmed else "model_inferred"
        await self._db.execute(
            """
            INSERT INTO user_preferences (
                key, value_json, category, confirmed, source_type,
                source_ref, restricted, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                category = excluded.category,
                confirmed = excluded.confirmed,
                source_type = excluded.source_type,
                source_ref = excluded.source_ref,
                restricted = excluded.restricted,
                updated_at = excluded.updated_at
            """,
            (
                key,
                serialized,
                category,
                1 if confirmed else 0,
                src_type,
                source_ref,
                1 if restricted else 0,
                created_at,
                now,
            ),
        )
        row = await self._db.fetch_one("SELECT * FROM user_preferences WHERE key = ?", (key,))
        assert row is not None
        return self._row_to_preference(row)

    async def get_preference(self, key: str) -> UserPreference | None:
        row = await self._db.fetch_one("SELECT * FROM user_preferences WHERE key = ?", (key,))
        return self._row_to_preference(row) if row else None

    async def list_preferences(
        self,
        *,
        category: str | None = None,
        for_cloud: bool = False,
        limit: int = 50,
    ) -> list[UserPreference]:
        clauses: list[str] = []
        params: list[Any] = []
        if category:
            clauses.append("category = ?")
            params.append(category)
        if for_cloud:
            clauses.append("restricted = 0")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))
        rows = await self._db.fetch_all(
            f"SELECT * FROM user_preferences {where_sql} ORDER BY updated_at DESC LIMIT ?",
            tuple(params),
        )
        return [self._row_to_preference(r) for r in rows]

    async def delete_preference(self, key: str) -> bool:
        affected = await self._db.execute("DELETE FROM user_preferences WHERE key = ?", (key,))
        return affected > 0

    # --- Conversations & Rollup Summaries ---

    async def append_turn(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        metadata: dict[str, Any] | None = None,
        project_id: str | None = None,
    ) -> ConversationTurn:
        now = _utc_now_iso()
        turn_id = f"turn_{uuid.uuid4().hex[:16]}"
        safe_content, secret_redacted = self._redact_sensitive_text(content)
        turn_meta = dict(metadata or {})
        if secret_redacted:
            turn_meta["secret_redacted"] = True

        await self._db.execute(
            """
            INSERT INTO conversations (
                id, title, project_id, turn_count, last_message_at, created_at, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                project_id = COALESCE(excluded.project_id, conversations.project_id),
                turn_count = conversations.turn_count + 1,
                last_message_at = excluded.last_message_at,
                updated_at = excluded.updated_at
            """,
            (session_id, session_id, project_id, now, now, now),
        )
        await self._db.execute(
            """
            INSERT INTO conversation_turns (
                id, session_id, role, content, provider, model, metadata_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                turn_id,
                session_id,
                role,
                safe_content,
                provider,
                model,
                json.dumps(turn_meta),
                now,
            ),
        )
        return ConversationTurn(
            id=turn_id,
            session_id=session_id,
            role=role,
            content=safe_content,
            provider=provider,
            model=model,
            metadata=turn_meta,
            created_at=now,
        )

    async def get_history(self, session_id: str, limit: int = 20) -> list[ConversationTurn]:
        clamped = max(1, min(limit, 200))
        rows = await self._db.fetch_all(
            """
            SELECT * FROM (
                SELECT rowid AS _rowid, * FROM conversation_turns
                WHERE session_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
            ) ORDER BY created_at ASC, _rowid ASC
            """,
            (session_id, clamped),
        )
        return [
            ConversationTurn(
                id=r["id"],
                session_id=r["session_id"],
                role=r["role"],
                content=r["content"],
                provider=r["provider"],
                model=r["model"],
                metadata=json.loads(r["metadata_json"] or "{}"),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    async def summarize_session(
        self,
        session_id: str,
        *,
        max_chars: int = 500,
    ) -> ConversationSummaryRecord | None:
        turns = await self.get_history(session_id, limit=50)
        if not turns:
            return None

        highlights: list[str] = []
        used = 0
        for turn in turns:
            snippet = " ".join(turn.content.strip().split())
            if len(snippet) > 110:
                snippet = snippet[:107] + "..."
            prefix = "User" if turn.role == "user" else "JARVIS"
            part = f"{prefix}: {snippet}"
            if used + len(part) + 3 > max_chars:
                break
            highlights.append(part)
            used += len(part) + 3

        summary_text = " | ".join(highlights)
        sum_id = f"csum_{uuid.uuid4().hex[:16]}"
        now = _utc_now_iso()
        await self._db.execute(
            """
            INSERT INTO conversation_summaries (
                id, session_id, summary, turn_count, start_turn_at, end_turn_at,
                source_type, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'deterministic_rollup', 0.85, ?)
            """,
            (
                sum_id,
                session_id,
                summary_text,
                len(turns),
                turns[0].created_at,
                turns[-1].created_at,
                now,
            ),
        )
        await self._db.execute(
            "UPDATE conversations SET active_summary_id = ?, updated_at = ? WHERE id = ?",
            (sum_id, now, session_id),
        )
        return ConversationSummaryRecord(
            id=sum_id,
            session_id=session_id,
            summary=summary_text,
            turn_count=len(turns),
            start_turn_at=turns[0].created_at,
            end_turn_at=turns[-1].created_at,
            source_type="deterministic_rollup",
            confidence=0.85,
            created_at=now,
        )

    async def get_latest_summary(self, session_id: str) -> ConversationSummaryRecord | None:
        row = await self._db.fetch_one(
            """
            SELECT * FROM conversation_summaries
            WHERE session_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (session_id,),
        )
        if row is None:
            return None
        return ConversationSummaryRecord(
            id=row["id"],
            session_id=row["session_id"],
            summary=row["summary"],
            turn_count=int(row["turn_count"]),
            start_turn_at=row.get("start_turn_at"),
            end_turn_at=row.get("end_turn_at"),
            source_type=row.get("source_type") or "deterministic_rollup",
            confidence=float(row.get("confidence", 0.85)),
            created_at=row["created_at"],
        )

    # --- Retention & Export ---

    async def apply_retention(
        self,
        *,
        memory_days: int = 90,
        turn_days: int = 30,
        audit_days: int = 90,
    ) -> dict[str, int]:
        """Prune expired unconfirmed memories, old conversation turns, and old audit logs."""
        now = datetime.now(UTC)
        mem_cutoff = (now - timedelta(days=max(1, memory_days))).isoformat()
        turn_cutoff = (now - timedelta(days=max(1, turn_days))).isoformat()
        audit_cutoff = (now - timedelta(days=max(1, audit_days))).isoformat()

        # Keep user-confirmed facts and confirmed workflows across retention sweeps
        pruned_memories = await self._db.execute(
            """
            DELETE FROM memories
            WHERE updated_at < ?
              AND user_confirmed = 0
              AND namespace != 'workflows'
            """,
            (mem_cutoff,),
        )
        pruned_turns = await self._db.execute(
            "DELETE FROM conversation_turns WHERE created_at < ?",
            (turn_cutoff,),
        )
        pruned_audits = await self._db.execute(
            "DELETE FROM audit_logs WHERE created_at < ?",
            (audit_cutoff,),
        )
        return {
            "pruned_memories": pruned_memories,
            "pruned_turns": pruned_turns,
            "pruned_audit_logs": pruned_audits,
        }

    async def export_all(self, *, include_restricted: bool = True) -> dict[str, Any]:
        """Export owner-readable personal memory snapshot without any secrets."""
        mem_rows = await self._db.fetch_all(
            "SELECT * FROM memories ORDER BY updated_at DESC"
            if include_restricted
            else "SELECT * FROM memories WHERE restricted = 0 ORDER BY updated_at DESC"
        )
        pref_rows = await self._db.fetch_all(
            "SELECT * FROM user_preferences ORDER BY key ASC"
            if include_restricted
            else "SELECT * FROM user_preferences WHERE restricted = 0 ORDER BY key ASC"
        )
        conv_rows = await self._db.fetch_all(
            "SELECT * FROM conversations ORDER BY last_message_at DESC"
        )
        summary_rows = await self._db.fetch_all(
            "SELECT * FROM conversation_summaries ORDER BY created_at DESC"
        )
        project_rows = await self._db.fetch_all(
            "SELECT * FROM dev_projects ORDER BY updated_at DESC"
        )
        return {
            "exported_at": _utc_now_iso(),
            "schema_version": await self._db.get_schema_version(),
            "include_restricted": include_restricted,
            "preferences": [self._row_to_preference(r).model_dump() for r in pref_rows],
            "memories": [self._row_to_record(r).model_dump() for r in mem_rows],
            "conversations": conv_rows,
            "conversation_summaries": summary_rows,
            "registered_projects": project_rows,
        }
