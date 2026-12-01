"""Shared load balancers: the Ingresses of a cluster that have one each, put together on one that serves them all.

Ingresses share one when the cloud and the load balancer's controller take them together, and every request still gets
the answer it gets today. Today's rules are all that is read, so a host name is taken to lead to one load balancer: the
one whose rules name it, or the one whose rules take any host. A setting a load balancer has once, and that doesn't
decide who reaches its apps, is taken to do for all of them.

What is saved is the hourly fee of each load balancer that goes. The shared one tries more rules on a request than
today's did, and what that adds to its capacity units, at most, is taken off.
"""

import math
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Dict, FrozenSet, Hashable, Iterable, List, Optional, Sequence, Set, Tuple

from zoorik.pricing.balancer_prices import BalancerRate
from zoorik.pricing.machines import HOURS_PER_MONTH
from zoorik.savings import Item, Kind, Place, Saving, counted

ROW = "Shared load balancer (EKS)"
ASSUMPTION = (
    "one set of load balancer settings does for all of them, each host name leads to one load balancer, and you move "
    "its DNS"
)
TODO = (
    "Give the Ingresses of each shared load balancer one group and one set of settings, with a wildcard host, or none, "
    "after the hosts it takes. Then move their DNS names to it."
)
# A rule's host that stands for every host.
ANY_HOST = "*"
WILD = frozenset("*?")
# A load balancer tries 10 rules on a request free of charge; a capacity unit holds 1,000 more a second for an hour.
FREE_RULES = 10
UNIT_RULES = 1000 * 3600
# A load balancer checks its clients' certificates on 2 listeners at most.
CHECKED_LISTENERS = 2
# A security group has 60 inbound rules at most, unless the account's quota was raised: then one of today's may show it.
INBOUND_RULES = 60


@dataclass(frozen=True)
class Listener:
    """One listener of a load balancer."""

    port: int
    # Plain HTTP, the one protocol that is redirected.
    plain: bool
    # What decides who reaches all its rules, so that load balancers which differ in it on a port can't share one.
    settings: Hashable
    # It checks its clients' certificates against a trust store.
    checks_clients: bool
    # How many inbound rules the load balancer's security group has for it, where each load balancer gets its own.
    inbound: int
    certificates: FrozenSet[str]
    # How many rules it has, besides its default one.
    rules: int
    # The hosts it answers, with * and ? as wildcards; ANY_HOST where it answers every host.
    hosts: FrozenSet[str]
    # Those without a wildcard it has a rule for whatever the request: no request for them goes past its rules.
    whole: FrozenSet[str]
    # Where it sends every request; empty when it doesn't.
    redirect: Tuple[str, ...]


@dataclass(frozen=True)
class Balancer:
    """One load balancer, which serves one Ingress."""

    arn: str
    # Its namespace and its name, such as shop/web.
    ingress: str
    place: Place
    # What decides who reaches all its listeners, and what guards them: those which differ in it can't share one.
    settings: Hashable
    listeners: Tuple[Listener, ...]
    target_groups: int
    targets: int
    # The most requests it gets in an hour; None when that isn't known.
    requests: Optional[float]

    @property
    def rules(self) -> int:
        """Count its rules."""
        return sum(listener.rules for listener in self.listeners)


@dataclass(frozen=True)
class Limits:
    """The most one load balancer may have, by the account's quotas in a region."""

    listeners: int
    rules: int
    certificates: int
    target_groups: int
    targets: int


@dataclass(frozen=True)
class RegionBalancers:
    """The load balancers of a region, with its quotas and prices."""

    balancers: Tuple[Balancer, ...]
    limits: Limits
    rate: BalancerRate


@dataclass(frozen=True)
class Shared:
    """The saving, and the ARN of every load balancer in it: the saving counts what becomes of each."""

    savings: Tuple[Saving, ...]
    taken: FrozenSet[str]


@lru_cache(maxsize=1 << 16)
def overlap(one: str, other: str) -> bool:
    """Tell whether a host may fit both, each with * for any characters and ? for one."""
    # At each place of other: whether a host may fit both what is left of other there and what is left of one.
    fit = [not other[place:].strip("*") for place in range(len(other) + 1)]
    for char in reversed(one):
        after, fit = fit, [*fit[:-1], char == "*" and fit[-1]]
        for place in reversed(range(len(other))):
            pair = (char, other[place])
            if "*" in pair:
                fit[place] = after[place] or fit[place + 1]
            else:
                fit[place] = after[place + 1] and (char == other[place] or "?" in pair)
    return fit[0]


def precedes(first: Listener, second: Listener) -> bool:
    """Tell whether every request gets today's answer from both listeners' rules, the first one's before the second's.

    A request for a host of both must be the first's alone: a host it answers whatever the request, and that the second
    doesn't name. A wildcard is never the first's alone, as which of its hosts lead to the second isn't known.
    """
    if first.redirect and first.redirect == second.redirect:
        return True
    wild = [host for host in second.hosts if WILD.intersection(host)]
    return first.hosts.isdisjoint(second.hosts) and not any(
        overlap(host, other)
        for host in first.hosts - first.whole
        for other in (second.hosts if WILD.intersection(host) else wild)
    )


