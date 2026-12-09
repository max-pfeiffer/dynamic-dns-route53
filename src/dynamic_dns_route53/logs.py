"""JSON line logging for vlagent / VictoriaLogs.

vlagent (default collector settings) reads the message from `msg` and the timestamp from `time`
and stores them as `_msg` / `_time`. The Kubernetes log explorer dashboard filters on `level`.
"""

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, override

# Attributes every LogRecord has; everything else was passed via `extra=` and is a context field.
_STANDARD_ATTRS = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}

# Set by vlagent from Kubernetes metadata or used for the Talos logs; never emitted by the app.
_RESERVED_FIELDS = frozenset({"_msg", "_time", "_stream", "source"})

_LIBRARY_LOGGERS = ("boto3", "botocore", "urllib3", "s3transfer")


def _flat(value: Any) -> Any:
    """Keep scalars, encode everything else as a JSON string so all fields stay top-level."""
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return json.dumps(value, default=str, sort_keys=True)


class JsonFormatter(logging.Formatter):
    """Formats a log record as one flat JSON object on a single line."""

    @override
    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        event = getattr(record, "event", None) or "log"
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "msg": message or event,
            "logger": record.name,
            "event": event,
        }
        for key, value in record.__dict__.items():
            if (
                key in _STANDARD_ATTRS
                or key in entry
                or key in _RESERVED_FIELDS
                or key.startswith("kubernetes.")
            ):
                continue
            entry[key] = _flat(value)
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            entry.setdefault("error_type", type(exc).__name__)
            entry.setdefault("error", str(exc))
            entry["stacktrace"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def configure_logging(level: str) -> None:
    """Send all logs as JSON lines to stdout. Safe to call again to change the level."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    library_level = logging.DEBUG if level == "DEBUG" else logging.WARNING
    for name in _LIBRARY_LOGGERS:
        logging.getLogger(name).setLevel(library_level)
