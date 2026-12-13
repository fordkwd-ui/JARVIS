"""Async SQLite database manager with versioned migrations, backups, and corruption recovery."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite
import structlog

from backend.storage.migrations import LATEST_SCHEMA_VERSION, apply_migrations

logger = structlog.get_logger(__name__)


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")


def _check_sqlite_integrity_sync(db_file: Path) -> tuple[bool, str]:
    """Run SQLite header and B-tree integrity verification synchronously."""
    if not db_file.exists():
        return True, "not_created"
    if db_file.stat().st_size == 0:
        return True, "empty_file"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_file))
        row = conn.execute("PRAGMA integrity_check(10);").fetchone()
        if not row or str(row[0]).lower() != "ok":
            return False, str(row[0] if row else "integrity_check_failed")
        return True, "ok"
    except sqlite3.DatabaseError as exc:
        return False, str(exc)
    finally:
        if conn is not None:
            conn.close()


def _create_online_backup_sync(src_path: Path, dst_path: Path) -> tuple[bool, str]:
    """Copy a live SQLite database cleanly using SQLite's online backup API."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_suffix(".tmp.db")
    if tmp_path.exists():
        tmp_path.unlink()
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(src_path))
        dst_conn = sqlite3.connect(str(tmp_path))
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
    ok, msg = _check_sqlite_integrity_sync(tmp_path)
    if not ok:
        if tmp_path.exists():
            tmp_path.unlink()
        return False, msg
    tmp_path.replace(dst_path)
    return True, "ok"


