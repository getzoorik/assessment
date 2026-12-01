"""Shared load balancers: which load balancers one can stand in for, and what that saves."""

import unittest
from dataclasses import replace
from typing import List, Sequence, Tuple

from zoorik.kubernetes.balancers import (
    ANY_HOST,
    Balancer,
    Limits,
    Listener,
    RegionBalancers,
    Shared,
    overlap,
    share,
    shared_balancers,
)
from zoorik.pricing.balancer_prices import BalancerRate
from zoorik.savings import Kind, Place

PLACE = Place("aws", "account-one", "us-east-1", "cluster-one")
# AWS's default quotas, and its us-east-1 prices: 0.0225 x 730 = $16.425 a month for a load balancer.
LIMITS = Limits(listeners=50, rules=100, certificates=25, target_groups=100, targets=1000)
RATE = BalancerRate(hour=0.0225, unit=0.008)
TO_HTTPS = ("HTTPS", "443", "#{host}", "/#{path}", "#{query}", "HTTP_301")


def listener(*hosts: str, **changes: object) -> Listener:
    """Make an HTTPS listener on port 443 with a rule for each host, which takes every request for it, and changes."""
    made = Listener(
        port=443,
        plain=False,
        settings="the same",
        checks_clients=False,
        inbound=1,
        certificates=frozenset(),
        rules=len(hosts),
        hosts=frozenset(hosts),
        whole=frozenset(host for host in hosts if "*" not in host),
        redirect=(),
    )
    return replace(made, **changes)  # type: ignore[arg-type]


def plain(*hosts: str, **changes: object) -> Listener:
    """Make a plain HTTP listener on port 80."""
    return listener(*hosts, **{"port": 80, "plain": True, **changes})


def redirects(to: Tuple[str, ...] = TO_HTTPS, rules: int = 0) -> Listener:
    """Make a plain HTTP listener on port 80 that redirects every request."""
    return plain(ANY_HOST, rules=rules, redirect=to)


def balancer(name: str, *listeners: Listener, **changes: object) -> Balancer:
    """Make the load balancer of the Ingress web/name, with no requests, and changes."""
    made = Balancer(
        arn=f"arn-{name}",
        ingress=f"web/{name}",
        place=PLACE,
        settings="the same",
        listeners=listeners,
        target_groups=1,
        targets=1,
        requests=0.0,
    )
    return replace(made, **changes)  # type: ignore[arg-type]


def names(balancers: Sequence[Balancer]) -> List[List[str]]:
    """Put load balancers together, and name the Ingresses of each shared one."""
    return [sorted(one.ingress[len("web/") :] for one in together) for together in share(balancers, LIMITS, RATE)]


def counted(*balancers: Balancer) -> Shared:
    """Count what the load balancers of one region save."""
    return shared_balancers([RegionBalancers(balancers, LIMITS, RATE)], ())


def month(*balancers: Balancer) -> float:
    """Give what load balancers save a month."""
    return sum(item.dollars for saving in counted(*balancers).savings for item in saving.items)


