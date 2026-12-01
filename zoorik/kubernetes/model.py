"""The Kubernetes part's values: each cluster as the steps see it, and what the part found on it.

A cluster's state is its pools, the machines of each pool with what each costs, the pods on those machines, and the
phases: the hours of the week that other machines run in. A line is a pool's machines of one type bought one way, which
is how costs are rounded and reported. Requests are in scheduler units: CPU in millicores, memory and every other
resource in whole units, and one pod slot under "pods".
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import FrozenSet, Mapping, Optional, Sequence, Tuple, Union

from zoorik.cloud.aws import Ec2Instance
from zoorik.kubectl.api import Snapshot
from zoorik.kubectl.objects import PersistentVolume, Taint
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.pricing.machines import HOURS_PER_MONTH, AllDay, Capacity
from zoorik.savings import Place, Saving, joined

MEMORY = "memory"
PODS = "pods"
DAEMON_SET = "DaemonSet"
# The hours of a week.
WEEK = 168
# How many volumes a CSI driver that gives a node no count attaches there.
UNBOUNDED = 2**31 - 1

# A resource list, such as a pod's request, in scheduler units.
Resources = Mapping[str, int]
# A line: a pool's id, a machine type, how it is bought, and why it has no price; "" for one that has one.
LineKey = Tuple[str, Optional[str], Optional[Capacity], str]


class Hold(Enum):
    """What sets a machine apart from one that is charged for at its type's price, for the hours it runs."""

    RESERVATION = "its capacity is reserved"
    HOST = "its host is dedicated"
    # It is charged for while it runs, at a price of its own.
    TENANCY = "its hardware is dedicated"
    # The run can't tell whether something does.
    UNKNOWN = "not known"


# What keeps a machine charged for while it doesn't run.
CHARGED_ANYWAY = frozenset({Hold.RESERVATION, Hold.HOST})


@dataclass(frozen=True)
class ClusterId:
    """A cluster: its cloud, its subscription or account, its region and its name."""

    cloud: str
    account: str
    region: str
    name: str
    # An AKS cluster's resource group, as another group may have a cluster of the same name; "" for an EKS cluster.
    group: str = ""


@dataclass(frozen=True)
class ClusterRead:
    """What the run read of one cluster: its API, and the EC2 instances of its region where its nodes need them."""

    snapshot: Snapshot
    # The region's EC2 instances by id, or why they couldn't be read; read only when an EKS node's labels leave out its
    # pool or how it is bought.
    instances: Union[Mapping[str, Ec2Instance], str]
    # Each vCPU of its machines has a fee that has no price here.
    vcpu_fee: bool = False
    # Why the cluster takes no ARM machines; "" when it does.
    no_arm: str = ""
    # An AKS cluster's Windows licence, such as Windows_Server for one of the customer's own; "" for none.
    licence: str = ""
    # What sets the machines of an AKS cluster's pools apart, by the pool's id.
    holds: Mapping[str, Hold] = field(default_factory=dict)


@dataclass(frozen=True)
class Rate:
    """What a machine costs: its price and its fee an hour, its own disk a month, and the spot price it may run at."""

    # The list price; the spot price for a machine bought on spot.
    hourly: float
    fee: float = 0.0
    disk: float = 0.0
    # None for a machine on spot, and for a type with no spot price.
    spot: Optional[float] = None
    # What it costs besides that has no price here: 1 for its disk, and its vCPUs for a fee on them.
    uncounted: Tuple[int, int] = (0, 0)
    # What its own disk costs a month on gp3; None when that isn't less.
    cheaper_disk: Optional[float] = None

    @property
    def month(self) -> float:
        """Give what a machine that runs every hour costs a month."""
        return HOURS_PER_MONTH * (self.hourly + self.fee) + self.disk


@dataclass(frozen=True)
class Pool:
    """A pool of machines, by the provisioner that runs it: its kind and name."""

    # Unique in its cluster: its kind and its name.
    id: str
    name: str
    kind: str


# The pool of the machines a step makes: it has every type, and runs all the cluster's DaemonSets.
ONE_POOL = Pool("one big pool", "one big pool", "node pool")

# The pool of the machines that run for a scheduled job alone, each at its price for the job's share of the week.
JOBS_POOL = "scheduled jobs"


@dataclass(frozen=True)
class Machine:
    """A machine of a pool: where it is, its labels and taints, what it holds, and what it costs."""

    name: str
    pool: str
    # None when its node doesn't name its machine type.
    machine_type: Optional[str]
    # None when the run can't tell how it is bought.
    capacity: Optional[Capacity]
    # Its zone label; "" for a machine in no zone.
    zone: str
    labels: Mapping[str, str]
    taints: Tuple[Taint, ...]
    allocatable: Resources
    # How many volumes it takes of each CSI driver it has.
    attach: Mapping[str, int]
    # The kinds of Azure disk it takes besides standard ones: premium disks, Ultra Disk.
    gives: FrozenSet[str]
    # A machine of an AKS pool in System mode, which keeps at least one.
    system: bool
    # None when it has no price, with the reason in note; it counts in no total.
    rate: Optional[Rate] = None
    note: str = ""
    # A closed machine keeps its pods and takes no other: one with no price, with a GPU, or not on Linux.
    open: bool = True
    # The labels that a machine a step makes may have or not, whatever labels holds; none on a node.
    unsure: FrozenSet[str] = frozenset()
    # None when nothing sets it apart, as nothing does a machine a step makes.
    hold: Optional[Hold] = None

    @property
    def charged_anyway(self) -> bool:
        """Tell whether it is charged for without running: it is on reserved capacity or on a dedicated host."""
        return self.hold in CHARGED_ANYWAY


