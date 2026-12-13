"""Safe allowlisted Windows file and document management operations."""

from __future__ import annotations

import asyncio
import shutil
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from backend.core.permissions import PermissionEngine, PolicyViolationError

_TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".csv",
        ".log",
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".xml",
        ".html",
        ".css",
        ".ps1",
    }
)


class WindowsFileManager:
    """Bounded file search, document reading, creation, rename, copy, and move."""

    def __init__(self, permissions: PermissionEngine) -> None:
        self._permissions = permissions

    def search_files(
        self, directory: str = ".", pattern: str = "*", *, recursive: bool = True, limit: int = 100
    ) -> dict[str, Any]:
        if ".." in pattern or "/" in pattern or "\\" in pattern:
            raise PolicyViolationError("Path traversal characters prohibited in search pattern.")
        root = self._permissions.validate_read_path(directory)
        if not root.is_dir():
            raise FileNotFoundError(f"Directory not found: {root}")

        iterator = root.rglob(pattern) if recursive else root.glob(pattern)
        matches: list[dict[str, Any]] = []
        for entry in iterator:
            if len(matches) >= limit:
                break
            try:
                self._permissions._assert_not_protected_path(entry.resolve())
            except PolicyViolationError:
                continue
            matches.append(
                {
                    "path": str(entry),
                    "name": entry.name,
                    "is_dir": entry.is_dir(),
                    "size_bytes": entry.stat().st_size if entry.is_file() else None,
                }
            )
        return {"directory": str(root), "pattern": pattern, "matches": matches}

    def read_document(self, path: str, *, max_chars: int = 12000) -> dict[str, Any]:
        resolved = self._permissions.validate_read_path(path)
        if not resolved.is_file():
            raise FileNotFoundError(f"File not found: {resolved}")

        suffix = resolved.suffix.lower()
        if suffix == ".docx":
            text = self._extract_docx_text(resolved)
        elif suffix in _TEXT_EXTENSIONS or suffix == "":
            text = resolved.read_text(encoding="utf-8", errors="replace")
        else:
            raise ValueError(f"Unsupported document format '{suffix}'.")

        return {
            "path": str(resolved),
            "format": suffix or "text",
            "truncated": len(text) > max_chars,
            "content": text[:max_chars],
        }

    @staticmethod
    def _extract_docx_text(path: Path) -> str:
        with zipfile.ZipFile(path, "r") as zf:
            if "word/document.xml" not in zf.namelist():
                raise ValueError("Invalid .docx archive: missing word/document.xml")
            xml_bytes = zf.read("word/document.xml")
        upper_head = xml_bytes[:4096].upper()
        if b"<!DOCTYPE" in upper_head or b"<!ENTITY" in upper_head:
            raise PolicyViolationError(
                "Blocked potentially malicious XML DOCTYPE/ENTITY declaration in .docx document."
            )
        tree = ET.fromstring(xml_bytes)
        paragraphs: list[str] = []
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        for p in tree.iter(f"{ns}p"):
            runs = [t.text for t in p.iter(f"{ns}t") if t.text]
            if runs:
                paragraphs.append("".join(runs))
        return "\n".join(paragraphs)

    def create_file_or_folder(
        self, path: str, *, is_dir: bool = False, content: str = "", overwrite: bool = False
    ) -> dict[str, Any]:
        resolved = self._permissions.validate_write_path(path)
        if is_dir:
            resolved.mkdir(parents=True, exist_ok=True)
            return {"path": str(resolved), "is_dir": True, "created": True, "size_bytes": 0}

        if resolved.exists() and not overwrite:
            raise FileExistsError(f"File '{resolved}' already exists and overwrite=False.")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")
        return {
            "path": str(resolved),
            "is_dir": False,
            "created": True,
            "size_bytes": resolved.stat().st_size,
        }

    def rename_path(self, src_path: str, dst_path: str) -> dict[str, Any]:
        src = self._permissions.validate_write_path(src_path)
        dst = self._permissions.validate_write_path(dst_path)
        if not src.exists():
            raise FileNotFoundError(f"Source not found: {src}")
        if dst.exists():
            raise FileExistsError(f"Destination already exists: {dst}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        return {"src_path": str(src), "dst_path": str(dst), "renamed": True}

    def copy_or_move(
        self, src_path: str, dst_path: str, *, move: bool = False, overwrite: bool = False
    ) -> dict[str, Any]:
        src = (
            self._permissions.validate_write_path(src_path)
            if move
            else self._permissions.validate_read_path(src_path)
        )
        dst = self._permissions.validate_write_path(dst_path)
        if not src.exists():
            raise FileNotFoundError(f"Source not found: {src}")
        if dst.exists() and not overwrite:
            raise FileExistsError(f"Destination '{dst}' already exists and overwrite=False.")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if move:
            shutil.move(str(src), str(dst))
        elif src.is_dir():
            shutil.copytree(str(src), str(dst), dirs_exist_ok=overwrite)
        else:
            shutil.copy2(str(src), str(dst))
        return {
            "src_path": str(src),
            "dst_path": str(dst),
            "operation": "move" if move else "copy",
            "completed": True,
        }

    async def verify_path_exists(self, path_str: str, *, expect_dir: bool | None = None) -> bool:
        p = Path(path_str)

        def _check() -> bool:
            if not p.exists():
                return False
            if expect_dir is True:
                return p.is_dir()
            if expect_dir is False:
                return p.is_file()
            return True

        return await asyncio.to_thread(_check)
