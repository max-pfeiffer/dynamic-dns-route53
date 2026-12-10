from collections.abc import Callable

import dns.exception
import dns.flags
import dns.message
import dns.rcode
import dns.resolver
import dns.rrset
import pytest

from dynamic_dns_route53.desired import DesiredRecord, Lookup
from dynamic_dns_route53.dns_check import (
    Action,
    DnsCheckError,
    Nameserver,
    check_records,
    discover_nameservers,
    wait_until_served,
)

NS1 = Nameserver("ns-1.awsdns-01.com", ("192.0.2.1",))
NS2 = Nameserver("ns-2.awsdns-02.net", ("192.0.2.2",))
NAMESERVERS = [NS1, NS2]

HOME_A = DesiredRecord("home.example.com", "A", 60, frozenset({"1.1.1.1"}))
MX = DesiredRecord(
    "example.com", "MX", 300, frozenset({"10 mx1.example.net.", "20 mx2.example.net."})
)
DELEGATION = DesiredRecord(
    "lab.example.com",
    "NS",
    300,
    frozenset({"ns1.lab.example.com.", "ns.x.net."}),
    Lookup.DELEGATION,
    "lab.example.com",
)
GLUE = DesiredRecord(
    "ns1.lab.example.com", "A", 300, frozenset({"1.1.1.1"}), Lookup.GLUE, "lab.example.com"
)


def rrset(name: str, rdtype: str, ttl: int, *values: str) -> dns.rrset.RRset:
    return dns.rrset.from_text(name, ttl, "IN", rdtype, *values)


type Responder = Callable[[dns.message.Message, str], dns.message.Message | BaseException]


def answer(
    *rrsets: dns.rrset.RRset,
    aa: bool = True,
    rcode: dns.rcode.Rcode = dns.rcode.NOERROR,
    authority: tuple[dns.rrset.RRset, ...] = (),
    additional: tuple[dns.rrset.RRset, ...] = (),
) -> Responder:
    def respond(query: dns.message.Message, address: str) -> dns.message.Message:
        response = dns.message.make_response(query)
        if aa:
            response.flags |= dns.flags.AA
        response.set_rcode(rcode)
        response.answer = list(rrsets)
        response.authority = list(authority)
        response.additional = list(additional)
        return response

    return respond


class FakeDns:
    """Plays the authoritative nameservers; responders per server address, last one repeats."""

    def __init__(self, **by_address: Responder | list[Responder]) -> None:
        self.by_address = {
            address.replace("_", "."): v if isinstance(v, list) else [v]
            for address, v in by_address.items()
        }
        self.queries: list[tuple[str, dns.message.Message]] = []

    def __call__(
        self, query: dns.message.Message, address: str, timeout: float
    ) -> dns.message.Message:
        self.queries.append((address, query))
        responders = self.by_address[address]
        result = (responders.pop(0) if len(responders) > 1 else responders[0])(query, address)
        if isinstance(result, BaseException):
            raise result
        return result


def failing(exc: BaseException) -> Responder:
    return lambda query, address: exc


def both(responder: Responder) -> FakeDns:
    return FakeDns(**{"192_0_2_1": responder, "192_0_2_2": responder})


def check_one(record: DesiredRecord, fake: FakeDns) -> Action:
    (result,) = check_records([record], NAMESERVERS, 5, send=fake)
    return result.action


# --- nameserver discovery --------------------------------------------------------------------


def resolver(table: dict[tuple[str, str], list[str] | BaseException]):
    def resolve(name: str, rdtype: str, timeout: float) -> list[str]:
        result = table[(name, rdtype)]
        if isinstance(result, BaseException):
            raise result
        return result

    return resolve


def test_discover_route53_nameservers() -> None:
    resolve = resolver(
        {
            ("example.com", "NS"): [
                "NS-2.awsdns-02.net.",
                "ns-1.awsdns-01.com.",
                "ns-3.awsdns-03.org.",
                "ns-4.awsdns-04.co.uk.",
            ],
            ("ns-1.awsdns-01.com", "A"): ["192.0.2.1"],
            ("ns-2.awsdns-02.net", "A"): ["192.0.2.2"],
            ("ns-3.awsdns-03.org", "A"): ["192.0.2.3"],
            ("ns-4.awsdns-04.co.uk", "A"): ["192.0.2.4"],
        }
    )
    nameservers = discover_nameservers("example.com", 5, resolve=resolve)
    assert [ns.name for ns in nameservers] == [
        "ns-1.awsdns-01.com",
        "ns-2.awsdns-02.net",
        "ns-3.awsdns-03.org",
        "ns-4.awsdns-04.co.uk",
    ]
    assert nameservers[0].addresses == ("192.0.2.1",)


