"""Structured logs and per-analysis traces.

Every module logs through stdlib ``logging`` with an ``event`` field in ``extra``. This module
turns those records into (a) JSON lines in ``logs/anychain.jsonl`` and (b) a trace attached
to each analysis report, so a reader can see every request the assistant made and how long
it took. Traces are scoped with a context variable, so concurrent analyses do not mix.
"""

from __future__ import annotations

import contextvars
import json
import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

_RUN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("anychain_run", default=None)
_TRACE_FIELDS = (
    "stage",
    "reason",
    "service",
    "method",
    "url",
    "status",
    "error",
    "attempt",
    "duration_ms",
    "repository",
    "provider",
    "model",
    "input_tokens",
    "output_tokens",
)
_STANDARD_ATTRS = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "run_id"}


class TraceEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    at_ms: float
    event: str
    message: str
    details: dict[str, Any]


class _RunIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.run_id = _RUN_ID.get()
        return True


class _TraceHandler(logging.Handler):
    def __init__(self, run_id: str, started: float) -> None:
        super().__init__(level=logging.DEBUG)
        self.run_id = run_id
        self.started = started
        self.events: list[TraceEvent] = []
        self.addFilter(_RunIdFilter())

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "run_id", None) != self.run_id or not hasattr(record, "event"):
            return
        details = {key: getattr(record, key) for key in _TRACE_FIELDS if hasattr(record, key)}
        self.events.append(
            TraceEvent(
                at_ms=round((record.created - self.started) * 1000, 1),
                event=str(record.event),
                message=record.getMessage(),
                details={key: value for key, value in details.items() if value is not None},
            )
        )


class Trace:
    def __init__(self, handler: _TraceHandler) -> None:
        self._handler = handler
        self.run_id = handler.run_id

    @property
    def events(self) -> list[TraceEvent]:
        return list(self._handler.events)


@contextmanager
def capture_trace() -> Iterator[Trace]:
    """Collect every structured log record emitted inside the block (this run only)."""
    run_id = uuid.uuid4().hex[:12]
    token = _RUN_ID.set(run_id)
    handler = _TraceHandler(run_id, time.time())
    logger = logging.getLogger("anychain")
    previous_level = logger.level
    if logger.getEffectiveLevel() > logging.INFO:
        logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        yield Trace(handler)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        _RUN_ID.reset(token)


class JsonLinesFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "run_id": getattr(record, "run_id", None),
        }
        payload.update(
            {key: value for key, value in record.__dict__.items() if key not in _STANDARD_ATTRS}
        )
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def setup_logging(verbose: bool = False, log_dir: Path | None = Path("logs")) -> None:
    """Console logs for humans (stderr) plus JSON lines for machines (logs/anychain.jsonl)."""
    logger = logging.getLogger("anychain")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)

    console = logging.StreamHandler()
    console.setLevel(logging.INFO if verbose else logging.WARNING)
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(console)

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_dir / "anychain.jsonl", encoding="utf-8")
        file_handler.setLevel(logging.INFO)
        file_handler.addFilter(_RunIdFilter())
        file_handler.setFormatter(JsonLinesFormatter())
        logger.addHandler(file_handler)
