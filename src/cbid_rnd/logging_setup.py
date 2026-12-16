"""Structured JSON-lines logging with secret redaction."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from .config import SECRET_ENV_KEYS

_TOKEN_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),                 # OpenAI / Anthropic style keys
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_\-]{30,}\b"),       # Telegram bot tokens
    re.compile(r"ya29\.[A-Za-z0-9_\-]{20,}"),               # Google OAuth access tokens
    re.compile(r"1//[A-Za-z0-9_\-]{20,}"),                  # Google refresh tokens
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{20,}"),
]


def redact(text: str) -> str:
    if not text:
        return text
    for key in SECRET_ENV_KEYS:
        val = os.environ.get(key)
        if val and len(val) >= 8:
            text = text.replace(val, f"<redacted:{key}>")
    for pat in _TOKEN_PATTERNS:
        text = pat.sub("<redacted>", text)
    return text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        extra = getattr(record, "fields", None)
        if extra:
            payload["fields"] = json.loads(redact(json.dumps(extra, default=str)))
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


_configured: set[str] = set()


def setup_logging(log_dir: Path, level: str = "INFO", console: bool = False) -> logging.Logger:
    logger = logging.getLogger("cbid")
    key = str(log_dir)
    if key in _configured:
        return logger
    log_dir.mkdir(parents=True, exist_ok=True)
    logger.setLevel(level)
    fh = logging.FileHandler(log_dir / "system.jsonl", encoding="utf-8")
    fh.setFormatter(JsonFormatter())
    logger.addHandler(fh)
    if console:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        logger.addHandler(sh)
    _configured.add(key)
    return logger


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"cbid.{name}")


def log_event(logger: logging.Logger, msg: str, level: int = logging.INFO, **fields) -> None:
    logger.log(level, msg, extra={"fields": fields})
