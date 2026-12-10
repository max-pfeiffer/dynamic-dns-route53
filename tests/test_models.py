from typing import Any

import pytest
from pydantic import ValidationError

from dynamic_dns_route53.models import (
    AddressRecord,
    CnameRecord,
    DnsConfig,
    MxRecord,
    MxValue,
    SrvRecord,
)
from tests.conftest import config_data


def validate(data: dict[str, Any]) -> DnsConfig:
    return DnsConfig.model_validate(data)


def a(name: str) -> dict[str, Any]:
    return {"name": name, "type": "A"}


def cname(name: str, target: str) -> dict[str, Any]:
    return {"name": name, "type": "CNAME", "values": [target]}


def ns(name: str, *servers: str) -> dict[str, Any]:
    return {"name": name, "type": "NS", "values": list(servers)}


def mx(name: str, host: str, preference: int = 10) -> dict[str, Any]:
    return {"name": name, "type": "MX", "values": [{"preference": preference, "host": host}]}


def srv(name: str, target: str = "host.example.com", port: int = 5060) -> dict[str, Any]:
    value = {"priority": 10, "weight": 60, "port": port, "target": target}
    return {"name": name, "type": "SRV", "values": [value]}


# --- valid configs ---------------------------------------------------------------------------


def test_full_config_is_parsed() -> None:
    config = validate(
        config_data(
            a("example.com"),
            {"name": "vpn.example.com", "type": "AAAA", "ttl": 60},
            cname("www.example.com", "home.example.com"),
            mx("example.com", "mx1.example.net"),
            srv("_sip._tcp.example.com"),
            ns("lab.example.com", "ns1.lab-dns.example.net"),
            defaultTtl=120,
        )
    )
    assert config.domain == "example.com"
    assert config.default_ttl == 120
    assert [r.type for r in config.records] == ["A", "AAAA", "CNAME", "MX", "SRV", "NS"]
    assert isinstance(config.records[2], CnameRecord)
    assert config.records[2].values == ["home.example.com"]
    assert isinstance(config.records[3], MxRecord)
    assert config.records[3].values == [MxValue(preference=10, host="mx1.example.net")]
    assert isinstance(config.records[4], SrvRecord)


def test_ttl_falls_back_to_default_ttl() -> None:
    config = validate(config_data(a("a.example.com"), {**a("b.example.com"), "ttl": 60}))
    assert [config.ttl_for(r) for r in config.records] == [300, 60]


def test_names_and_hostnames_are_normalised() -> None:
    config = validate(
        config_data(
            a("Home.Example.COM."),
            cname("WWW.example.com", "Home.Example.com."),
            domain="Example.com.",
            hostedZoneId="/hostedzone/Z0123456789ABCDEFGHIJ",
        )
    )
    assert config.domain == "example.com"
    assert config.hosted_zone_id == "Z0123456789ABCDEFGHIJ"
    assert config.records[0].name == "home.example.com"
    record = config.records[1]
    assert isinstance(record, CnameRecord)
    assert (record.name, record.values) == ("www.example.com", ["home.example.com"])


@pytest.mark.parametrize(
    "records",
    [
        pytest.param([a("*.home.example.com")], id="wildcard"),
        pytest.param(
            [cname("_abc123.example.com", "_xyz789.acm-validations.aws")], id="acm-validation"
        ),
        pytest.param([cname("s1._domainkey.example.com", "s1.dkim.example.net")], id="dkim"),
        pytest.param([cname("_acme-challenge.example.com", "x.acme.example.net")], id="acme"),
        pytest.param([srv("_sip._tcp.example.com")], id="srv-tcp"),
        pytest.param([srv("_sip._sctp.example.com")], id="srv-any-protocol"),
        pytest.param([srv("_xmpp-server._tls.example.com")], id="srv-tls"),
        pytest.param([mx("example.com", "mx.other-provider.net")], id="mx-outside-domain"),
        pytest.param(
            [ns("lab.example.com", "ns1.lab.example.com", "ns2.x.net"), a("ns1.lab.example.com")],
            id="glue-a",
        ),
        pytest.param(
            [
                ns("lab.example.com", "ns1.lab.example.com"),
                {"name": "ns1.lab.example.com", "type": "AAAA"},
            ],
            id="glue-aaaa",
        ),
        pytest.param(
            [cname("a.example.com", "b.example.com"), cname("b.example.com", "c.example.net")],
            id="cname-chain-without-loop",
        ),
        pytest.param(
            [a("home.example.com"), {"name": "home.example.com", "type": "AAAA"}],
            id="a-and-aaaa-same-name",
        ),
    ],
)
def test_valid_records(records: list[dict[str, Any]]) -> None:
    validate(config_data(*records))


