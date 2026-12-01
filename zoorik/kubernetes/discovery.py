"""Every AKS and EKS cluster the signed-in clouds hold, and how each one is read, decided from its settings.

AKS, per enabled subscription: a stopped cluster is named, and so is one whose record can't be read. A cluster whose
API server is private, or limited to authorized IP ranges, is read through az aks command invoke; it is named instead
when command invoke is turned off for it, or under --no-invoke. Any other cluster is read with kubectl, through the
kubeconfig az aks get-credentials writes in the run's temporary folder; with Entra ID sign-in, kubelogin converts it
first. EKS, per enabled region: an ACTIVE or UPDATING cluster is read with kubectl through the kubeconfig aws eks
update-kubeconfig writes; any other status is named. An EKS API server that doesn't answer is named; when its endpoint
is private only, the reason says to run this from inside its VPC.
"""

from dataclasses import dataclass
from functools import partial
from typing import Callable, Dict, List, Mapping, Optional, Protocol, Tuple, Union

from zoorik.cloud.aws import RUNNING_EKS, AwsCli, AwsScope, EksCluster
from zoorik.cloud.azure import STOPPED, AksCluster, AzureCli, AzureScope, region_of
from zoorik.cloud.fields import Unreadable
from zoorik.cloud.keys import AWS, AZURE
from zoorik.console import Progress
from zoorik.errors import ApiUnreachable, AssessmentError
from zoorik.kubectl.api import KubeApi, Snapshot
from zoorik.kubectl.direct import UNREACHABLE, Kubeconfig
from zoorik.kubectl.usage import SampleWindow
from zoorik.kubernetes.aws_facts import AwsFacts
from zoorik.kubernetes.aws_unjoined import EksMachines
from zoorik.kubernetes.azure_facts import AzureFacts
from zoorik.kubernetes.azure_unjoined import AksMachines
from zoorik.kubernetes.collect import AGENT_POOL, not_read, unmarked
from zoorik.kubernetes.facts import Facts
from zoorik.kubernetes.model import ClusterId, ClusterRead, Hold, NotAssessed, Unread
from zoorik.kubernetes.unjoined import PoolMachines
from zoorik.system.clock import Clock
from zoorik.system.workers import parallel

STOPPED_REASON = "the cluster is stopped"
NO_NAME = "a cluster with no name"
INVOKE_OFF = "command invoke is turned off for this cluster"
NO_INVOKE = (
    "its API server is private (or limited to authorized IP ranges); run without --no-invoke to read it through "
    "az aks command invoke"
)
PRIVATE_ENDPOINT = f"{UNREACHABLE}: its endpoint is private, so run this from inside its VPC"


@dataclass(frozen=True)
class Readers:
    """The two read methods, each made for one cluster."""

    direct: Callable[[Kubeconfig], KubeApi]
    # None under --no-invoke.
    invoke: Optional[Callable[[AksCluster], KubeApi]]


class Target(Protocol):
    """A cluster to read, by the read method its settings chose."""

    @property
    def cluster(self) -> ClusterId:
        """Name the cluster."""

    def read(self, window: SampleWindow) -> ClusterRead:
        """Read the cluster, its usage sampled over window."""


@dataclass(frozen=True)
class Known:
    """A cluster whose record was read: what reads its facts, and the machines its cloud lists for it."""

    cluster: ClusterId
    facts: Callable[[], Facts]
    machines: PoolMachines


@dataclass(frozen=True)
class Found:
    """A cloud's clusters: those to read, those named with the reason, and the scopes whose clusters weren't listed."""

    targets: Tuple[Target, ...]
    not_assessed: Tuple[NotAssessed, ...]
    # Those whose record was read, of both.
    known: Tuple[Known, ...]
    unread: Tuple[Unread, ...]
    # How many subscriptions or regions listed no clusters.
    empty: int
    # Azure subscriptions' names by id.
    names: Mapping[str, str]


class ClusterSource(Protocol):
    """A cloud's clusters."""

    def clusters(self, progress: Progress) -> Found:
        """List the clusters, and choose how each is read, reporting progress."""


