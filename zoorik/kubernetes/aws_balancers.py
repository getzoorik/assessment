"""AWS's load balancers that each serve one Ingress of an EKS cluster, read for a shared one in their place.

The AWS Load Balancer Controller makes them, Application Load Balancers, and tags each with its cluster and with what it
serves: an Ingress, as its namespace and name with a slash between them, or a group of Ingresses, whose name has no
slash and whose load balancer is shared already. EKS Auto Mode does the same, with tags of other names.

Load balancers share when the same clients reach them and the same guards stand before them. Their other settings, such
as the idle timeout, aren't read: the controller refuses a group whose Ingresses say different things, so one set is
given to all of them. A load balancer is read in full only when another one of its cluster may share with it.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, FrozenSet, Hashable, Iterable, List, Mapping, Sequence, Tuple, Union

from zoorik.cloud.aws import (
    AppBalancer,
    AppListener,
    AwsCli,
    CloudWatchSeries,
    ListenerAction,
    ListenerRule,
    RuleCondition,
    SecurityGroup,
    balancer_name,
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
from zoorik.metrics.model import METRIC_DAYS
from zoorik.pricing.balancer_prices import BalancerPrices, BalancerRate
from zoorik.savings import Place
from zoorik.system.workers import parallel

# The tags of each controller, the AWS Load Balancer Controller and EKS Auto Mode's: the one that names the cluster of
# all it makes, and the one that says what a load balancer is for.
CONTROLLERS = (
    ("elbv2.k8s.aws/cluster", "ingress.k8s.aws/stack"),
    ("eks:eks-cluster-name", "ingress.eks.amazonaws.com/stack"),
)
CLUSTER_TAGS = frozenset(cluster_tag for cluster_tag, _ in CONTROLLERS)
# An impaired load balancer serves too, with no room to grow.
SERVING = ("active", "active_impaired")
# The controller's answer to a request that none of an Ingress's rules takes.
NOT_FOUND = (ListenerAction("fixed-response", ("404", "")),)
HOSTS = "host-header"
PATHS = "path-pattern"
ANY_PATH = frozenset(("/*", "*"))
TCP = ("tcp", "6", "-1")
PREFIX_LIST = "pl-"
# The requests of an Application Load Balancer: those a target took, and those the load balancer answered itself. A
# request may be in two of them, so their sum is the most there were.
REQUEST_METRICS = (
    "RequestCount",
    "HTTP_Fixed_Response_Count",
    "HTTPCode_ELB_3XX_Count",
    "HTTPCode_ELB_4XX_Count",
    "HTTPCode_ELB_5XX_Count",
)
DAY_HOURS = 24
DAY_SECONDS = 86400


@dataclass(frozen=True)
class RegionReads:
    """What one region's reads give each of its load balancers."""

    # Each load balancer's target groups, by its ARN.
    target_groups: Mapping[str, Tuple[str, ...]]
    # By their id.
    security_groups: Mapping[str, SecurityGroup]
    # The most requests an hour, by ARN, of the load balancers that were there for a whole day or more; or why they
    # can't be read.
    requests: Union[Mapping[str, float], str]
    limits: Limits
    rate: BalancerRate


