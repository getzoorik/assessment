"""AWS's resources that nothing uses, each kind by its own test, and what they are charged by the hour.

Where a test reads metrics, a resource made within their window never counts.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from zoorik.account.unused import Found, Reasons, Unused, not_counted, part_unused, priced
from zoorik.cloud.aws import EC2_PRICES, AwsCli, AwsScope, CloudWatchSeries, MetricTotals
from zoorik.cloud.cli import Window, utc_text
from zoorik.cloud.fields import Listed, Record, listed
from zoorik.cloud.keys import AWS
from zoorik.console import Progress
from zoorik.errors import AssessmentError, UnexpectedResponse
from zoorik.format import count
from zoorik.pricing.machines import HOURS_PER_MONTH
from zoorik.pricing.unused_prices import ELB_PRICES, VPC_PRICES, AwsMeter, UnusedPrices
from zoorik.savings import Place
from zoorik.system.workers import parallel

HOUR = timedelta(hours=1)
# The pool of the addresses that are Amazon's, which it charges for; an account's own addresses are free.
AMAZON_POOL = "amazon"
ADDRESS = AwsMeter(VPC_PRICES, (), "PublicIPv4:IdleAddress")
# Each type of load balancer: where its metrics are, the one that counts what came to it, and its price's operation.
BALANCERS = {
    "application": ("AWS/ApplicationELB", "NewConnectionCount", "LoadBalancing:Application"),
    "network": ("AWS/NetworkELB", "NewFlowCount", "LoadBalancing:Network"),
    "gateway": ("AWS/GatewayELB", "NewFlowCount", "LoadBalancing:Gateway"),
}
# The type that is charged for each zone it is in.
BY_ZONE = "gateway"
BALANCER_HOURS = "LoadBalancerUsage"
OUTPOST_BALANCER_HOURS = "Outposts-LoadBalancerUsage"
CLASSIC = AwsMeter(ELB_PRICES, (("operation", "LoadBalancing"),), BALANCER_HOURS)
# A load balancer's metrics name it by what follows this in its ARN.
ARN_NAME = ":loadbalancer/"
# A regional NAT gateway is charged for each zone it is in.
ZONAL_NAT = AwsMeter(EC2_PRICES, (("operation", "NatGateway"),), "NatGateway-Hours")
# How an address of a regional gateway says that it keeps the gateway in no zone.
OUT_OF_ZONE = ("failed", "disassociating", "unassigning")
REGIONAL_NAT = AwsMeter(EC2_PRICES, (("operation", "RegionalNatGateway"),), "RegionalNatGateway-Hours")
CREATE_VPN = (("operation", "CreateVpnConnection"),)
VPN = AwsMeter(VPC_PRICES, CREATE_VPN, "VPN-Usage-Hours:ipsec.1")
# A connection whose tunnels carry more.
LARGE_VPN = AwsMeter(VPC_PRICES, CREATE_VPN, "VPN-large-Usage-Hours:ipsec.1")
# A connection of a concentrator costs less; the concentrator itself is charged too, and stays.
CONCENTRATOR_VPN = AwsMeter(VPC_PRICES, CREATE_VPN, "VPN-concentrator-site-Usage-Hours:ipsec.1")
# The operation that prices each platform of a reservation.
PLATFORMS = {
    "Linux/UNIX": "RunInstances",
    "Red Hat Enterprise Linux": "RunInstances:0010",
    "RHEL with HA": "RunInstances:1010",
    "RHEL with HA and SQL Server Standard": "RunInstances:1014",
    "RHEL with HA and SQL Server Enterprise": "RunInstances:1110",
    "RHEL with SQL Server Standard": "RunInstances:0014",
    "RHEL with SQL Server Web": "RunInstances:0210",
    "RHEL with SQL Server Enterprise": "RunInstances:0110",
    "Linux with SQL Server Standard": "RunInstances:0004",
    "Linux with SQL Server Web": "RunInstances:0200",
    "Linux with SQL Server Enterprise": "RunInstances:0100",
    "SUSE Linux": "RunInstances:000g",
    "Ubuntu Pro": "RunInstances:0g00",
    "Windows": "RunInstances:0002",
    "Windows with SQL Server Standard": "RunInstances:0006",
    "Windows with SQL Server Web": "RunInstances:0202",
    "Windows with SQL Server Enterprise": "RunInstances:0102",
}
# The price of a reserved machine that no instance is in, by the reservation's tenancy.
TENANCIES = {"default": "UnusedBox", "dedicated": "UnusedDed"}
UNUSED_CAPACITY = ("capacitystatus", "UnusedCapacityReservation")
MONTH = timedelta(hours=HOURS_PER_MONTH)
# A UTC time to the second is the first part of every form AWS and utc_text write it in.
TO_THE_SECOND = 19


@dataclass(frozen=True)
class Spare:
    """Why a resource counts as unused, its price, and how often it is charged."""

    why: str
    meter: AwsMeter
    units: int = 1


@dataclass(frozen=True)
class Candidate:
    """A resource that nothing is known to use: the metrics to ask, and what those make of it, None when it is used."""

    name: str
    series: Tuple[CloudWatchSeries, ...]
    judge: Callable[[Sequence[MetricTotals]], Optional[Spare]]


# What a region's list gives of a kind: its candidates, and None for each resource that is known to be used.
Candidates = Listed[Optional[Candidate]]


@dataclass(frozen=True)
class Rule:
    """A kind of resource: what it is called, and how a region's are read."""

    what: str
    read: Callable[[str], Candidates]