def test_domain_not_delegated_to_route53() -> None:
    resolve = resolver({("example.com", "NS"): ["ns1.other-dns.net.", "ns-1.awsdns-01.com."]})
    with pytest.raises(DnsCheckError, match=r"not delegated to Route53.*ns1.other-dns.net"):
        discover_nameservers("example.com", 5, resolve=resolve)


@pytest.mark.parametrize(
    "error", [dns.resolver.NXDOMAIN(), dns.resolver.NoAnswer(), dns.exception.Timeout()]
)
def test_nameserver_lookup_fails(error: BaseException) -> None:
    resolve = resolver({("example.com", "NS"): error})
    with pytest.raises(DnsCheckError, match=r"cannot look up the nameservers"):
        discover_nameservers("example.com", 5, resolve=resolve)


def test_nameserver_address_lookup_fails() -> None:
    resolve = resolver(
        {
            ("example.com", "NS"): ["ns-1.awsdns-01.com."],
            ("ns-1.awsdns-01.com", "A"): dns.exception.Timeout(),
        }
    )
    with pytest.raises(DnsCheckError, match=r"cannot resolve the nameserver ns-1.awsdns-01.com"):
        discover_nameservers("example.com", 5, resolve=resolve)


# --- comparing answers -----------------------------------------------------------------------


def test_matching_record_is_unchanged() -> None:
    assert (
        check_one(HOME_A, both(answer(rrset("home.example.com.", "A", 60, "1.1.1.1"))))
        is Action.UNCHANGED
    )


@pytest.mark.parametrize(
    ("responder", "expected"),
    [
        (answer(rcode=dns.rcode.NXDOMAIN), Action.CREATE),
        (answer(), Action.CREATE),  # NODATA
        (answer(rrset("home.example.com.", "A", 60, "8.8.8.8")), Action.UPDATE),
        (answer(rrset("home.example.com.", "A", 300, "1.1.1.1")), Action.UPDATE),  # TTL
        (answer(rrset("home.example.com.", "A", 60, "1.1.1.1", "8.8.8.8")), Action.UPDATE),
        (answer(rrset("other.example.com.", "A", 60, "1.1.1.1")), Action.CREATE),  # other name
    ],
    ids=["nxdomain", "nodata", "ip-changed", "ttl-changed", "multiple-ips", "other-owner-name"],
)
def test_mismatches(responder: Responder, expected: Action) -> None:
    assert check_one(HOME_A, both(responder)) is expected


def test_order_case_and_trailing_dot_do_not_matter() -> None:
    responder = answer(
        rrset("Example.COM.", "MX", 300, "20 MX2.example.net.", "10 mx1.Example.net.")
    )
    assert check_one(MX, both(responder)) is Action.UNCHANGED


def test_ipv6_notation_does_not_matter() -> None:
    record = DesiredRecord("v.example.com", "AAAA", 300, frozenset({"2606:4700:4700::1111"}))
    responder = answer(rrset("v.example.com.", "AAAA", 300, "2606:4700:4700:0:0:0:0:1111"))
    assert check_one(record, both(responder)) is Action.UNCHANGED


def test_wildcard_is_queried_literally() -> None:
    record = DesiredRecord("*.home.example.com", "A", 60, frozenset({"1.1.1.1"}))
    fake = both(answer(rrset("*.home.example.com.", "A", 60, "1.1.1.1")))
    assert check_one(record, fake) is Action.UNCHANGED
    assert str(fake.queries[0][1].question[0].name) == "*.home.example.com."


def test_query_asks_without_recursion() -> None:
    fake = both(answer(rrset("home.example.com.", "A", 60, "1.1.1.1")))
    check_one(HOME_A, fake)
    query = fake.queries[0][1]
    assert not query.flags & dns.flags.RD
    assert query.edns == 0


# --- conflicts and unreliable answers --------------------------------------------------------


def test_cname_at_configured_name_is_a_conflict() -> None:
    # Route53 answers an A query at a CNAME with the CNAME plus the chased target
    responder = answer(
        rrset("home.example.com.", "CNAME", 300, "target.example.com."),
        rrset("target.example.com.", "A", 60, "1.1.1.1"),
    )
    with pytest.raises(
        DnsCheckError, match=r"conflict.*home.example.com/A: the name holds a CNAME"
    ):
        check_records([HOME_A], NAMESERVERS, 5, send=both(responder))


