"""Persistent request and token consumption tracking for cloud AI providers."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

from backend.storage.database import DatabaseManager


class AIUsageSummaryRow(BaseModel):
    provider: str
    model: str
    total_requests: int
    completed_requests: int
    failed_requests: int
    rate_limited_requests: int
    cancelled_requests: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class AIUsageSummary(BaseModel):
    total_requests: int = 0
    total_tokens: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    breakdown: list[AIUsageSummaryRow] = Field(default_factory=list)


class AIUsageTracker:
    """Persists per-request AI invocation metrics and token counts in SQLite."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def record(
        self,
        *,
        request_id: str,
        provider: str,
        model: str,
        status: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: float = 0.0,
        error: str | None = None,
    ) -> None:
        usage_id = f"usg_{uuid.uuid4().hex[:16]}"
        created_at = datetime.now(UTC).isoformat()
        await self._db.execute(
            """
            INSERT INTO ai_usage_logs (
                id, request_id, provider, model, status,
                prompt_tokens, completion_tokens, total_tokens,
                latency_ms, error, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                usage_id,
                request_id,
                provider,
                model,
                status,
                int(prompt_tokens),
                int(completion_tokens),
                int(total_tokens),
                float(latency_ms),
                error,
                created_at,
            ),
        )

    async def get_summary(self, *, provider: str | None = None) -> AIUsageSummary:
        where_sql = "WHERE provider = ?" if provider else ""
        params: tuple[Any, ...] = (provider,) if provider else ()
        rows = await self._db.fetch_all(
            f"""
            SELECT
                provider,
                model,
                COUNT(*) AS total_requests,
                SUM(CASE WHEN status IN ('completed', 'streamed') THEN 1 ELSE 0 END)
                    AS completed_requests,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_requests,
                SUM(CASE WHEN status = 'rate_limited' THEN 1 ELSE 0 END)
                    AS rate_limited_requests,
                SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END) AS cancelled_requests,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM ai_usage_logs
            {where_sql}
            GROUP BY provider, model
            ORDER BY total_requests DESC, provider ASC
            """,
            params,
        )
        breakdown = [
            AIUsageSummaryRow(
                provider=r["provider"],
                model=r["model"],
                total_requests=int(r["total_requests"] or 0),
                completed_requests=int(r["completed_requests"] or 0),
                failed_requests=int(r["failed_requests"] or 0),
                rate_limited_requests=int(r["rate_limited_requests"] or 0),
                cancelled_requests=int(r["cancelled_requests"] or 0),
                prompt_tokens=int(r["prompt_tokens"] or 0),
                completion_tokens=int(r["completion_tokens"] or 0),
                total_tokens=int(r["total_tokens"] or 0),
            )
            for r in rows
        ]
        return AIUsageSummary(
            total_requests=sum(r.total_requests for r in breakdown),
            total_tokens=sum(r.total_tokens for r in breakdown),
            prompt_tokens=sum(r.prompt_tokens for r in breakdown),
            completion_tokens=sum(r.completion_tokens for r in breakdown),
            breakdown=breakdown,
        )
