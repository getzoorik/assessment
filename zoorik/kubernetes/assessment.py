"""The Kubernetes part of the run: every AKS and EKS cluster read and priced, and what the steps save on each.

Each cluster is read the way its settings choose, a few at a time. The machine types of each region with a machine that
may have a price are read once, the candidates of each part of a cluster are planned, and what its machines cost besides
their price is read. Machines and candidates are priced at list prices, at spot for a part on spot today, and at spot
too for step 10. Then each cluster becomes one big pool, and the steps run on it in order: first those that change its
pods and machines, then the tail, which goes by the whole fleet they leave. The customer's own steps run on that fleet
too, apart. A cluster that can't be read, a machine that can't be priced, and a cluster whose usage, volumes, machine
disks or autoscalers can't be read or whose cheaper machine types can't be counted are named with the reason.
"""

from collections import Counter
from dataclasses import dataclass, replace
from functools import partial
from typing import Callable, Dict, Generic, List, Mapping, Optional, Sequence, Set, Tuple, TypeVar, Union

from zoorik.cloud.aws import AwsCli, AwsScope
from zoorik.cloud.azure import AzureCli, AzureScope
from zoorik.cloud.keys import AWS, AZURE, PLATFORMS
from zoorik.console import ConsolePart
from zoorik.errors import AssessmentError, PriceNotFound
from zoorik.format import count
from zoorik.kubectl.usage import SampleWindow
from zoorik.kubernetes.all_day import all_day, may_be_on_host
from zoorik.kubernetes.allocatable import ClusterNodes
from zoorik.kubernetes.autoscalers import autoscaled
from zoorik.kubernetes.aws_extras import AwsExtras
from zoorik.kubernetes.aws_facts import AwsFacts
from zoorik.kubernetes.aws_fargate import fargate_pods
from zoorik.kubernetes.azure_extras import AzureExtras
from zoorik.kubernetes.azure_facts import AzureFacts
from zoorik.kubernetes.catalogue import SPOT_NODE, AwsCatalogue, AzureCatalogue, MachineCatalogue, MachineType
from zoorik.kubernetes.collect import VOLUME_UNKNOWN, Collected, attach_counts, collect
from zoorik.kubernetes.discovery import AksSource, ClusterSource, EksSource, Found, Known, Readers, Target
from zoorik.kubernetes.extras import Extra, ExtraReader, Extras, dearest
from zoorik.kubernetes.facts import Facts
from zoorik.kubernetes.fees import cluster_fees, support_fees
from zoorik.kubernetes.manual import ManualStep, fleet_rows
from zoorik.kubernetes.model import (
    AppResult,
    ClusterId,
    ClusterRead,
    ClusterResult,
    ClusterState,
    KubernetesResult,
    LineKey,
    LineResult,
    Machine,
    NotAssessed,
    Rate,
    line_of,
)
from zoorik.kubernetes.one_pool import has_gpu, one_pool
from zoorik.kubernetes.shares import workload_results
from zoorik.kubernetes.steps import SHARED_ROW, Pipeline, Step, line_months
from zoorik.kubernetes.steps.arm_machines import ARM, ArmMachines, arm_plans, unread_arm
from zoorik.kubernetes.steps.bare_pods import BarePods
from zoorik.kubernetes.steps.broken_apps import BrokenApps, broken_apps
from zoorik.kubernetes.steps.cheaper_types import Candidate, CheaperTypes, Planned, plans
from zoorik.kubernetes.steps.gp3_disks import Gp3Disks
from zoorik.kubernetes.steps.gpu_machines import GpuMachines, gpu_plans, unread_gpus
from zoorik.kubernetes.steps.managed_autoscalers import ManagedAutoscalers
from zoorik.kubernetes.steps.nights import Nights, plan
from zoorik.kubernetes.steps.packed import OneBigPool, SpareMachines
from zoorik.kubernetes.steps.part_search import Offer, Part
from zoorik.kubernetes.steps.quiet_times import Autoscalers, FewerCopies
from zoorik.kubernetes.steps.scheduled_jobs import ScheduledJobs, job_hours, unread_jobs
from zoorik.kubernetes.steps.smaller_pods import SmallerPods
from zoorik.kubernetes.steps.spot import Spot, unpriced
from zoorik.kubernetes.steps.startup import StartUp
from zoorik.kubernetes.steps.windows import WindowsMachines, unread_windows, windows_machines
from zoorik.kubernetes.unjoined import (
    PoolMachines,
    Unused,
    cluster_with_no_apps,
    machines_with_no_node,
    no_apps,
    unused,
)
from zoorik.pricing.disks import DiskPrices
from zoorik.pricing.fargate_prices import FargatePrices
from zoorik.pricing.fees import AwsFees, AzureFees
from zoorik.pricing.machines import HOURS_PER_MONTH, Capacity, MachinePrices, System
from zoorik.savings import Item, Kind, Place, Saving, counted
from zoorik.system.clock import Clock
from zoorik.system.workers import parallel, side_by_side

