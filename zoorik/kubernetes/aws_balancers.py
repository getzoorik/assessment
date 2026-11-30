"""AWS's load balancers that each serve one Ingress of an EKS cluster, read for a shared one in their place.

The AWS Load Balancer Controller makes them, Application Load Balancers, and tags each with its cluster and with what it
serves: an Ingress, as its namespace and name with a slash between them, or a group of Ingresses, whose name has no
slash and whose load balancer is shared already. EKS Auto Mode writes neither tag, so its load balancers aren't counted.

What the Ingresses of a group have once is in the settings: the controller refuses a group whose Ingresses say different
things, and where one says nothing it gets what the others say, which would change its app's traffic. A load balancer is
read in full only when another one of its cluster may share with it.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, FrozenSet, Hashable, Iterable, List, Mapping, Sequence, Tuple

from zoorik.cloud.aws import (
    AppBalancer,
    AppListener,
    AwsCli,
    ListenerAction,
    ListenerRule,
    RuleCondition,
    SecurityGroup,
)
from zoorik.cloud.cli import Window, utc_text
from zoorik.console import Progress
from zoorik.errors import AssessmentError, UnexpectedResponse
from zoorik.format import count
from zoorik.kubernetes.balancers import (
    ANY_HOST,
    INBOUND_RULES,
    WILD,
    Balancer,
    Limits,
    Listener,
    RegionBalancers,
    Shared,
    shared_balancers,
)
from zoorik.pricing.balancer_prices import BalancerPrices, BalancerRate
from zoorik.savings import Place
from zoorik.system.workers import parallel

# The controller's tags: the cluster of all it makes, and what each thing it makes is for.
CLUSTER_TAG = "elbv2.k8s.aws/cluster"
STACK_TAG = "ingress.k8s.aws/stack"
# An impaired load balancer serves too, with no room to grow.
SERVING = ("active", "active_impaired")
# The attributes that change nothing for an app.
OTHER_ATTRIBUTES = frozenset(("deletion_protection.enabled",))
# The controller's answer to a request that none of an Ingress's rules takes.
NOT_FOUND = (ListenerAction("fixed-response", ("404", "")),)
HOSTS = "host-header"
PATHS = "path-pattern"
ANY_PATH = frozenset(("/*", "*"))
TCP = ("tcp", "6", "-1")
PREFIX_LIST = "pl-"
REQUEST_DAYS = 14
REQUEST_HOURS = REQUEST_DAYS * 24


@dataclass(frozen=True)
class RegionReads:
    """What one region's reads give each of its load balancers."""

    # Each load balancer's target groups, by its ARN.
    target_groups: Mapping[str, Tuple[str, ...]]
    # By their id.
    security_groups: Mapping[str, SecurityGroup]
    # The most requests over the days counted, by ARN, of the load balancers that were there all those days.
    requests: Mapping[str, float]
    limits: Limits
    rate: BalancerRate


@dataclass(frozen=True)
class Candidate:
    """A load balancer of one Ingress that may share with another one of its cluster."""

    record: AppBalancer
    ingress: str
    place: Place
    reads: RegionReads


@dataclass(frozen=True)
class RegionCandidates:
    """A region's load balancers to read in full, and why each one that can't be read isn't among them."""

    candidates: Tuple[Candidate, ...]
    unreadable: Tuple[str, ...]