class LimitsTest(unittest.TestCase):
    """The quotas of one load balancer."""

    def several(self, many: int, rules: int = 1, **changes: object) -> List[Balancer]:
        """Make load balancers with changes, each with one host and its rules."""
        listeners = [listener(f"{index}.example.com", rules=rules) for index in range(many)]
        return [balancer(str(index), each, **changes) for index, each in enumerate(listeners)]

    def test_five_become_one(self) -> None:
        """Five with 3 rules and 2 target groups each: 15 rules, 10 groups. Four go: 4 x 0.0225 x 730 = $65.70."""
        self.assertAlmostEqual(month(*self.several(5, rules=3, target_groups=2)), 65.70)

    def test_one_alone_stays(self) -> None:
        """One has nothing to share with."""
        self.assertEqual(names(self.several(1)), [])

    def test_rules(self) -> None:
        """Three with 60 rules stay (60 + 60 = 120, over 100); two with 50 are 100 and become one."""
        self.assertEqual(names(self.several(3, rules=60)), [])
        self.assertEqual(names(self.several(2, rules=50)), [["0", "1"]])

    def test_the_rules_of_every_listener_count(self) -> None:
        """Two with 30 rules on each of two ports have 120."""
        two = [balancer(name, listener(f"{name}.com", rules=30), plain(f"{name}.com", rules=30)) for name in "ab"]
        self.assertEqual(names(two), [])

    def test_the_ones_with_the_most_rules_go_first(self) -> None:
        """60, 50, 40 and 30 rules: 60 with 40, and 50 with 30. In the order of their names, 30 would take the 60."""
        sizes = {"a": 30, "b": 40, "c": 50, "d": 60}
        found = names([balancer(name, listener(f"{name}.com", rules=rules)) for name, rules in sizes.items()])
        self.assertEqual(found, [["b", "d"], ["a", "c"]])

    def test_the_order_they_are_read_in_changes_nothing(self) -> None:
        """Three with a rule each, of which a and b, or b and c, may share: a and b do, however AWS lists them."""
        three = [balancer("a", listener("x.com")), balancer("b", listener("b.com")), balancer("c", listener("x.com"))]
        self.assertEqual((names(three), names(three[::-1])), ([["a", "b"]], [["a", "b"]]))

    def test_certificates(self) -> None:
        """Five with 6 certificates each, 24 on four of them and 30 on five, over 25: four become one, and one stays.

        Three go: 3 x 0.0225 x 730 = $49.275.
        """
        five = [
            balancer(name, listener(f"{name}.com", certificates=frozenset(f"{name}-{index}" for index in range(6))))
            for name in "abcde"
        ]
        self.assertEqual(names(five), [["a", "b", "c", "d"]])
        self.assertAlmostEqual(month(*five), 49.275)

    def test_a_certificate_two_share_counts_once_on_a_port(self) -> None:
        """Two with the same 20 certificates have 20, on one port; on two ports they have 40."""
        same = frozenset(str(index) for index in range(20))
        one, other = listener("a.com", certificates=same), listener("b.com", certificates=same)
        self.assertEqual(names([balancer("a", one), balancer("b", other)]), [["a", "b"]])
        self.assertEqual(names([balancer("a", one), balancer("b", replace(other, port=8443))]), [])

    def test_target_groups(self) -> None:
        """Three with 40 target groups: 80 on two, and 120 on three, over 100. One goes: 0.0225 x 730 = $16.425."""
        three = self.several(3, target_groups=40)
        self.assertEqual(names(three), [["0", "1"]])
        self.assertAlmostEqual(month(*three), 16.425)

    def test_targets(self) -> None:
        """Three with 400 targets: 800 on two, and 1,200 on three, over 1,000."""
        self.assertEqual(names(self.several(3, targets=400)), [["0", "1"]])

    def test_listeners(self) -> None:
        """Two that listen on 26 ports each, none the same, have 52, over 50; 25 each make 50."""
        for many, found in ((26, []), (25, [["a", "b"]])):
            with self.subTest(many):
                low = balancer("a", *(listener("a.com", port=1000 + index) for index in range(many)))
                high = balancer("b", *(listener("b.com", port=2000 + index) for index in range(many)))
                self.assertEqual(names([low, high]), found)

    def test_listeners_that_check_their_clients_certificates(self) -> None:
        """One load balancer checks them on 2 listeners: three ports are one too many, and the same port counts once."""
        three = [
            balancer(name, listener(f"{name}.com", port=port, checks_clients=True))
            for name, port in (("a", 443), ("b", 8443), ("c", 9443), ("d", 443))
        ]
        self.assertEqual(names(three), [["a", "b", "d"]])

    def test_the_inbound_rules_of_the_security_group(self) -> None:
        """Two ports reached from 30 places each need 60 rules, and 31 and 30 are 61; one port needs its 31 once."""
        one, other = listener("a.com", inbound=31), listener("b.com", inbound=31)
        second = listener("b.com", port=8443, inbound=30)
        self.assertEqual(names([balancer("a", replace(one, inbound=30)), balancer("b", second)]), [["a", "b"]])
        self.assertEqual(names([balancer("a", one), balancer("b", second)]), [])
        self.assertEqual(names([balancer("a", one), balancer("b", other)]), [["a", "b"]])

    def test_a_security_group_may_be_as_large_as_one_is_today(self) -> None:
        """One with 70 inbound rules today shows a raised quota: with it, 70 and 0 more are taken, and 71 are not."""
        today = balancer("a", listener("a.com", inbound=70))
        self.assertEqual(names([today, balancer("b", listener("b.com", inbound=70))]), [["a", "b"]])
        self.assertEqual(names([today, balancer("b", listener("b.com", port=8443, inbound=1))]), [])