# How each cloud's lines name the scope its clusters are listed in.
SCOPE_WORDS = {AZURE: "Subscription", AWS: "Region"}

# What a machine is priced by: its cloud, region, machine type and capacity, and the system its price holds.
PriceKey = Tuple[str, str, str, Capacity, System]
# A machine's hourly price, or why it has none.
Price = Union[float, str]
# A region's machine types are read once for each subscription or account: its cloud, account and region.
RegionKey = Tuple[str, str, str]
# Each region's machine types, or why they couldn't be read.
TypeLists = Mapping[RegionKey, Union[Mapping[str, MachineType], AssessmentError]]

Fees = TypeVar("Fees", AzureFees, AwsFees)


@dataclass(frozen=True)
class PriceLists(Generic[Fees]):
    """A cloud's list prices: its machines', its disks' and those of the fees a machine pays."""

    machines: MachinePrices
    disks: DiskPrices
    fees: Fees


# Gives what a cloud's clusters could save on the pods that the cloud runs on no machine of theirs.
PodRows = Callable[[Sequence[Tuple[ClusterId, ClusterRead]]], Tuple[Saving, ...]]


@dataclass(frozen=True)
class ClusterCloud:
    """One cloud as the Kubernetes part reads it: its clusters, its machine types, and what machines and pods cost."""

    key: str
    source: ClusterSource
    prices: MachinePrices
    catalogue: MachineCatalogue
    extras: ExtraReader
    pods: PodRows


def azure_clusters(
    cli: AzureCli, scope: AzureScope, prices: PriceLists[AzureFees], readers: Readers, clock: Clock
) -> ClusterCloud:
    """Read the AKS clusters of scope's subscriptions through cli and readers, at the time now, priced with prices."""
    subscriptions = [each.id for each in scope.subscriptions]
    facts = AzureFacts(cli, subscriptions, prices.fees)
    source = AksSource(cli, scope, readers, facts, clock)
    extras = AzureExtras(cli, subscriptions, prices.disks, prices.fees)
    return ClusterCloud(AZURE, source, prices.machines, AzureCatalogue(cli), extras, lambda _clusters: ())


def aws_clusters(
    cli: AwsCli, scope: AwsScope, prices: PriceLists[AwsFees], readers: Readers, clock: Clock
) -> ClusterCloud:
    """Read the EKS clusters of scope's regions through cli and readers, for the days up to now, priced with prices."""
    source = EksSource(cli, scope, readers, AwsFacts(cli, prices.fees, clock), clock)
    extras, fargate = AwsExtras(cli, prices.disks, prices.fees), FargatePrices(cli)

    def pods(clusters: Sequence[Tuple[ClusterId, ClusterRead]]) -> Tuple[Saving, ...]:
        """Give what they could save on the pods that Fargate runs."""
        return (fargate_pods(clusters, fargate),)

    return ClusterCloud(AWS, source, prices.machines, AwsCatalogue(cli), extras, pods)


@dataclass(frozen=True)
class Reading:
    """A cluster the run read: its name, what was read, the cluster as the steps see it, and the facts beside it."""

    cluster: ClusterId
    source: ClusterRead
    collected: Collected
    facts: Facts