class AwsBalancers:
    """The load balancers of EKS clusters."""

    def __init__(self, aws: AwsCli, prices: BalancerPrices, now: datetime) -> None:
        """Read through aws, price with prices, and count the requests of the last whole days before now."""
        self._aws = aws
        self._prices = prices
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        self._window = Window(today - timedelta(days=REQUEST_DAYS), today)

    def shared(self, clusters: Iterable[Place], progress: Progress) -> Shared:
        """Count the shared load balancers of some EKS clusters, and name the regions and load balancers not read."""
        regions: Dict[str, Dict[str, Place]] = {}
        for place in clusters:
            regions.setdefault(place.region, {})[place.cluster] = place
        candidates: List[Candidate] = []
        unread: List[str] = []
        failed: List[Tuple[str, str]] = []
        for region, found in zip(regions, parallel(self._region, list(regions.items()), progress)):
            if isinstance(found, AssessmentError):
                unread.append(f"load balancers in {region}: {found}")
                continue
            candidates += found.candidates
            failed += ((region, reason) for reason in found.unreadable)
        read: Dict[str, List[Balancer]] = {}
        for candidate, balancer in zip(candidates, parallel(self._balancer, candidates, progress)):
            if isinstance(balancer, AssessmentError):
                failed.append((candidate.place.region, str(balancer)))
            else:
                read.setdefault(candidate.place.region, []).append(balancer)
        reads = {candidate.place.region: candidate.reads for candidate in candidates}
        for (region, reason), many in Counter(failed).items():
            unread.append(f"{count(many, 'load balancer')} in {region}: {reason}")
        return shared_balancers(
            [RegionBalancers(tuple(found), reads[region].limits, reads[region].rate) for region, found in read.items()],
            tuple(unread),
        )

    def _region(self, item: Tuple[str, Mapping[str, Place]]) -> RegionCandidates:
        """Find the load balancers of a region's clusters, by cluster name, that may share with another one."""
        region, clusters = item
        listing = self._aws.app_balancers(region)
        serving = [balancer for balancer in listing.read if balancer.state in SERVING]
        tags = self._aws.balancer_tags(region, [balancer.arn for balancer in serving])
        unreadable = [row.reason for row in listing.unreadable]
        alike: Dict[Hashable, List[Tuple[AppBalancer, str, Place]]] = {}
        for balancer in serving:
            own = tags.get(balancer.arn)
            if own is None:
                unreadable.append("its tags can't be read")
                continue
            cluster, ingress = own.get(CLUSTER_TAG, ""), own.get(STACK_TAG, "")
            if cluster in clusters and "/" in ingress:
                alike.setdefault((cluster, placing(balancer)), []).append((balancer, ingress, clusters[cluster]))
        found = [each for group in alike.values() if len(group) > 1 for each in group]
        if not found:
            return RegionCandidates((), tuple(unreadable))
        reads = self._reads(region, [balancer for balancer, _, _ in found])
        return RegionCandidates(tuple(Candidate(*each, reads) for each in found), tuple(unreadable))

    def _reads(self, region: str, balancers: Sequence[AppBalancer]) -> RegionReads:
        """Read what a region's load balancers are worked out with."""
        there = [balancer.arn for balancer in balancers if balancer.created < utc_text(self._window.start)]
        return RegionReads(
            target_groups=self._aws.balancer_target_groups(region),
            security_groups=self._aws.security_groups(region),
            requests=self._aws.balancer_requests(region, there, self._window),
            limits=limits_of(self._aws.balancer_limits(region)),
            rate=self._prices.rate(region),
        )

    def _balancer(self, candidate: Candidate) -> Balancer:
        """Read one load balancer in full."""
        record, reads, region = candidate.record, candidate.reads, candidate.place.region
        if not record.security_groups <= set(reads.security_groups):
            raise UnexpectedResponse("its security groups can't be read")
        groups = {group: reads.security_groups[group] for group in record.security_groups}
        attributes = self._aws.balancer_attributes(region, record.arn)
        target_groups = reads.target_groups.get(record.arn, ())
        requests = reads.requests.get(record.arn)
        return Balancer(
            arn=record.arn,
            ingress=candidate.ingress,
            place=candidate.place,
            settings=(
                placing(record),
                # The security groups the controller makes for an Ingress are its own; what they let in is compared.
                frozenset(name for name, group in groups.items() if CLUSTER_TAG not in group.tags),
                frozenset((key, value) for key, value in attributes if key not in OTHER_ATTRIBUTES),
                self._aws.balancer_firewall(region, record.arn),
            ),
            listeners=tuple(
                self._listener(region, listener, groups.values())
                for listener in self._aws.app_listeners(region, record.arn)
            ),
            target_groups=len(target_groups),
            targets=sum(self._aws.target_count(region, group) for group in target_groups),
            requests=None if requests is None else requests / REQUEST_HOURS,
        )

    def _listener(self, region: str, record: AppListener, groups: Iterable[SecurityGroup]) -> Listener:
        """Read one listener of a load balancer behind some security groups."""
        rules = self._aws.listener_rules(region, record.arn)
        plain = record.protocol == "HTTP"
        attributes = self._aws.listener_attributes(region, record.arn)
        own = let_in([group for group in groups if CLUSTER_TAG in group.tags], record.port)
        return Listener(
            port=record.port,
            plain=plain,
            settings=(record.protocol, record.tls_policy, record.client_tls, attributes, let_in(groups, record.port)),
            checks_clients="verify" in record.client_tls,
            # A prefix list counts for all the rules it may hold, which can be as many as a security group takes.
            inbound=sum(INBOUND_RULES if source.startswith(PREFIX_LIST) else 1 for source in own),
            certificates=frozenset() if plain else self._aws.listener_certificates(region, record.arn),
            rules=len(rules),
            hosts=frozenset(() if record.default == NOT_FOUND else (ANY_HOST,)).union(*map(hosts_of, rules)),
            whole=frozenset(
                host for rule in rules if takes_all(rule) for host in hosts_of(rule) if not WILD.intersection(host)
            ),
            redirect=redirect_of(record, rules),
        )