def aks_id(record: AksCluster) -> ClusterId:
    """Name an AKS cluster: its subscription, its region, its name and its resource group."""
    return ClusterId(AZURE, record.subscription, record.location, record.name, record.resource_group)


def unreadable_aks(subscription: str, found: Unreadable) -> NotAssessed:
    """Name an AKS cluster whose record can't be read, by what its record does give."""
    region, name = region_of(found.record.known_text("location")), found.record.known_text("name") or NO_NAME
    return NotAssessed(AZURE, subscription, region, name, found.reason)


def holds(record: AksCluster) -> Dict[str, Hold]:
    """Give what keeps the machines of an AKS cluster's pools charged for, by the pool's id."""
    reserved = {f"{AGENT_POOL} {name}": Hold.RESERVATION for name in record.reserved_pools}
    return {**reserved, **{f"{AGENT_POOL} {name}": Hold.HOST for name in record.host_pools}}


def aks_read(record: AksCluster, snapshot: Snapshot) -> ClusterRead:
    """Give what was read of an AKS cluster: its API, and what its record says."""
    return ClusterRead(
        snapshot, {}, vcpu_fee=record.automatic, licence=record.licence, no_arm=record.no_arm, holds=holds(record)
    )


@dataclass(frozen=True)
class AksDirect:
    """An AKS cluster read with kubectl."""

    cli: AzureCli
    record: AksCluster
    readers: Readers

    @property
    def cluster(self) -> ClusterId:
        """Name the cluster."""
        return aks_id(self.record)

    def read(self, window: SampleWindow) -> ClusterRead:
        """Write the cluster's kubeconfig, then read the cluster with kubectl."""
        path = self.cli.write_kubeconfig(self.record)
        snapshot = self.readers.direct(Kubeconfig(path, self.record.entra_id)).read(window)
        return aks_read(self.record, snapshot)


@dataclass(frozen=True)
class AksInvoke:
    """An AKS cluster read through az aks command invoke."""

    record: AksCluster
    invoke: Callable[[AksCluster], KubeApi]

    @property
    def cluster(self) -> ClusterId:
        """Name the cluster."""
        return aks_id(self.record)

    def read(self, window: SampleWindow) -> ClusterRead:
        """Read the cluster through command invoke."""
        return aks_read(self.record, self.invoke(self.record).read(window))


class AksSource:
    """The AKS clusters of each enabled subscription of the signed-in directory."""

    def __init__(self, cli: AzureCli, scope: AzureScope, readers: Readers, facts: AzureFacts, clock: Clock) -> None:
        """List scope's clusters through cli, with their facts from facts and the time from clock."""
        self._cli = cli
        self._scope = scope
        self._readers = readers
        self._facts = facts
        self._clock = clock

    def clusters(self, progress: Progress) -> Found:
        """List each subscription's clusters, a few subscriptions at a time."""
        subscriptions = self._scope.subscriptions
        results = parallel(self._cli.clusters, [sub.id for sub in subscriptions], progress)
        targets: List[Target] = []
        named: List[NotAssessed] = []
        known: List[Known] = []
        unread: List[Unread] = []
        for sub, result in zip(subscriptions, results):
            if isinstance(result, AssessmentError):
                unread.append(Unread(AZURE, sub.name, str(result)))
                continue
            for record in sorted(result.read, key=lambda each: each.name):
                machines = AksMachines(self._cli, self._clock, record)
                known.append(Known(aks_id(record), partial(self._facts.facts, record), machines))
                way = self._way(record)
                if isinstance(way, str):
                    where, runs = aks_id(record), record.power != STOPPED
                    named.append(NotAssessed(AZURE, where.account, where.region, where.name, way, runs))
                else:
                    targets.append(way)
            named.extend(unreadable_aks(sub.id, each) for each in result.unreadable)
        empty = sum(
            1
            for result in results
            if not isinstance(result, AssessmentError) and not (result.read or result.unreadable)
        )
        names = {sub.id: sub.name for sub in subscriptions}
        return Found(tuple(targets), tuple(named), tuple(known), tuple(unread), empty, names)

    def _way(self, record: AksCluster) -> Union[Target, str]:
        """Give the read method a cluster's settings choose, or why it is not read."""
        if record.power == STOPPED:
            return STOPPED_REASON
        access = record.access
        if access is None or not (access.private_cluster or access.authorized_ip_ranges):
            return AksDirect(self._cli, record, self._readers)
        if access.run_command_disabled:
            return INVOKE_OFF
        if self._readers.invoke is None:
            return NO_INVOKE
        return AksInvoke(record, self._readers.invoke)


