"""Read the current state of the records via DNS, directly from the zone's authoritative
Route53 nameservers - never via the Route53 API, which saves API calls.
"""

import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum

import dns.exception
import dns.flags
import dns.message
import dns.name
import dns.query
import dns.rcode
import dns.rdatatype
import dns.resolver
import dns.rrset

from dynamic_dns_route53.desired import DesiredRecord, Lookup
from dynamic_dns_route53.errors import DdnsError

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 5.0
_ROUTE53_NAMESERVER = re.compile(r"ns-\d+\.awsdns-\d+\.(?:com|net|org|co\.uk)")

# send(query, server_address, timeout) -> response; injectable for tests
type Send = Callable[[dns.message.Message, str, float], dns.message.Message]
# resolve(name, rdtype, timeout) -> rdata texts, via the system (cluster) resolver
type Resolve = Callable[[str, str, float], list[str]]
type Sleep = Callable[[float], None]
type Clock = Callable[[], float]


class DnsCheckError(DdnsError):
    """The current state could not be determined reliably, or conflicts were found."""


class Action(StrEnum):
    UNCHANGED = "unchanged"
    CREATE = "create"
    UPDATE = "update"


@dataclass(frozen=True)
class Nameserver:
    name: str
    addresses: tuple[str, ...]


@dataclass(frozen=True)
class Observed:
    """A record as served by one nameserver; `values` is None if it does not exist."""

    values: frozenset[str] | None
    ttl: int | None
    server: str


@dataclass(frozen=True)
class RecordCheck:
    desired: DesiredRecord
    observed: Observed

    @property
    def action(self) -> Action:
        return _action(self.desired, self.observed)


def _action(desired: DesiredRecord, observed: Observed) -> Action:
    if observed.values is None:
        return Action.CREATE
    if observed.values != desired.values or observed.ttl != desired.ttl:
        return Action.UPDATE
    return Action.UNCHANGED


class _ConflictError(DnsCheckError):
    """A conflict in the zone; collected for all records before failing."""


class _UnreachableError(DnsCheckError):
    """No asked nameserver gave a usable answer (timeout, network error, SERVFAIL, ...)."""


# --- transport -------------------------------------------------------------------------------


def send_query(query: dns.message.Message, address: str, timeout: float) -> dns.message.Message:
    """UDP, retried over TCP if the answer is truncated."""
    response, _ = dns.query.udp_with_fallback(query, address, timeout=timeout)
    return response


def system_resolve(name: str, rdtype: str, timeout: float) -> list[str]:
    answer = dns.resolver.resolve(name, rdtype, lifetime=timeout, search=False)
    return [rdata.to_text() for rdata in answer]


# --- nameserver discovery --------------------------------------------------------------------


def discover_nameservers(
    domain: str, timeout: float, *, resolve: Resolve = system_resolve
) -> list[Nameserver]:
    """Find the authoritative nameservers of `domain` via DNS (no Route53 API call)."""
    try:
        names = sorted({n.lower().removesuffix(".") for n in resolve(domain, "NS", timeout)})
    except dns.exception.DNSException as exc:
        raise DnsCheckError(f"cannot look up the nameservers of {domain}: {exc}") from exc
    foreign = [n for n in names if not _ROUTE53_NAMESERVER.fullmatch(n)]
    if not names or foreign:
        raise DnsCheckError(
            f"{domain} is not delegated to Route53, its nameservers are: "
            f"{', '.join(names) or 'none'}"
        )
    nameservers = []
    for name in names:
        try:
            addresses = tuple(resolve(name, "A", timeout))
        except dns.exception.DNSException as exc:
            raise DnsCheckError(f"cannot resolve the nameserver {name}: {exc}") from exc
        nameservers.append(Nameserver(name, addresses))
    logger.debug(
        "authoritative nameservers of %s: %s",
        domain,
        ", ".join(names),
        extra={"event": "nameservers_found", "nameservers": names},
    )
    return nameservers


# --- querying one record ---------------------------------------------------------------------


def _make_query(record: DesiredRecord) -> dns.message.Message:
    query = dns.message.make_query(record.fqdn, record.type, use_edns=0, payload=1232)
    query.flags &= ~dns.flags.RD  # ask the authoritative server itself, no recursion
    return query


def _find(
    section: Sequence[dns.rrset.RRset], name: dns.name.Name, rdtype: dns.rdatatype.RdataType
) -> dns.rrset.RRset | None:
    return next((r for r in section if r.name == name and r.rdtype == rdtype), None)


def _observed(rrset: dns.rrset.RRset | None, server: str) -> Observed:
    if rrset is None:
        return Observed(None, None, server)
    return Observed(frozenset(r.to_text().lower() for r in rrset), rrset.ttl, server)


def _interpret(record: DesiredRecord, response: dns.message.Message, server: str) -> Observed:
    qname = dns.name.from_text(record.fqdn)
    rdtype = dns.rdatatype.from_text(record.type)

    if response.flags & dns.flags.AA:
        rrset = _find(response.answer, qname, rdtype)
        if rrset is None and rdtype != dns.rdatatype.CNAME:
            cname = _find(response.answer, qname, dns.rdatatype.CNAME)
            if cname is not None:
                raise _ConflictError(
                    f"{record.label}: the name holds a CNAME ({cname[0]}) in the zone, which "
                    "Route53 does not allow next to other records; delete it manually"
                )
        return _observed(rrset, server)

    # Not authoritative: only a referral to the delegation this record belongs to is expected.
    referral = next((r for r in response.authority if r.rdtype == dns.rdatatype.NS), None)
    if record.lookup is Lookup.ANSWER or referral is None:
        raise DnsCheckError(
            f"{record.label}: non-authoritative answer from {server}"
            + (f" (referral to {referral.name})" if referral is not None else "")
            + "; is the name below a subdomain delegated outside of this config?"
        )
    expected = dns.name.from_text(f"{record.delegation}.")
    if referral.name != expected:
        raise DnsCheckError(
            f"{record.label}: {server} refers to the delegation {referral.name}, "
            f"expected {expected}"
        )
    if record.lookup is Lookup.DELEGATION:
        return _observed(referral, server)
    return _observed(_find(response.additional, qname, rdtype), server)


