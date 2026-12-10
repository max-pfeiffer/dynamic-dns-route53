"""The desired state of every configured record, in DNS presentation format.

The same canonical values are compared with DNS answers and sent to Route53 as
`ResourceRecords[].Value`: lowercase, absolute names with trailing dot, IPv6 compressed.
"""

from dataclasses import dataclass
from enum import StrEnum

import dns.rdata

from dynamic_dns_route53.ip_lookup import PublicIps
from dynamic_dns_route53.models import (
    AddressRecord,
    CnameRecord,
    DnsConfig,
    MxRecord,
    NsRecord,
    Record,
    SrvRecord,
    is_below,
)


class Lookup(StrEnum):
    """Where the authoritative nameservers return the record."""

    ANSWER = "answer"  # normal authoritative answer
    DELEGATION = "delegation"  # NS below the apex: authority section of a referral
    GLUE = "glue"  # A/AAAA of an in-bailiwick nameserver: additional section of a referral


@dataclass(frozen=True)
class DesiredRecord:
    name: str  # normalised, without trailing dot
    type: str
    ttl: int
    values: frozenset[str]  # canonical presentation format
    lookup: Lookup = Lookup.ANSWER
    delegation: str | None = None  # the delegated name for DELEGATION and GLUE

    @property
    def label(self) -> str:
        return f"{self.name}/{self.type}"

    @property
    def fqdn(self) -> str:
        return self.name + "."


def canonical(rdtype: str, text: str) -> str:
    """Canonical presentation format of one value, used on both sides of every comparison."""
    return dns.rdata.from_text("IN", rdtype, text).to_text().lower()


def _texts(record: Record, ips: PublicIps) -> list[str]:
    match record:
        case AddressRecord(type="A"):
            if ips.ipv4 is None:
                raise ValueError(f"no public IPv4 address for {record.name}/A")
            return [str(ips.ipv4)]
        case AddressRecord():
            if ips.ipv6 is None:
                raise ValueError(f"no public IPv6 address for {record.name}/AAAA")
            return [str(ips.ipv6)]
        case CnameRecord() | NsRecord():
            return [f"{value}." for value in record.values]
        case MxRecord():
            return [f"{v.preference} {v.host}." for v in record.values]
        case SrvRecord():
            return [f"{v.priority} {v.weight} {v.port} {v.target}." for v in record.values]


def desired_records(config: DnsConfig, ips: PublicIps) -> list[DesiredRecord]:
    delegations = [r for r in config.records if isinstance(r, NsRecord) and r.name != config.domain]
    result = []
    for record in config.records:
        lookup, delegation = Lookup.ANSWER, None
        if isinstance(record, NsRecord) and record in delegations:
            lookup, delegation = Lookup.DELEGATION, record.name
        elif isinstance(record, AddressRecord):
            for ns in delegations:
                if record.name in ns.values and is_below(record.name, ns.name):
                    lookup, delegation = Lookup.GLUE, ns.name
        result.append(
            DesiredRecord(
                name=record.name,
                type=record.type,
                ttl=config.ttl_for(record),
                values=frozenset(canonical(record.type, t) for t in _texts(record, ips)),
                lookup=lookup,
                delegation=delegation,
            )
        )
    return result
