import json
import logging
import re
from typing import Any

import pytest

from dynamic_dns_route53.logs import JsonFormatter, configure_logging


def emit(
    message: str, level: int = logging.INFO, exc: BaseException | None = None, **extra: Any
) -> dict[str, Any]:
    record = logging.LogRecord(
        "dynamic_dns_route53.test",
        level,
        __file__,
        1,
        message,
        None,
        (type(exc), exc, exc.__traceback__) if exc else None,
    )
    record.__dict__.update(extra)
    line = JsonFormatter().format(record)
    assert "\n" not in line
    return json.loads(line)


def test_fields_match_vlagent_defaults() -> None:
    entry = emit("record updated", event="record_updated", record_name="home.example.com")
    assert entry["msg"] == "record updated"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", entry["time"])
    assert entry["level"] == "info"
    assert entry["logger"] == "dynamic_dns_route53.test"
    assert entry["event"] == "record_updated"
    assert entry["record_name"] == "home.example.com"
    assert not {"_msg", "_time", "message", "args", "levelname"} & entry.keys()


@pytest.mark.parametrize(
    ("level", "name"),
    [(logging.DEBUG, "debug"), (logging.WARNING, "warning"), (logging.CRITICAL, "critical")],
)
def test_level_is_lowercase(level: int, name: str) -> None:
    assert emit("x", level)["level"] == name


def test_event_and_message_defaults() -> None:
    entry = emit("")
    assert entry["event"] == "log"
    assert entry["msg"] == "log"


def test_non_scalar_context_fields_are_flattened() -> None:
    entry = emit("x", old_values=["b", "a"], counts={"updated": 1}, ttl=60, dry_run=False)
    assert entry["old_values"] == '["b", "a"]'
    assert entry["counts"] == '{"updated": 1}'
    assert entry["ttl"] == 60
    assert entry["dry_run"] is False


def test_reserved_fields_are_never_emitted() -> None:
    entry = emit(
        "x",
        **{"_msg": "a", "_time": "b", "_stream": "c", "source": "d", "kubernetes.pod_name": "e"},
    )
    assert not {"_msg", "_time", "_stream", "source", "kubernetes.pod_name"} & entry.keys()


def test_exception_is_a_single_line_field() -> None:
    try:
        raise RuntimeError("boom")
    except RuntimeError as exc:
        entry = emit("failed", logging.ERROR, exc)
    assert entry["error_type"] == "RuntimeError"
    assert entry["error"] == "boom"
    assert entry["stacktrace"].startswith("Traceback")
    assert "RuntimeError: boom" in entry["stacktrace"]


def test_configure_logging_writes_json_to_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    logging.getLogger("dynamic_dns_route53").info("hello", extra={"event": "test"})
    logging.getLogger("dynamic_dns_route53").debug("hidden")
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1
    assert json.loads(out[0])["msg"] == "hello"


@pytest.mark.parametrize(
    ("level", "library_level"), [("INFO", logging.WARNING), ("DEBUG", logging.DEBUG)]
)
def test_library_loggers_are_quiet_unless_debug(level: str, library_level: int) -> None:
    configure_logging(level)
    assert logging.getLogger("botocore").level == library_level
