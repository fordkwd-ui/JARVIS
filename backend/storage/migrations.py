"""Versioned SQLite schema migrations for all JARVIS persistent subsystems."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiosqlite

MigrationFn = Callable[[aiosqlite.Connection], Awaitable[None]]


@dataclass(frozen=True)
class SchemaMigration:
    version: int
    name: str
    description: str
    apply: MigrationFn
    checksum: str


class MigrationRecord(dict[str, Any]):
    """Typed dictionary representation of an applied schema migration."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _checksum_for(version: int, name: str, signature: str) -> str:
    return hashlib.sha256(f"{version}:{name}:{signature}".encode()).hexdigest()[:16]


async def _ensure_columns(
    conn: aiosqlite.Connection,
    table: str,
    columns: list[tuple[str, str]],
) -> None:
    async with conn.execute(f"PRAGMA table_info({table});") as cur:
        existing = {row[1] for row in await cur.fetchall()}
    for col_name, col_def in columns:
        if col_name not in existing:
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def};")


_V1_SQL = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL DEFAULT 'default',
    key TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    tags_text TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    importance REAL NOT NULL DEFAULT 0.5,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memories_namespace_updated
    ON memories(namespace, updated_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    key,
    content,
    tags_text,
    content='memories',
    content_rowid='rowid',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, key, content, tags_text)
    VALUES (new.rowid, new.key, new.content, new.tags_text);
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, key, content, tags_text)
    VALUES ('delete', old.rowid, old.key, old.content, old.tags_text);
END;

CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, key, content, tags_text)
    VALUES ('delete', old.rowid, old.key, old.content, old.tags_text);
    INSERT INTO memories_fts(rowid, key, content, tags_text)
    VALUES (new.rowid, new.key, new.content, new.tags_text);
END;