class SettingsTest(unittest.TestCase):
    """What load balancers that share one must have the same."""

    def test_other_settings_keep_load_balancers_apart(self) -> None:
        """Three with two kinds of settings: the two alike become one."""
        three = [balancer(name, listener(f"{name}.com")) for name in "abc"]
        self.assertEqual(names([three[0], replace(three[1], settings="other"), three[2]]), [["a", "c"]])

    def test_a_port_both_listen_on_has_one_kind_of_settings(self) -> None:
        """Two whose listeners differ on port 443 stay; on two ports they become one."""
        one, other = balancer("a", listener("a.com")), listener("b.com", settings="other")
        self.assertEqual(names([one, balancer("b", other)]), [])
        self.assertEqual(names([one, balancer("b", replace(other, port=8443))]), [["a", "b"]])


class RoutingTest(unittest.TestCase):
    """Every request gets the answer it gets today."""

    def test_each_host_once(self) -> None:
        """Two with a rule for the same host stay: one's rules would take the other's requests."""
        same = [balancer(name, listener("shop.example.com", f"{name}.example.com")) for name in "ab"]
        self.assertEqual(names(same), [])

    def test_the_same_host_on_two_ports(self) -> None:
        """A request comes to one port, so each port's rules are on their own."""
        ports = [balancer("a", listener("a.com")), balancer("b", listener("a.com", port=8443))]
        self.assertEqual(names(ports), [["a", "b"]])

    def test_one_that_takes_any_host(self) -> None:
        """Two that take any host stay apart, each could take the other's requests; a third goes with the first.

        One goes: 0.0225 x 730 = $16.425.
        """
        three = [balancer("a", listener(ANY_HOST)), balancer("b", listener(ANY_HOST)), balancer("c", listener("c.com"))]
        self.assertEqual(names(three), [["a", "c"]])
        self.assertAlmostEqual(month(*three), 16.425)

    def test_a_host_with_a_path_no_rule_takes(self) -> None:
        """Beside one that takes any host, a host needs a rule for every path: else the other would answer the rest."""
        part = balancer("b", listener("b.com", whole=frozenset()))
        self.assertEqual(names([balancer("a", listener(ANY_HOST)), part]), [])
        self.assertEqual(names([balancer("a", listener("a.com")), part]), [["a", "b"]])

    def test_a_wildcard_takes_the_hosts_it_fits(self) -> None:
        """A host goes with another's wildcard that fits it when it has a rule for every path, ahead of the wildcard."""
        wild = balancer("a", listener("*.example.com"))
        for other, found in (
            (listener("shop.example.com"), [["a", "b"]]),
            (listener("shop.example.com", whole=frozenset()), []),
            (listener("shop.example.org", whole=frozenset()), [["a", "b"]]),
            (listener("*.example.com"), []),
            (listener("shop*.com"), []),
            (listener("*.example.org"), [["a", "b"]]),
            (listener(ANY_HOST), []),
        ):
            with self.subTest(other.hosts):
                self.assertEqual(names([wild, balancer("b", other)]), found)

    def test_a_question_mark_takes_the_hosts_it_fits(self) -> None:
        """It stands for one character, so a host of three letters isn't among them."""
        wild = balancer("a", listener("??.com", whole=frozenset()))
        for other, found in (
            (listener("ab.com"), [["a", "b"]]),
            (listener("ab.com", whole=frozenset()), []),
            (listener("abc.com", whole=frozenset()), [["a", "b"]]),
            (listener("a?.com", whole=frozenset()), []),
        ):
            with self.subTest(other.hosts):
                self.assertEqual(names([wild, balancer("b", other)]), found)

    def test_one_that_does_not_listen(self) -> None:
        """It gets no request and costs its fee: 0.0225 x 730 = $16.425."""
        self.assertAlmostEqual(month(balancer("a"), balancer("b", listener("b.com"), requests=None)), 16.425)

    def test_no_order_serves_two_that_must_both_come_first(self) -> None:
        """Each has a host the other's wildcard fits, on one port, or on two: whichever came last would lose it."""
        one = balancer("a", listener("shop.example.com", "*.example.org"))
        self.assertEqual(names([one, balancer("b", listener("shop.example.org", "*.example.com"))]), [])
        crossed = [
            balancer("a", listener(ANY_HOST), plain("a.com")),
            balancer("b", listener("b.com"), plain(ANY_HOST)),
        ]
        self.assertEqual(names(crossed), [])

    def test_no_order_serves_three_in_a_circle(self) -> None:
        """Each must come before the next, on a port of their own: two of them go together, and the third stays."""

        def pair(first: int, last: int) -> Tuple[Listener, Listener]:
            return listener(f"{first}.com", port=first), listener(ANY_HOST, port=last)

        circle = [balancer("a", *pair(1, 3)), balancer("b", *pair(2, 1)), balancer("c", *pair(3, 2))]
        self.assertEqual(names(circle), [["a", "b"]])

    def test_the_one_that_comes_first_may_be_anywhere(self) -> None:
        """The order is the group's own: one that takes any host goes last, however many rules it has."""
        three = [balancer("a", listener(ANY_HOST, rules=9))]
        three += [balancer(name, listener(f"{name}.com")) for name in "bc"]
        self.assertEqual(names(three), [["a", "b", "c"]])

    def test_the_same_redirect_serves_all(self) -> None:
        """Two whose plain HTTP redirects every request to the same place become one, by a rule or with none."""
        two = [
            balancer("a", listener("a.com"), redirects()),
            balancer("b", listener("b.com"), redirects(rules=1)),
        ]
        self.assertEqual(names(two), [["a", "b"]])

    def test_another_redirect_stays_apart(self) -> None:
        """Two that redirect every request to two ports stay, by a rule or with none."""
        other = ("HTTPS", "8443", *TO_HTTPS[2:])
        for rules in (0, 1):
            with self.subTest(rules):
                two = [
                    balancer("a", listener("a.com"), redirects(rules=rules)),
                    balancer("b", listener("b.com"), redirects(other, rules=rules)),
                ]
                self.assertEqual(names(two), [])

    def test_a_redirect_with_no_rule_takes_every_plain_port(self) -> None:
        """The controller then redirects every plain HTTP listener of the group: one that serves apps stays apart."""
        app = balancer("b", listener("b.com"), plain("b.com", port=8080))
        self.assertEqual(names([balancer("a", listener("a.com"), redirects()), app]), [])
        self.assertEqual(names([balancer("a", listener("a.com"), redirects(rules=1)), app]), [["a", "b"]])

    def test_a_redirect_with_no_rule_and_one_with_no_plain_port(self) -> None:
        """One that listens on HTTPS alone has no answer for the redirect to take."""
        two = [balancer("a", listener("a.com"), redirects()), balancer("b", listener("b.com"))]
        self.assertEqual(names(two), [["a", "b"]])


