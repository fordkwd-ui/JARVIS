"""Tests for persistent personal memory, migrations, compression, privacy, and DB recovery."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.main import create_app
from backend.security.credentials import InMemoryCredentialStore
from backend.storage.database import DatabaseManager
from backend.storage.memory import SensitiveMemoryRejectedError
from backend.storage.migrations import LATEST_SCHEMA_VERSION


def _make_settings(
    tmp_path: Path, *, db_name: str = "memory_test.db", api_token: str = ""
) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / db_name,
        jarvis_backup_dir=tmp_path / "data" / "backups",
        jarvis_workspace_root=tmp_path,
        jarvis_allowed_read_roots=str(tmp_path),
        jarvis_api_token=api_token,
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        telegram_enabled=False,
        hermes_integration_mode="disabled",
    )


@pytest.mark.asyncio
async def test_persistence_across_restarts_and_tool_execution_history(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = InMemoryCredentialStore()

    c1 = AppContainer.build(settings, credential_store=store)
    await c1.startup()
    try:
        await c1.memory.set_preference("response_style", "concise", category="communication")
        wf = await c1.memory.store(
            "Always run ruff format, ruff check, and pytest before finishing Python work.",
            key="workflow.python_verify",
            namespace="workflows",
            tags=["workflow", "python"],
            importance=0.95,
            user_confirmed=True,
        )
        await c1.memory.append_turn("sess-persist", "user", "Remember my verification workflow.")
        await c1.memory.append_turn("sess-persist", "assistant", "Saved and confirmed.")
        summary = await c1.memory.summarize_session("sess-persist")
        assert summary is not None

        # Execute a deterministic tool and ensure tool_executions table records it
        tool_res = await c1.tools.execute("time.now", {})
        assert tool_res.success is True
    finally:
        await c1.shutdown()

    # Restart with a brand-new container using the exact same SQLite database file
    c2 = AppContainer.build(settings, credential_store=store)
    await c2.startup()
    try:
        pref = await c2.memory.get_preference("response_style")
        assert pref is not None
        assert pref.value == "concise"
        assert pref.confirmed is True

        recalled_wf = await c2.memory.get(wf.id)
        assert recalled_wf is not None
        assert recalled_wf.user_confirmed is True
        assert recalled_wf.source_type == "user_confirmed"

        turns = await c2.memory.get_history("sess-persist")
        assert len(turns) == 2
        latest_sum = await c2.memory.get_latest_summary("sess-persist")
        assert latest_sum is not None
        assert "verification workflow" in latest_sum.summary

        exec_rows = await c2.db.fetch_all(
            "SELECT * FROM tool_executions WHERE tool_name = 'time.now'"
        )
        assert len(exec_rows) == 1
        assert exec_rows[0]["success"] == 1
    finally:
        await c2.shutdown()


@pytest.mark.asyncio
async def test_versioned_migrations_upgrade_v1_to_latest(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "migrate.db"
    db = DatabaseManager(db_path, backup_dir=tmp_path / "data" / "backups")
    await db.initialize(target_version=1)
    assert await db.get_schema_version() == 1
    # Insert legacy v1 memory and conversation turn prior to v4 upgrade
    await db.execute(
        """
        INSERT INTO memories (
            id, namespace, key, content, tags_json, tags_text,
            metadata_json, importance, created_at, updated_at
        ) VALUES (
            'mem_legacy1', 'default', 'legacy.key', 'Legacy note preserved',
            '[]', '', '{}', 0.7,
            '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
        )
        """
    )
    await db.close()

    # Re-open without target_version to upgrade through v2, v3, v4
    upgraded = DatabaseManager(db_path, backup_dir=tmp_path / "data" / "backups")
    await upgraded.initialize()
    try:
        assert await upgraded.get_schema_version() == LATEST_SCHEMA_VERSION
        migrations = await upgraded.list_migrations()
        assert [m["version"] for m in migrations] == list(range(1, LATEST_SCHEMA_VERSION + 1))

        # All 12 domain tables exist
        tables = {
            r["name"]
            for r in await upgraded.fetch_all("SELECT name FROM sqlite_master WHERE type='table';")
        }
        expected_tables = {
            "user_preferences",
            "conversations",
            "conversation_summaries",
            "memories",
            "dev_projects",
            "tasks",
            "task_steps",
            "tool_executions",
            "approvals",
            "scheduled_jobs",
            "ai_usage_logs",
            "audit_logs",
            "schema_migrations",
        }
        assert expected_tables.issubset(tables)

        legacy = await upgraded.fetch_one("SELECT * FROM memories WHERE id = 'mem_legacy1'")
        assert legacy is not None
        assert legacy["content"] == "Legacy note preserved"
        assert legacy["content_hash"] != ""
    finally:
        await upgraded.close()


@pytest.mark.asyncio
async def test_retrieval_relevance_project_boost_and_context_compression(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    c = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c.startup()
    try:
        # Insert 25 filler memories so we verify context NEVER dumps the full DB
        for i in range(25):
            await c.memory.store(
                f"Unrelated trivia item number {i} about gardening and cooking recipes.",
                key=f"trivia.{i}",
                namespace="notes",
                importance=0.2,
            )

        await c.memory.set_preference("code_formatter", "ruff", category="dev")
        proj_mem = await c.memory.store(
            "Backend API server deploys on port 8000 using FastAPI and SQLite WAL mode.",
            key="proj.arch",
            namespace="projects",
            project_id="prj_alpha",
            importance=0.95,
            user_confirmed=True,
        )
        # Restricted memory mentioning deploy must NEVER enter for_cloud=True retrieval
        await c.memory.store(
            "Private deploy note in .env.prod pointing to internal admin box.",
            key="proj.secret_note",
            namespace="projects",
            project_id="prj_alpha",
            importance=0.99,
            restricted=True,
        )

        ctx = await c.memory.retrieve_context(
            "FastAPI deploy SQLite",
            project_id="prj_alpha",
            for_cloud=True,
            limit=5,
            max_tokens=160,
        )
        assert ctx.total_memories_in_db >= 27
        assert len(ctx.selected_memories) <= 5
        assert ctx.selected_memories[0].id == proj_mem.id
        assert ctx.estimated_tokens <= 170
        assert ".env.prod" not in ctx.compressed_prompt
        assert "recipes" not in ctx.compressed_prompt
        assert "code_formatter=ruff" in ctx.compressed_prompt
        assert ctx.excluded_restricted_count >= 1
    finally:
        await c.shutdown()


@pytest.mark.asyncio
async def test_memory_quality_dedup_contradictions_correction_and_privacy(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = InMemoryCredentialStore()
    c = AppContainer.build(settings, credential_store=store)
    await c.startup()
    try:
        # 1. Deduplication on identical normalized content
        m1 = await c.memory.store(
            "Owner uses Windows 11 Pro.",
            key="os.version",
            namespace="profile",
            importance=0.6,
            user_confirmed=True,
        )
        m2 = await c.memory.store(
            "Owner uses   Windows 11 Pro.",
            key="os.version",
            namespace="profile",
            importance=0.9,
        )
        assert m2.id == m1.id
        assert m2.importance == 0.9

        # 2. Contradicting model assumption does NOT overwrite confirmed fact
        after_guess = await c.memory.store(
            "Owner might be running macOS Ventura.",
            key="os.version",
            namespace="profile",
            source_type="model_inferred",
            user_confirmed=False,
        )
        assert after_guess.id == m1.id
        assert "Windows 11" in after_guess.content

        # 3. Owner correction updates content, source_type & FTS5 index cleanly
        corrected = await c.memory.correct(
            m1.id,
            content="Owner uses Windows 11 Enterprise on Core i7.",
            importance=0.95,
            note="Updated edition",
        )
        assert corrected is not None
        assert corrected.source_type == "owner_edit"
        hits = await c.memory.search("Enterprise", namespace="profile")
        assert len(hits) == 1 and hits[0].id == m1.id

        # 4. Reject passwords, API keys, and active secrets from memory
        for bad_text in (
            "My database password=SuperSecretPassword99",
            "Use token gsk_abcdefghijklmnopqrstuvwxyz123456 for Groq",
            "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        ):
            with pytest.raises(SensitiveMemoryRejectedError):
                await c.memory.store(bad_text, namespace="default")

        # Conversation turns redact accidental secret exposure cleanly
        turn = await c.memory.append_turn(
            "sess-priv", "user", "Here is my key gsk_abcdefghijklmnopqrstuvwxyz123456"
        )
        assert "gsk_" not in turn.content
        assert "[REDACTED_SECRET]" in turn.content
        assert turn.metadata.get("secret_redacted") is True

        # 5. Export includes non-secret data; deletion removes from FTS5
        exported = await c.memory.export_all(include_restricted=False)
        assert any(r["id"] == m1.id for r in exported["memories"])
        assert await c.memory.delete(m1.id) is True
        assert await c.memory.get(m1.id) is None
    finally:
        await c.shutdown()


@pytest.mark.asyncio
async def test_retention_backups_and_corruption_recovery(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, db_name="recovery.db")
    c = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c.startup()

    # Store confirmed vs old ephemeral unconfirmed record & create verified backup
    confirmed = await c.memory.store(
        "Owner confirmed backup policy.",
        key="policy.backup",
        user_confirmed=True,
    )
    ephemeral = await c.memory.store(
        "Old temporary observation",
        key="temp.obs",
        source_type="model_inferred",
        user_confirmed=False,
    )
    old_ts = (datetime.now(UTC) - timedelta(days=120)).isoformat()
    await c.db.execute("UPDATE memories SET updated_at = ? WHERE id = ?", (old_ts, ephemeral.id))

    retention_res = await c.memory.apply_retention(memory_days=30, turn_days=30, audit_days=30)
    assert retention_res["pruned_memories"] >= 1
    assert await c.memory.get(confirmed.id) is not None
    assert await c.memory.get(ephemeral.id) is None

    backup_info = await c.db.create_backup(label="pre_corrupt")
    assert backup_info["verified"] is True

    # Delete confirmed item, then verify restore_backup brings it back!
    await c.memory.delete(confirmed.id)
    assert await c.memory.get(confirmed.id) is None
    restore_res = await c.db.restore_backup(backup_info["filename"])
    assert restore_res["restored"] is True
    assert await c.memory.get(confirmed.id) is not None
    await c.shutdown()

    # Case A: Corrupt the DB file completely -> startup quarantines & recovers from backup!
    await asyncio.to_thread(settings.jarvis_db_path.write_bytes, b"NOT_A_VALID_SQLITE_HEADER_12345")
    c_recovered = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c_recovered.startup()
    try:
        health = await c_recovered.db.health_check()
        assert health["healthy"] is True
        assert c_recovered.db.last_recovery is not None
        assert c_recovered.db.last_recovery["action"] == "restored_from_backup"
        assert await c_recovered.memory.get(confirmed.id) is not None
    finally:
        await c_recovered.shutdown()

    # Case B: Break FTS5 index shadow rows directly -> startup rebuilds FTS5 automatically
    def _corrupt_fts_sync() -> None:
        conn = sqlite3.connect(str(settings.jarvis_db_path))
        conn.execute("DELETE FROM memories_fts_docsize;")
        conn.commit()
        conn.close()

    await asyncio.to_thread(_corrupt_fts_sync)
    c_fts = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c_fts.startup()
    try:
        matches = await c_fts.memory.search("backup policy")
        assert matches and matches[0].id == confirmed.id
    finally:
        await c_fts.shutdown()


def test_memory_rest_api_endpoints(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, db_name="rest_mem.db", api_token="mem-token")
    app = create_app(settings)
    headers = {"Authorization": "Bearer mem-token"}

    with TestClient(app) as client:
        # Secret storage rejected with 400
        bad = client.post(
            "/api/v1/memory",
            headers=headers,
            json={"content": "password=my_secret_pw_12345"},
        )
        assert bad.status_code == 400

        # Store preference & memory
        pref = client.put(
            "/api/v1/memory/preferences/editor",
            headers=headers,
            json={"value": "vscode", "category": "tools", "confirmed": True},
        )
        assert pref.status_code == 200
        assert pref.json()["value"] == "vscode"

        stored = client.post(
            "/api/v1/memory",
            headers=headers,
            json={
                "content": "Project uses Vitest for React component tests.",
                "key": "proj.testing",
                "namespace": "projects",
                "user_confirmed": True,
            },
        )
        assert stored.status_code == 201
        mem_id = stored.json()["id"]

        # Inspect, correct via PATCH, check compressed context, export & backup
        assert client.get(f"/api/v1/memory/{mem_id}", headers=headers).status_code == 200
        patched = client.patch(
            f"/api/v1/memory/{mem_id}",
            headers=headers,
            json={
                "content": "Project uses Vitest and Playwright for UI tests.",
                "note": "expanded",
            },
        )
        assert patched.status_code == 200
        assert "Playwright" in patched.json()["content"]

        ctx = client.get(
            "/api/v1/memory/context",
            headers=headers,
            params={"q": "Playwright Vitest", "max_tokens": 250},
        )
        assert ctx.status_code == 200
        assert ctx.json()["estimated_tokens"] <= 260

        exp = client.get("/api/v1/memory/export", headers=headers)
        assert exp.status_code == 200
        assert len(exp.json()["preferences"]) == 1

        mig = client.get("/api/v1/memory/migrations", headers=headers)
        assert mig.status_code == 200
        assert mig.json()["schema_version"] == LATEST_SCHEMA_VERSION

        bk = client.post("/api/v1/memory/backup", headers=headers, json={"label": "api_test"})
        assert bk.status_code == 200
        assert bk.json()["verified"] is True

        ret = client.post("/api/v1/memory/retention/run", headers=headers)
        assert ret.status_code == 200