CREATE TABLE IF NOT EXISTS conversation_turns (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_turns_session_created
    ON conversation_turns(session_id, created_at ASC);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    goal TEXT NOT NULL,
    objective TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT 'default',
    status TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT 'jarvis',
    hermes_run_id TEXT,
    plan_source TEXT NOT NULL,
    clarification_needed INTEGER NOT NULL DEFAULT 0,
    clarification_question TEXT,
    recalled_memory_ids_json TEXT NOT NULL DEFAULT '[]',
    verification_json TEXT,
    result_summary TEXT,
    error TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS task_steps (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    tool_name TEXT,
    tool_args_json TEXT NOT NULL DEFAULT '{}',
    side_effect TEXT NOT NULL DEFAULT 'read_only',
    timeout_seconds REAL NOT NULL DEFAULT 30.0,
    max_retries INTEGER NOT NULL DEFAULT 1,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    approval_id TEXT,
    output_json TEXT,
    verification_json TEXT,
    error TEXT,
    started_at TEXT,
    completed_at TEXT,
    FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_task_steps_task
    ON task_steps(task_id, step_index ASC);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    arguments_json TEXT NOT NULL DEFAULT '{}',
    reason TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    status TEXT NOT NULL,
    decision_by TEXT,
    decision_note TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_approvals_status_created
    ON approvals(status, created_at DESC);

CREATE TABLE IF NOT EXISTS scheduled_jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    prompt TEXT,
    tool_name TEXT,
    tool_args_json TEXT NOT NULL DEFAULT '{}',
    cron_expr TEXT,
    interval_seconds INTEGER,
    run_at TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_at TEXT,
    next_run_at TEXT,
    last_status TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    subsystem TEXT NOT NULL,
    severity TEXT NOT NULL,
    summary TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_created
    ON audit_logs(created_at DESC);

CREATE TABLE IF NOT EXISTS ai_usage_logs (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    error TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ai_usage_created
    ON ai_usage_logs(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_ai_usage_provider_model
    ON ai_usage_logs(provider, model);
"""

_V3_SQL = """
CREATE TABLE IF NOT EXISTS dev_projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    root_path TEXT NOT NULL UNIQUE,
    stack_json TEXT NOT NULL DEFAULT '[]',
    allowed_commands_json TEXT NOT NULL DEFAULT '{}',
    deploy_url TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dev_projects_updated
    ON dev_projects(updated_at DESC);
"""

_V4_SQL = """
CREATE TABLE IF NOT EXISTS user_preferences (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    confirmed INTEGER NOT NULL DEFAULT 1,
    source_type TEXT NOT NULL DEFAULT 'user_confirmed',
    source_ref TEXT NOT NULL DEFAULT 'owner',
    restricted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_preferences_category
    ON user_preferences(category, updated_at DESC);

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    project_id TEXT,
    active_summary_id TEXT,
    turn_count INTEGER NOT NULL DEFAULT 0,
    last_message_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_conversations_last_msg
    ON conversations(last_message_at DESC);

CREATE TABLE IF NOT EXISTS conversation_summaries (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    summary TEXT NOT NULL,
    turn_count INTEGER NOT NULL DEFAULT 0,
    start_turn_at TEXT,
    end_turn_at TEXT,
    source_type TEXT NOT NULL DEFAULT 'deterministic_rollup',
    confidence REAL NOT NULL DEFAULT 0.85,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_conv_summaries_session
    ON conversation_summaries(session_id, created_at DESC);

CREATE TABLE IF NOT EXISTS tool_executions (
    id TEXT PRIMARY KEY,
    task_id TEXT,
    session_id TEXT NOT NULL DEFAULT 'default',
    actor TEXT NOT NULL DEFAULT 'system',
    tool_name TEXT NOT NULL,
    arguments_json TEXT NOT NULL DEFAULT '{}',
    success INTEGER NOT NULL,
    duration_ms REAL NOT NULL DEFAULT 0.0,
    timed_out INTEGER NOT NULL DEFAULT 0,
    side_effect TEXT NOT NULL DEFAULT 'read_only',
    verification_json TEXT,
    error TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tool_exec_created
    ON tool_executions(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_tool_exec_tool
    ON tool_executions(tool_name, created_at DESC);
"""


async def _apply_v1(conn: aiosqlite.Connection) -> None:
    await conn.executescript(_V1_SQL)


async def _apply_v2(conn: aiosqlite.Connection) -> None:
    await _ensure_columns(
        conn,
        "tasks",
        [
            ("objective", "TEXT NOT NULL DEFAULT ''"),
            ("harness", "TEXT NOT NULL DEFAULT 'jarvis'"),
            ("hermes_run_id", "TEXT"),
            ("clarification_needed", "INTEGER NOT NULL DEFAULT 0"),
            ("clarification_question", "TEXT"),
            ("recalled_memory_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("verification_json", "TEXT"),
            ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
        ],
    )
    await _ensure_columns(
        conn,
        "task_steps",
        [
            ("side_effect", "TEXT NOT NULL DEFAULT 'read_only'"),
            ("timeout_seconds", "REAL NOT NULL DEFAULT 30.0"),
            ("max_retries", "INTEGER NOT NULL DEFAULT 1"),
            ("attempt_count", "INTEGER NOT NULL DEFAULT 0"),
            ("verification_json", "TEXT"),
        ],
    )


async def _apply_v3(conn: aiosqlite.Connection) -> None:
    await conn.executescript(_V3_SQL)


async def _apply_v4(conn: aiosqlite.Connection) -> None:
    await conn.executescript(_V4_SQL)
    await _ensure_columns(
        conn,
        "memories",
        [
            ("source_type", "TEXT NOT NULL DEFAULT 'system'"),
            ("source_ref", "TEXT NOT NULL DEFAULT ''"),
            ("confidence", "REAL NOT NULL DEFAULT 0.8"),
            ("user_confirmed", "INTEGER NOT NULL DEFAULT 0"),
            ("project_id", "TEXT"),
            ("restricted", "INTEGER NOT NULL DEFAULT 0"),
            ("content_hash", "TEXT NOT NULL DEFAULT ''"),
            ("superseded_by", "TEXT"),
            ("last_accessed_at", "TEXT"),
        ],
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_project ON memories(project_id, updated_at DESC);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_restricted "
        "ON memories(restricted, updated_at DESC);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_active "
        "ON memories(superseded_by, updated_at DESC);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_hash ON memories(namespace, key, content_hash);"
    )
    # Backfill content hashes for pre-existing memory records
    async with conn.execute("SELECT id, content FROM memories WHERE content_hash = '';") as cur:
        rows = await cur.fetchall()
    for row in rows:
        norm = " ".join(str(row[1]).strip().lower().split())
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
        await conn.execute(
            "UPDATE memories SET content_hash = ?, source_type = 'system' WHERE id = ?;",
            (digest, row[0]),
        )
    # Backfill conversations table from pre-existing conversation_turns
    await conn.execute(
        """
        INSERT OR IGNORE INTO conversations (
            id, title, turn_count, last_message_at, created_at, updated_at
        )
        SELECT
            session_id,
            session_id,
            COUNT(*),
            MAX(created_at),
            MIN(created_at),
            MAX(created_at)
        FROM conversation_turns
        GROUP BY session_id;
        """
    )


_V5_SQL = """
CREATE TABLE IF NOT EXISTS job_executions (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    status TEXT NOT NULL,
    trigger_source TEXT NOT NULL DEFAULT 'scheduler',
    attempt_count INTEGER NOT NULL DEFAULT 1,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    duration_ms REAL NOT NULL DEFAULT 0.0,
    condition_met INTEGER,
    condition_hash TEXT,
    notified INTEGER NOT NULL DEFAULT 0,
    missed_replay_skipped INTEGER NOT NULL DEFAULT 0,
    output_json TEXT,
    error TEXT,
    FOREIGN KEY(job_id) REFERENCES scheduled_jobs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_job_exec_job_started
    ON job_executions(job_id, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_job_exec_started
    ON job_executions(started_at DESC);
"""


async def _apply_v5(conn: aiosqlite.Connection) -> None:
    await conn.executescript(_V5_SQL)
    await _ensure_columns(
        conn,
        "scheduled_jobs",
        [
            ("timezone", "TEXT NOT NULL DEFAULT 'Asia/Kolkata'"),
            ("schedule_kind", "TEXT NOT NULL DEFAULT 'cron'"),
            ("timeout_seconds", "REAL NOT NULL DEFAULT 60.0"),
            ("max_retries", "INTEGER NOT NULL DEFAULT 1"),
            ("misfire_policy", "TEXT NOT NULL DEFAULT 'run_once_if_safe'"),
            ("condition_json", "TEXT"),
            ("notification_policy", "TEXT NOT NULL DEFAULT 'on_change'"),
            ("notify_cooldown_seconds", "INTEGER NOT NULL DEFAULT 0"),
            ("last_condition_hash", "TEXT"),
            ("last_notified_at", "TEXT"),
            ("in_flight", "INTEGER NOT NULL DEFAULT 0"),
            ("last_result_json", "TEXT"),
            ("natural_language_source", "TEXT"),
            ("requires_confirmation", "INTEGER NOT NULL DEFAULT 0"),
        ],
    )


_V6_SQL = """
CREATE TABLE IF NOT EXISTS telegram_processed_updates (
    update_id INTEGER PRIMARY KEY,
    chat_id INTEGER,
    user_id INTEGER,
    kind TEXT NOT NULL DEFAULT '',
    processed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tg_updates_processed_at
    ON telegram_processed_updates(processed_at DESC);

CREATE TABLE IF NOT EXISTS telegram_notification_queue (
    id TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    text TEXT,
    file_path TEXT,
    caption TEXT,
    reply_markup_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    next_attempt_at TEXT NOT NULL,
    last_error TEXT,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_tg_queue_status_next
    ON telegram_notification_queue(status, next_attempt_at ASC);

CREATE TABLE IF NOT EXISTS remote_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


async def _apply_v6(conn: aiosqlite.Connection) -> None:
    await conn.executescript(_V6_SQL)
    await _ensure_columns(
        conn,
        "approvals",
        [
            ("task_id", "TEXT"),
            ("action_hash", "TEXT NOT NULL DEFAULT ''"),
            ("owner_id", "TEXT"),
            ("nonce", "TEXT NOT NULL DEFAULT ''"),
            ("consumed_at", "TEXT"),
        ],
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_approvals_task ON approvals(task_id, status);"
    )


_V7_SQL = """
CREATE TABLE IF NOT EXISTS device_sessions (
    session_id TEXT PRIMARY KEY,
    device_name TEXT NOT NULL,
    device_type TEXT NOT NULL DEFAULT 'browser',
    channel TEXT NOT NULL DEFAULT 'netbird_web',
    client_ip TEXT,
    netbird_ip TEXT,
    user_agent TEXT,
    authenticated INTEGER NOT NULL DEFAULT 1,
    revoked INTEGER NOT NULL DEFAULT 0,
    last_command TEXT,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_device_sessions_active
    ON device_sessions(revoked, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS remote_commands (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    session_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    device_id TEXT,
    actor TEXT NOT NULL,
    command_text TEXT NOT NULL,
    status TEXT NOT NULL,
    response_summary TEXT,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_remote_commands_created
    ON remote_commands(created_at DESC);

CREATE TABLE IF NOT EXISTS notifications (
    id TEXT PRIMARY KEY,
    dedup_key TEXT,
    category TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal',
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    channels_json TEXT NOT NULL DEFAULT '["dashboard"]',
    delivered_telegram INTEGER NOT NULL DEFAULT 0,
    delivered_ws INTEGER NOT NULL DEFAULT 0,
    suppressed_quiet_hours INTEGER NOT NULL DEFAULT 0,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notifications_created
    ON notifications(created_at DESC);

CREATE TABLE IF NOT EXISTS notification_preferences (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS network_history (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'netbird',
    connected INTEGER NOT NULL,
    private_ip TEXT,
    hostname TEXT,
    peer_count INTEGER NOT NULL DEFAULT 0,
    connected_peers INTEGER NOT NULL DEFAULT 0,
    avg_latency_ms REAL,
    detail TEXT,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_network_history_recorded
    ON network_history(recorded_at DESC);
"""


async def _apply_v7(conn: aiosqlite.Connection) -> None:
    await conn.executescript(_V7_SQL)


MIGRATIONS: tuple[SchemaMigration, ...] = (
    SchemaMigration(
        version=1,
        name="initial_core_tables",
        description=(
            "Core memories+FTS5, conversation_turns, tasks, "
            "task_steps, approvals, jobs, audit, usage"
        ),
        apply=_apply_v1,
        checksum=_checksum_for(1, "initial_core_tables", "v1"),
    ),
    SchemaMigration(
        version=2,
        name="task_harness_columns",
        description="Task objective, harness, clarification, and step verification columns",
        apply=_apply_v2,
        checksum=_checksum_for(2, "task_harness_columns", "v2"),
    ),
    SchemaMigration(
        version=3,
        name="registered_projects_table",
        description="Registered development project records (dev_projects)",
        apply=_apply_v3,
        checksum=_checksum_for(3, "registered_projects_table", "v3"),
    ),
    SchemaMigration(
        version=4,
        name="personal_memory_and_privacy",
        description=(
            "User preferences, conversations, conversation_summaries, tool_executions, "
            "memory provenance/confidence/privacy/dedup columns"
        ),
        apply=_apply_v4,
        checksum=_checksum_for(4, "personal_memory_and_privacy", "v4"),
    ),
    SchemaMigration(
        version=5,
        name="scheduler_apscheduler_and_executions",
        description="APScheduler job metadata, timezone, policies, and job_executions",
        apply=_apply_v5,
        checksum=_checksum_for(5, "scheduler_apscheduler_and_executions", "v5"),
    ),
    SchemaMigration(
        version=6,
        name="remote_telegram_and_approval_binding",
        description=(
            "Approval task/action/owner binding & replay fields, Telegram update deduplication, "
            "and persistent outbound notification queue"
        ),
        apply=_apply_v6,
        checksum=_checksum_for(6, "remote_telegram_and_approval_binding", "v6"),
    ),
    SchemaMigration(
        version=7,
        name="netbird_gateway_devices_and_notifications",
        description=(
            "Authorized device sessions with revocation, idempotent remote commands ledger, "
            "proactive notifications/preferences, and NetBird network history"
        ),
        apply=_apply_v7,
        checksum=_checksum_for(7, "netbird_gateway_devices_and_notifications", "v7"),
    ),
)

LATEST_SCHEMA_VERSION = MIGRATIONS[-1].version


async def apply_migrations(
    conn: aiosqlite.Connection,
    *,
    target_version: int | None = None,
) -> list[dict[str, Any]]:
    """Create schema_migrations table and apply pending numbered migrations in order."""
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL
        );
        """
    )
    async with conn.execute("SELECT version, name, checksum FROM schema_migrations;") as cur:
        applied = {
            int(row[0]): {"name": row[1], "checksum": row[2]} for row in await cur.fetchall()
        }

    newly_applied: list[dict[str, Any]] = []
    max_ver = target_version if target_version is not None else LATEST_SCHEMA_VERSION
    for migration in MIGRATIONS:
        if migration.version > max_ver:
            break
        if migration.version in applied:
            continue
        await migration.apply(conn)
        now = _utc_now_iso()
        await conn.execute(
            """
            INSERT INTO schema_migrations (version, name, checksum, applied_at)
            VALUES (?, ?, ?, ?)
            """,
            (migration.version, migration.name, migration.checksum, now),
        )
        newly_applied.append(
            {
                "version": migration.version,
                "name": migration.name,
                "checksum": migration.checksum,
                "applied_at": now,
            }
        )
    await conn.commit()
    return newly_applied


def export_migration_manifest() -> str:
    return json.dumps(
        [
            {
                "version": m.version,
                "name": m.name,
                "description": m.description,
                "checksum": m.checksum,
            }
            for m in MIGRATIONS
        ],
        indent=2,
    )
