import json
import os
import signal
import socket
from pathlib import Path
from typing import Any

import pytest

from dynamic_dns_route53 import __main__ as entrypoint
from dynamic_dns_route53 import __version__
from dynamic_dns_route53.__main__ import main

EXAMPLE = Path(__file__).parents[1] / "examples" / "records.yaml"


def log_lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    """Every stdout line must be a JSON object."""
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access in --validate-only mode")

    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)


@pytest.mark.usefixtures("no_network")
def test_validate_only_with_valid_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DDNS_CONFIG_FILE", str(EXAMPLE))
    assert main(["--validate-only"]) == 0
    lines = log_lines(capsys)
    assert [line["event"] for line in lines] == ["config_valid", "run_finished"]
    assert lines[-1]["mode"] == "validate_only"
    assert lines[-1]["level"] == "info"


@pytest.mark.usefixtures("no_network")
def test_validate_only_with_invalid_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "records.yaml"
    path.write_text(
        "domain: example.com\nhostedZoneId: Z1\nrecords: [{name: x.example.org, type: A},"
        " {name: example.com, type: TXT}]\n"
    )
    monkeypatch.setenv("DDNS_CONFIG_FILE", str(path))
    assert main(["--validate-only"]) == 1
    (line,) = log_lines(capsys)
    assert line["event"] == "run_failed"
    assert line["level"] == "error"
    assert line["error_type"] == "ConfigError"
    assert line["error_count"] == 1
    assert "records[1] (example.com/TXT)" in line["msg"]
    assert "stacktrace" not in line
    assert "route53_api_calls" not in line  # only in sync mode


def test_invalid_settings_fail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DDNS_DRYRUN", "true")
    assert main(["--validate-only"]) == 1
    (line,) = log_lines(capsys)
    assert line["event"] == "run_failed"
    assert line["error_type"] == "SettingsError"


def test_unexpected_error_is_logged_with_stacktrace(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(path: Path) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(entrypoint, "load_config", broken)
    assert main(["--validate-only"]) == 1
    (line,) = log_lines(capsys)
    assert line["event"] == "run_failed"
    assert line["error_type"] == "RuntimeError"
    assert "Traceback" in line["stacktrace"]


def test_sigterm_ends_the_run_with_a_run_failed_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def killed(path: Path) -> None:
        os.kill(os.getpid(), signal.SIGTERM)  # the handler raises at the next bytecode
        raise AssertionError("SIGTERM did not interrupt the run")

    previous = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(entrypoint, "load_config", killed)
    assert main(["--validate-only"]) == 128 + signal.SIGTERM
    (line,) = log_lines(capsys)
    assert line["event"] == "run_failed"
    assert line["level"] == "error"
    assert line["error_type"] == "Terminated"
    assert "SIGTERM" in line["msg"]
    assert "activeDeadlineSeconds" in line["msg"]
    assert "stacktrace" not in line
    assert signal.getsignal(signal.SIGTERM) == previous  # restored after the run


def test_log_level_from_settings_applies(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DDNS_CONFIG_FILE", str(EXAMPLE))
    monkeypatch.setenv("DDNS_LOG_LEVEL", "WARNING")
    assert main(["--validate-only"]) == 0
    assert log_lines(capsys) == []


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--version"])
    assert exc_info.value.code == 0
    assert capsys.readouterr().out.strip() == __version__
