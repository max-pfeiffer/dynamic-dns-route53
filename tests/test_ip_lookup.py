import http.client
import logging
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv6Address
from typing import Any, override

import pytest

from dynamic_dns_route53.ip_lookup import (
    IpLookupError,
    PublicIps,
    _HttpsOnlyRedirectHandler,
    fetch_text,
    lookup_ip,
    lookup_public_ips,
)
from dynamic_dns_route53.models import DnsConfig
from dynamic_dns_route53.settings import Settings
from tests.conftest import config_data

V4_URL = "https://ipv4.example.net"
V6_URL = "https://ipv6.example.net"
PUBLIC_V4 = "1.1.1.1"
PUBLIC_V6 = "2606:4700:4700::1111"


class FakeTime:
    """Deterministic clock; sleep() advances it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeFetch:
    """Returns or raises the scripted results in order and records the calls."""

    def __init__(self, *results: str | BaseException) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url: str, timeout: float) -> str:
        self.calls.append((url, timeout))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def lookup(fetch: FakeFetch, version: Any = 4, timeout: float = 10, time: FakeTime | None = None):
    time = time or FakeTime()
    return lookup_ip(
        V4_URL if version == 4 else V6_URL,
        version,
        timeout,
        fetch=fetch,
        sleep=time.sleep,
        clock=time.clock,
    )


# --- parsing and validation ------------------------------------------------------------------


def test_ipv4_with_trailing_newline() -> None:
    assert lookup(FakeFetch(f"{PUBLIC_V4}\n")) == IPv4Address(PUBLIC_V4)


def test_ipv6_is_normalised() -> None:
    assert lookup(FakeFetch("2606:4700:4700:0:0:0:0:1111"), 6) == IPv6Address(PUBLIC_V6)


@pytest.mark.parametrize(
    ("body", "version", "expected"),
    [
        ("<html>error</html>", 4, "not an IP address"),
        ("", 4, "not an IP address"),
        (PUBLIC_V6, 4, "expected an IPv4 address"),
        (PUBLIC_V4, 6, "expected an IPv6 address"),
        ("192.168.1.10", 4, "not a public"),
        ("10.0.0.1", 4, "not a public"),
        ("100.64.0.1", 4, "not a public"),  # carrier-grade NAT
        ("127.0.0.1", 4, "not a public"),
        ("192.0.2.1", 4, "not a public"),  # documentation range
        ("fd00::1", 6, "not a public"),  # unique local
        ("fe80::1", 6, "not a public"),  # link local
        ("::ffff:1.1.1.1", 6, "IPv4-mapped"),
    ],
)
def test_unusable_answers_fail_without_retry(body: str, version: int, expected: str) -> None:
    fetch = FakeFetch(body)
    with pytest.raises(IpLookupError, match=expected):
        lookup(fetch, version)
    assert len(fetch.calls) == 1


# --- retries ---------------------------------------------------------------------------------


def test_network_error_is_retried(caplog: pytest.LogCaptureFixture) -> None:
    time = FakeTime()
    fetch = FakeFetch(urllib.error.URLError("connection refused"), PUBLIC_V4)
    with caplog.at_level(logging.WARNING):
        assert lookup(fetch, time=time) == IPv4Address(PUBLIC_V4)
    assert len(fetch.calls) == 2
    assert time.sleeps == [0.5]
    assert caplog.records[0].__dict__["event"] == "ip_lookup_retry"


@pytest.mark.parametrize(
    "error",
    [TimeoutError("timed out"), ConnectionResetError(), http.client.IncompleteRead(b"")],
)
def test_transient_errors_are_retried(error: BaseException) -> None:
    assert lookup(FakeFetch(error, PUBLIC_V4)) == IPv4Address(PUBLIC_V4)


def test_gives_up_after_max_attempts() -> None:
    time = FakeTime()
    fetch = FakeFetch(*(TimeoutError("timed out") for _ in range(3)))
    with pytest.raises(IpLookupError, match=r"failed after 3 attempt\(s\): TimeoutError"):
        lookup(fetch, time=time)
    assert time.sleeps == [0.5, 1.0]


def test_gives_up_when_the_timeout_is_used_up() -> None:
    time = FakeTime()
    fetch = FakeFetch(TimeoutError("timed out"), PUBLIC_V4)
    with pytest.raises(IpLookupError, match=r"after 1 attempt\(s\)"):
        lookup(fetch, timeout=0.4, time=time)
    assert time.sleeps == []


def test_fetch_gets_the_remaining_time() -> None:
    time = FakeTime()
    fetch = FakeFetch(TimeoutError(), PUBLIC_V4)
    lookup(fetch, timeout=10, time=time)
    assert [timeout for _, timeout in fetch.calls] == [10, 9.5]


# --- only the needed address families --------------------------------------------------------


def settings() -> Settings:
    return Settings(ipv4_lookup_url=V4_URL, ipv6_lookup_url=V6_URL)


@pytest.mark.parametrize(
    ("records", "responses", "expected_urls", "expected"),
    [
        (
            [{"name": "a.example.com", "type": "A"}],
            [PUBLIC_V4],
            [V4_URL],
            PublicIps(IPv4Address(PUBLIC_V4), None),
        ),
        (
            [{"name": "a.example.com", "type": "AAAA"}],
            [PUBLIC_V6],
            [V6_URL],
            PublicIps(None, IPv6Address(PUBLIC_V6)),
        ),
        (
            [{"name": "a.example.com", "type": "A"}, {"name": "a.example.com", "type": "AAAA"}],
            [PUBLIC_V4, PUBLIC_V6],
            [V4_URL, V6_URL],
            PublicIps(IPv4Address(PUBLIC_V4), IPv6Address(PUBLIC_V6)),
        ),
        (
            [{"name": "w.example.com", "type": "CNAME", "values": ["x.example.net"]}],
            [],
            [],
            PublicIps(None, None),
        ),
    ],
    ids=["a-only", "aaaa-only", "both", "hostname-records-only"],
)
def test_only_needed_families_are_looked_up(
    records: list[dict[str, Any]],
    responses: list[str],
    expected_urls: list[str],
    expected: PublicIps,
) -> None:
    fetch = FakeFetch(*responses)
    config = DnsConfig.model_validate(config_data(*records))
    assert lookup_public_ips(config, settings(), fetch=fetch) == expected
    assert [url.rstrip("/") for url, _ in fetch.calls] == expected_urls


def test_ipv6_failure_fails_even_if_ipv4_worked() -> None:
    fetch = FakeFetch(PUBLIC_V4, "not an ip")
    config = DnsConfig.model_validate(
        config_data(
            {"name": "a.example.com", "type": "A"}, {"name": "b.example.com", "type": "AAAA"}
        )
    )
    with pytest.raises(IpLookupError, match="not an IP address"):
        lookup_public_ips(config, settings(), fetch=fetch)


# --- the real HTTP fetch ---------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        bodies = {"/ip": PUBLIC_V4.encode() + b"\n", "/big": b"1" * 200, "/latin1": b"\xe9"}
        body = bodies.get(self.path)
        self.send_response(200 if body is not None else 500)
        self.end_headers()
        self.wfile.write(body or b"error")

    @override
    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def server_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_fetch_text(server_url: str) -> None:
    assert fetch_text(f"{server_url}/ip", 5).strip() == PUBLIC_V4


def test_fetch_text_rejects_large_responses(server_url: str) -> None:
    with pytest.raises(IpLookupError, match="more than 128 bytes"):
        fetch_text(f"{server_url}/big", 5)


def test_fetch_text_rejects_non_ascii(server_url: str) -> None:
    with pytest.raises(IpLookupError, match="non-ASCII"):
        fetch_text(f"{server_url}/latin1", 5)


def test_fetch_text_raises_retryable_error_on_http_error(server_url: str) -> None:
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        fetch_text(f"{server_url}/missing", 5)
    assert isinstance(exc_info.value, OSError)  # so lookup_ip retries it


def test_redirect_to_http_is_refused() -> None:
    handler = _HttpsOnlyRedirectHandler()
    request = urllib.request.Request("https://ip.example.net")
    with pytest.raises(IpLookupError, match="non-https"):
        handler.redirect_request(request, None, 302, "Found", None, "http://ip.example.net")  # ty: ignore[invalid-argument-type]


def test_redirect_to_https_is_followed() -> None:
    handler = _HttpsOnlyRedirectHandler()
    request = urllib.request.Request("https://ip.example.net")
    new = handler.redirect_request(request, None, 302, "Found", None, "https://other.example.net")  # ty: ignore[invalid-argument-type]
    assert new is not None
    assert new.full_url == "https://other.example.net"
