"""End-to-end runs against moto (Route53) and a fake authoritative nameserver that serves the
moto zone, so a second run sees what the first one wrote."""

import dataclasses
import json
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import boto3
import dns.flags
import dns.message
import dns.rcode
import dns.rdatatype
import dns.rrset
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from dynamic_dns_route53.__main__ import main
from dynamic_dns_route53.dns_check import DnsCheckError
from dynamic_dns_route53.errors import Terminated
from dynamic_dns_route53.ip_lookup import IpLookupError
from dynamic_dns_route53.models import DnsConfig
from dynamic_dns_route53.route53 import Route53Error
from dynamic_dns_route53.settings import Settings
from dynamic_dns_route53.sync import RunResult, SideEffects, run_sync
from tests.conftest import config_data

if TYPE_CHECKING:
    from mypy_boto3_route53 import Route53Client

V4_URL = "https://ipv4.example.net/"
V6_URL = "https://ipv6.example.net/"
IP1, IP2 = "1.1.1.1", "8.8.8.8"
IPV6 = "2606:4700:4700::1111"

RECORDS = [
    {"name": "example.com", "type": "A"},
    {"name": "home.example.com", "type": "A", "ttl": 60},
    {"name": "www.example.com", "type": "CNAME", "values": ["home.example.com"]},
    {
        "name": "example.com",
        "type": "MX",
        "values": [
            {"preference": 10, "host": "mx1.example.net"},
            {"preference": 20, "host": "mx2.example.net"},
        ],
    },
    {
        "name": "_sip._tcp.example.com",
        "type": "SRV",
        "values": [{"priority": 10, "weight": 60, "port": 5060, "target": "home.example.com"}],
    },
]


def rrsets(client: Route53Client, zone_id: str) -> dict[tuple[str, str], tuple[int, set[str]]]:
    result = {}
    for rrset in client.list_resource_record_sets(HostedZoneId=zone_id)["ResourceRecordSets"]:
        values = {r["Value"] for r in rrset.get("ResourceRecords", [])}
        result[(rrset["Name"], rrset["Type"])] = (rrset.get("TTL", 0), values)
    return result


def _closest_delegation(
    zone: dict[tuple[str, str], tuple[int, set[str]]], name: str, apex: str = "example.com."
) -> str | None:
    """The NS record set below the apex at or above `name`, if any."""
    labels = name.split(".")
    for index in range(len(labels)):
        candidate = ".".join(labels[index:])
        if candidate == apex or not candidate.endswith("." + apex):
            return None
        if (candidate, "NS") in zone:
            return candidate
    return None