class KubernetesAssessment:
    """The Kubernetes part: reads each cloud's clusters, prices their machines, and runs the steps on each."""

    def __init__(self, clouds: Sequence[ClusterCloud], window: SampleWindow, console: ConsolePart) -> None:
        """Assess the clusters of clouds, in their order, sampling usage over window and writing to console."""
        self._clouds = {cloud.key: cloud for cloud in clouds}
        self._window = window
        self._console = console

    def run(self) -> KubernetesResult:
        """Assess every cluster."""
        found = self._discover()
        known = {each.cluster: each for cloud in found for each in cloud.known}
        facts = self._facts(list(known.values()))
        targets = [target for each in found for target in each.targets]

        def read(target: Target) -> Tuple[ClusterRead, Unused]:
            return self._read(target, facts[target.cluster], known[target.cluster].machines)

        results = parallel(read, targets, self._console.progress("clusters"))
        assessed: List[Reading] = []
        nobody_uses: List[Unused] = []
        failed: List[NotAssessed] = []
        for target, result in zip(targets, results):
            cluster = target.cluster
            if isinstance(result, AssessmentError):
                named = NotAssessed(cluster.cloud, cluster.account, cluster.region, cluster.name, str(result))
                failed.append(named)
                self._console.line(not_assessed_line(named))
            else:
                source, no_node = result
                nobody_uses.append(no_node)
                assessed.append(Reading(cluster, source, collect(cluster, source), facts[cluster]))
                self._console.line(read_line(cluster, source))
        listed = self._type_lists(assessed)
        planned = self._plans(assessed, listed)
        extras = self._extras(assessed, listed)
        prices = offered(self._prices(assessed, planned, extras), listed)
        clusters: List[ClusterResult] = []
        for each in assessed:
            cluster = each.cluster
            clusters.append(assess(each, types_of(cluster, listed), prices, planned[cluster], extras[cluster]))
            # What a cluster with no apps costs is what the steps leave of it, where that ends with its machines.
            left = clusters[-1].after - clusters[-1].charged_anyway
            nobody_uses.append(cluster_with_no_apps(cluster, each.source.snapshot, each.facts, left))
        # A cluster with no apps is counted whole, with its fees.
        idle = tuple(each.cluster for each in assessed if no_apps(each.source.snapshot) is True)
        fees = [(cluster, own) for cluster, own in facts.items() if cluster not in idle]
        return KubernetesResult(
            clusters=tuple(clusters),
            not_assessed=(*(named for each in found for named in each.not_assessed), *failed),
            unread=tuple(scope for each in found for scope in each.unread),
            subscriptions={key: name for each in found for key, name in each.names.items()},
            fees=(cluster_fees(fees), support_fees(fees)),
            pods=self._pods([each for each in assessed if each.cluster not in idle]),
            unused=(unused(nobody_uses),),
            idle=idle,
            all_day=tuple(machines for cluster in clusters for machines in cluster.all_day),
            nodes=tuple(
                node.provider_id.lower() for each in assessed for node in each.source.snapshot.nodes if node.provider_id
            ),
        )

    def _discover(self) -> Tuple[Found, ...]:
        """List every cloud's clusters, and say which scopes and clusters are left out, and why."""
        clouds = self._clouds.values()
        found = side_by_side(*(partial(self._listed, cloud) for cloud in clouds))
        for cloud, each in zip(clouds, found):
            for line in discovery_lines(cloud.key, each):
                self._console.line(line)
        return found

    def _listed(self, cloud: ClusterCloud) -> Found:
        """List one cloud's clusters."""
        return cloud.source.clusters(self._console.progress(f"{SCOPE_WORDS[cloud.key].lower()}s"))

    def _facts(self, known: Sequence[Known]) -> Dict[ClusterId, Facts]:
        """Read the facts of each cluster whose record was read, a few at a time."""
        found = parallel(lambda each: each.facts(), known, self._console.progress("cluster fees"))
        # Facts name what can't be read, so none of them fails.
        return {each.cluster: facts for each, facts in zip(known, found) if not isinstance(facts, AssessmentError)}

    def _read(self, target: Target, facts: Facts, machines: PoolMachines) -> Tuple[ClusterRead, Unused]:
        """Read one cluster, its usage sampled over the window, then which of its machines have none of its nodes."""
        source, prices = target.read(self._window), self._clouds[target.cluster.cloud].prices
        return source, machines_with_no_node(target.cluster, source.snapshot.nodes, facts, machines, prices)

    def _type_lists(self, assessed: Sequence[Reading]) -> TypeLists:
        """Read the machine types of each region that has a machine that may have a price, once."""
        regions = sorted({region_key(each.cluster) for each in assessed if may_have_prices(each)})
        return dict(zip(regions, parallel(self._types, regions, self._console.progress("machine type lists"))))

    def _plans(self, assessed: Sequence[Reading], listed: TypeLists) -> Dict[ClusterId, Planned]:
        """Plan the candidates of each part and each GPU machine of each cluster, from its region's machine types.

        A list of machine types that can't be read is named once for each cloud.
        """
        planned = {each.cluster: Planned({}, ()) for each in assessed}
        unreadable: Dict[str, List[str]] = {}
        for each in assessed:
            cluster = each.cluster
            # The list of a region where no machine may have a price isn't read.
            types = listed.get(region_key(cluster))
            if isinstance(types, AssessmentError):
                planned[cluster] = Planned({}, (f"machine types not readable for {cluster.region}: {types}",))
                unreadable.setdefault(cluster.cloud, []).append(str(types))
            elif types is not None:
                nodes = cluster_nodes(each)
                planned[cluster] = replace(
                    plans(nodes, types), gpus=gpu_plans(nodes, types), arm=arm_plans(nodes, types)
                )
        for cloud in self._clouds:
            if cloud in unreadable:
                self._console.line(f"Machine types: {min(unreadable[cloud])}")
        return planned

    def _extras(self, assessed: Sequence[Reading], listed: TypeLists) -> Dict[ClusterId, Extras]:
        """Read what each cluster's machines cost besides their price, a few clusters at a time."""

        def read(each: Reading) -> Extras:
            reader = self._clouds[each.cluster.cloud].extras
            return reader.read(each.cluster, each.source, each.collected.state, types_of(each.cluster, listed))

        found = parallel(read, assessed, self._console.progress("machine costs"))
        # A reader names what it can't read, so none of them fails.
        return {
            each.cluster: extras for each, extras in zip(assessed, found) if not isinstance(extras, AssessmentError)
        }

    def _pods(self, in_use: Sequence[Reading]) -> Tuple[Saving, ...]:
        """Give what the clusters in use could save on the pods that their cloud runs on no machine of theirs."""
        return tuple(
            row
            for cloud in self._clouds.values()
            for row in cloud.pods([(each.cluster, each.source) for each in in_use if each.cluster.cloud == cloud.key])
        )

    def _types(self, key: RegionKey) -> Mapping[str, MachineType]:
        """Read the machine types one region offers a subscription or account."""
        cloud, account, region = key
        return self._clouds[cloud].catalogue.types(account, region)

    def _prices(
        self, assessed: Sequence[Reading], planned: Mapping[ClusterId, Planned], extras: Mapping[ClusterId, Extras]
    ) -> Dict[PriceKey, Price]:
        """Price each machine type, and each candidate, once per region, capacity and system, a few at a time.

        A Linux type bought at the regular price is priced at spot too, for step 10. Each region's price list is read
        first, once. A price list that can't be read is named once for each cloud.
        """
        found: Set[PriceKey] = set()
        for each in assessed:
            found |= price_keys(each, extras[each.cluster]) | candidate_keys(each.cluster, planned[each.cluster])
            found |= gpu_keys(each, planned[each.cluster], extras[each.cluster])
        found |= {
            (cloud, region, machine_type, Capacity.SPOT, system)
            for cloud, region, machine_type, capacity, system in found
            if capacity is Capacity.REGULAR and system is System.LINUX
        }
        keys = sorted(found, key=lambda key: (key[0], key[1], key[2], key[3].value, key[4].value))
        regions = sorted({(cloud, region) for cloud, region, *_ in keys})
        parallel(self._read_prices, regions, self._console.progress("price lists"))
        results = parallel(self._hourly, keys, self._console.progress("machine prices"))
        prices: Dict[PriceKey, Price] = {}
        unreadable: Dict[str, List[str]] = {}
        for key, result in zip(keys, results):
            if isinstance(result, PriceNotFound):
                prices[key] = str(result)
            elif isinstance(result, AssessmentError):
                listed = "spot prices" if key[3] is Capacity.SPOT else "price list"
                prices[key] = f"{listed} not readable for {key[1]}: {result}"
                unreadable.setdefault(key[0], []).append(str(result))
            else:
                prices[key] = result
        for cloud in self._clouds:
            if cloud in unreadable:
                self._console.line(f"Machine list prices: {min(unreadable[cloud])}")
        return prices

    def _read_prices(self, key: Tuple[str, str]) -> None:
        """Read one region's price list; a failure is kept for hourly to raise."""
        cloud, region = key
        self._clouds[cloud].prices.read(region)

    def _hourly(self, key: PriceKey) -> float:
        """Give one machine type's hourly list price in a region, bought one way."""
        cloud, region, machine_type, capacity, system = key
        return self._clouds[cloud].prices.hourly(region, machine_type, capacity, system)