@dataclass(frozen=True)
class Outcome:
    """A kind's unused resources of one region, and why each one that can't be read can't be."""

    things: Tuple[Unused[AwsMeter], ...]
    reasons: Tuple[str, ...]


class AwsUnused:
    """AWS's unused resources, in the regions given."""

    def __init__(
        self,
        cli: AwsCli,
        prices: UnusedPrices[AwsMeter],
        scope: AwsScope,
        window: Window,
        taken_balancers: FrozenSet[str],
    ) -> None:
        """Read the account and regions of scope through cli, and its metrics over window, and price at prices.

        taken_balancers are the ARNs of the load balancers that another saving takes away.
        """
        self._cli = cli
        self._prices = prices
        self._scope = scope
        self._window = window
        self._rules = (
            Rule("public IP", lambda region: listed(cli.addresses(region), address)),
            Rule(
                "load balancer",
                lambda region: listed(cli.balancers(region), partial(balancer, taken_balancers, window)),
            ),
            Rule(
                "Classic Load Balancer",
                lambda region: listed(cli.classic_balancers(region), partial(classic_balancer, window)),
            ),
            Rule("NAT gateway", partial(nat_gateways, cli)),
            Rule("VPN connection", lambda region: listed(cli.vpn_connections(region), partial(vpn_connection, window))),
            Rule(
                "machine reservation",
                lambda region: listed(cli.capacity_reservations(region), partial(reservation, scope.account, window)),
            ),
        )

    def read(self, progress: Progress) -> Found:
        """Find the resources that nothing uses, and price them."""
        asked = [(rule, region) for region in self._scope.regions for rule in self._rules]
        things: List[Unused[AwsMeter]] = []
        unreadable: Reasons = Counter()
        unlisted: Dict[Tuple[str, str], List[str]] = {}
        for (rule, region), outcome in zip(asked, parallel(self._outcome, asked, progress)):
            if isinstance(outcome, AssessmentError):
                unlisted.setdefault((rule.what, str(outcome)), []).append(region)
            else:
                things += outcome.things
                unreadable.update((rule.what, reason) for reason in outcome.reasons)
        result = priced(things, self._prices, progress)
        return Found(result.items, (*not_listed(unlisted), *not_counted(unreadable), *result.unread))

    def _outcome(self, asked: Tuple[Rule, str]) -> Outcome:
        """Read a kind's resources of a region, and ask the metrics of those that nothing is known to use."""
        rule, region = asked
        found = rule.read(region)
        candidates = [candidate for candidate in found.read if candidate is not None]
        series = [each for candidate in candidates for each in candidate.series]
        answers = iter(self._cli.metric_totals(region, series, self._window))
        place = Place(AWS, self._scope.account, region)
        things: List[Unused[AwsMeter]] = []
        reasons = [row.reason for row in found.unreadable]
        for candidate in candidates:
            mine = [next(answers) for _ in candidate.series]
            failures = [answer for answer in mine if isinstance(answer, AssessmentError)]
            if failures:
                reasons.append(f"its metrics can't be read: {failures[0]}")
                continue
            spare = candidate.judge([answer for answer in mine if isinstance(answer, MetricTotals)])
            if spare is not None:
                things.append(Unused(rule.what, candidate.name, place, spare.why, ((spare.meter, spare.units),)))
        return Outcome(tuple(things), tuple(reasons))