class DatabaseManager:
    """Lifecycle-managed async SQLite wrapper with WAL, versioned migrations, and backups."""

    def __init__(
        self,
        db_path: Path,
        *,
        backup_dir: Path | None = None,
        backup_retain_count: int = 10,
    ) -> None:
        self._db_path = Path(db_path)
        self._backup_dir = (
            Path(backup_dir) if backup_dir is not None else (self._db_path.parent / "backups")
        )
        self._backup_retain_count = max(1, int(backup_retain_count))
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._last_recovery: dict[str, Any] | None = None

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def backup_dir(self) -> Path:
        return self._backup_dir

    @property
    def last_recovery(self) -> dict[str, Any] | None:
        return self._last_recovery

    async def initialize(self, *, target_version: int | None = None) -> None:
        """Open SQLite connection, recover from corrupt states if needed, and run migrations."""
        await asyncio.to_thread(self._prepare_directories_and_recover_sync)

        conn = await aiosqlite.connect(str(self._db_path))
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.execute("PRAGMA foreign_keys=ON;")
        await conn.execute("PRAGMA busy_timeout=5000;")

        try:
            await apply_migrations(conn, target_version=target_version)
            await self._verify_and_repair_fts(conn)
        except sqlite3.DatabaseError as exc:
            await conn.close()
            await asyncio.to_thread(self._quarantine_and_recover_sync, str(exc))
            conn = await aiosqlite.connect(str(self._db_path))
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA synchronous=NORMAL;")
            await conn.execute("PRAGMA foreign_keys=ON;")
            await conn.execute("PRAGMA busy_timeout=5000;")
            await apply_migrations(conn, target_version=target_version)
            await self._verify_and_repair_fts(conn)

        self._conn = conn
        logger.info("database.initialized", db_path=str(self._db_path))

    def _prepare_directories_and_recover_sync(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._backup_dir.mkdir(parents=True, exist_ok=True)
        ok, detail = _check_sqlite_integrity_sync(self._db_path)
        if not ok:
            self._quarantine_and_recover_sync(detail)

    def _quarantine_and_recover_sync(self, reason: str) -> None:
        stamp = _utc_stamp()
        quarantine_path = self._db_path.with_name(f"{self._db_path.stem}.corrupt.{stamp}.db")
        if self._db_path.exists():
            shutil.move(str(self._db_path), str(quarantine_path))
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self._db_path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

        restored_from: str | None = None
        if self._backup_dir.exists():
            backups = sorted(
                self._backup_dir.glob("*.db"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for candidate in backups:
                ok, _ = _check_sqlite_integrity_sync(candidate)
                if ok:
                    shutil.copy2(str(candidate), str(self._db_path))
                    restored_from = str(candidate)
                    break

        action = "restored_from_backup" if restored_from else "recreated_clean_db"
        self._last_recovery = {
            "recovered": True,
            "action": action,
            "reason": reason,
            "quarantined_to": str(quarantine_path),
            "restored_from": restored_from,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        logger.warning("database.corruption_recovered", **self._last_recovery)

    async def _verify_and_repair_fts(self, conn: aiosqlite.Connection) -> None:
        async with conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='memories_fts';"
        ) as cur:
            if await cur.fetchone() is None:
                return
        needs_rebuild = False
        reason = ""
        try:
            await conn.execute(
                "INSERT INTO memories_fts(memories_fts, rank) VALUES('integrity-check', 1);"
            )
            async with conn.execute("SELECT COUNT(*) FROM memories;") as cur_m:
                mem_count = int((await cur_m.fetchone())[0])
            async with conn.execute("SELECT COUNT(*) FROM memories_fts_docsize;") as cur_d:
                doc_count = int((await cur_d.fetchone())[0])
            if mem_count != doc_count:
                needs_rebuild = True
                reason = f"fts_docsize_mismatch:{mem_count}!={doc_count}"
        except sqlite3.DatabaseError as exc:
            needs_rebuild = True
            reason = str(exc)

        if needs_rebuild:
            await conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild');")
            await conn.commit()
            self._last_recovery = {
                "recovered": True,
                "action": "rebuilt_fts5_index",
                "reason": reason,
                "timestamp": datetime.now(UTC).isoformat(),
            }
            logger.warning("database.fts5_rebuilt", reason=reason)

    async def rebuild_fts_index(self) -> None:
        """Rebuild the FTS5 inverted index from the canonical memories table."""
        conn = self._require_conn()
        async with self._write_lock:
            await conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild');")
            await conn.commit()

    async def create_backup(self, *, label: str = "manual") -> dict[str, Any]:
        """Create an integrity-verified SQLite backup and prune backups beyond retention."""
        conn = self._require_conn()
        safe_label = "".join(ch for ch in label if ch.isalnum() or ch in ("-", "_")) or "manual"
        filename = f"jarvis_{safe_label}_{_utc_stamp()}.db"
        dst = self._backup_dir / filename
        async with self._write_lock:
            await conn.commit()
            ok, detail = await asyncio.to_thread(_create_online_backup_sync, self._db_path, dst)
        if not ok:
            raise RuntimeError(f"Backup integrity verification failed: {detail}")
        pruned = await asyncio.to_thread(self._prune_old_backups_sync)
        size_bytes = await asyncio.to_thread(lambda: dst.stat().st_size)
        return {
            "filename": dst.name,
            "path": str(dst),
            "size_bytes": size_bytes,
            "verified": True,
            "pruned_count": pruned,
            "created_at": datetime.now(UTC).isoformat(),
        }

    def _prune_old_backups_sync(self) -> int:
        if not self._backup_dir.exists():
            return 0
        backups = sorted(
            self._backup_dir.glob("*.db"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        removed = 0
        for stale in backups[self._backup_retain_count :]:
            stale.unlink(missing_ok=True)
            removed += 1
        return removed

    async def list_backups(self) -> list[dict[str, Any]]:
        def _scan() -> list[dict[str, Any]]:
            if not self._backup_dir.exists():
                return []
            files = sorted(
                self._backup_dir.glob("*.db"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            return [
                {
                    "filename": p.name,
                    "path": str(p),
                    "size_bytes": p.stat().st_size,
                    "modified_at": datetime.fromtimestamp(p.stat().st_mtime, UTC).isoformat(),
                }
                for p in files
            ]

        return await asyncio.to_thread(_scan)

    async def restore_backup(self, filename: str) -> dict[str, Any]:
        """Restore the active database from a verified backup file cleanly."""
        backup_path = (self._backup_dir / Path(filename).name).resolve()
        if not backup_path.is_file():
            raise FileNotFoundError(f"Backup file '{filename}' not found.")
        ok, detail = await asyncio.to_thread(_check_sqlite_integrity_sync, backup_path)
        if not ok:
            raise RuntimeError(f"Backup '{filename}' failed integrity check: {detail}")

        await self.close()

        def _swap_sync() -> None:
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{self._db_path}{suffix}")
                if sidecar.exists():
                    sidecar.unlink()
            shutil.copy2(str(backup_path), str(self._db_path))

        await asyncio.to_thread(_swap_sync)
        await self.initialize()
        return {
            "restored": True,
            "backup": backup_path.name,
            "schema_version": await self.get_schema_version(),
        }

    async def list_migrations(self) -> list[dict[str, Any]]:
        return await self.fetch_all(
            "SELECT version, name, checksum, applied_at "
            "FROM schema_migrations ORDER BY version ASC;"
        )

    async def get_schema_version(self) -> int:
        row = await self.fetch_one("SELECT MAX(version) AS ver FROM schema_migrations;")
        return int(row["ver"]) if row and row["ver"] is not None else 0

    async def close(self) -> None:
        """Close the underlying SQLite connection gracefully."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            logger.info("database.closed")

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("DatabaseManager is not initialized.")
        return self._conn

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        conn = self._require_conn()
        async with self._write_lock:
            cursor = await conn.execute(sql, params)
            await conn.commit()
            return cursor.rowcount

    async def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        conn = self._require_conn()
        async with conn.execute(sql, params) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row is not None else None

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        conn = self._require_conn()
        async with conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def health_check(self) -> dict[str, Any]:
        """Verify SQLite connectivity, WAL mode, migration version, and FTS5 availability."""
        try:
            conn = self._require_conn()
            async with conn.execute("PRAGMA journal_mode;") as cur:
                mode_row = await cur.fetchone()
            async with conn.execute("SELECT count(*) AS cnt FROM memories_fts;") as cur:
                fts_row = await cur.fetchone()
            schema_ver = await self.get_schema_version()
            backups = await self.list_backups()
            return {
                "healthy": True,
                "sqlite_version": sqlite3.sqlite_version,
                "journal_mode": mode_row[0] if mode_row else "unknown",
                "fts5_indexed_memories": int(fts_row[0]) if fts_row else 0,
                "schema_version": schema_ver,
                "latest_schema_version": LATEST_SCHEMA_VERSION,
                "backup_count": len(backups),
                "last_recovery": self._last_recovery,
            }
        except Exception as exc:
            return {"healthy": False, "error": str(exc)}
