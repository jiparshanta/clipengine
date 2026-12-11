"""Structured logging: JSON lines to the run's log file, a short human line on stderr."""
from __future__ import annotations

import json
import logging
import sys
import time
from contextlib import contextmanager
from pathlib import Path

_LOGGER = logging.getLogger("v2")


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        d = {"ts": round(record.created, 3), "level": record.levelname.lower(), "msg": record.getMessage()}
        d.update(getattr(record, "fields", {}) or {})
        return json.dumps(d, ensure_ascii=False, default=str)


class _HumanFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        f = getattr(record, "fields", {}) or {}
        extra = " ".join(f"{k}={v}" for k, v in f.items() if k not in ("run_id",))
        return f"[v2 {time.strftime('%H:%M:%S', time.localtime(record.created))}] {record.getMessage()}" + (f"  {extra}" if extra else "")


def setup(level: int = logging.INFO) -> logging.Logger:
    if not _LOGGER.handlers:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(_HumanFormatter())
        _LOGGER.addHandler(h)
        _LOGGER.setLevel(level)
        _LOGGER.propagate = False
    return _LOGGER


def to_file(path: Path) -> logging.Handler:
    """Add a JSON-lines file handler (one per run). Returns it so the caller can remove it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    h = logging.FileHandler(path, encoding="utf-8")
    h.setFormatter(_JsonFormatter())
    setup().addHandler(h)
    return h


def remove(handler: logging.Handler) -> None:
    _LOGGER.removeHandler(handler)
    handler.close()


def event(msg: str, level: int = logging.INFO, **fields) -> None:
    setup().log(level, msg, extra={"fields": fields})


def warn(msg: str, **fields) -> None:
    event(msg, logging.WARNING, **fields)


@contextmanager
def stage(name: str, **fields):
    t0 = time.monotonic()
    event(f"{name} start", stage=name, **fields)
    try:
        yield
    except Exception as e:
        event(f"{name} failed: {e}", logging.ERROR, stage=name, elapsed_ms=int((time.monotonic() - t0) * 1000), **fields)
        raise
    event(f"{name} done", stage=name, elapsed_ms=int((time.monotonic() - t0) * 1000), **fields)