class World:
    """moto Route53 + fake DNS + fake IP lookup + a spy that records every Route53 API call."""

    def __init__(self) -> None:
        self.reader = boto3.client("route53")  # for the fake DNS and assertions, not counted
        zone = self.reader.create_hosted_zone(Name="example.com", CallerReference="ref")
        self.zone_id = zone["HostedZone"]["Id"].removeprefix("/hostedzone/")
        self.nameservers = zone["DelegationSet"]["NameServers"]
        self.addresses = {ns: f"192.0.2.{i}" for i, ns in enumerate(self.nameservers, 1)}
        self.ips = {V4_URL: IP1, V6_URL: IPV6}
        self.api_calls: list[str] = []
        self.clients_created = 0
        self.stale_addresses: set[str] = set()  # nameservers that never see changes
        self.ns_answer: list[str] | None = None  # override the NS discovery answer

    # --- injected side effects ---------------------------------------------------------------

    def fetch(self, url: str, timeout: float) -> str:
        value = self.ips[url]
        if isinstance(value, BaseException):
            raise value
        return value

    def resolve(self, name: str, rdtype: str, timeout: float) -> list[str]:
        if rdtype == "NS":
            return [f"{ns}." for ns in (self.ns_answer or self.nameservers)]
        return [self.addresses.get(name, "192.0.2.99")]

    def send(self, query: dns.message.Message, address: str, timeout: float) -> dns.message.Message:
        question = query.question[0]
        name, rdtype = question.name.to_text(), dns.rdatatype.to_text(question.rdtype)
        response = dns.message.make_response(query)
        zone = {} if address in self.stale_addresses else rrsets(self.reader, self.zone_id)
        delegation = _closest_delegation(zone, name)
        if delegation is not None:
            # Like Route53: a name at or below a delegation gets a referral (no AA flag) with the
            # NS set in the authority section and glue of in-bailiwick nameservers as additional.
            ttl, servers = zone[(delegation, "NS")]
            response.authority.append(dns.rrset.from_text(delegation, ttl, "IN", "NS", *servers))
            for server in sorted(servers):
                for glue_type in ("A", "AAAA"):
                    if server.endswith("." + delegation) and (server, glue_type) in zone:
                        glue_ttl, glue = zone[(server, glue_type)]
                        response.additional.append(
                            dns.rrset.from_text(server, glue_ttl, "IN", glue_type, *glue)
                        )
            return response
        response.flags |= dns.flags.AA
        if (name, rdtype) in zone:
            ttl, values = zone[(name, rdtype)]
            response.answer.append(dns.rrset.from_text(name, ttl, "IN", rdtype, *values))
        elif (name, "CNAME") in zone:
            ttl, values = zone[(name, "CNAME")]
            response.answer.append(dns.rrset.from_text(name, ttl, "IN", "CNAME", *values))
        elif not any(key[0] == name for key in zone):
            response.set_rcode(dns.rcode.NXDOMAIN)
        return response

    def route53_client(self) -> Route53Client:
        self.clients_created += 1
        client = boto3.client("route53")
        client.meta.events.register(
            "before-call.route53", lambda model, **_: self.api_calls.append(model.name)
        )
        return client

    def effects(self) -> SideEffects:
        return SideEffects(
            fetch=self.fetch,
            resolve=self.resolve,
            send=self.send,
            route53_client=self.route53_client,
            sleep=lambda _: None,
            clock=self._clock,
        )

    _now = 0.0

    def _clock(self) -> float:
        self._now += 1
        return self._now

    # --- helpers -----------------------------------------------------------------------------

    def config(self, *records: dict[str, Any], **top_level: Any) -> DnsConfig:
        top_level.setdefault("hostedZoneId", self.zone_id)
        data = config_data(*(records or RECORDS), **top_level)
        return DnsConfig.model_validate(data)

    def run(self, config: DnsConfig | None = None, **settings: Any) -> RunResult:
        self.api_calls.clear()
        configured = Settings(ipv4_lookup_url=V4_URL, ipv6_lookup_url=V6_URL, **settings)
        return run_sync(config or self.config(), configured, self.effects())

    def put(self, name: str, rdtype: str, ttl: int, *values: str) -> None:
        self.reader.change_resource_record_sets(
            HostedZoneId=self.zone_id,
            ChangeBatch={  # ty: ignore[invalid-argument-type] - rdtype is a plain str
                "Changes": [
                    {
                        "Action": "UPSERT",
                        "ResourceRecordSet": {
                            "Name": name,
                            "Type": rdtype,
                            "TTL": ttl,
                            "ResourceRecords": [{"Value": v} for v in values],
                        },
                    }
                ]
            },
        )

    def records(self) -> dict[tuple[str, str], tuple[int, set[str]]]:
        return rrsets(self.reader, self.zone_id)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    for key in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        yield World()


# --- the API call budget ---------------------------------------------------------------------


def test_first_run_creates_all_records_with_two_api_calls(world: World) -> None:
    result = world.run()
    assert world.api_calls == ["GetHostedZone", "ChangeResourceRecordSets"]
    assert result.route53_api_calls == 2
    assert result.actions == {"create": 5}
    assert result.change_id
    records = world.records()
    assert records[("example.com.", "A")] == (300, {IP1})
    assert records[("home.example.com.", "A")] == (60, {IP1})
    assert records[("www.example.com.", "CNAME")] == (300, {"home.example.com."})
    assert records[("example.com.", "MX")] == (300, {"10 mx1.example.net.", "20 mx2.example.net."})
    assert records[("_sip._tcp.example.com.", "SRV")] == (300, {"10 60 5060 home.example.com."})