class OverlapTest(unittest.TestCase):
    """Whether a host may fit two patterns."""

    def test_hosts_and_patterns(self) -> None:
        """A * stands for any characters, none too, and a ? for one; patterns are compared both ways round."""
        for one, other, found in (
            ("a.com", "a.com", True),
            ("a.com", "b.com", False),
            ("a.com", "*", True),
            ("a.com", "*.com", True),
            (".com", "*.com", True),
            ("a.com", "a.*.com", False),
            ("a.com", "?.com", True),
            ("ab.com", "?.com", False),
            ("*.a.com", "*.com", True),
            ("*.a.com", "*.b.com", False),
            ("a*.com", "*b.com", True),
            ("a?.com", "?b.com", True),
            ("?.com", "*.org", False),
            ("*?", "a", True),
            ("??", "a", False),
            ("*", "*", True),
        ):
            with self.subTest(one=one, other=other):
                self.assertIs(overlap(one, other), found)
                self.assertIs(overlap(other, one), found)

    def test_the_longest_hosts(self) -> None:
        """A host has up to 128 characters and a rule up to 6 wildcards."""
        self.assertTrue(overlap("a" * 122 + "*" * 6, "*a" * 6 + "a" * 116))
        self.assertFalse(overlap("*a" * 6 + "a" * 115 + "b", "*a" * 6 + "a" * 116))

    def test_a_host_of_any_length(self) -> None:
        """One longer than AWS takes is compared as any other."""
        self.assertTrue(overlap("a" * 5000, "a*"))
        self.assertTrue(overlap("*" * 5000, "a"))
        self.assertFalse(overlap("b", "*" * 5000 + "a"))