def discovery_lines(key: str, found: Found) -> List[str]:
    """Say which scopes of a cloud, and which clusters, are left out, and why."""
    word = SCOPE_WORDS[key]
    lines = [f"{word} {scope.name}: clusters not listed, {scope.reason}" for scope in found.unread]
    if found.empty:
        lines.append(f"{count(found.empty, word.lower())} with no {PLATFORMS[key]} clusters.")
    return lines + [not_assessed_line(named) for named in found.not_assessed]


def read_line(cluster: ClusterId, read: ClusterRead) -> str:
    """Say what was read of a cluster, and why its usage wasn't read, when it wasn't."""
    snapshot = read.snapshot
    nodes, pods = count(len(snapshot.nodes) - len(snapshot.passing), "node"), count(len(snapshot.pods), "pod")
    reason = snapshot.usage.reason
    usage = "" if reason is None else f" (usage not read: {reason})"
    return f"Cluster {cluster.name} ({cluster.region}): {nodes}, {pods}{usage}"


def not_assessed_line(named: NotAssessed) -> str:
    """Say why a cluster is not assessed, with its region when its record gives one."""
    where = f" ({named.region})" if named.region else ""
    return f"Cluster {named.name}{where}: not assessed, {named.reason}"


def may_have_prices(reading: Reading) -> bool:
    """Tell whether a cluster has a machine that nothing it says of itself leaves without a price."""
    return any(not machine.note for machine in reading.collected.state.machines)