def observe(
    record: DesiredRecord,
    nameservers: Sequence[Nameserver],
    timeout: float,
    *,
    send: Send = send_query,
    failed: set[str] | None = None,
    deadline: float | None = None,
    clock: Clock = time.monotonic,
) -> Observed:
    """Ask the nameservers one by one until one gives a usable answer.

    `failed` holds the addresses that failed earlier in the run: they are asked last, so an
    unreachable nameserver costs one timeout per run instead of one per record. No query waits
    beyond `deadline` (a `clock()` value).
    """
    failed = set() if failed is None else failed
    candidates = [(ns.name, address) for ns in nameservers for address in ns.addresses]
    candidates.sort(key=lambda candidate: candidate[1] in failed)  # stable: keeps the order
    errors = []
    for name, address in candidates:
        server = f"{name} ({address})"
        query_timeout = timeout
        if deadline is not None:
            remaining = deadline - clock()
            if remaining <= 0:
                errors.append(f"{server}: not asked, the time limit is reached")
                break
            query_timeout = min(timeout, remaining)
        try:
            response = send(_make_query(record), address, query_timeout)
        except (dns.exception.DNSException, OSError) as exc:
            errors.append(f"{server}: {type(exc).__name__} {exc}".strip())
            failed.add(address)
            continue
        rcode = response.rcode()
        if rcode not in (dns.rcode.NOERROR, dns.rcode.NXDOMAIN):
            errors.append(f"{server}: {dns.rcode.to_text(rcode)}")
            failed.add(address)
            continue
        failed.discard(address)
        return _interpret(record, response, server)
    raise _UnreachableError(
        f"{record.label}: no authoritative nameserver answered: {'; '.join(errors)}"
    )


# --- checking all records and verifying a change ---------------------------------------------


def check_records(
    records: Sequence[DesiredRecord],
    nameservers: Sequence[Nameserver],
    timeout: float,
    *,
    send: Send = send_query,
) -> list[RecordCheck]:
    """Compare every record with DNS. All conflicts are collected, then the run fails."""
    checks, conflicts = [], []
    failed: set[str] = set()  # shared by all records: a dead nameserver is skipped after once
    for record in records:
        try:
            observed = observe(record, nameservers, timeout, send=send, failed=failed)
            checks.append(RecordCheck(record, observed))
        except _ConflictError as exc:
            conflicts.append(str(exc))
    if conflicts:
        raise DnsCheckError(
            f"{len(conflicts)} conflict(s) with existing records: " + "; ".join(conflicts)
        )
    return checks


def _describe(record: DesiredRecord, observed: Observed) -> str:
    def state(values: frozenset[str], ttl: int | None) -> str:
        return f"{', '.join(sorted(values))} (TTL {ttl})"

    expected = state(record.values, record.ttl)
    if observed.values is None:
        return f"the record does not exist yet, expected {expected}"
    return f"serves {state(observed.values, observed.ttl)}, expected {expected}"


def wait_until_served(
    records: Sequence[DesiredRecord],
    nameservers: Sequence[Nameserver],
    timeout: float,
    change_timeout: float,
    *,
    send: Send = send_query,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    poll_interval: float = POLL_INTERVAL_SECONDS,
) -> None:
    """Poll every nameserver until it serves every changed record as desired.

    Takes at most `change_timeout` (plus `poll_interval` rounding): queries never wait beyond the
    deadline, and a nameserver that does not answer is asked once per round, not once per record.
    On timeout, the error names every record still pending with the last reason seen for it.
    """
    deadline = clock() + change_timeout
    # (record, nameserver) -> why it is not done yet
    pending = {(record, ns): "not asked yet" for record in records for ns in nameservers}
    while True:
        unreachable: dict[str, str] = {}  # nameserver name -> error, in this round
        for record, nameserver in list(pending):
            key = (record, nameserver)
            if nameserver.name in unreachable:
                pending[key] = unreachable[nameserver.name]
                continue
            try:
                observed = observe(
                    record, [nameserver], timeout, send=send, deadline=deadline, clock=clock
                )
            except _UnreachableError as exc:
                pending[key] = unreachable[nameserver.name] = _reason(record, exc)
                continue
            except DnsCheckError as exc:
                pending[key] = _reason(record, exc)
                continue
            if _action(record, observed) is Action.UNCHANGED:
                del pending[key]
            else:
                pending[key] = _describe(record, observed)
        if not pending:
            return
        if clock() + poll_interval > deadline:
            raise DnsCheckError(
                f"the change was not served by all nameservers within {change_timeout:g} s: "
                + "; ".join(f"{r.label} on {ns.name}: {why}" for (r, ns), why in pending.items())
            )
        sleep(poll_interval)


def _reason(record: DesiredRecord, exc: DnsCheckError) -> str:
    return str(exc).removeprefix(f"{record.label}: ")
