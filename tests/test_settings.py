from pathlib import Path

import pytest

from dynamic_dns_route53.errors import SettingsError
from dynamic_dns_route53.settings import load_settings


def test_defaults() -> None:
    settings = load_settings()
    assert settings.config_file == Path("/config/records.yaml")
    assert str(settings.ipv4_lookup_url) == "https://checkip.amazonaws.com/"
    assert str(settings.ipv6_lookup_url) == "https://api6.ipify.org/"
    assert (settings.dns_timeout, settings.http_timeout, settings.change_timeout) == (5, 10, 180)
    assert settings.dry_run is False
    assert settings.log_level == "INFO"


def test_environment_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DDNS_CONFIG_FILE", "/tmp/records.yaml")  # noqa: S108
    monkeypatch.setenv("DDNS_IPV4_LOOKUP_URL", "https://ip.example.net")
    monkeypatch.setenv("DDNS_DNS_TIMEOUT", "2.5")
    monkeypatch.setenv("DDNS_DRY_RUN", "true")
    monkeypatch.setenv("DDNS_LOG_LEVEL", "debug")
    settings = load_settings()
    assert settings.config_file == Path("/tmp/records.yaml")  # noqa: S108
    assert str(settings.ipv4_lookup_url) == "https://ip.example.net/"
    assert settings.dns_timeout == 2.5
    assert settings.dry_run is True
    assert settings.log_level == "DEBUG"


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("DDNS_IPV4_LOOKUP_URL", "http://ip.example.net", "URL scheme should be 'https'"),
        ("DDNS_IPV6_LOOKUP_URL", "not a url", "DDNS_IPV6_LOOKUP_URL"),
        ("DDNS_DNS_TIMEOUT", "0", "greater than 0"),
        ("DDNS_HTTP_TIMEOUT", "-1", "greater than 0"),
        ("DDNS_CHANGE_TIMEOUT", "soon", "valid number"),
        ("DDNS_DRY_RUN", "maybe", "valid boolean"),
        ("DDNS_LOG_LEVEL", "VERBOSE", "DDNS_LOG_LEVEL"),
    ],
)
def test_invalid_values(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, expected: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(SettingsError, match="invalid settings") as exc_info:
        load_settings()
    assert expected in str(exc_info.value)


def test_unknown_ddns_variable_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DDNS_DRYRUN", "true")
    with pytest.raises(SettingsError, match=r"unknown environment variable.*DDNS_DRYRUN"):
        load_settings()


def test_other_variables_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    monkeypatch.setenv("DDNSX", "1")
    load_settings()