def not_listed(reasons: Mapping[Tuple[str, str], Sequence[str]]) -> Tuple[str, ...]:
    """Say which kinds of resource couldn't be listed, in which regions, and why."""
    return tuple(
        f"{what}s not listed in {regions[0] if len(regions) == 1 else count(len(regions), 'region')}: {reason}"
        for (what, reason), regions in sorted(reasons.items())
    )


def unmeasured(name: str, spare: Spare) -> Candidate:
    """Make the candidate of a resource that is known to be unused without its metrics."""
    return Candidate(name, (), lambda _: spare)


def metric_of(namespace: str, metric: str, dimension: str, name: str, stat: str) -> CloudWatchSeries:
    """Name the series of one resource's metric, read hour by hour."""
    return CloudWatchSeries(namespace, metric, ((dimension, name),), stat=stat)


def hours(window: Window) -> int:
    """Give how many hours a window has."""
    return int((window.end - window.start) / HOUR)


def by_then(text: str, time: datetime) -> bool:
    """Tell whether a time of AWS's is at or before another."""
    return text[:TO_THE_SECOND] <= utc_text(time)[:TO_THE_SECOND]


def days(window: Window) -> str:
    """Write how many days a window has."""
    return count((window.end - window.start).days, "day")


def silent(spare: Spare, totals: Sequence[MetricTotals]) -> Optional[Spare]:
    """Count a resource all of whose metrics are 0, or have no figure, in every hour."""
    return None if any(each.sum for each in totals) else spare


def quiet(window: Window, spare: Spare, totals: Sequence[MetricTotals]) -> Optional[Spare]:
    """Count a resource whose first metric has a figure in every hour, and all of whose metrics are 0 in each."""
    return None if totals[0].periods < hours(window) else silent(spare, totals)


def address(row: Record) -> Optional[Candidate]:
    """Find an Elastic IP address that is Amazon's and attached to nothing."""
    if row.optional_text("AssociationId") or row.optional_text("ServiceManaged"):
        return None
    if row.optional_text("PublicIpv4Pool") != AMAZON_POOL:
        return None
    return unmeasured(row.text("PublicIp"), Spare("public IP attached to nothing", ADDRESS))


def balancer(taken: FrozenSet[str], window: Window, row: Record) -> Optional[Candidate]:
    """Find a load balancer that may have no traffic, unless another saving takes it."""
    arn, kind = row.text("LoadBalancerArn"), row.text("Type")
    if arn in taken or kind not in BALANCERS:
        return None
    namespace, came, operation = BALANCERS[kind]
    name = arn.split(ARN_NAME)[-1]
    # The capacity it used is reported in every hour, and what came to it only in hours in which something did.
    series = tuple(metric_of(namespace, metric, "LoadBalancer", name, "Sum") for metric in ("ConsumedLCUs", came))
    zones = row.records("AvailabilityZones")
    on_outpost = any(zone.optional_text("OutpostId") for zone in zones)
    usage = OUTPOST_BALANCER_HOURS if on_outpost else BALANCER_HOURS
    meter = AwsMeter(ELB_PRICES, (("operation", operation),), usage)
    units = len(zones) if kind == BY_ZONE else 1
    spare = Spare(f"load balancer with no traffic in {days(window)}", meter, units)
    return Candidate(row.text("LoadBalancerName"), series, partial(quiet, window, spare))


def classic_balancer(window: Window, row: Record) -> Optional[Candidate]:
    """Find a Classic Load Balancer with no instance now, which may have had none in the whole window."""
    if row.optional_records("Instances") or not by_then(row.text("CreatedTime"), window.start):
        return None
    name = row.text("LoadBalancerName")
    # Each is reported only while it has instances: those an Auto Scaling group adds by day may be gone now.
    hosts = ("HealthyHostCount", "UnHealthyHostCount")
    series = tuple(metric_of("AWS/ELB", metric, "LoadBalancerName", name, "Maximum") for metric in hosts)
    spare = Spare(f"load balancer with no instances in {days(window)}", CLASSIC)
    return Candidate(name, series, partial(silent, spare))