# --- invalid configs -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        # top level
        pytest.param(
            {"domain": "example.com", "records": [a("example.com")]},
            "hostedZoneId",
            id="missing-hosted-zone-id",
        ),
        pytest.param(config_data(hostedZoneId="abc"), "hosted zone id", id="bad-hosted-zone-id"),
        pytest.param(config_data(domain="com"), "fully qualified", id="single-label-domain"),
        pytest.param(config_data(domain="exa_mple.com"), "invalid", id="underscore-in-domain"),
        pytest.param(config_data(records=[]), "at least 1 item", id="empty-records"),
        pytest.param(config_data(defaultTtl=59), "greater than or equal to 60", id="ttl-too-low"),
        pytest.param(
            config_data(defaultTtl=86_401), "less than or equal to 86400", id="ttl-too-high"
        ),
        pytest.param(config_data(defaultTtl="300"), "valid integer", id="ttl-as-string"),
        pytest.param(config_data(recordz=[]), "Extra inputs are not permitted", id="unknown-key"),
        pytest.param(config_data(hosted_zone_id="Z1"), "Extra inputs", id="snake-case-key"),
        # record syntax
        pytest.param(
            config_data({"name": "x.example.com"}), "Unable to extract tag", id="missing-type"
        ),
        pytest.param(
            config_data({"name": "x.example.com", "type": "TXT"}),
            "does not match any of the expected tags",
            id="txt",
        ),
        pytest.param(
            config_data({"name": "x.example.com", "type": "PTR"}),
            "does not match any of the expected tags",
            id="ptr",
        ),
        pytest.param(
            config_data({"name": "example.com", "type": "CAA"}),
            "does not match any of the expected tags",
            id="caa",
        ),
        pytest.param(
            config_data({"name": "x.example.com", "type": "a"}),
            "does not match any of the expected tags",
            id="lowercase-type",
        ),
        pytest.param(
            config_data({**a("x.example.com"), "values": ["192.0.2.1"]}),
            "Extra inputs",
            id="values-on-a",
        ),
        pytest.param(
            config_data({**a("x.example.com"), "ttl": 30}),
            "greater than or equal",
            id="record-ttl-too-low",
        ),
        pytest.param(
            config_data({**a("x.example.com"), "ttl": True}), "valid integer", id="record-ttl-bool"
        ),
        pytest.param(config_data(a("-bad.example.com")), "invalid", id="leading-hyphen"),
        pytest.param(config_data(a("bad-.example.com")), "invalid", id="trailing-hyphen"),
        pytest.param(config_data(a("b..example.com")), "empty labels", id="empty-label"),
        pytest.param(config_data(a("ümlaut.example.com")), "punycode", id="non-ascii"),
        pytest.param(config_data(a("sp ace.example.com")), "invalid", id="space"),
        pytest.param(config_data(a("a.*.example.com")), "first label", id="wildcard-not-first"),
        pytest.param(
            config_data(a(f"{'x' * 64}.example.com")), "longer than 63", id="label-too-long"
        ),
        pytest.param(
            config_data(a(("x" * 60 + ".") * 4 + "example.com")), "253", id="name-too-long"
        ),
        pytest.param(config_data({"name": 123, "type": "A"}), "valid string", id="name-not-str"),
        # values of hostname records
        pytest.param(
            config_data({"name": "w.example.com", "type": "CNAME"}),
            "Field required",
            id="cname-without-values",
        ),
        pytest.param(
            config_data({"name": "w.example.com", "type": "CNAME", "values": []}),
            "at least 1 item",
            id="cname-empty-values",
        ),
        pytest.param(
            config_data(
                {"name": "w.example.com", "type": "CNAME", "values": ["a.x.net", "b.x.net"]}
            ),
            "at most 1 item",
            id="cname-two-values",
        ),
        pytest.param(
            config_data(cname("w.example.com", "w.example.com")), "own name", id="cname-to-itself"
        ),
        pytest.param(
            config_data(cname("w.example.com", "192.0.2.1")), "not an IP address", id="cname-to-ip"
        ),
        pytest.param(
            config_data(cname("w.example.com", "*.example.net")), "invalid", id="cname-to-wildcard"
        ),
        pytest.param(config_data(ns("lab.example.com")), "at least 1 item", id="ns-empty"),
        pytest.param(
            config_data(ns("lab.example.com", "2001:db8::1")), "not an IP address", id="ns-ip"
        ),
        pytest.param(
            config_data(ns("lab.example.com", "ns_1.x.net")), "invalid", id="ns-underscore"
        ),
        pytest.param(
            config_data(ns("lab.example.com", "ns1.x.net", "NS1.x.net.")),
            "duplicate",
            id="ns-duplicate-values",
        ),
        pytest.param(
            config_data(mx("example.com", "mail")), "fully qualified", id="mx-single-label"
        ),
        pytest.param(config_data(mx("example.com", "mx_1.x.net")), "invalid", id="mx-underscore"),
        pytest.param(config_data(mx("example.com", "192.0.2.1")), "not an IP address", id="mx-ip"),
        pytest.param(
            config_data(mx("example.com", "mx.x.net", preference=65_536)),
            "less than or equal to 65535",
            id="mx-preference-too-high",
        ),
        pytest.param(
            config_data({"name": "example.com", "type": "MX", "values": [{"host": "mx.x.net"}]}),
            "Field required",
            id="mx-missing-preference",
        ),
        pytest.param(
            config_data(
                {
                    "name": "example.com",
                    "type": "MX",
                    "values": [{"preference": 1, "host": "mx.x.net", "prio": 1}],
                }
            ),
            "Extra inputs",
            id="mx-unknown-key",
        ),
        pytest.param(
            config_data(srv("_sip._tcp.example.com", port=65_536)),
            "less than or equal to 65535",
            id="srv-port-too-high",
        ),
        pytest.param(
            config_data(srv("_sip._tcp.example.com", target="_x.example.com")),
            "invalid",
            id="srv-target-underscore",
        ),
        pytest.param(
            config_data(srv("sip.tcp.example.com")),
            "_<service>._<protocol>",
            id="srv-without-underscores",
        ),
        pytest.param(
            config_data(srv("_sip.example.com")),
            "_<service>._<protocol>",
            id="srv-without-protocol",
        ),
        pytest.param(
            config_data(srv("_._tcp.example.com")), "_<service>._<protocol>", id="srv-empty-service"
        ),
        # rules spanning several records
        pytest.param(config_data(a("example.org")), "not inside the domain", id="outside-domain"),
        pytest.param(
            config_data(a("notexample.com")), "not inside the domain", id="suffix-is-not-subdomain"
        ),
        pytest.param(
            config_data(a("home.example.com"), a("HOME.example.com.")),
            "duplicate record",
            id="duplicate-after-normalisation",
        ),
        pytest.param(
            config_data(cname("example.com", "x.example.net")), "zone apex", id="cname-at-apex"
        ),
        pytest.param(
            config_data(
                cname("w.example.com", "x.net.example.org"), mx("w.example.com", "m.x.net")
            ),
            "same name as a CNAME",
            id="cname-shares-name",
        ),
        pytest.param(
            config_data(
                cname("a.example.com", "b.example.com"),
                cname("b.example.com", "c.example.com"),
                cname("c.example.com", "a.example.com"),
            ),
            "CNAME loop: a.example.com -> b.example.com -> c.example.com -> a.example.com",
            id="cname-loop",
        ),
        pytest.param(
            config_data(ns("example.com", "ns.x.net")), "managed by Route53", id="ns-at-apex"
        ),
        pytest.param(
            config_data(ns("lab.example.com", "ns.x.net"), a("host.lab.example.com")),
            "below the delegation",
            id="below-delegation",
        ),
        pytest.param(
            config_data(ns("lab.example.com", "ns.x.net"), a("lab.example.com")),
            "below the delegation",
            id="at-delegation",
        ),
        pytest.param(
            config_data(
                ns("lab.example.com", "ns1.lab.example.com"),
                cname("ns1.lab.example.com", "x.example.net"),
            ),
            "below the delegation",
            id="glue-must-be-address-record",
        ),
        pytest.param(
            config_data(ns("lab.example.com", "ns.x.net"), ns("sub.lab.example.com", "ns.y.net")),
            "below the delegation",
            id="nested-delegation",
        ),
        pytest.param(
            config_data(ns("*.lab.example.com", "ns.x.net")),
            "NS records can't have a wildcard name",
            id="wildcard-ns",
        ),
        pytest.param(
            config_data(ns("lab.example.com", "lab.example.com", "ns.x.net")),
            "must not have the delegated name itself",
            id="nameserver-is-the-delegation",
        ),
        pytest.param(
            config_data(ns("lab.example.com", "lab.example.com"), a("lab.example.com")),
            "must not have the delegated name itself",
            id="glue-at-the-delegation",
        ),
        pytest.param(
            config_data(
                cname("mail.example.com", "mx.x.net"), mx("example.com", "mail.example.com")
            ),
            "RFC 2181",
            id="mx-to-cname",
        ),
        pytest.param(
            config_data(
                cname("sip.example.com", "s.x.net"),
                srv("_sip._tcp.example.com", target="sip.example.com"),
            ),
            "RFC 2181",
            id="srv-to-cname",
        ),
    ],
)
def test_invalid_config(data: dict[str, Any], expected: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        validate(data)
    assert expected in str(exc_info.value)


def test_all_field_errors_are_reported_together() -> None:
    data = config_data(
        {**a("a.example.com"), "ttl": 1},
        {"name": "b.example.com", "type": "TXT"},
        mx("example.com", "192.0.2.1"),
    )
    with pytest.raises(ValidationError) as exc_info:
        validate(data)
    assert exc_info.value.error_count() == 3


def test_all_cross_record_errors_are_reported_together() -> None:
    data = config_data(
        a("example.org"), cname("example.com", "x.example.net"), ns("example.com", "ns.x.net")
    )
    with pytest.raises(ValidationError) as exc_info:
        validate(data)
    message = str(exc_info.value)
    for expected in ("not inside the domain", "CNAME is not allowed", "managed by Route53"):
        assert expected in message


def test_models_are_immutable() -> None:
    record = AddressRecord.model_validate(a("x.example.com"))
    with pytest.raises(ValidationError):
        record.name = "y.example.com"  # ty: ignore[invalid-assignment]
