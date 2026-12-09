from ipaddress import IPv4Address, IPv6Address

import pytest

from dynamic_dns_route53.desired import DesiredRecord, Lookup, canonical, desired_records
from dynamic_dns_route53.ip_lookup import PublicIps
from dynamic_dns_route53.models import DnsConfig
from tests.conftest import config_data

IPS = PublicIps(IPv4Address("1.1.1.1"), IPv6Address("2606:4700:4700:0:0:0:0:1111"))


def build(*records: dict, **top_level: object) -> list[DesiredRecord]:
    return desired_records(DnsConfig.model_validate(config_data(*records, **top_level)), IPS)


def test_values_are_canonical() -> None:
    records = build(
        {"name": "Home.example.com", "type": "A", "ttl": 60},
        {"name": "home.example.com", "type": "AAAA"},
        {"name": "www.example.com", "type": "CNAME", "values": ["Home.Example.com."]},
        {
            "name": "example.com",
            "type": "MX",
            "values": [
                {"preference": 10, "host": "MX1.example.net"},
                {"preference": 20, "host": "mx2.example.net."},
            ],
        },
        {
            "name": "_sip._tcp.example.com",
            "type": "SRV",
            "values": [{"priority": 1, "weight": 2, "port": 5060, "target": "Home.example.com"}],
        },
        defaultTtl=300,
    )
    assert [(r.label, r.ttl, r.values) for r in records] == [
        ("home.example.com/A", 60, frozenset({"1.1.1.1"})),
        ("home.example.com/AAAA", 300, frozenset({"2606:4700:4700::1111"})),
        ("www.example.com/CNAME", 300, frozenset({"home.example.com."})),
        ("example.com/MX", 300, frozenset({"10 mx1.example.net.", "20 mx2.example.net."})),
        ("_sip._tcp.example.com/SRV", 300, frozenset({"1 2 5060 home.example.com."})),
    ]
    assert all(r.lookup is Lookup.ANSWER for r in records)
    assert records[0].fqdn == "home.example.com."


def test_delegation_and_glue_lookups() -> None:
    records = build(
        {"name": "lab.example.com", "type": "NS", "values": ["ns1.lab.example.com", "ns.x.net"]},
        {"name": "ns1.lab.example.com", "type": "A"},
        {"name": "ns.example.com", "type": "A"},
    )
    assert [(r.label, r.lookup, r.delegation) for r in records] == [
        ("lab.example.com/NS", Lookup.DELEGATION, "lab.example.com"),
        ("ns1.lab.example.com/A", Lookup.GLUE, "lab.example.com"),
        ("ns.example.com/A", Lookup.ANSWER, None),
    ]


def test_missing_ip_is_a_programming_error() -> None:
    config = DnsConfig.model_validate(config_data({"name": "a.example.com", "type": "AAAA"}))
    with pytest.raises(ValueError, match="no public IPv6"):
        desired_records(config, PublicIps(IPS.ipv4, None))


@pytest.mark.parametrize(
    ("rdtype", "text", "expected"),
    [
        ("AAAA", "2606:4700:4700:0:0:0:0:1111", "2606:4700:4700::1111"),
        ("MX", "10 MX1.Example.NET.", "10 mx1.example.net."),
        ("CNAME", "_X.acm-validations.aws.", "_x.acm-validations.aws."),
    ],
)
def test_canonical(rdtype: str, text: str, expected: str) -> None:
    assert canonical(rdtype, text) == expected