def test_all_conflicts_are_reported_together() -> None:
    other = DesiredRecord("other.example.com", "AAAA", 60, frozenset({"2606:4700:4700::1111"}))

    def respond(query: dns.message.Message, address: str) -> dns.message.Message | BaseException:
        name = query.question[0].name.to_text()
        return answer(rrset(name, "CNAME", 300, "t.example.net."))(query, address)

    with pytest.raises(DnsCheckError, match=r"2 conflict\(s\)") as exc_info:
        check_records([HOME_A, other], NAMESERVERS, 5, send=both(respond))
    assert "home.example.com/A" in str(exc_info.value)
    assert "other.example.com/AAAA" in str(exc_info.value)


def test_non_authoritative_answer_fails() -> None:
    responder = answer(
        aa=False, authority=(rrset("sub.example.com.", "NS", 300, "ns.elsewhere.net."),)
    )
    with pytest.raises(
        DnsCheckError, match=r"non-authoritative answer.*referral to sub.example.com"
    ):
        check_one(HOME_A, both(responder))


@pytest.mark.parametrize(
    "first",
    [
        failing(dns.exception.Timeout()),
        failing(OSError("network unreachable")),
        answer(rcode=dns.rcode.SERVFAIL),
        answer(rcode=dns.rcode.REFUSED),
    ],
    ids=["timeout", "oserror", "servfail", "refused"],
)
def test_next_nameserver_is_tried(first: Responder) -> None:
    fake = FakeDns(
        **{"192_0_2_1": first, "192_0_2_2": answer(rrset("home.example.com.", "A", 60, "1.1.1.1"))}
    )
    assert check_one(HOME_A, fake) is Action.UNCHANGED
    assert [address for address, _ in fake.queries] == ["192.0.2.1", "192.0.2.2"]


def test_unreachable_nameserver_is_asked_last_for_the_following_records() -> None:
    fake = FakeDns(
        **{
            "192_0_2_1": failing(dns.exception.Timeout()),
            "192_0_2_2": answer(rrset("home.example.com.", "A", 60, "1.1.1.1")),
        }
    )
    check_records([HOME_A, HOME_A, HOME_A], NAMESERVERS, 5, send=fake)
    # one timeout per run, not one per record
    assert [address for address, _ in fake.queries] == ["192.0.2.1"] + ["192.0.2.2"] * 3


def test_all_nameservers_failing_is_an_error_not_a_missing_record() -> None:
    fake = FakeDns(
        **{
            "192_0_2_1": failing(dns.exception.Timeout()),
            "192_0_2_2": answer(rcode=dns.rcode.SERVFAIL),
        }
    )
    with pytest.raises(DnsCheckError, match=r"no authoritative nameserver answered.*SERVFAIL"):
        check_one(HOME_A, fake)


# --- delegations and glue --------------------------------------------------------------------


def referral(
    *ns_values: str,
    delegation: str = "lab.example.com.",
    ttl: int = 300,
    additional: tuple[dns.rrset.RRset, ...] = (),
) -> Responder:
    return answer(
        aa=False,
        authority=(rrset(delegation, "NS", ttl, *ns_values),),
        additional=additional,
    )


def test_delegation_is_read_from_the_referral() -> None:
    fake = both(referral("ns1.lab.example.com.", "ns.x.net."))
    assert check_one(DELEGATION, fake) is Action.UNCHANGED


def test_delegation_with_other_nameservers_is_updated() -> None:
    assert check_one(DELEGATION, both(referral("ns.y.net."))) is Action.UPDATE


def test_missing_delegation_is_created() -> None:
    assert check_one(DELEGATION, both(answer(rcode=dns.rcode.NXDOMAIN))) is Action.CREATE


def test_referral_to_another_delegation_fails() -> None:
    with pytest.raises(DnsCheckError, match=r"refers to the delegation example.org"):
        check_one(DELEGATION, both(referral("ns.y.net.", delegation="example.org.")))


def test_glue_is_read_from_the_additional_section() -> None:
    responder = referral(
        "ns1.lab.example.com.",
        "ns.x.net.",
        additional=(rrset("ns1.lab.example.com.", "A", 300, "1.1.1.1"),),
    )
    assert check_one(GLUE, both(responder)) is Action.UNCHANGED


def test_missing_glue_is_created() -> None:
    assert check_one(GLUE, both(referral("ns.x.net."))) is Action.CREATE


