"""Structured logging setup with automatic secret redaction and rotating log files."""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import structlog

_SECRET_KEY_FRAGMENTS = ("api_key", "token", "secret", "password", "authorization", "bearer")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return _BEARER_RE.sub(r"\1[REDACTED]", value)
    if isinstance(value, dict):
        return {
            k: "[REDACTED]"
            if any(frag in str(k).lower() for frag in _SECRET_KEY_FRAGMENTS)
            else _redact_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def redact_secrets(_logger: Any, _method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Structlog processor that masks credential values before emission."""
    cleaned: dict[str, Any] = {}
    for key, val in event_dict.items():
        if any(frag in key.lower() for frag in _SECRET_KEY_FRAGMENTS) and val:
            cleaned[key] = "[REDACTED]"
        else:
            cleaned[key] = _redact_value(val)
    return cleaned


def configure_logging(
    level: str = "INFO",
    json_logs: bool = False,
    *,
    log_dir: Path | None = None,
    log_filename: str = "jarvis.log",
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
) -> Path | None:
    """Configure structlog and stdlib logging with stdout and rotating file output."""
    log_level = getattr(logging, level.upper(), logging.INFO)

    shared_processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        redact_secrets,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    console_renderer: Any = (
        structlog.processors.JSONRenderer()
        if json_logs
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    console_formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            console_renderer,
        ],
    )

    root = logging.getLogger()
    for existing in list(root.handlers):
        existing.close()
    root.handlers.clear()

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(console_formatter)
    root.addHandler(stdout_handler)

    log_path: Path | None = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = (log_dir / log_filename).resolve()
        file_formatter = structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared_processors,
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.JSONRenderer(),
            ],
        )
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(file_formatter)
        root.addHandler(file_handler)

    root.setLevel(log_level)

    for noisy in ("httpx", "httpcore", "aiosqlite"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return log_path