def leads(first: Balancer, second: Balancer) -> bool:
    """Tell whether the first's Ingress may come before the second's in their group, on each port both listen on."""
    ports = {listener.port: listener for listener in second.listeners}
    return all(precedes(listener, ports[listener.port]) for listener in first.listeners if listener.port in ports)


def ordered(balancers: Sequence[Balancer]) -> bool:
    """Tell whether an order of their Ingresses leaves every request today's answer."""
    left = list(balancers)
    while left:
        first = next((one for one in left if all(one is other or leads(one, other) for other in left)), None)
        if first is None:
            return False
        left.remove(first)
    return True


def redirects_agree(listeners: Sequence[Listener]) -> bool:
    """Tell whether plain HTTP keeps its answers: a redirect with no rule of its own takes the whole group's."""
    plain = [listener for listener in listeners if listener.plain]
    return not any(one.redirect and not one.rules for one in plain) or len({one.redirect for one in plain}) == 1


def inbound_rules(listeners: Sequence[Listener]) -> int:
    """Count the inbound rules of a security group for these listeners, each port once."""
    return sum({listener.port: listener.inbound for listener in listeners}.values())


def fits(balancers: Sequence[Balancer], limits: Limits) -> bool:
    """Tell whether one load balancer may serve them all: within the quotas, and each request answered as today."""
    listeners = [listener for balancer in balancers for listener in balancer.listeners]
    ports = {listener.port for listener in listeners}
    # The default certificate is counted too, as another Ingress may list it again.
    certificates = {(listener.port, arn) for listener in listeners for arn in listener.certificates}
    return (
        len({balancer.settings for balancer in balancers}) == 1
        and len({(listener.port, listener.settings) for listener in listeners}) == len(ports)
        and len(ports) <= limits.listeners
        and len({listener.port for listener in listeners if listener.checks_clients}) <= CHECKED_LISTENERS
        and inbound_rules(listeners) <= max(INBOUND_RULES, *(inbound_rules(one.listeners) for one in balancers))
        and len(certificates) <= limits.certificates
        and sum(balancer.rules for balancer in balancers) <= limits.rules
        and sum(balancer.target_groups for balancer in balancers) <= limits.target_groups
        and sum(balancer.targets for balancer in balancers) <= limits.targets
        and redirects_agree(listeners)
        and ordered(balancers)
    )


def more_units(balancers: Sequence[Balancer]) -> float:
    """Give the most capacity units an hour one load balancer uses beyond what they use today.

    A request is tried on no more rules than its listener has, and the others' rules are all it may be tried on beyond
    today's. Connections and bytes add up to no more than today's.
    """
    rules: Dict[int, int] = {}
    for balancer in balancers:
        for listener in balancer.listeners:
            rules[listener.port] = rules.get(listener.port, 0) + listener.rules
    units = 0.0
    for balancer in balancers:
        more = max((rules[one.port] - max(one.rules, FREE_RULES) for one in balancer.listeners), default=0)
        if more > 0:
            if balancer.requests is None:
                return math.inf
            units += balancer.requests * more / UNIT_RULES
    return units


def saved(balancers: Sequence[Balancer], rate: BalancerRate) -> float:
    """Give what one load balancer in their place saves in an hour."""
    return (len(balancers) - 1) * rate.hour - more_units(balancers) * rate.unit


def share(balancers: Sequence[Balancer], limits: Limits, rate: BalancerRate) -> List[Tuple[Balancer, ...]]:
    """Put each load balancer, the one with the most rules first, with the first ones it fits and saves with."""
    shared: List[Tuple[Balancer, ...]] = []
    for balancer in sorted(balancers, key=lambda each: (-each.rules, each.ingress)):
        for index, members in enumerate(shared):
            together = (*members, balancer)
            if saved(together, rate) > saved(members, rate) and fits(together, limits):
                shared[index] = together
                break
        else:
            shared.append((balancer,))
    return [members for members in shared if len(members) > 1]


def items_of(members: Sequence[Balancer], number: int, rate: BalancerRate) -> List[Item]:
    """Give the Ingresses of one shared load balancer, its saving split evenly between them."""
    dollars = saved(members, rate) * HOURS_PER_MONTH / len(members)
    change = f"shared load balancer {number} of its cluster"
    items = []
    for one in members:
        namespace, _, name = one.ingress.partition("/")
        items.append(Item(Kind.WORKLOAD, name, replace(one.place, namespace=namespace), change, dollars))
    return items


def shared_balancers(regions: Iterable[RegionBalancers], unread: Tuple[str, ...]) -> Shared:
    """Count what the Ingresses of each cluster save on shared load balancers; unread says what isn't in it, and why."""
    items: List[Item] = []
    taken: Set[str] = set()
    for region in regions:
        clusters: Dict[str, List[Balancer]] = {}
        for balancer in region.balancers:
            clusters.setdefault(balancer.place.cluster, []).append(balancer)
        for balancers in clusters.values():
            for number, members in enumerate(share(balancers, region.limits, region.rate), 1):
                items += items_of(members, number, region.rate)
                taken.update(member.arn for member in members)
    found = counted(items)
    savings = (Saving(ROW, ASSUMPTION, TODO, found, unread),) if found or unread else ()
    return Shared(savings, frozenset(taken))