def test_unchanged_run_makes_no_api_call_at_all(world: World) -> None:
    world.run()
    world.clients_created = 0
    result = world.run()
    assert world.api_calls == []
    assert world.clients_created == 0  # no boto3 client, no credentials needed
    assert result.route53_api_calls == 0
    assert result.actions == {"unchanged": 5}


def test_ip_change_updates_only_address_records(world: World) -> None:
    world.run()
    world.ips[V4_URL] = IP2
    result = world.run()
    assert world.api_calls == ["GetHostedZone", "ChangeResourceRecordSets"]
    assert result.actions == {"update": 2, "unchanged": 3}
    assert world.records()[("home.example.com.", "A")] == (60, {IP2})


def test_ttl_change_is_applied(world: World) -> None:
    world.run()
    result = world.run(world.config(*RECORDS, defaultTtl=600))
    assert result.actions == {"update": 4, "unchanged": 1}  # home.example.com has its own TTL
    assert world.records()[("example.com.", "A")] == (600, {IP1})


def test_dry_run_with_changes_only_checks_the_hosted_zone(world: World) -> None:
    result = world.run(dry_run=True)
    assert world.api_calls == ["GetHostedZone"]
    assert result.actions == {"dry_run": 5}
    assert ("home.example.com.", "A") not in world.records()


def test_dry_run_without_changes_makes_no_api_call(world: World) -> None:
    world.run()
    result = world.run(dry_run=True)
    assert world.api_calls == []
    assert result.actions == {"unchanged": 5}


def test_aaaa_records_use_the_public_ipv6(world: World) -> None:
    world.run(world.config({"name": "vpn.example.com", "type": "AAAA"}))
    assert world.records()[("vpn.example.com.", "AAAA")] == (300, {IPV6})


# --- delegations and glue: read from Route53's referrals ------------------------------------

DELEGATION = {
    "name": "lab.example.com",
    "type": "NS",
    "values": ["ns1.lab.example.com", "ns.example.net"],
}
GLUE = {"name": "ns1.lab.example.com", "type": "A"}


def test_delegation_and_glue_are_created_verified_and_then_unchanged(world: World) -> None:
    config = world.config(DELEGATION, GLUE)
    result = world.run(config)  # verification only passes if the referral is read correctly
    assert world.api_calls == ["GetHostedZone", "ChangeResourceRecordSets"]
    assert result.actions == {"create": 2}
    records = world.records()
    assert records[("lab.example.com.", "NS")] == (300, {"ns1.lab.example.com.", "ns.example.net."})
    assert records[("ns1.lab.example.com.", "A")] == (300, {IP1})

    result = world.run(config)
    assert world.api_calls == []
    assert result.actions == {"unchanged": 2}


def test_glue_follows_the_ip_change(world: World) -> None:
    config = world.config(DELEGATION, GLUE)
    world.run(config)
    world.ips[V4_URL] = IP2
    result = world.run(config)
    assert world.api_calls == ["GetHostedZone", "ChangeResourceRecordSets"]
    assert result.actions == {"update": 1, "unchanged": 1}
    assert world.records()[("ns1.lab.example.com.", "A")] == (300, {IP2})


def test_changed_delegation_is_updated(world: World) -> None:
    world.run(world.config(DELEGATION, GLUE))
    moved = {**DELEGATION, "values": ["ns1.lab.example.com", "ns2.example.net"], "ttl": 600}
    result = world.run(world.config(moved, GLUE))
    assert result.actions == {"update": 1, "unchanged": 1}
    assert world.records()[("lab.example.com.", "NS")] == (
        600,
        {"ns1.lab.example.com.", "ns2.example.net."},
    )


def test_record_below_a_manual_delegation_fails_before_any_api_call(world: World) -> None:
    world.put("lab.example.com.", "NS", 300, "ns.example.net.")
    with pytest.raises(DnsCheckError, match=r"host.lab.example.com/A: non-authoritative answer"):
        world.run(world.config({"name": "host.lab.example.com", "type": "A"}))
    assert world.api_calls == []


# --- ownership -------------------------------------------------------------------------------


