"""Structured logging with automatic secret redaction."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import threading

from .dpapi import apply_restrictive_permissions


class SecretRedactor(logging.Filter):
    """Logging filter that scrubs registered secrets and common token patterns."""

    _TOKEN_PATTERNS = (
        re.compile(r"(Authorization[\"':=\s]+(?:Bot\s+)?)[A-Za-z0-9._\-]{20,}", re.IGNORECASE),
        re.compile(r"(BW_SESSION[\"':=\s]+)[A-Za-z0-9+/=]{16,}", re.IGNORECASE),
        re.compile(r"(BW_MASTER_PASS[\"':=\s]+)(\S+)", re.IGNORECASE),
        re.compile(r"((?:app_password|password)[\"':=\s]+)(\S+)", re.IGNORECASE),
        re.compile(r"([?&](?:token|ex|is|hm)=|\btoken=)([^&\s\"']+)", re.IGNORECASE),
        re.compile(r"(-p\s*)(\S+)"),
    )

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._secrets: set[str] = set()

    def register(self, secret: str | None) -> None:
        """Register an exact secret value so it is never emitted to logs."""
        if secret and len(secret) >= 8:
            with self._lock:
                self._secrets.add(secret)

    def scrub(self, text: str) -> str:
        # Scrub structured key=value token patterns first so substring matches cannot break keys like BW_SESSION
        for pattern in self._TOKEN_PATTERNS:
            text = pattern.sub(r"\1***REDACTED***", text)
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for sec in secrets:
            if sec in text:
                text = text.replace(sec, "***REDACTED***")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            scrubbed = self.scrub(rendered)
            if scrubbed != rendered:
                record.msg = scrubbed
                record.args = ()
            if record.exc_text:
                record.exc_text = self.scrub(record.exc_text)
        except Exception:
            pass
        return True


_REDACTOR = SecretRedactor()
_CONFIGURED_DIR: Path | None = None


def register_secret(secret: str | None) -> None:
    """Register a sensitive string for automatic log redaction."""
    _REDACTOR.register(secret)


def scrub_text(text: str) -> str:
    """Scrub registered secrets and token patterns from arbitrary text."""
    return _REDACTOR.scrub(text)


class _ScrubbingFormatter(logging.Formatter):
    """Formatter that scrubs the entire formatted output including exception tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return _REDACTOR.scrub(super().format(record))


def configure_logging(logs_dir: Path, level: int = logging.INFO) -> logging.Logger:
    """Configure rotating info/debug logs and dedicated error.log."""
    global _CONFIGURED_DIR
    resolved_dir = logs_dir.resolve()
    resolved_dir.mkdir(parents=True, exist_ok=True)
    apply_restrictive_permissions(resolved_dir, is_dir=True)
    logger = logging.getLogger("disbott")
    logger.setLevel(level)
    logger.propagate = False

    if logger.handlers and _CONFIGURED_DIR == resolved_dir:
        return logger

    for old_handler in list(logger.handlers):
        logger.removeHandler(old_handler)
        try:
            old_handler.close()
        except Exception:
            pass
    _CONFIGURED_DIR = resolved_dir

    fmt = _ScrubbingFormatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    app_handler = RotatingFileHandler(
        logs_dir / "disbott.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    app_handler.setLevel(level)
    app_handler.setFormatter(fmt)
    app_handler.addFilter(_REDACTOR)

    err_handler = RotatingFileHandler(
        logs_dir / "error.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    err_handler.setLevel(logging.WARNING)
    err_handler.setFormatter(fmt)
    err_handler.addFilter(_REDACTOR)

    logger.addHandler(app_handler)
    logger.addHandler(err_handler)
    return logger