def price_key(cluster: ClusterId, machine: Machine, extras: Extras) -> Optional[PriceKey]:
    """Give what a machine is priced by; None for one that can't have a price."""
    system = extras.system(machine)
    if machine.note or machine.machine_type is None or machine.capacity is None or isinstance(system, str):
        return None
    return (cluster.cloud, cluster.region, machine.machine_type, machine.capacity, system)


def price_keys(reading: Reading, extras: Extras) -> Set[PriceKey]:
    """Give what each of a cluster's machines that can have a price is priced by."""
    keys = (price_key(reading.cluster, machine, extras) for machine in reading.collected.state.machines)
    return {key for key in keys if key is not None}


def region_key(cluster: ClusterId) -> RegionKey:
    """Give the region whose machine types a cluster is compared with, as the subscription or account sees it."""
    return (cluster.cloud, cluster.account, cluster.region)


def types_of(cluster: ClusterId, listed: TypeLists) -> Mapping[str, MachineType]:
    """Give the machine types of a cluster's region by name in lowercase; none when they weren't read."""
    types = listed.get(region_key(cluster), {})
    return {} if isinstance(types, AssessmentError) else types


def offered(prices: Mapping[PriceKey, Price], listed: TypeLists) -> Dict[PriceKey, Price]:
    """Give the prices, with the reason in place of the spot price of a type that its region has no spot machines of."""
    regular = {
        (cloud, region, name)
        for (cloud, _, region), types in listed.items()
        if not isinstance(types, AssessmentError)
        for name, kind in types.items()
        if SPOT_NODE in kind.lacks
    }

    def of(key: PriceKey) -> Price:
        cloud, region, machine_type, capacity, _ = key
        if capacity is Capacity.SPOT and (cloud, region, machine_type.lower()) in regular:
            return f"no spot machines of {machine_type} in {region}"
        return prices[key]

    return {key: of(key) for key in prices}


def equipped(state: ClusterState, types: Mapping[str, MachineType]) -> ClusterState:
    """Give the state with the kinds of Azure disk that each machine's type takes, besides those its pods use."""

    def with_disks(machine: Machine) -> Machine:
        kind = None if machine.machine_type is None else types.get(machine.machine_type.lower())
        return machine if kind is None else replace(machine, gives=machine.gives | kind.gives)

    return replace(state, machines=tuple(map(with_disks, state.machines)))


