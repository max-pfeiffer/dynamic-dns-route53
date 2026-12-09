"""The only two Route53 API calls of a run: `GetHostedZone` and `ChangeResourceRecordSets`.

Both are only made when the DNS check found a difference.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from dynamic_dns_route53.desired import DesiredRecord
from dynamic_dns_route53.errors import DdnsError

if TYPE_CHECKING:
    from mypy_boto3_route53 import Route53Client
    from mypy_boto3_route53.literals import RRTypeType
    from mypy_boto3_route53.type_defs import ChangeTypeDef

logger = logging.getLogger(__name__)


class Route53Error(DdnsError):
    """A Route53 API call failed or the hosted zone does not match the config."""


@dataclass(frozen=True)
class HostedZone:
    id: str
    name: str  # normalised, without trailing dot
    private: bool
    nameservers: frozenset[str]  # normalised, without trailing dot


def make_client() -> Route53Client:
    """Route53 client with botocore's standard retries for throttling and transient errors."""
    return boto3.client("route53", config=Config(retries={"mode": "standard"}))


def _error(action: str, exc: ClientError | BotoCoreError) -> Route53Error:
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        detail = f"{error.get('Code', 'Error')}: {error.get('Message', exc)}"
    else:
        detail = f"{type(exc).__name__}: {exc}"
    return Route53Error(f"{action} failed: {detail}")


def _normalise(name: str) -> str:
    return name.lower().removesuffix(".")


class Route53:
    """Thin wrapper that counts the API calls made through it."""

    def __init__(self, client: Route53Client) -> None:
        self._client = client
        self.api_calls = 0
        client.meta.events.register("before-call.route53", self._count)

    def _count(self, **_: Any) -> None:
        self.api_calls += 1

    def get_hosted_zone(self, zone_id: str) -> HostedZone:
        try:
            response = self._client.get_hosted_zone(Id=zone_id)
        except (ClientError, BotoCoreError) as exc:
            raise _error(f"GetHostedZone for {zone_id}", exc) from exc
        zone = response["HostedZone"]
        delegation_set = response.get("DelegationSet")
        return HostedZone(
            id=zone["Id"].removeprefix("/hostedzone/"),
            name=_normalise(zone["Name"]),
            private=zone.get("Config", {}).get("PrivateZone", False),
            nameservers=frozenset(
                _normalise(ns) for ns in (delegation_set or {}).get("NameServers", [])
            ),
        )

    def upsert(self, zone_id: str, records: Sequence[DesiredRecord]) -> str:
        """Apply all records in one atomic change batch; return the change id."""
        changes = [_upsert_change(record) for record in records]
        try:
            response = self._client.change_resource_record_sets(
                HostedZoneId=zone_id,
                ChangeBatch={"Comment": "dynamic-dns-route53", "Changes": changes},
            )
        except (ClientError, BotoCoreError) as exc:
            # InvalidChangeBatch (e.g. a conflict with a manually created record): the batch is
            # atomic, nothing was changed.
            raise _error(f"ChangeResourceRecordSets for {zone_id}", exc) from exc
        return response["ChangeInfo"]["Id"].removeprefix("/change/")


def _upsert_change(record: DesiredRecord) -> ChangeTypeDef:
    return {
        "Action": "UPSERT",
        "ResourceRecordSet": {
            "Name": record.fqdn,
            "Type": cast("RRTypeType", record.type),
            "TTL": record.ttl,
            "ResourceRecords": [{"Value": value} for value in sorted(record.values)],
        },
    }


def verify_hosted_zone(zone: HostedZone, domain: str, nameservers: Sequence[str]) -> None:
    """The zone from `hostedZoneId` must be the public zone that was just checked via DNS."""
    if zone.private:
        raise Route53Error(f"hosted zone {zone.id} is a private zone, only public zones work")
    if zone.name != domain:
        raise Route53Error(
            f"hosted zone {zone.id} is for {zone.name}, not for {domain}: check hostedZoneId"
        )
    if zone.nameservers != frozenset(nameservers):
        raise Route53Error(
            f"hosted zone {zone.id} has the nameservers {', '.join(sorted(zone.nameservers))}, "
            f"but {domain} is delegated to {', '.join(sorted(nameservers))}: the domain is "
            "served by another hosted zone, check hostedZoneId and the delegation"
        )
