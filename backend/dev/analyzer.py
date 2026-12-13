"""Repository structure analysis, multi-stack command discovery, and static security scanning."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "dist",
        "build",
        ".next",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)

_EXT_TO_LANG: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "react_jsx",
    ".ts": "typescript",
    ".tsx": "react_tsx",
    ".json": "json",
    ".md": "markdown",
    ".html": "html",
    ".css": "css",
    ".ps1": "powershell",
}

_BUG_SECURITY_RULES: tuple[tuple[str, str, str, re.Pattern[str]], ...] = (
    (
        "hardcoded_secret",
        "high",
        "Potential hardcoded API key or credential token.",
        re.compile(
            r"(?:AIza[0-9A-Za-z\-_]{20,}|gsk_[0-9A-Za-z]{20,}"
            r"|sk-or-v1-[0-9A-Za-z]{20,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)"
        ),
    ),
    (
        "shell_injection_risk",
        "high",
        "subprocess called with shell=True or os.system() risks command injection.",
        re.compile(r"\bshell\s*=\s*True\b|\bos\.system\s*\("),
    ),
    (
        "dynamic_code_exec",
        "high",
        "Dynamic eval()/exec()/new Function() execution risk.",
        re.compile(r"\b(?:eval|exec)\s*\(|new\s+Function\s*\("),
    ),
    (
        "xss_dom_sink",
        "medium",
        "Potential XSS sink via dangerouslySetInnerHTML or innerHTML assignment.",
        re.compile(r"dangerouslySetInnerHTML|\.innerHTML\s*="),
    ),
    (
        "insecure_deserialization",
        "high",
        "pickle.loads() on untrusted input can execute arbitrary code.",
        re.compile(r"\bpickle\.loads\s*\("),
    ),
    (
        "bare_except",
        "low",
        "Bare 'except:' swallows KeyboardInterrupt and SystemExit.",
        re.compile(r"^\s*except\s*:\s*(?:#.*)?$", re.MULTILINE),
    ),
)


class SecurityFinding(BaseModel):
    rule_id: str
    severity: str
    file: str
    line: int
    message: str


class RepoAnalysis(BaseModel):
    project_id: str
    name: str
    root_path: str
    stack: list[str] = Field(default_factory=list)
    total_files: int = 0
    language_counts: dict[str, int] = Field(default_factory=dict)
    key_files: list[str] = Field(default_factory=list)
    package_scripts: dict[str, str] = Field(default_factory=dict)
    git_branch: str | None = None
    git_dirty: bool = False
    security_findings: list[SecurityFinding] = Field(default_factory=list)


class CommandExecutionReport(BaseModel):
    command_key: str
    argv: list[str]
    exit_code: int
    passed: bool
    duration_ms: float
    stdout_tail: str = ""
    stderr_tail: str = ""
    diagnostics: list[str] = Field(default_factory=list)


class DevSummaryReport(BaseModel):
    project_id: str
    modified_files: list[str] = Field(default_factory=list)
    verification_results: list[CommandExecutionReport] = Field(default_factory=list)
    all_verified: bool
    unresolved_errors: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    recommended_next_steps: list[str] = Field(default_factory=list)


def detect_project_stack(root: Path) -> tuple[list[str], dict[str, str], dict[str, list[str]]]:
    """Detect Python/JS/TS/React/Node stack, package scripts, and safe default commands."""
    stack: list[str] = []
    scripts: dict[str, str] = {}
    commands: dict[str, list[str]] = {}

    has_py = (
        (root / "pyproject.toml").exists()
        or (root / "requirements.txt").exists()
        or any(root.glob("*.py"))
    )
    if has_py:
        stack.append("python")
        has_test_files = (
            (root / "tests").is_dir()
            or any(root.glob("test_*.py"))
            or any(root.glob("*_test.py"))
        )
        if (root / "pyproject.toml").exists():
            py_txt = (root / "pyproject.toml").read_text(encoding="utf-8", errors="replace").lower()
            if "fastapi" in py_txt:
                stack.append("fastapi")
            if "ruff" in py_txt:
                commands["lint"] = ["python", "-m", "ruff", "check", "."]
            if "pytest" in py_txt or has_test_files:
                commands["test"] = ["python", "-m", "pytest", "-q"]
        elif has_test_files:
            commands["test"] = ["python", "-m", "pytest", "-q"]

    pkg_json = root / "package.json"
    if pkg_json.exists():
        stack.append("node")
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
        except json.JSONDecodeError:
            pkg = {}
        deps = {
            **(pkg.get("dependencies") or {}),
            **(pkg.get("devDependencies") or {}),
        }
        if "react" in deps:
            stack.append("react")
        if "typescript" in deps or (root / "tsconfig.json").exists():
            stack.append("typescript")
        if "vite" in deps:
            stack.append("vite")
        if "next" in deps:
            stack.append("nextjs")
        raw_scripts = pkg.get("scripts") or {}
        if isinstance(raw_scripts, dict):
            scripts = {str(k): str(v) for k, v in raw_scripts.items()}
            for key in ("lint", "typecheck", "build", "test"):
                if key in scripts and key not in commands:
                    commands[key] = ["npm", "run", key]
            if "typecheck" not in commands and "typescript" in stack:
                commands["typecheck"] = ["npx", "tsc", "--noEmit"]

    if (root / ".git").exists():
        stack.append("git")

    return list(dict.fromkeys(stack)), scripts, commands


def walk_project_files(root: Path, *, max_files: int = 500) -> list[Path]:
    """Enumerate project files while skipping build artifacts and virtualenvs."""
    files: list[Path] = []

    def _walk(current: Path) -> None:
        if len(files) >= max_files:
            return
        try:
            entries = sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return
        for entry in entries:
            if len(files) >= max_files:
                return
            if entry.is_dir():
                if entry.name in _IGNORED_DIRS or entry.name.startswith("."):
                    continue
                _walk(entry)
            elif entry.is_file():
                if entry.name.startswith(".env"):
                    continue
                files.append(entry)

    _walk(root)
    return files


def scan_files_for_issues(root: Path, files: list[Path]) -> list[SecurityFinding]:
    """Scan non-secret source files for common security & reliability defects."""
    findings: list[SecurityFinding] = []
    scannable_exts = {".py", ".js", ".jsx", ".ts", ".tsx", ".html"}
    for file_path in files:
        if file_path.suffix.lower() not in scannable_exts:
            continue
        try:
            text = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(file_path.relative_to(root))
        for rule_id, severity, msg, pattern in _BUG_SECURITY_RULES:
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                findings.append(
                    SecurityFinding(
                        rule_id=rule_id,
                        severity=severity,
                        file=rel,
                        line=line_no,
                        message=msg,
                    )
                )
    return findings


def extract_error_diagnostics(output_text: str) -> list[str]:
    """Extract concise compiler, linter, or test failure lines from command output."""
    diags: list[str] = []
    pat = re.compile(
        r"(?:error\s+TS\d+|SyntaxError|TypeError|AssertionError|FAILED\s+|E\s+\w+|:\d+:\d+:)",
        re.IGNORECASE,
    )
    for line in output_text.splitlines():
        if pat.search(line):
            diags.append(line.strip()[:220])
            if len(diags) >= 20:
                break
    return diags


def summarize_language_counts(files: list[Path]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for p in files:
        lang = _EXT_TO_LANG.get(p.suffix.lower(), "other")
        counts[lang] = counts.get(lang, 0) + 1
    return counts


def parse_json_safe(raw: str, default: Any) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return default
