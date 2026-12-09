"""Load and validate the records config file."""

from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from pydantic_core import ErrorDetails

from dynamic_dns_route53.errors import ConfigError
from dynamic_dns_route53.models import CrossRecordError, DnsConfig


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys instead of silently keeping the last one."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in keys:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def load_config(path: Path) -> DnsConfig:
    """Read, parse and validate the config file; raise `ConfigError` with all problems found."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror or exc}") from exc
    try:
        data = yaml.load(text, Loader=_UniqueKeySafeLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        raise ConfigError(f"config file {path} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(
            f"config file {path} must contain a mapping with domain, hostedZoneId and records "
            "(the content of the Helm dns block)"
        )
    try:
        return DnsConfig.model_validate(data)
    except ValidationError as exc:
        details = [line for error in exc.errors() for line in _describe(error, data)]
        raise ConfigError(
            f"config file {path} is invalid ({len(details)} error(s)): " + "; ".join(details),
            details=details,
        ) from exc


# Clearer wording for common mistakes, keyed by (pydantic error type, record type, *location)
_FRIENDLIER_MESSAGES: dict[tuple[Any, ...], str] = {
    ("extra_forbidden", "A", "values"): "A records take no values, the value is always the "
    "current public IPv4 address",
    ("extra_forbidden", "AAAA", "values"): "AAAA records take no values, the value is always the "
    "current public IPv6 address",
    ("too_long", "CNAME", "values"): "a CNAME record has exactly one target",
    ("too_short", "CNAME", "values"): "a CNAME record has exactly one target",
}


def _describe(error: ErrorDetails, data: dict[str, Any]) -> list[str]:
    """Turn one pydantic error into readable lines that name the affected record."""
    cause = error.get("ctx", {}).get("error")
    if isinstance(cause, CrossRecordError):
        return cause.errors
    message = str(cause) if isinstance(cause, ValueError) else error["msg"]

    loc = list(error["loc"])
    if len(loc) >= 2 and loc[0] == "records" and isinstance(loc[1], int):
        index = loc[1]
        rest = loc[2:]
        where = f"records[{index}]"
        raw = data.get("records")
        record = raw[index] if isinstance(raw, list) and index < len(raw) else None
        if isinstance(record, dict):
            where += f" ({record.get('name', '?')}/{record.get('type', '?')})"
            # pydantic puts the discriminator tag of the record type into the location
            if rest and rest[0] == record.get("type"):
                rest = rest[1:]
            message = _FRIENDLIER_MESSAGES.get((error["type"], record.get("type"), *rest), message)
        path = ".".join(map(str, rest))
        return [f"{where} {path}: {message}" if path else f"{where}: {message}"]
    return [f"{'.'.join(map(str, loc)) or '(root)'}: {message}"]