class UnitsTest(unittest.TestCase):
    """What the longer list of rules may add to the capacity units is taken off."""

    def one(self, name: str, rules: int, requests: object) -> Balancer:
        """Make a load balancer with a number of rules and of requests an hour."""
        return balancer(name, listener(f"{name}.com", rules=rules), requests=requests)

    def test_rules_beyond_ten(self) -> None:
        """Five with 3 rules and 36,000 requests an hour each: each may be tried on 15 rules, 5 beyond the 10 free ones.

        5 x 36,000 x 5 = 900,000 in an hour, of the 3,600,000 a unit holds: 0.25 units x $0.008 x 730 = $1.46.
        65.70 - 1.46 = $64.24.
        """
        self.assertAlmostEqual(month(*(self.one(name, 3, 36000.0) for name in "abcde")), 64.24)

    def test_only_the_rules_of_the_others_are_new(self) -> None:
        """30 rules and 1, with 36,000 requests an hour each: 31 - 30 = 1 more on the first, 31 - 10 = 21 on the other.

        36,000 x (1 + 21) = 792,000: 0.22 units x $0.008 x 730 = $1.2848. 16.425 - 1.2848 = $15.1402.
        """
        self.assertAlmostEqual(month(self.one("a", 30, 36000.0), self.one("b", 1, 36000.0)), 15.1402)

    def test_the_longest_of_its_lists_counts(self) -> None:
        """Both listen on 80 with 6 rules, and on 443 with 8: 16 - 10 = 6 more at most, for 36,000 requests an hour.

        2 x 36,000 x 6 = 432,000: 0.12 units x $0.008 x 730 = $0.7008. 16.425 - 0.7008 = $15.7242.
        """
        two = [
            balancer(name, plain(f"{name}.com", rules=6), listener(f"{name}.com", rules=8), requests=36000.0)
            for name in "ab"
        ]
        self.assertAlmostEqual(month(*two), 15.7242)

    def test_it_stays_when_that_costs_more_than_its_fee(self) -> None:
        """30 rules and 360,000 requests an hour each: 2 x 360,000 x 30 = 21.6 million, 6 units, $0.048 an hour.

        The fee is $0.0225 an hour.
        """
        self.assertEqual(names([self.one("a", 30, 360000.0), self.one("b", 30, 360000.0)]), [])

    def test_requests_that_are_not_known(self) -> None:
        """5 rules and 5 are 10, tried free of charge; 6 and 5 are one more, for requests nobody counted."""
        self.assertEqual(names([self.one("a", 5, None), self.one("b", 5, 36000.0)]), [["a", "b"]])
        self.assertEqual(names([self.one("a", 6, None), self.one("b", 5, 36000.0)]), [])