def candidate_keys(cluster: ClusterId, planned: Planned) -> Set[PriceKey]:
    """Give what each planned candidate is priced by: its type, bought as its part's machines are."""
    return {
        (cluster.cloud, cluster.region, each.kind.name, part.capacity, System.LINUX)
        for candidates in (planned.candidates, planned.arm)
        for part, found in candidates.items()
        for each in found
    }


def gpu_keys(reading: Reading, planned: Planned, extras: Extras) -> Set[PriceKey]:
    """Give what each candidate of a cluster's GPU machines is priced by: its type, with all else the machine's."""
    keys = ((each, price_key(reading.cluster, each, extras)) for each in reading.collected.state.machines)
    return {as_type(key, each.kind) for machine, key in keys if key for each in planned.gpus.get(machine.name, ())}


def as_type(key: PriceKey, kind: MachineType) -> PriceKey:
    """Give what a machine priced by key would be priced by as one of another type."""
    cloud, region, _, capacity, system = key
    return (cloud, region, kind.name, capacity, system)


def cluster_nodes(reading: Reading) -> ClusterNodes:
    """Give a cluster as its pools' models are made from it: its nodes and their attach limits by name."""
    snapshot = reading.source.snapshot
    return ClusterNodes(
        cloud=reading.cluster.cloud,
        state=reading.collected.state,
        nodes={node.name: node for node in snapshot.nodes},
        attach=attach_counts(snapshot.storage.csi_nodes),
    )


def rate(key: PriceKey, prices: Mapping[PriceKey, Price], extra: Extra) -> Union[Rate, str]:
    """Give what a machine priced by key costs with extra, or why it has no price.

    Its spot price is there for a regular one: no step moves a machine that pays for Windows to spot.
    """
    cloud, region, machine_type, capacity, system = key
    price = prices[key]
    if isinstance(price, str):
        return price
    spot = None if system is System.WINDOWS else prices[(cloud, region, machine_type, Capacity.SPOT, system)]
    at_spot = None if capacity is Capacity.SPOT or isinstance(spot, str) else spot
    return Rate(price, extra.fee, extra.disk, at_spot, extra.uncounted, extra.cheaper_disk)


def offers_of(
    cluster: ClusterId,
    today: ClusterState,
    planned: Mapping[Part, Sequence[Candidate]],
    prices: Mapping[PriceKey, Price],
    extras: Extras,
) -> Dict[Part, List[Offer]]:
    """Give each part's offers: its candidates that have a price, at the price its machines are bought at.

    Each costs what it would in the part's pool where it costs most.
    """
    found: Dict[Part, List[Offer]] = {}
    for part, candidates in planned.items():
        pools = sorted({machine.pool for machine in today.machines if part.has(machine)})
        found[part] = []
        for each in candidates:
            extra = dearest([extras.new(pool, each.kind) for pool in pools])
            key = (cluster.cloud, cluster.region, each.kind.name, part.capacity, System.LINUX)
            offer = offer_of(each, key, extra, prices)
            if offer is not None:
                found[part].append(offer)
    return found


def gpu_offers(
    cluster: ClusterId, today: ClusterState, planned: Planned, prices: Mapping[PriceKey, Price], extras: Extras
) -> Dict[str, List[Offer]]:
    """Give each GPU machine's offers: its candidates that have a price, bought as it is, in its pool."""
    found: Dict[str, List[Offer]] = {}
    for machine in today.machines:
        key = price_key(cluster, machine, extras)
        if key is None:
            continue
        for each in planned.gpus.get(machine.name, ()):
            offer = offer_of(each, as_type(key, each.kind), extras.new(machine.pool, each.kind), prices)
            if offer is not None:
                found.setdefault(machine.name, []).append(offer)
    return found


def offer_of(
    candidate: Candidate, key: PriceKey, extra: Optional[Extra], prices: Mapping[PriceKey, Price]
) -> Optional[Offer]:
    """Give a candidate that is priced by key and costs extra besides as an offer; None where one of them isn't known.

    What has no known cost can't be compared, so it is not offered.
    """
    cost = None if extra is None else rate(key, prices, extra)
    room = candidate.room
    if not isinstance(cost, Rate):
        return None
    return Offer(candidate.kind.name, cost, room.allocatable, room.attach, candidate.zones)


