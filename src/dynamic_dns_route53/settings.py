"""Runtime settings from `DDNS_*` environment variables."""

import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, HttpUrl, UrlConstraints, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from dynamic_dns_route53.errors import SettingsError

ENV_PREFIX = "DDNS_"

type HttpsUrl = Annotated[HttpUrl, UrlConstraints(allowed_schemes=["https"])]
type Timeout = Annotated[float, Field(gt=0)]
type LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX, frozen=True, validate_default=True, extra="forbid"
    )

    config_file: Path = Path("/config/records.yaml")
    ipv4_lookup_url: HttpsUrl = HttpUrl("https://checkip.amazonaws.com")
    ipv6_lookup_url: HttpsUrl = HttpUrl("https://api6.ipify.org")
    dns_timeout: Timeout = 5.0
    http_timeout: Timeout = 10.0
    change_timeout: Timeout = 180.0
    dry_run: bool = False
    log_level: LogLevel = "INFO"

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value


def load_settings() -> Settings:
    """Load and validate the settings from the environment.

    Unknown `DDNS_*` variables are an error, so a typo (e.g. `DDNS_DRYRUN`) fails the run instead of
    being silently ignored.
    """
    known = {ENV_PREFIX + name.upper() for name in Settings.model_fields}
    unknown = sorted(
        key for key in os.environ if key.upper().startswith(ENV_PREFIX) and key.upper() not in known
    )
    if unknown:
        raise SettingsError(
            f"unknown environment variable(s): {', '.join(unknown)}; "
            f"supported: {', '.join(sorted(known))}"
        )
    try:
        return Settings()
    except ValidationError as exc:
        details = "; ".join(
            f"{ENV_PREFIX}{'.'.join(map(str, err['loc'])).upper()}: {err['msg']}"
            for err in exc.errors()
        )
        raise SettingsError(f"invalid settings: {details}") from exc
