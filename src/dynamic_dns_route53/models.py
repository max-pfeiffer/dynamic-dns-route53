"""Pydantic models of the records config file, i.e. the content of the Helm `dns` block.

Field validation (types, ranges, name syntax, per-record rules) is done by pydantic and reports all
errors at once. Rules spanning several records run afterwards in `DnsConfig` and are collected into
one `CrossRecordError` exception, so they are reported together as well.
"""

import ipaddress
import re
from collections import defaultdict
from collections.abc import Hashable, Iterator
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

MIN_TTL = 60
MAX_TTL = 86_400
SUPPORTED_TYPES = ("A", "AAAA", "CNAME", "MX", "NS", "SRV")

_MAX_NAME_LENGTH = 253
_MAX_LABEL_LENGTH = 63
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_LABEL_WITH_UNDERSCORE = re.compile(r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?")
# The API only defines "max 32 characters"; real ids are uppercase letters and digits.
_HOSTED_ZONE_ID = re.compile(r"[A-Z0-9]{1,32}")


class CrossRecordError(ValueError):
    """Several violated rules that span more than one record."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


# --- name syntax -----------------------------------------------------------------------------


def _normalise_name(value: str, *, underscore: bool, wildcard: bool) -> str:
    """Lowercase, strip one trailing dot and check the DNS name syntax."""
    name = value.lower().removesuffix(".")
    if not name:
        raise ValueError("must not be empty")
    if len(name) > _MAX_NAME_LENGTH:
        raise ValueError(f"must not be longer than {_MAX_NAME_LENGTH} characters")
    labels = name.split(".")
    if len(labels) < 2:
        raise ValueError("must be a fully qualified name, e.g. host.example.com")
    pattern = _LABEL_WITH_UNDERSCORE if underscore else _LABEL
    allowed = "letters, digits, hyphens" + (" and underscores" if underscore else "")
    for index, label in enumerate(labels):
        if wildcard and index == 0 and label == "*":
            continue
        if not label:
            raise ValueError("must not contain empty labels ('..')")
        if len(label) > _MAX_LABEL_LENGTH:
            raise ValueError(f"label {label!r} is longer than {_MAX_LABEL_LENGTH} characters")
        if not pattern.fullmatch(label):
            raise ValueError(
                f"label {label!r} is invalid: only {allowed} are allowed, no leading or trailing "
                "hyphen (use punycode for non-ASCII names)"
                + (" ('*' is only allowed as the first label)" if "*" in label else "")
            )
    return name


def _reject_ip_address(value: str) -> None:
    try:
        ipaddress.ip_address(value.removesuffix("."))
    except ValueError:
        return
    raise ValueError("must be a hostname, not an IP address")


def _record_name(value: str) -> str:
    return _normalise_name(value, underscore=True, wildcard=True)


def _domain(value: str) -> str:
    return _normalise_name(value, underscore=False, wildcard=False)


def _hostname(value: str) -> str:
    _reject_ip_address(value)
    return _normalise_name(value, underscore=False, wildcard=False)


def _cname_target(value: str) -> str:
    _reject_ip_address(value)
    return _normalise_name(value, underscore=True, wildcard=False)


def _hosted_zone_id(value: str) -> str:
    zone_id = value.removeprefix("/hostedzone/")
    if not _HOSTED_ZONE_ID.fullmatch(zone_id):
        raise ValueError("must be a Route53 hosted zone id like Z0123456789ABCDEFGHIJ")
    return zone_id


def _unique[T: Hashable](values: list[T]) -> list[T]:
    if len(set(values)) != len(values):
        raise ValueError("must not contain duplicate values")
    return values


type RecordName = Annotated[str, AfterValidator(_record_name)]
type Domain = Annotated[str, AfterValidator(_domain)]
type Hostname = Annotated[str, AfterValidator(_hostname)]
type CnameTarget = Annotated[str, AfterValidator(_cname_target)]
type HostedZoneId = Annotated[str, AfterValidator(_hosted_zone_id)]
type Ttl = Annotated[int, Field(ge=MIN_TTL, le=MAX_TTL)]
type Uint16 = Annotated[int, Field(ge=0, le=65_535)]


# --- models ----------------------------------------------------------------------------------


class _Model(BaseModel):
    # strict: no type coercion, e.g. a YAML string "60" is not accepted as TTL.
    # camelCase aliases match values.yaml; unknown keys are an error, so typos fail fast.
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, alias_generator=to_camel)


class _Record(_Model):
    name: RecordName
    ttl: Ttl | None = None


class AddressRecord(_Record):
    """`A` / `AAAA`: the value is always the current public IP, so there is no `values` field."""

    type: Literal["A", "AAAA"]


class CnameRecord(_Record):
    type: Literal["CNAME"]
    values: Annotated[list[CnameTarget], Field(min_length=1, max_length=1)]

    @model_validator(mode="after")
    def _target_is_not_itself(self) -> Self:
        if self.values[0] == self.name:
            raise ValueError("the CNAME target must not be the record's own name")
        return self


class NsRecord(_Record):
    type: Literal["NS"]
    values: Annotated[list[Hostname], Field(min_length=1), AfterValidator(_unique)]

    @field_validator("name")
    @classmethod
    def _no_wildcard(cls, name: str) -> str:
        if name.startswith("*."):
            raise ValueError("NS records can't have a wildcard name (Route53 rejects them)")
        return name

    @model_validator(mode="after")
    def _nameserver_is_not_the_delegation_itself(self) -> Self:
        # Its glue would be an A/AAAA record at the delegation point itself, which the DNS
        # check can't read back reliably.
        if self.name in self.values:
            raise ValueError(
                "a nameserver of the delegation must not have the delegated name itself, "
                f"use a name below it, e.g. ns1.{self.name}"
            )
        return self


class MxValue(_Model):
    preference: Uint16
    host: Hostname


class MxRecord(_Record):
    type: Literal["MX"]
    values: Annotated[list[MxValue], Field(min_length=1), AfterValidator(_unique)]


class SrvValue(_Model):
    priority: Uint16
    weight: Uint16
    port: Uint16
    target: Hostname


class SrvRecord(_Record):
    type: Literal["SRV"]
    values: Annotated[list[SrvValue], Field(min_length=1), AfterValidator(_unique)]

    @field_validator("name")
    @classmethod
    def _service_and_protocol_labels(cls, name: str) -> str:
        labels = name.split(".")
        if len(labels) < 4 or not all(
            len(label) > 1 and label.startswith("_") for label in labels[:2]
        ):
            raise ValueError(
                "an SRV record name must start with _<service>._<protocol>., "
                "e.g. _sip._tcp.example.com"
            )
        return name


type Record = Annotated[
    AddressRecord | CnameRecord | MxRecord | NsRecord | SrvRecord, Field(discriminator="type")
]


def record_label(record: Record) -> str:
    """Short identification of a record for messages, e.g. `www.example.com/CNAME`."""
    return f"{record.name}/{record.type}"


class DnsConfig(_Model):
    """The whole config file."""

    domain: Domain
    hosted_zone_id: HostedZoneId
    default_ttl: Ttl = 300
    records: Annotated[list[Record], Field(min_length=1)]

    def ttl_for(self, record: Record) -> int:
        return self.default_ttl if record.ttl is None else record.ttl

    @model_validator(mode="after")
    def _cross_record_rules(self) -> Self:
        errors = list(_cross_record_errors(self))
        if errors:
            raise CrossRecordError(errors)
        return self


# --- rules spanning several records ----------------------------------------------------------


def is_below(name: str, parent: str) -> bool:
    return name.endswith("." + parent)


def _is_at_or_below(name: str, parent: str) -> bool:
    return name == parent or is_below(name, parent)


def _cross_record_errors(config: DnsConfig) -> Iterator[str]:
    domain = config.domain
    records = config.records
    by_name: dict[str, list[Record]] = defaultdict(list)
    seen: set[tuple[str, str]] = set()

    for record in records:
        label = record_label(record)
        if not _is_at_or_below(record.name, domain):
            yield f"{label}: the name is not inside the domain {domain}"
        if (record.name, record.type) in seen:
            yield f"{label}: duplicate record, name and type must be unique"
        seen.add((record.name, record.type))
        by_name[record.name].append(record)

    yield from _cname_errors(domain, records, by_name)
    yield from _delegation_errors(domain, records)
    yield from _target_is_cname_errors(records)


def _cnames(records: list[Record]) -> dict[str, str]:
    return {r.name: r.values[0] for r in records if isinstance(r, CnameRecord)}


def _cname_errors(
    domain: str, records: list[Record], by_name: dict[str, list[Record]]
) -> Iterator[str]:
    cnames = _cnames(records)
    for name in cnames:
        if name == domain:
            yield f"{name}/CNAME: a CNAME is not allowed at the zone apex"
        others = sorted({r.type for r in by_name[name] if r.type != "CNAME"})
        if others:
            yield (
                f"{name}/CNAME: no other record may have the same name as a CNAME "
                f"(found {', '.join(others)})"
            )

    reported: set[frozenset[str]] = set()
    for start in cnames:
        chain = [start]
        current = cnames[start]
        while current in cnames:
            if current in chain:
                loop = chain[chain.index(current) :]
                if frozenset(loop) not in reported:
                    reported.add(frozenset(loop))
                    yield f"CNAME loop: {' -> '.join([*loop, current])}"
                break
            chain.append(current)
            current = cnames[current]


def _delegation_errors(domain: str, records: list[Record]) -> Iterator[str]:
    delegations = [r for r in records if isinstance(r, NsRecord)]
    for ns in delegations:
        if ns.name == domain:
            yield f"{ns.name}/NS: NS records at the zone apex are managed by Route53"
    for ns in delegations:
        if ns.name == domain:
            continue
        for record in records:
            if record is ns or not _is_at_or_below(record.name, ns.name):
                continue
            if isinstance(record, AddressRecord) and record.name in ns.values:
                # glue record of an in-bailiwick nameserver of this delegation; never at the
                # delegated name itself, NsRecord rejects that nameserver name
                continue
            yield (
                f"{record_label(record)}: the record is at or below the delegation "
                f"{ns.name}/NS and would be hidden by it (only glue A/AAAA records of the "
                "delegation's own nameservers are allowed there)"
            )


def _target_is_cname_errors(records: list[Record]) -> Iterator[str]:
    cnames = _cnames(records)
    for record in records:
        if isinstance(record, MxRecord):
            targets = [value.host for value in record.values]
        elif isinstance(record, SrvRecord):
            targets = [value.target for value in record.values]
        else:
            continue
        for target in targets:
            if target in cnames:
                yield (
                    f"{record_label(record)}: the target {target} is a CNAME, which is not "
                    f"allowed for {record.type} targets (RFC 2181 section 10.3), use the "
                    f"canonical name {cnames[target]} instead"
                )