class SavingTest(unittest.TestCase):
    """The row."""

    def test_each_ingress_is_named_with_its_shared_load_balancer(self) -> None:
        """Two pairs, apart by their settings: each saves 0.0225 x 730 = $16.425, $8.2125 for each of its two.

        The row is 2 x 16.425 = $32.85, $33.
        """
        four = [balancer(name, listener(f"{name}.com"), settings=name in "ab") for name in "abcd"]
        (saving,) = counted(*four).savings
        self.assertEqual(saving.row, "Shared load balancer (EKS)")
        self.assertEqual(
            saving.assumption,
            "one set of load balancer settings does for all of them, each host name leads to one load balancer, and "
            "you move its DNS",
        )
        self.assertEqual(
            saving.todo,
            "Give the Ingresses of each shared load balancer one group and one set of settings, with a wildcard host, "
            "or none, after the hosts it takes. Then move their DNS names to it.",
        )
        one, two = (f"shared load balancer {number} of its cluster" for number in (1, 2))
        web = replace(PLACE, namespace="web")
        self.assertEqual(
            [(item.kind, item.name, item.place, item.change) for item in saving.items],
            [
                (Kind.WORKLOAD, "a", web, one),
                (Kind.WORKLOAD, "b", web, one),
                (Kind.WORKLOAD, "c", web, two),
                (Kind.WORKLOAD, "d", web, two),
            ],
        )
        self.assertEqual([round(item.dollars, 4) for item in saving.items], [8.2125] * 4)
        self.assertEqual(saving.month, 33)

    def test_the_largest_saving_comes_first(self) -> None:
        """A pair saves 16.425 / 2 = $8.2125 an Ingress, and three 2 x 16.425 / 3 = $10.95."""
        five = [balancer(name, listener(f"{name}.com"), settings=name in "ab") for name in "abcde"]
        (saving,) = counted(*five).savings
        self.assertEqual([item.name for item in saving.items], ["c", "d", "e", "a", "b"])

    def test_every_load_balancer_of_the_row_is_taken(self) -> None:
        """The one that stays too: another row that counted it as unused would save the one that is left."""
        three = [balancer("a", listener("a.com")), balancer("b", listener("b.com")), balancer("c", listener("a.com"))]
        self.assertEqual(counted(*three).taken, frozenset(("arn-a", "arn-b")))

    def test_each_cluster_shares_its_own(self) -> None:
        """Two in two clusters stay, and each cluster's shared load balancers are numbered from 1."""
        other = replace(PLACE, cluster="cluster-two")
        four = [
            balancer(name, listener(f"{name}.com"), place=place)
            for name, place in (("a", PLACE), ("b", other), ("c", PLACE), ("d", other))
        ]
        self.assertEqual(counted(*four[:2]).savings, ())
        (saving,) = counted(*four).savings
        first = "shared load balancer 1 of its cluster"
        self.assertEqual(
            {(item.name, item.place.cluster, item.change) for item in saving.items},
            {(one.ingress[len("web/") :], one.place.cluster, first) for one in four},
        )

    def test_each_region_has_its_quotas_and_prices(self) -> None:
        """One region's fee is $0.10 an hour: $73 a month. One takes 1 rule a load balancer, so its two stay.

        In the third, two with 6 rules and 3,600,000 requests an hour each are tried on 2 more, 4 units of $0.008:
        (0.10 - 0.032) x 730 = $49.64. At the first one's prices they would stay: 4 x 0.03 = $0.12 is over the fee.
        """
        two = tuple(balancer(name, listener(f"{name}.com")) for name in "ab")
        busy = tuple(balancer(name, listener(f"{name}.com", rules=6), requests=3600000.0) for name in "cd")
        regions = [
            RegionBalancers(two, LIMITS, BalancerRate(hour=0.10, unit=0.03)),
            RegionBalancers(two, replace(LIMITS, rules=1), RATE),
            RegionBalancers(busy, LIMITS, BalancerRate(hour=0.10, unit=0.008)),
        ]
        (saving,) = shared_balancers(regions, ()).savings
        self.assertEqual(
            [(item.name, round(item.dollars, 4)) for item in saving.items],
            [("a", 36.5), ("b", 36.5), ("c", 24.82), ("d", 24.82)],
        )
        self.assertEqual(saving.month, 123)

    def test_what_was_not_read_is_named_with_nothing_to_save_too(self) -> None:
        """The row then has no items, and says what isn't in it; with neither there is no row."""
        (saving,) = shared_balancers([], ("load balancers in us-east-1: access denied",)).savings
        self.assertEqual((saving.items, saving.unread), ((), ("load balancers in us-east-1: access denied",)))
        self.assertEqual(shared_balancers([], ()), Shared((), frozenset()))