def placing(balancer: AppBalancer) -> Hashable:
    """Give where a load balancer is, and who can reach it: what load balancers that share have the same."""
    return balancer.scheme, balancer.vpc, balancer.addresses, balancer.subnets, balancer.pools


def limits_of(quotas: Mapping[str, int]) -> Limits:
    """Give the most one Application Load Balancer may have, by the account's quotas."""
    names = [
        f"{what}-per-application-load-balancer"
        for what in ("listeners", "rules", "certificates", "target-groups", "targets")
    ]
    for name in names:
        if name not in quotas:
            raise UnexpectedResponse(f"unexpected answer: aws elbv2 describe-account-limits gives no {name}")
    return Limits(*(quotas[name] for name in names))


def let_in(groups: Iterable[SecurityGroup], port: int) -> FrozenSet[str]:
    """Give where security groups let a TCP port be reached from."""
    return frozenset(
        source
        for group in groups
        for rule in group.inbound
        if rule.protocol in TCP and rule.first_port <= port <= rule.last_port
        for source in rule.sources
    )


def any_path(condition: RuleCondition) -> bool:
    """Tell whether a condition takes every request, being one on paths that takes every path."""
    return condition.field == PATHS and not ANY_PATH.isdisjoint(condition.values)


def hosts_of(rule: ListenerRule) -> FrozenSet[str]:
    """Give the hosts a rule takes: ANY_HOST when it says none, or says them as regular expressions."""
    hosts = [host.lower() for condition in rule.conditions if condition.field == HOSTS for host in condition.values]
    return frozenset(hosts or (ANY_HOST,))


def takes_all(rule: ListenerRule) -> bool:
    """Tell whether a rule takes every request for its hosts."""
    return all(condition.field == HOSTS or any_path(condition) for condition in rule.conditions)


def redirect_of(listener: AppListener, rules: Sequence[ListenerRule]) -> Tuple[str, ...]:
    """Give where a listener sends every request, by its first rule or, with no rules, its default one; else nothing."""
    actions = listener.default if not rules else rules[0].actions if all(map(any_path, rules[0].conditions)) else ()
    return actions[0].answer if len(actions) == 1 and actions[0].kind == "redirect" else ()
