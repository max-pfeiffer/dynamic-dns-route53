"""Determine the current public IPv4 / IPv6 address via plain-text lookup services."""

import http.client
import ipaddress
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address
from typing import IO, Literal, overload, override
from urllib.parse import urlsplit

from dynamic_dns_route53 import __version__
from dynamic_dns_route53.errors import DdnsError
from dynamic_dns_route53.models import DnsConfig
from dynamic_dns_route53.settings import Settings

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
FIRST_BACKOFF_SECONDS = 0.5
_MAX_BODY_BYTES = 128  # an IPv6 address has at most 45 characters

# fetch(url, timeout_seconds) -> response body; injectable for tests
type Fetch = Callable[[str, float], str]
type Sleep = Callable[[float], None]
type Clock = Callable[[], float]


class IpLookupError(DdnsError):
    """The public IP address could not be determined or is not usable."""


@dataclass(frozen=True)
class PublicIps:
    """The addresses needed by the configured records; `None` if no record needs that family."""

    ipv4: IPv4Address | None
    ipv6: IPv6Address | None


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to https URLs, never downgrade to plain http."""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if urlsplit(newurl).scheme != "https":
            raise IpLookupError(f"refusing redirect from {req.full_url} to non-https URL {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler)


def fetch_text(url: str, timeout: float) -> str:
    """GET `url` and return the (small, ASCII) response body."""
    request = urllib.request.Request(  # noqa: S310 - the settings only allow https URLs
        url, headers={"User-Agent": f"dynamic-dns-route53/{__version__}", "Accept": "text/plain"}
    )
    try:
        response = _opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        exc.close()  # an HTTP error carries the open response; release the connection
        raise
    with response:
        body = response.read(_MAX_BODY_BYTES + 1)
    if len(body) > _MAX_BODY_BYTES:
        raise IpLookupError(f"{url} returned more than {_MAX_BODY_BYTES} bytes, expected one IP")
    try:
        return body.decode("ascii")
    except UnicodeDecodeError as exc:
        raise IpLookupError(f"{url} returned non-ASCII content, expected one IP") from exc


def _parse(text: str, version: Literal[4, 6], url: str) -> IPv4Address | IPv6Address:
    value = text.strip()
    try:
        ip = ipaddress.ip_address(value)
    except ValueError as exc:
        raise IpLookupError(f"{url} returned {value[:60]!r}, which is not an IP address") from exc
    if ip.version != version:
        raise IpLookupError(f"{url} returned {ip}, expected an IPv{version} address")
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
        raise IpLookupError(f"{url} returned {ip}, an IPv4-mapped address, expected a real IPv6")
    if not ip.is_global:
        raise IpLookupError(
            f"{url} returned {ip}, which is not a public (globally routable) address "
            "and must not be published in DNS"
        )
    return ip


@overload
def lookup_ip(
    url: str,
    version: Literal[4],
    timeout: float,
    *,
    fetch: Fetch = ...,
    sleep: Sleep = ...,
    clock: Clock = ...,
) -> IPv4Address: ...
@overload
def lookup_ip(
    url: str,
    version: Literal[6],
    timeout: float,
    *,
    fetch: Fetch = ...,
    sleep: Sleep = ...,
    clock: Clock = ...,
) -> IPv6Address: ...
def lookup_ip(
    url: str,
    version: Literal[4, 6],
    timeout: float,
    *,
    fetch: Fetch = fetch_text,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
) -> IPv4Address | IPv6Address:
    """Look up the public IP, retrying network errors with backoff within `timeout` seconds.

    An answer that is not a valid public IP of the right family is not retried: it fails at once.
    """
    deadline = clock() + timeout
    backoff = FIRST_BACKOFF_SECONDS
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            text = fetch(url, max(deadline - clock(), 0.1))
        except (OSError, http.client.HTTPException) as exc:
            error = f"{type(exc).__name__}: {exc}"
            if attempt == MAX_ATTEMPTS or clock() + backoff >= deadline:
                raise IpLookupError(
                    f"IPv{version} lookup at {url} failed after {attempt} attempt(s): {error}"
                ) from exc
            logger.warning(
                "IPv%s lookup failed, retrying",
                version,
                extra={"event": "ip_lookup_retry", "url": url, "attempt": attempt, "error": error},
            )
            sleep(backoff)
            backoff *= 2
            continue
        ip = _parse(text, version, url)
        logger.info(
            "public IPv%s address is %s",
            version,
            ip,
            extra={"event": "public_ip", "ip_version": version, "ip": str(ip), "url": url},
        )
        return ip
    raise AssertionError("unreachable")  # pragma: no cover


def lookup_public_ips(
    config: DnsConfig,
    settings: Settings,
    *,
    fetch: Fetch = fetch_text,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
) -> PublicIps:
    """Look up only the address families the configured records need."""
    types = {record.type for record in config.records}
    timeout = settings.http_timeout
    ipv4 = (
        lookup_ip(str(settings.ipv4_lookup_url), 4, timeout, fetch=fetch, sleep=sleep, clock=clock)
        if "A" in types
        else None
    )
    ipv6 = (
        lookup_ip(str(settings.ipv6_lookup_url), 6, timeout, fetch=fetch, sleep=sleep, clock=clock)
        if "AAAA" in types
        else None
    )
    return PublicIps(ipv4=ipv4, ipv6=ipv6)
