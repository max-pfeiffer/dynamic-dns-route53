import logging
import os
from collections.abc import Iterator
from typing import Any

import pytest


@pytest.fixture(autouse=True)
def _clean_ddns_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests must not depend on DDNS_* variables of the developer's shell."""
    for key in list(os.environ):
        if key.upper().startswith("DDNS_"):
            monkeypatch.delenv(key)


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    """configure_logging() replaces the root handlers; undo it after every test."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def config_data(*records: dict[str, Any], **top_level: Any) -> dict[str, Any]:
    """A config file as parsed from YAML; defaults to one valid A record."""
    data: dict[str, Any] = {
        "domain": "example.com",
        "hostedZoneId": "Z0123456789ABCDEFGHIJ",
        "records": list(records) or [{"name": "home.example.com", "type": "A"}],
    }
    data.update(top_level)
    return data