@dataclass(frozen=True)
class Workload:
    """A pod's workload: the top controller found above it, or the pod itself when nothing recreates it."""

    kind: str
    namespace: str
    name: str


@dataclass(frozen=True)
class Pod:
    """A pod on one of the cluster's machines, as a state has it: where it is and what it asks for."""

    source: ApiPod
    workload: Workload
    node: str
    # The pool it runs in: a DaemonSet's or static pod stays its pool's overhead, whichever machines a step removes.
    pool: str
    # Its request with one pod slot, as the scheduler counts it.
    request: Resources
    # What each of its containers and init containers asks, by name, and its pod-level requests before they are held
    # up to what those come to; None when it sets none.
    requests: Mapping[str, Resources]
    level: Optional[Resources]
    # The volumes its claims are bound to, and the kinds of Azure disk a machine must take for them.
    volumes: Tuple[PersistentVolume, ...]
    needs: FrozenSet[str]
    # What its images run on: the operating system, CPU architecture and Windows build of its machine today, and any
    # other architecture a step takes them to be built for.
    os: Optional[str]
    archs: FrozenSet[Optional[str]]
    build: Optional[str]
    # Why it stays on its node, such as a pod nothing would recreate; None for a pod that may move.
    stays: Optional[str]
    # Smaller pods gave each of its running containers a request for what it uses.
    sized: bool
    # Smaller pods raised one of its containers above today's request.
    raised: bool
    # Smaller pods would raise its workload, but a machine has no room for that, so it keeps today's requests.
    held: bool
    # The node labels its own rules read, once its pools' are gone: a machine unsure of one of them takes it not.
    reads: FrozenSet[str] = frozenset()

    @property
    def key(self) -> str:
        """Name the pod uniquely in its cluster."""
        return f"{self.source.namespace}/{self.source.name}"

    @property
    def overhead(self) -> bool:
        """Tell whether the pod is machine overhead: a DaemonSet's pod or a static pod, which no step packs."""
        return self.workload.kind == DAEMON_SET or self.source.static


def line_of(machine: Machine) -> LineKey:
    """Give the line a machine is in."""
    return (machine.pool, machine.machine_type, machine.capacity, machine.note)


@dataclass(frozen=True)
class Phase:
    """Hours of the week, and the machines that run and the pods on them in those hours."""

    # Of the week's.
    hours: int
    machines: Tuple[Machine, ...]
    pods: Tuple[Pod, ...]


@dataclass(frozen=True)
class ClusterState:
    """A cluster as a step leaves it: its pools, their machines, and the pods on those machines."""

    pools: Tuple[Pool, ...]
    machines: Tuple[Machine, ...]
    pods: Tuple[Pod, ...]
    # The hours in which other machines run, such as fewer of them at quiet times.
    phases: Tuple[Phase, ...] = ()
    # Every autoscaler's minimum may be lowered, those that something else sets too.
    lowered: bool = False

    def times(self) -> Tuple[Phase, ...]:
        """Give every hour of the week: the hours no phase takes, with the state's own machines, then the phases."""
        left = WEEK - sum(phase.hours for phase in self.phases)
        return (Phase(left, self.machines, self.pods), *self.phases)


@dataclass(frozen=True)
class StepResult:
    """What one step left: the cost a month before and after it, in whole dollars, and the row it counts in."""

    name: str
    row: str
    # The assumption its figure rests on, stated beside it; "" for none.
    assumption: str
    # How it is saved, DIRECT or INDIRECT.
    todo: str
    before: int
    after: int

    @property
    def saving(self) -> int:
        """Give the step's saving a month."""
        return self.before - self.after


@dataclass(frozen=True)
class LineResult:
    """A line's machines and cost a month, today and after the steps; an unpriced line has the reason instead."""

    pool: str
    kind: str
    machine_type: Optional[str]
    # regular or spot; None when the run can't tell.
    capacity: Optional[str]
    hourly: Optional[float]
    note: str
    today: int
    after: int
    # Its machines at quiet times, after the steps.
    quiet: int
    # An unpriced line counts in neither total, so its costs are 0.
    cost_today: int
    cost_after: int


@dataclass(frozen=True)
class WorkloadResult:
    """A workload's part of the saving: the CPU and memory it frees, whether it was raised or held, and its share."""

    kind: str
    namespace: str
    name: str
    # Millicores and bytes, over all its pods.
    cpu: int
    memory: int
    raised: bool
    # Raising it needs room a machine doesn't have, so it keeps today's requests.
    held: bool
    share: int