def rated(cluster: ClusterId, state: ClusterState, prices: Mapping[PriceKey, Price], extras: Extras) -> ClusterState:
    """Give the state with what each machine costs and what keeps it charged for, or why it has no price."""

    def with_rate(machine: Machine) -> Machine:
        system = extras.system(machine)
        if not machine.note and isinstance(system, str):
            return replace(machine, note=system)
        key = price_key(cluster, machine, extras)
        if key is None:
            return machine
        cost = rate(key, prices, extras.machine(machine))
        if isinstance(cost, str):
            return replace(machine, note=cost)
        return replace(machine, rate=cost, hold=extras.hold(machine))

    return replace(state, machines=tuple(map(with_rate, state.machines)))


def line_order(key: LineKey) -> Tuple[str, str, str, str]:
    """Order lines by pool, machine type and capacity, and those with a price first."""
    pool, machine_type, capacity, note = key
    return (pool, "" if machine_type is None else machine_type, "" if capacity is None else capacity.value, note)


def not_on_spot(cluster: ClusterId, after: ClusterState, prices: Mapping[PriceKey, Price]) -> Tuple[str, ...]:
    """Say why fewer of a cluster's machines run on spot than step 10 moves there, when some have no spot price."""
    names = unpriced(after)
    types = {machine.machine_type or "" for machine in after.machines if machine.name in names}
    reasons = {str(prices[(cluster.cloud, cluster.region, each, Capacity.SPOT, System.LINUX)]) for each in types}
    return (f"fewer than 20% of the machines on spot: {'; '.join(sorted(reasons))}",) if reasons else ()


def line_results(today: ClusterState, after: ClusterState) -> Tuple[LineResult, ...]:
    """Give each line's machines and cost a month, today and after the steps; an unpriced line costs nothing in both.

    A pool's lines of today come first, then those that the steps add. A line the steps add and empty again has no
    machines today or after, so it is left out; its machines at quiet times are among those after.
    """
    machines = {line_of(machine): machine for machine in (*after.machines, *today.machines)}
    before, left = Counter(map(line_of, today.machines)), Counter(map(line_of, after.machines))
    quiet = Counter(map(line_of, after.times()[-1].machines))
    costs_today, costs_after = line_months(today), line_months(after)
    results: List[LineResult] = []
    for pool in after.pools:
        lines = [line for line in machines if line[0] == pool.id]
        for line in sorted(lines, key=lambda each: (each not in before, line_order(each))):
            machine, rate = machines[line], machines[line].rate
            results.append(
                LineResult(
                    pool=pool.name,
                    kind=pool.kind,
                    machine_type=machine.machine_type,
                    capacity=None if machine.capacity is None else machine.capacity.value,
                    hourly=None if rate is None else rate.hourly,
                    note=machine.note,
                    today=before[line],
                    after=left[line],
                    quiet=quiet[line],
                    cost_today=costs_today.get(line, 0),
                    cost_after=costs_after.get(line, 0),
                )
            )
    return tuple(results)


def app_results(after: ClusterState) -> Tuple[AppResult, ...]:
    """Give each app that runs fewer copies at quiet times, by namespace and name; none when that frees no machine."""
    last = after.times()[-1]
    if len(last.machines) == len(after.machines):
        return ()
    copies = Counter(pod.workload for pod in after.pods)
    quiet = Counter(pod.workload for pod in last.pods)
    apps = [
        AppResult(app.kind, app.namespace, app.name, number, quiet[app])
        for app, number in copies.items()
        if quiet[app] < number
    ]
    return tuple(sorted(apps, key=lambda app: (app.namespace, app.name, app.kind)))