@dataclass(frozen=True)
class Candidate:
    """A load balancer of one Ingress that may share with another one of its cluster."""

    # The tag its controller names the cluster with. A group is one controller's.
    controller: str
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
        self._window = Window(today - timedelta(days=METRIC_DAYS), today)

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
        reads = {candidate.place.region: candidate.reads for candidate in candidates}
        for region, each in reads.items():
            if isinstance(each.requests, str):
                unread.append(f"requests of load balancers in {region}: {each.requests}")
        read: Dict[str, List[Balancer]] = {}
        for candidate, balancer in zip(candidates, parallel(self._balancer, candidates, progress)):
            if isinstance(balancer, AssessmentError):
                failed.append((candidate.place.region, str(balancer)))
            else:
                read.setdefault(candidate.place.region, []).append(balancer)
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
        alike: Dict[Hashable, List[Tuple[str, AppBalancer, str, Place]]] = {}
        for balancer in serving:
            own = tags.get(balancer.arn)
            if own is None:
                unreadable.append("its tags can't be read")
                continue
            for controller, stack_tag in CONTROLLERS:
                cluster, ingress = own.get(controller, ""), own.get(stack_tag, "")
                if cluster in clusters and "/" in ingress:
                    found = (controller, balancer, ingress, clusters[cluster])
                    alike.setdefault((controller, cluster, placing(balancer)), []).append(found)
                    break
        several = [each for group in alike.values() if len(group) > 1 for each in group]
        if not several:
            return RegionCandidates((), tuple(unreadable))
        reads = self._reads(region, [balancer for _, balancer, _, _ in several])
        return RegionCandidates(tuple(Candidate(*each, reads) for each in several), tuple(unreadable))

    def _reads(self, region: str, balancers: Sequence[AppBalancer]) -> RegionReads:
        """Read what a region's load balancers are worked out with."""
        return RegionReads(
            target_groups=self._aws.balancer_target_groups(region),
            security_groups=self._aws.security_groups(region),
            requests=self._requests(region, balancers),
            limits=limits_of(self._aws.balancer_limits(region)),
            rate=self._prices.rate(region),
        )

    def _requests(self, region: str, balancers: Sequence[AppBalancer]) -> Union[Mapping[str, float], str]:
        """Read the most requests an hour of a region's load balancers, or name why they can't be read."""
        days = {balancer.arn: self._days(balancer) for balancer in balancers}
        requests = {arn: 0.0 for arn, many in days.items() if many}
        series = [request_series(arn, metric) for arn in requests for metric in REQUEST_METRICS]
        arns = [arn for arn in requests for _ in REQUEST_METRICS]
        for arn, total in zip(arns, self._aws.metric_totals(region, series, self._window)):
            if isinstance(total, AssessmentError):
                return str(total)
            requests[arn] += total.sum
        return {arn: total / (days[arn] * DAY_HOURS) for arn, total in requests.items()}

    def _days(self, balancer: AppBalancer) -> int:
        """Count the days a load balancer was there from their start: the one it was made on isn't a whole one."""
        starts = (self._window.start + timedelta(days=day) for day in range(METRIC_DAYS))
        return sum(balancer.created < utc_text(start) for start in starts)

    def _balancer(self, candidate: Candidate) -> Balancer:
        """Read one load balancer in full."""
        record, reads, region = candidate.record, candidate.reads, candidate.place.region
        if not record.security_groups <= set(reads.security_groups):
            raise UnexpectedResponse("its security groups can't be read")
        groups = [reads.security_groups[group] for group in record.security_groups]
        target_groups = reads.target_groups.get(record.arn, ())
        return Balancer(
            arn=record.arn,
            ingress=candidate.ingress,
            place=candidate.place,
            settings=(candidate.controller, placing(record), self._aws.balancer_firewall(region, record.arn)),
            listeners=tuple(
                self._listener(region, listener, groups) for listener in self._aws.app_listeners(region, record.arn)
            ),
            target_groups=len(target_groups),
            targets=sum(self._aws.target_count(region, group) for group in target_groups),
            requests=None if isinstance(reads.requests, str) else reads.requests.get(record.arn),
        )

    def _listener(self, region: str, record: AppListener, groups: Iterable[SecurityGroup]) -> Listener:
        """Read one listener of a load balancer behind some security groups."""
        rules = self._aws.listener_rules(region, record.arn)
        plain = record.protocol == "HTTP"
        own = let_in([group for group in groups if not CLUSTER_TAGS.isdisjoint(group.tags)], record.port)
        return Listener(
            port=record.port,
            plain=plain,
            settings=(record.protocol, record.client_tls, let_in(groups, record.port)),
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


def request_series(balancer: str, metric: str) -> CloudWatchSeries:
    """Name the series of one metric of an Application Load Balancer, added up over each day."""
    dimensions = (("LoadBalancer", balancer_name(balancer)),)
    return CloudWatchSeries("AWS/ApplicationELB", metric, dimensions, DAY_SECONDS, "Sum")


def placing(balancer: AppBalancer) -> Hashable:
    """Give where a load balancer is, and who can reach it: what load balancers that share have the same."""
    return balancer.scheme, balancer.vpc, balancer.addresses, balancer.sites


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