def test_other_records_in_the_zone_stay_untouched(world: World) -> None:
    world.put("example.com.", "TXT", 300, '"v=spf1 -all"')
    world.put("manual.example.com.", "A", 300, "192.0.2.50")
    world.run()
    records = world.records()
    assert records[("example.com.", "TXT")] == (300, {'"v=spf1 -all"'})
    assert records[("manual.example.com.", "A")] == (300, {"192.0.2.50"})


def test_manually_changed_values_are_overwritten(world: World) -> None:
    world.run()
    world.put("example.com.", "MX", 300, "5 evil.example.org.")
    result = world.run()
    assert result.actions == {"update": 1, "unchanged": 4}
    assert world.records()[("example.com.", "MX")][1] == {
        "10 mx1.example.net.",
        "20 mx2.example.net.",
    }


# --- failures: non-zero exit and no ChangeResourceRecordSets ---------------------------------


def test_cname_at_configured_name_fails_before_any_api_call(world: World) -> None:
    world.put("home.example.com.", "CNAME", 300, "elsewhere.example.net.")
    with pytest.raises(DnsCheckError, match=r"home\.example\.com/A: the name holds a CNAME"):
        world.run()
    assert world.api_calls == []


def test_ipv6_failure_fails_even_though_ipv4_works(world: World) -> None:
    world.ips[V6_URL] = "not an ip"
    with pytest.raises(IpLookupError):
        world.run(world.config(*RECORDS, {"name": "vpn.example.com", "type": "AAAA"}))
    assert world.api_calls == []


def test_unknown_hosted_zone(world: World) -> None:
    config = world.config(hostedZoneId="Z0000000000000000NONE")
    with pytest.raises(Route53Error, match=r"GetHostedZone.*NoSuchHostedZone"):
        world.run(config)
    assert world.api_calls == ["GetHostedZone"]


def test_hosted_zone_of_another_domain(world: World) -> None:
    other = world.reader.create_hosted_zone(Name="example.org", CallerReference="other")
    config = world.config(hostedZoneId=other["HostedZone"]["Id"].removeprefix("/hostedzone/"))
    with pytest.raises(Route53Error, match=r"is for example\.org, not for example\.com"):
        world.run(config)
    assert world.api_calls == ["GetHostedZone"]


def test_private_hosted_zone(world: World) -> None:
    private = world.reader.create_hosted_zone(
        Name="example.com",
        CallerReference="private",
        HostedZoneConfig={"PrivateZone": True},
        VPC={"VPCRegion": "us-east-1", "VPCId": "vpc-1"},
    )
    config = world.config(hostedZoneId=private["HostedZone"]["Id"].removeprefix("/hostedzone/"))
    with pytest.raises(Route53Error, match="private zone"):
        world.run(config)
    assert world.api_calls == ["GetHostedZone"]


def test_domain_delegated_to_another_hosted_zone(world: World) -> None:
    world.ns_answer = ["ns-1.awsdns-01.com", "ns-2.awsdns-02.net"]
    world.addresses.update({"ns-1.awsdns-01.com": "192.0.2.1", "ns-2.awsdns-02.net": "192.0.2.2"})
    with pytest.raises(Route53Error, match="served by another hosted zone"):
        world.run()
    assert world.api_calls == ["GetHostedZone"]