@dataclass(frozen=True)
class AppResult:
    """An app that runs fewer copies at quiet times: its copies today and at quiet times."""

    kind: str
    namespace: str
    name: str
    copies: int
    quiet: int


@dataclass(frozen=True)
class ClusterResult:
    """What the part found on one cluster: its lines, the steps' figures, each workload's share and the apps counted."""

    cluster: ClusterId
    lines: Tuple[LineResult, ...]
    steps: Tuple[StepResult, ...]
    workloads: Tuple[WorkloadResult, ...]
    apps: Tuple[AppResult, ...]
    # The priced machines that have a GPU, and those without one that run Windows, which stay as they are.
    gpu_machines: int
    windows_machines: int
    # Fargate, virtual and AKS-hosted nodes, and nodes that give pods no room: not machines the run counts.
    not_machines: int
    # Why the cluster's usage wasn't read, so its pods keep today's requests; None when it was.
    usage: Optional[str]
    # Why the pods' volumes weren't read, so the pods with volume claims stay on their nodes; None when they were, or
    # no pod stays for it.
    volumes: Optional[str]
    # Why cheaper machine types couldn't be counted on some of the cluster's parts, each reason once.
    cheaper_types: Tuple[str, ...]
    # Why fewer copies and autoscalers at quiet times couldn't be counted on the cluster; None when they could.
    fewer_copies: Optional[str]
    # What the machines' costs leave out, such as disks that couldn't be read or spot prices, each reason once.
    cost_notes: Tuple[str, ...]
    # What the customer can save on it with steps of their own, worked out on what the steps leave: a row for each.
    manual: Tuple[Saving, ...]
    # The machines that run all day at their regular price, after all those steps.
    all_day: Tuple[AllDay, ...]
    # What its machines cost a month that stays without them: reserved capacity, and dedicated hosts.
    charged_anyway: float

    @property
    def today(self) -> int:
        """Give the cost a month today of the cluster's priced machines."""
        return sum(line.cost_today for line in self.lines)

    @property
    def after(self) -> int:
        """Give the cost a month after the steps."""
        return sum(line.cost_after for line in self.lines)

    @property
    def saving(self) -> int:
        """Give the saving a month: the sum of the steps' savings."""
        return self.today - self.after


@dataclass(frozen=True)
class NotAssessed:
    """A cluster the part names with the reason, such as one that is stopped or can't be read."""

    cloud: str
    account: str
    # Empty when the cluster's record gives none.
    region: str
    name: str
    reason: str
    # Not so for one that is stopped, being made or being deleted: its cloud takes no change of it.
    runs: bool = True


@dataclass(frozen=True)
class Unread:
    """A subscription or region whose clusters couldn't be listed, and why."""

    cloud: str
    name: str
    reason: str


@dataclass(frozen=True)
class KubernetesResult:
    """The Kubernetes part's result: each assessed cluster, the clusters and scopes left out, and the totals."""

    clusters: Tuple[ClusterResult, ...]
    not_assessed: Tuple[NotAssessed, ...]
    unread: Tuple[Unread, ...]
    # Azure subscriptions' names by id.
    subscriptions: Mapping[str, str]
    # What the clusters pay for themselves and could do without, one saving for each kind of fee.
    fees: Tuple[Saving, ...] = ()
    # What they could save on the pods that their cloud runs on no machine of theirs.
    pods: Tuple[Saving, ...] = ()
    # What they pay for that nobody uses.
    unused: Tuple[Saving, ...] = ()
    # The clusters with no apps, which count there whole.
    idle: Tuple[ClusterId, ...] = ()
    # The machines that run all day at their regular price, whatever else is done.
    all_day: Tuple[AllDay, ...] = ()
    # The provider id of each node, in lowercase.
    nodes: Tuple[str, ...] = ()

    @property
    def today(self) -> int:
        """Give the cost a month today of every assessed cluster's priced machines."""
        return sum(cluster.today for cluster in self.clusters)

    def runs_on(self, machine: str) -> bool:
        """Tell whether a machine, by its id in its cloud, is one that a cluster's node is on."""
        end = f"/{machine.lower().lstrip('/')}"
        return any(node.endswith(end) for node in self.nodes)

    @property
    def manual(self) -> Tuple[Saving, ...]:
        """Give what the customer can save with steps of their own: each row once, over every assessed cluster."""
        return joined(saving for cluster in self.clusters for saving in cluster.manual)

    @property
    def places(self) -> Tuple[Place, ...]:
        """Give where each cluster is whose record gives it, those that weren't read too."""
        return places_of((*(each.cluster for each in self.clusters), *self.not_assessed))

    @property
    def with_apps(self) -> Tuple[Place, ...]:
        """Give where each cluster is that may run apps: those read that have some, and those not read that run."""
        read = (each.cluster for each in self.clusters if each.cluster not in self.idle)
        return places_of((*read, *(each for each in self.not_assessed if each.runs)))


def places_of(clusters: Sequence[Union[ClusterId, NotAssessed]]) -> Tuple[Place, ...]:
    """Give where each of the clusters is whose region is known."""
    return tuple(Place(each.cloud, each.account, each.region, each.name) for each in clusters if each.region)
