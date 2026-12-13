"""Tests for SQLite WAL + FTS5 persistent memory and conversation history."""

from __future__ import annotations

from backend.app.container import AppContainer


async def test_memory_store_and_fts5_search(container: AppContainer) -> None:
    db_health = await container.db.health_check()
    assert db_health["healthy"] is True
    assert db_health["journal_mode"].lower() == "wal"

    rec1 = await container.memory.store(
        "User prefers dark mode dashboards and concise engineering summaries.",
        key="preferences.ui",
        namespace="profile",
        tags=["preferences", "ui"],
        importance=0.9,
    )
    await container.memory.store(
        "Groq and Gemini free-tier models are configured for cloud reasoning.",
        key="ai.routing",
        namespace="system",
        tags=["cloud", "ai"],
        importance=0.8,
    )

    matches = await container.memory.search("dashboard concise", namespace="profile")
    assert len(matches) == 1
    assert matches[0].id == rec1.id
    assert "dark mode" in matches[0].content

    # Delete synchronizes with FTS5 index via trigger
    deleted = await container.memory.delete(rec1.id)
    assert deleted is True
    after_delete = await container.memory.search("dashboard concise", namespace="profile")
    assert after_delete == []


async def test_conversation_turn_history(container: AppContainer) -> None:
    await container.memory.append_turn("sess-1", "user", "Hello JARVIS")
    await container.memory.append_turn(
        "sess-1",
        "assistant",
        "Hello, ready to assist.",
        provider="gemini",
        model="gemini-2.5-flash",
    )
    history = await container.memory.get_history("sess-1", limit=10)
    assert [t.role for t in history] == ["user", "assistant"]
    assert history[1].provider == "gemini"