def test_conflict_rejected_by_route53(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    create_client = world.route53_client

    def client_rejecting_changes() -> Route53Client:
        client = create_client()

        def reject(**_: Any) -> None:
            raise ClientError(
                {
                    "Error": {
                        "Code": "InvalidChangeBatch",
                        "Message": "RRSet of type CNAME with DNS name www.example.com. is not "
                        "permitted as it conflicts with other records",
                    }
                },
                "ChangeResourceRecordSets",
            )

        monkeypatch.setattr(client, "change_resource_record_sets", reject)
        return client

    monkeypatch.setattr(world, "route53_client", client_rejecting_changes)
    with pytest.raises(Route53Error, match="InvalidChangeBatch: RRSet of type CNAME"):
        world.run()


def test_change_not_served_in_time_reports_the_change_id(world: World) -> None:
    world.stale_addresses = {world.addresses[world.nameservers[-1]]}
    with pytest.raises(DnsCheckError, match=r"not served by all nameservers.*change id \w+"):
        world.run(change_timeout=20)
    assert world.api_calls == ["GetHostedZone", "ChangeResourceRecordSets"]


def test_ip_lookup_retries_use_the_injected_sleep(world: World) -> None:
    answers: list[str | OSError] = [OSError("connection reset"), IP1]

    def flaky(url: str, timeout: float) -> str:
        answer = answers.pop(0)
        if isinstance(answer, OSError):
            raise answer
        return answer

    sleeps: list[float] = []
    effects = dataclasses.replace(world.effects(), fetch=flaky, sleep=sleeps.append)
    settings = Settings(ipv4_lookup_url=V4_URL, ipv6_lookup_url=V6_URL)
    run_sync(world.config({"name": "home.example.com", "type": "A"}), settings, effects)
    assert sleeps == [0.5]  # the retry backoff went through the injected sleep
    assert world.records()[("home.example.com.", "A")] == (300, {IP1})


def test_termination_while_waiting_reports_the_change_id(world: World) -> None:
    world.stale_addresses = {world.addresses[world.nameservers[-1]]}

    def terminated(seconds: float) -> None:
        raise Terminated("terminated by SIGTERM")

    effects = dataclasses.replace(world.effects(), sleep=terminated)
    settings = Settings(ipv4_lookup_url=V4_URL, ipv6_lookup_url=V6_URL)
    with pytest.raises(Terminated, match=r"terminated by SIGTERM \(Route53 change id \w+\)"):
        run_sync(world.config(), settings, effects)


# --- through the entrypoint ------------------------------------------------------------------


def write_config(tmp_path: Path, world: World) -> Path:
    path = tmp_path / "records.yaml"
    path.write_text(json.dumps(config_data(*RECORDS, hostedZoneId=world.zone_id)))
    return path


def test_main_logs_a_summary(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DDNS_CONFIG_FILE", str(write_config(tmp_path, world)))
    monkeypatch.setenv("DDNS_IPV4_LOOKUP_URL", V4_URL)
    assert main([], world.effects()) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    events = [line["event"] for line in lines]
    assert events.count("record_created") == 5
    assert events[-1] == "run_finished"
    summary = lines[-1]
    assert summary["records_created"] == 5
    assert summary["route53_api_calls"] == 2
    assert summary["mode"] == "sync"
    created = next(line for line in lines if line.get("record_name") == "home.example.com")
    assert created["new_values"] == '["1.1.1.1"]'
    assert created["old_values"] is None


def test_main_fails_with_exit_code_1(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DDNS_CONFIG_FILE", str(write_config(tmp_path, world)))
    monkeypatch.setenv("DDNS_IPV4_LOOKUP_URL", V4_URL)
    world.ips[V4_URL] = "10.0.0.1"
    assert main([], world.effects()) == 1
    last = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert last["event"] == "run_failed"
    assert last["error_type"] == "IpLookupError"
    assert last["route53_api_calls"] == 0
    assert "change_id" not in last


def test_failed_verification_still_logs_what_was_written(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DDNS_CONFIG_FILE", str(write_config(tmp_path, world)))
    monkeypatch.setenv("DDNS_IPV4_LOOKUP_URL", V4_URL)
    monkeypatch.setenv("DDNS_CHANGE_TIMEOUT", "20")
    world.stale_addresses = {world.addresses[world.nameservers[-1]]}
    assert main([], world.effects()) == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    events = [line["event"] for line in lines]
    assert events.count("record_created") == 5
    assert events.index("change_submitted") < events.index("record_created")
    created = next(line for line in lines if line.get("record_name") == "home.example.com")
    assert created["new_values"] == '["1.1.1.1"]'
    failed = lines[-1]
    assert failed["event"] == "run_failed"
    assert failed["error_type"] == "DnsCheckError"
    assert failed["route53_api_calls"] == 2
    assert failed["change_id"]
    assert failed["change_id"] in failed["msg"]