@dataclass(frozen=True)
class EksDirect:
    """An EKS cluster read with kubectl."""

    cli: AwsCli
    account: str
    record: EksCluster
    readers: Readers

    @property
    def cluster(self) -> ClusterId:
        """Name the cluster: its account, its region and its name."""
        return ClusterId(AWS, self.account, self.record.region, self.record.name)

    def read(self, window: SampleWindow) -> ClusterRead:
        """Write the cluster's kubeconfig, read it with kubectl, then its region's instances where a node needs one."""
        path = self.cli.write_kubeconfig(self.record.region, self.record.name)
        try:
            snapshot = self.readers.direct(Kubeconfig(path, False)).read(window)
        except ApiUnreachable:
            # Only a run inside its VPC reaches a private-only endpoint.
            if self.record.public_endpoint is not False:
                raise
            raise ApiUnreachable(PRIVATE_ENDPOINT) from None
        if not any(unmarked(node) for node in snapshot.nodes):
            return ClusterRead(snapshot, {})
        try:
            instances = self.cli.instances(self.record.region)
        except AssessmentError as error:
            return ClusterRead(snapshot, not_read(error))
        return ClusterRead(snapshot, {instance.id: instance for instance in instances.read})


def not_running(target: EksDirect) -> NotAssessed:
    """Name an EKS cluster that doesn't run, by its status."""
    where, reason = target.cluster, f"the cluster's status is {target.record.status}"
    return NotAssessed(where.cloud, where.account, where.region, where.name, reason, runs=False)


class EksSource:
    """The EKS clusters of each enabled region of the signed-in account."""

    def __init__(self, cli: AwsCli, scope: AwsScope, readers: Readers, facts: AwsFacts, clock: Clock) -> None:
        """List scope's clusters through cli, with their facts from facts and the time from clock."""
        self._cli = cli
        self._scope = scope
        self._readers = readers
        self._facts = facts
        self._clock = clock

    def clusters(self, progress: Progress) -> Found:
        """List each region's clusters, a few regions at a time."""
        regions = self._scope.regions
        results = parallel(self._region, regions, progress)
        targets: List[Target] = []
        named: List[NotAssessed] = []
        known: List[Known] = []
        unread: List[Unread] = []
        for region, result in zip(regions, results):
            if isinstance(result, AssessmentError):
                unread.append(Unread(AWS, region, str(result)))
                continue
            for way in result:
                if isinstance(way, NotAssessed):
                    named.append(way)
                    continue
                machines = EksMachines(self._cli, self._clock, way.record)
                known.append(Known(way.cluster, partial(self._facts.facts, way.record), machines))
                if way.record.status in RUNNING_EKS:
                    targets.append(way)
                else:
                    named.append(not_running(way))
        empty = sum(1 for result in results if not isinstance(result, AssessmentError) and not result)
        return Found(tuple(targets), tuple(named), tuple(known), tuple(unread), empty, {})

    def _region(self, region: str) -> List[Union[EksDirect, NotAssessed]]:
        """Read the records of a region's clusters, or why each one can't be read."""
        return [self._cluster(region, name) for name in self._cli.cluster_names(region)]

    def _cluster(self, region: str, name: str) -> Union[EksDirect, NotAssessed]:
        """Read one cluster's record."""
        try:
            record = self._cli.cluster(region, name)
        except AssessmentError as error:
            return NotAssessed(AWS, self._scope.account, region, name, f"could not read the cluster: {error}")
        return EksDirect(self._cli, self._scope.account, record, self._readers)
