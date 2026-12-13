"""OS-level single-instance lock and PID lifecycle utilities for 24/7 operation."""

from __future__ import annotations

import os
import platform
from pathlib import Path
from typing import IO, Any


class DuplicateInstanceError(RuntimeError):
    """Raised when another active instance holds the exclusive OS lock."""


class SingleInstanceLock:
    """Cross-platform OS file lock preventing duplicate JARVIS instances cleanly across crashes."""

    def __init__(self, data_dir: Path, name: str = "jarvis_backend") -> None:
        self._data_dir = data_dir
        self._name = name
        self._lock_path = (data_dir / f"{name}.lock").resolve()
        self._pid_path = (data_dir / f"{name}.pid").resolve()
        self._fh: IO[str] | None = None
        self._is_windows = platform.system().lower() == "windows"

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def pid_path(self) -> Path:
        return self._pid_path

    def acquire(self) -> None:
        if self._fh is not None:
            return
        self._data_dir.mkdir(parents=True, exist_ok=True)
        fh = self._lock_path.open("a+", encoding="utf-8")
        try:
            if self._is_windows:
                import msvcrt

                fh.seek(0)
                fh.write("0")
                fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            existing_pid = self.read_pid()
            raise DuplicateInstanceError(
                f"Another '{self._name}' instance is already running"
                f"{f' (pid={existing_pid})' if existing_pid else ''}."
            ) from exc

        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        self._pid_path.write_text(str(os.getpid()), encoding="utf-8")

    def read_pid(self) -> int | None:
        try:
            raw = self._pid_path.read_text(encoding="utf-8").strip()
            return int(raw) if raw.isdigit() else None
        except OSError:
            return None

    def release(self) -> None:
        if self._fh is not None:
            try:
                if self._is_windows:
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                self._fh.close()
                self._fh = None
        try:
            if self._pid_path.exists():
                pid_val = self.read_pid()
                if pid_val is None or pid_val == os.getpid():
                    self._pid_path.unlink(missing_ok=True)
        except OSError:
            pass

    def __enter__(self) -> SingleInstanceLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()