def test_glue_with_old_ip_is_updated() -> None:
    responder = referral(
        "ns1.lab.example.com.", additional=(rrset("ns1.lab.example.com.", "A", 300, "8.8.8.8"),)
    )
    assert check_one(GLUE, both(responder)) is Action.UPDATE


# --- verifying a change ----------------------------------------------------------------------


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


NEW = answer(rrset("home.example.com.", "A", 60, "1.1.1.1"))
OLD = answer(rrset("home.example.com.", "A", 60, "8.8.8.8"))


def wait(fake: FakeDns, time: FakeTime, change_timeout: float = 180) -> None:
    wait_until_served(
        [HOME_A], NAMESERVERS, 5, change_timeout, send=fake, sleep=time.sleep, clock=time.clock
    )


def test_change_already_served_everywhere() -> None:
    time = FakeTime()
    fake = both(NEW)
    wait(fake, time)
    assert time.sleeps == []
    assert sorted(address for address, _ in fake.queries) == ["192.0.2.1", "192.0.2.2"]


def test_waits_for_the_slow_nameserver() -> None:
    time = FakeTime()
    fake = FakeDns(**{"192_0_2_1": NEW, "192_0_2_2": [OLD, failing(dns.exception.Timeout()), NEW]})
    wait(fake, time)
    assert time.sleeps == [5.0, 5.0]
    # the nameserver that was already done is not asked again
    assert [address for address, _ in fake.queries].count("192.0.2.1") == 1


def test_gives_up_after_the_change_timeout() -> None:
    time = FakeTime()
    fake = FakeDns(**{"192_0_2_1": NEW, "192_0_2_2": OLD})
    with pytest.raises(
        DnsCheckError,
        match=r"within 12 s: home.example.com/A on ns-2.awsdns-02.net: "
        r"serves 8.8.8.8 \(TTL 60\), expected 1.1.1.1 \(TTL 60\)$",
    ):
        wait(fake, time, change_timeout=12)
    assert time.sleeps == [5.0, 5.0]


def test_timeout_names_the_last_error_of_each_pending_record() -> None:
    time = FakeTime()
    fake = FakeDns(**{"192_0_2_1": NEW, "192_0_2_2": answer(aa=False)})
    with pytest.raises(
        DnsCheckError, match=r"on ns-2.awsdns-02.net: non-authoritative answer from ns-2"
    ):
        wait(fake, time, change_timeout=12)


def test_timeout_says_when_the_record_does_not_exist_yet() -> None:
    time = FakeTime()
    fake = FakeDns(**{"192_0_2_1": NEW, "192_0_2_2": answer(rcode=dns.rcode.NXDOMAIN)})
    with pytest.raises(DnsCheckError, match=r"does not exist yet, expected 1.1.1.1 \(TTL 60\)"):
        wait(fake, time, change_timeout=12)


def test_unreachable_nameserver_is_asked_once_per_round() -> None:
    time = FakeTime()
    fake = FakeDns(**{"192_0_2_1": NEW, "192_0_2_2": failing(dns.exception.Timeout())})
    other = DesiredRecord("vpn.example.com", "A", 60, frozenset({"1.1.1.1"}))
    with pytest.raises(DnsCheckError) as exc_info:
        wait_until_served(
            [HOME_A, other], NAMESERVERS, 5, 12, send=fake, sleep=time.sleep, clock=time.clock
        )
    rounds = len(time.sleeps) + 1
    assert [address for address, _ in fake.queries].count("192.0.2.2") == rounds
    message = str(exc_info.value)
    assert "home.example.com/A on ns-2.awsdns-02.net: no authoritative nameserver" in message
    assert "vpn.example.com/A on ns-2.awsdns-02.net: no authoritative nameserver" in message
    assert "Timeout" in message


def test_queries_never_wait_beyond_the_change_timeout() -> None:
    time = FakeTime()
    timeouts: list[float] = []

    def hanging(query: dns.message.Message, address: str, timeout: float) -> dns.message.Message:
        timeouts.append(timeout)
        time.now += timeout
        raise dns.exception.Timeout

    with pytest.raises(DnsCheckError, match="within 12 s"):
        wait_until_served([HOME_A], [NS1], 5, 12, send=hanging, sleep=time.sleep, clock=time.clock)
    # round 1 at t=0 (5 s), sleep to t=10, round 2 gets only the 2 s left
    assert timeouts == [5, 2]
    assert time.now == 12