def assess(
    reading: Reading,
    types: Mapping[str, MachineType],
    prices: Mapping[PriceKey, Price],
    planned: Planned,
    extras: Extras,
) -> ClusterResult:
    """Price one cluster's machines and run the steps on it, step 4 with its planned candidates."""
    snapshot = reading.source.snapshot
    today = one_pool(rated(reading.cluster, equipped(reading.collected.state, types), prices, extras), types)
    one_big_pool = OneBigPool(today.machines)
    cheaper_types = CheaperTypes(today, offers_of(reading.cluster, today, planned.candidates, prices, extras))
    again: List[Step] = [one_big_pool, cheaper_types, one_big_pool]
    smaller_pods = SmallerPods(snapshot.usage.peaks, snapshot.limit_ranges)
    first = Pipeline(
        [
            smaller_pods,
            SpareMachines(),
            *again,
            StartUp(snapshot.limit_ranges, again),
            BarePods([StartUp(snapshot.limit_ranges, []), *again]),
        ]
    )
    held = autoscaled(snapshot.scaling.autoscalers)
    fewer_copies = FewerCopies(held if snapshot.scaling.reason is None else None)
    tail: List[Step] = [fewer_copies, Autoscalers(held), Gp3Disks(), Spot()]
    fleet, first_steps = first.run(today)
    after, last_steps = Pipeline(tail).run(fleet)
    search = Pipeline(again, tail)
    windows = windows_machines(today, types)
    arm = {} if reading.source.no_arm else offers_of(reading.cluster, today, planned.arm, prices, extras)
    arm_types = CheaperTypes(today, arm, ARM)
    own_steps: List[ManualStep] = [
        BrokenApps(broken_apps(snapshot), search),
        ScheduledJobs(job_hours(snapshot), unread_jobs(snapshot), search),
        ManagedAutoscalers(held),
        WindowsMachines(windows, unread_windows(today)),
        GpuMachines(gpu_offers(reading.cluster, today, planned, prices, extras), unread_gpus(today, types)),
        ArmMachines(Pipeline([arm_types, *again], tail), unread_arm(reading.source, planned)),
        Nights(reading.cluster.name, reading.facts.off, plan(snapshot, reading.facts, today.machines)),
    ]
    manual, left = fleet_rows(reading.cluster, fleet, search, own_steps, tail)
    if no_apps(snapshot) is True:
        # It is one to delete, so nothing else is done about it, and no machine of it is committed to.
        manual, left = (), ClusterState((), (), ())
    steps = (*first_steps, *last_steps)
    unknown = any(pod.stays == VOLUME_UNKNOWN and not pod.overhead for pod in today.pods)
    shared = sum(step.saving for step in steps if step.row == SHARED_ROW)
    return ClusterResult(
        cluster=reading.cluster,
        lines=line_results(today, after),
        steps=steps,
        workloads=workload_results(today, smaller_pods.apply(today), shared),
        apps=app_results(after),
        gpu_machines=sum(1 for machine in today.machines if machine.rate is not None and has_gpu(machine, types)),
        windows_machines=len(windows),
        not_machines=reading.collected.not_machines,
        usage=snapshot.usage.reason,
        volumes=snapshot.storage.reason if unknown else None,
        cheaper_types=planned.reasons,
        fewer_copies=snapshot.scaling.reason,
        cost_notes=(*extras.notes, *not_on_spot(reading.cluster, after, prices), *may_be_on_host(left)),
        manual=manual,
        all_day=all_day(reading.cluster, left),
        charged_anyway=charged_anyway(today),
    )


def charged_anyway(state: ClusterState) -> float:
    """Give what a cluster's machines on reserved capacity and dedicated hosts cost a month, with and without them."""
    machines = (each for each in state.machines if each.charged_anyway)
    return sum(HOURS_PER_MONTH * each.rate.hourly for each in machines if each.rate is not None)


def part_one(result: KubernetesResult) -> Tuple[Saving, ...]:
    """Give the rows the steps count in, in their order, each with what it saves on each cluster."""
    steps = {step.row: step for cluster in result.clusters for step in cluster.steps}
    return tuple(
        Saving(row, step.assumption, step.todo, counted(saved(cluster, row) for cluster in result.clusters))
        for row, step in steps.items()
    )


def saved(cluster: ClusterResult, row: str) -> Item:
    """Give what a cluster saves in a row: the sum of its steps, in whole dollars, so the rows add up exactly."""
    where = cluster.cluster
    dollars = sum(step.saving for step in cluster.steps if step.row == row)
    return Item(Kind.CLUSTER, where.name, Place(where.cloud, where.account, where.region), "", dollars)
