"""One synchronisation run: check via DNS, and only on a difference talk to Route53.

Phase 1 (read-only): public IPs, nameservers, DNS check, conflict check, hosted zone check.
Phase 2 (apply): one atomic change batch, then wait until every nameserver serves it.
"""

import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from dynamic_dns_route53.desired import desired_records
from dynamic_dns_route53.dns_check import (
    Action,
    DnsCheckError,
    RecordCheck,
    Resolve,
    Send,
    check_records,
    discover_nameservers,
    send_query,
    system_resolve,
    wait_until_served,
)
from dynamic_dns_route53.errors import Terminated
from dynamic_dns_route53.ip_lookup import Fetch, fetch_text, lookup_public_ips
from dynamic_dns_route53.models import DnsConfig
from dynamic_dns_route53.route53 import Route53, make_client, verify_hosted_zone
from dynamic_dns_route53.settings import Settings

if TYPE_CHECKING:
    from mypy_boto3_route53 import Route53Client

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SideEffects:
    """Everything that touches the network or the clock, injectable for tests."""

    fetch: Fetch = fetch_text
    resolve: Resolve = system_resolve
    send: Send = send_query
    route53_client: Callable[[], Route53Client] = make_client
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic


@dataclass
class RunResult:
    actions: Counter[str] = field(default_factory=Counter)
    route53_api_calls: int = 0
    change_id: str | None = None


def _log_record(check: RecordCheck, event: str, action: str, message: str) -> None:
    desired, observed = check.desired, check.observed
    logger.info(
        message,
        desired.label,
        extra={
            "event": event,
            "action": action,
            "record_name": desired.name,
            "record_type": desired.type,
            "ttl": desired.ttl,
            "old_ttl": observed.ttl,
            "old_values": sorted(observed.values) if observed.values is not None else None,
            "new_values": sorted(desired.values),
            "nameserver": observed.server,
        },
    )


def run_sync(
    config: DnsConfig,
    settings: Settings,
    effects: SideEffects | None = None,
    result: RunResult | None = None,
) -> RunResult:
    """One run. Pass `result` to still see the API calls and change id if the run fails."""
    effects = effects or SideEffects()
    result = RunResult() if result is None else result

    # --- phase 1: read-only ----------------------------------------------------------------
    ips = lookup_public_ips(
        config, settings, fetch=effects.fetch, sleep=effects.sleep, clock=effects.clock
    )
    desired = desired_records(config, ips)
    nameservers = discover_nameservers(config.domain, settings.dns_timeout, resolve=effects.resolve)
    checks = check_records(desired, nameservers, settings.dns_timeout, send=effects.send)

    changes = [c for c in checks if c.action is not Action.UNCHANGED]
    for check in checks:
        if check.action is Action.UNCHANGED:
            result.actions[Action.UNCHANGED] += 1
            _log_record(check, "record_unchanged", "unchanged", "%s is up to date")
    if not changes:
        return result  # no Route53 API call at all

    route53 = Route53(effects.route53_client())  # created only now: AWS is not needed before
    try:
        zone = route53.get_hosted_zone(config.hosted_zone_id)
        verify_hosted_zone(zone, config.domain, [ns.name for ns in nameservers])

        if settings.dry_run:
            for check in changes:
                result.actions["dry_run"] += 1
                _log_record(check, "record_dry_run", "dry_run", f"dry run: would {check.action} %s")
            return result

        # --- phase 2: apply ------------------------------------------------------------------
        result.change_id = route53.upsert(zone.id, [c.desired for c in changes])
        logger.info(
            "submitted %d change(s) to Route53",
            len(changes),
            extra={
                "event": "change_submitted",
                "change_id": result.change_id,
                "hosted_zone_id": zone.id,
            },
        )
    finally:
        result.route53_api_calls = route53.api_calls

    # Logged once Route53 accepted the batch, before the verification: if the verification fails,
    # these lines still show what was written.
    for check in changes:
        result.actions[check.action] += 1
        verb = "created" if check.action is Action.CREATE else "updated"
        _log_record(check, f"record_{verb}", str(check.action), f"%s {verb}")

    try:
        wait_until_served(
            [c.desired for c in changes],
            nameservers,
            settings.dns_timeout,
            settings.change_timeout,
            send=effects.send,
            sleep=effects.sleep,
            clock=effects.clock,
        )
    except (DnsCheckError, Terminated) as exc:
        # the change was submitted and may still be applied: the id is needed to follow it up
        raise type(exc)(f"{exc} (Route53 change id {result.change_id})") from exc
    return result