def nat_gateways(cli: AwsCli, region: str) -> Candidates:
    """Read a region's NAT gateways, with what its route tables send through them."""
    gateways = cli.nat_gateways(region)
    tables = listed(cli.route_tables(region) if gateways else [], routed)
    used = frozenset(name for table in tables.read for name in table)
    return listed(gateways, partial(nat_gateway, used, bool(tables.unreadable)))


def routed(table: Record) -> List[Optional[str]]:
    """Give the NAT gateways a table's routes lead to, with None for each route that leads to none."""
    return [route.optional_text("NatGatewayId") for route in table.optional_records("Routes") or ()]


def nat_gateway(used: FrozenSet[Optional[str]], doubt: bool, row: Record) -> Optional[Candidate]:
    """Find a NAT gateway that no route leads to, and no appliance is attached to; with doubt, a table isn't known."""
    name = row.text("NatGatewayId")
    if row.text("State") != "available" or name in used or row.optional_records("AttachedAppliances"):
        return None
    if doubt:
        raise UnexpectedResponse("a route table that may lead to it can't be read")
    why = "NAT gateway with no route to it"
    if row.optional_text("AvailabilityMode") != "regional":
        return unmeasured(name, Spare(why, ZONAL_NAT))
    addresses = row.records("NatGatewayAddresses")
    zones = {each.text("AvailabilityZone") for each in addresses if each.optional_text("Status") not in OUT_OF_ZONE}
    return unmeasured(name, Spare(why, REGIONAL_NAT, len(zones)))


def vpn_connection(window: Window, row: Record) -> Optional[Candidate]:
    """Find a VPN connection whose tunnels may be down."""
    if row.text("State") != "available":
        return None
    name = row.text("VpnConnectionId")
    meter = LARGE_VPN if row.optional_text("TunnelBandwidth") == "large" else VPN
    if row.optional_text("VpnConcentratorId"):
        meter = CONCENTRATOR_VPN
    tunnels = metric_of("AWS/VPN", "TunnelState", "VpnId", name, "Maximum")
    return Candidate(name, (tunnels,), partial(quiet, window, Spare(f"VPN connection down for {days(window)}", meter)))


def reservation(account: str, window: Window, row: Record) -> Optional[Candidate]:
    """Find a reservation of machines that may have more than account uses, and that it may give up."""
    active = row.text("State") == "active" and row.text("OwnerId") == account
    free = row.integer("AvailableInstanceCount")
    if not active or free <= 0 or not releasable(account, window.end, row):
        return None
    if row.optional_text("CapacityReservationFleetId"):
        # AWS lets nobody change it alone. Lowered as a whole, the fleet itself chooses which reservations to lower.
        raise UnexpectedResponse("a capacity reservation fleet sets its number of machines")
    machine, platform, tenancy = row.text("InstanceType"), row.text("InstancePlatform"), row.text("Tenancy")
    if platform not in PLATFORMS or tenancy not in TENANCIES:
        raise UnexpectedResponse(f"{platform} machines are not priced")
    terms = (("instanceType", machine), ("operation", PLATFORMS[platform]), UNUSED_CAPACITY)
    meter = AwsMeter(EC2_PRICES, terms, f"{TENANCIES[tenancy]}:{machine}")
    machines, name = row.integer("TotalInstanceCount"), row.text("CapacityReservationId")
    metric = "AvailableInstanceCount"
    least = metric_of("AWS/EC2CapacityReservations", metric, "CapacityReservationId", name, "Minimum")

    def never_used(totals: Sequence[MetricTotals]) -> Optional[Spare]:
        """Count the machines that no instance was in at any time, and that none is in now."""
        unused = int(min(free, totals[0].least))
        if totals[0].periods < hours(window) or unused <= 0:
            return None
        return Spare(part_unused(unused, machines, machine), meter, unused)

    return Candidate(name, (least,), never_used)


def releasable(account: str, now: datetime, row: Record) -> bool:
    """Tell whether account may give up what a reservation has free, and would pay for it a month or more otherwise."""
    commitment = row.optional_record("CommitmentInfo")
    committed = None if commitment is None else commitment.optional_text("CommitmentEndDate")
    ends = row.optional_text("EndDate")
    return (
        row.text("ReservationType") == "default"
        and not row.optional_text("OutpostArn")
        and not row.optional_flag("Interruptible")
        and row.optional_text("UnusedReservationBillingOwnerId") in (None, account)
        and (committed is None or by_then(committed, now))
        and (ends is None or not by_then(ends, now + MONTH))
    )
