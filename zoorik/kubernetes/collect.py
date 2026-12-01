"""One cluster as the steps see it: its pools by what provisions their machines, and the pods on those machines.

A node's pool is its Karpenter NodePool, its AKS node pool or its EKS managed node group; an EKS node none of them
label belongs to its Auto Scaling group. Fargate, virtual and AKS-hosted nodes, and nodes that give pods no room, are
not machines: they are counted, and their pods left out. A machine's type, zone, CPU architecture and OS come from its
labels, and so does how it is bought; what an EKS node's labels leave out of its pool and of how it is bought, its EC2
instance says. A pod's workload is the top controller found above it. A machine with a pod whose volume claim the run
can't follow to a volume takes no more volumes than the run knows on it, since that volume may hold its other slots.
"""

from collections import Counter
from dataclasses import dataclass, replace
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from zoorik.cloud.aws import GROUP_TAG, Ec2Instance
from zoorik.cloud.azure import node_subscription
from zoorik.cloud.keys import AWS
from zoorik.errors import AssessmentError
from zoorik.kubectl.api import Snapshot, Storage
from zoorik.kubectl.objects import CsiNode, Node, OwnerRef, PersistentVolume
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.quantity import CPU
from zoorik.kubernetes.catalogue import disk_needs
from zoorik.kubernetes.model import (
    MEMORY,
    PODS,
    UNBOUNDED,
    ClusterId,
    ClusterRead,
    ClusterState,
    Machine,
    Pod,
    Pool,
    Workload,
)
from zoorik.kubernetes.placement import (
    ARCH_LABEL,
    BUILD_LABEL,
    OS_LABEL,
    ZONE_LABEL,
    bound_to_one_node,
    pod_request,
    requests_of,
    selects_namespaces_by_label,
)
from zoorik.pricing.machines import Capacity

TYPE_LABEL = "node.kubernetes.io/instance-type"
NODE_POOL_LABEL = "karpenter.sh/nodepool"
CAPACITY_LABEL = "karpenter.sh/capacity-type"
AGENT_POOL_LABEL = "kubernetes.azure.com/agentpool"
MODE_LABEL = "kubernetes.azure.com/mode"
SCALE_SET_PRIORITY_LABEL = "kubernetes.azure.com/scalesetpriority"
NODE_GROUP_LABEL = "eks.amazonaws.com/nodegroup"
GROUP_CAPACITY_LABEL = "eks.amazonaws.com/capacityType"
# Karpenter's labels on a machine whose capacity was reserved on AWS.
RESERVATION_TYPE_LABEL = "karpenter.k8s.aws/capacity-reservation-type"
INTERRUPTIBLE_LABEL = "karpenter.k8s.aws/capacity-reservation-interruptible"
# How EKS runs a node that is in no node group.
COMPUTE_TYPE_LABEL = "eks.amazonaws.com/compute-type"
AUTO_MODE = "auto"
FARGATE = "fargate"
# Fargate nodes and virtual nodes run each pod on capacity of their own, which no pool's machines hold.
NOT_MACHINES = ((COMPUTE_TYPE_LABEL, FARGATE), ("type", "virtual-kubelet"))
# Every pod takes some of each, so a node that gives none of one holds no pod.
NEEDED = (CPU, MEMORY, PODS)
LINUX = "linux"
WINDOWS = "windows"
SYSTEM_MODE = "system"
SPOT_PRIORITY = "spot"
RESERVED = "reserved"
CAPACITY_BLOCK = "capacity-block"
INTERRUPTIBLE = "interruptible"
# What the labels of Karpenter and of EKS managed node groups say. A machine on reserved capacity is billed on demand.
CAPACITIES = {
    "spot": Capacity.SPOT,
    "on-demand": Capacity.REGULAR,
    RESERVED: Capacity.REGULAR,
    "SPOT": Capacity.SPOT,
    "ON_DEMAND": Capacity.REGULAR,
}
# EC2 leaves InstanceLifecycle out for an on-demand instance.
LIFECYCLES = {None: Capacity.REGULAR, "spot": Capacity.SPOT}
# A pool's kind names what provisions its machines.
NODE_POOL = "NodePool"
AGENT_POOL = "node pool"
NODE_GROUP = "node group"
SCALING_GROUP = "Auto Scaling group"
LONE_NODE = "node"
NO_INSTANCE = "its EC2 instance was not found"
# A pod no controller would recreate is its own workload.
BARE = "Pod"
TOP_KINDS = ("ReplicaSet", "Job")
# Why a pod stays on its node.
NO_CONTROLLER = "nothing would recreate it"
LOCAL_VOLUME = "its volume is bound to its node"
VOLUME_UNKNOWN = "its volume claim is not bound to a volume the run read"
NAMESPACES_BY_LABEL = "its required affinity selects namespaces by label"
DEVICE_CLAIM = "its device claim is bound to its node"

# The controller of each ReplicaSet and Job, by its kind, namespace and name.
Owners = Mapping[Tuple[str, str, str], OwnerRef]
# What each of a pod's claims is bound to.
Bound = Tuple[Optional[PersistentVolume], ...]


@dataclass(frozen=True)
class Membership:
    """The pool a node is in, how its machine is bought, and why it has no price when it can't have one."""

    kind: str
    name: str
    system: bool
    # None when the run can't tell how the machine is bought.
    capacity: Optional[Capacity]
    note: str

    @property
    def pool(self) -> str:
        """Name the pool uniquely in its cluster: its kind and its name."""
        return f"{self.kind} {self.name}"


@dataclass(frozen=True)
class Collected:
    """A cluster as the steps see it, and how many of its nodes are not machines."""

    state: ClusterState
    not_machines: int


def holds_pods(node: Node) -> bool:
    """Tell whether pods run in a node's own room: it isn't a Fargate or virtual node, and gives them some."""
    elsewhere = any(node.labels.get(key) == value for key, value in NOT_MACHINES)
    return not elsewhere and all(node.allocatable.get(resource, 0) > 0 for resource in NEEDED)


def not_machine(cluster: ClusterId, node: Node) -> bool:
    """Tell whether a node is not a machine of the cluster's: Fargate, virtual, with no room for pods, or AKS-hosted.

    The VM of a node AKS hosts is in a subscription other than the cluster's, which no VM of the user's nodes is.
    """
    subscription = None if node.provider_id is None else node_subscription(node.provider_id)
    return not holds_pods(node) or subscription not in (None, cluster.account.lower())


def bought(labels: Mapping[str, str]) -> Optional[str]:
    """Give what a machine's labels say of how it is bought; None when they leave it or its pool out.

    Karpenter calls a machine of a Capacity Block or of an interruptible reservation reserved too. Neither is billed on
    demand, so each has a name of its own.
    """
    if NODE_POOL_LABEL not in labels:
        return labels.get(GROUP_CAPACITY_LABEL) if NODE_GROUP_LABEL in labels else None
    value = labels.get(CAPACITY_LABEL)
    if value == RESERVED and labels.get(RESERVATION_TYPE_LABEL) == CAPACITY_BLOCK:
        return CAPACITY_BLOCK
    if value == RESERVED and labels.get(INTERRUPTIBLE_LABEL) == "true":
        return INTERRUPTIBLE
    return value


def unmarked(node: Node) -> bool:
    """Tell whether an EKS machine's labels leave out its pool or how it is bought, so its EC2 instance says."""
    return holds_pods(node) and bought(node.labels) is None


def instance_id(node: Node) -> Optional[str]:
    """Give the EC2 instance id at the end of a node's provider id, such as aws:///eu-west-1a/i-0abc."""
    return None if node.provider_id is None else node.provider_id.rsplit("/", 1)[-1]


def not_read(error: AssessmentError) -> str:
    """Say why an EKS machine's EC2 instance isn't known."""
    return f"could not read its EC2 instance: {error}"


def priced_or_why(value: Optional[str], capacity: Optional[Capacity]) -> str:
    """Say why a machine bought some way has no price; "" when its capacity is known."""
    if capacity is not None:
        return ""
    return "its node doesn't say how it is bought" if value is None else f"{value} capacity is not priced"


class Memberships:
    """Finds each node's pool from its labels and, on EKS, from its EC2 instance."""

    def __init__(self, cloud: str, read: ClusterRead) -> None:
        """Look nodes up in read's instances, by the rules of cloud."""
        self._cloud = cloud
        self._instances = read.instances

    def of(self, node: Node) -> Membership:
        """Give a machine's pool, by the first provisioner whose label it carries."""
        if self._cloud == AWS:
            return self._eks(node)
        labels = node.labels
        if NODE_POOL_LABEL in labels:
            return node_pool(labels)
        if AGENT_POOL_LABEL in labels:
            return agent_pool(labels)
        return Membership(LONE_NODE, node.name, False, None, "its node names no node pool")

    def _eks(self, node: Node) -> Membership:
        """Give an EKS machine's pool and how it is bought; what its labels leave out, its EC2 instance says."""
        labels = node.labels
        kind, name = LONE_NODE, node.name
        if NODE_POOL_LABEL in labels:
            kind, name = NODE_POOL, labels[NODE_POOL_LABEL]
        elif NODE_GROUP_LABEL in labels:
            kind, name = NODE_GROUP, labels[NODE_GROUP_LABEL]
        value = bought(labels)
        if value is not None:
            capacity = CAPACITIES.get(value)
            return Membership(kind, name, False, capacity, priced_or_why(value, capacity))
        instance = self._instance(node)
        if isinstance(instance, str):
            return Membership(kind, name, False, None, instance)
        group = None if instance.tags is None else instance.tags.get(GROUP_TAG)
        if kind == LONE_NODE and group is not None:
            kind, name = SCALING_GROUP, group
        capacity = LIFECYCLES.get(instance.lifecycle)
        return Membership(kind, name, False, capacity, priced_or_why(instance.lifecycle, capacity))

    def _instance(self, node: Node) -> Union[Ec2Instance, str]:
        """Find an EKS machine's EC2 instance, or say why it isn't known."""
        if isinstance(self._instances, str):
            return self._instances
        key = instance_id(node)
        instance = None if key is None else self._instances.get(key)
        return NO_INSTANCE if instance is None else instance


def node_pool(labels: Mapping[str, str]) -> Membership:
    """Give an AKS machine's Karpenter NodePool, bought as its capacity-type label says."""
    value = bought(labels)
    capacity = None if value is None else CAPACITIES.get(value)
    return Membership(NODE_POOL, labels[NODE_POOL_LABEL], False, capacity, priced_or_why(value, capacity))


def agent_pool(labels: Mapping[str, str]) -> Membership:
    """Give an AKS node's node pool, from its labels: AKS labels a spot node, and no regular one of a scale set."""
    capacity = Capacity.SPOT if labels.get(SCALE_SET_PRIORITY_LABEL) == SPOT_PRIORITY else Capacity.REGULAR
    return Membership(AGENT_POOL, labels[AGENT_POOL_LABEL], labels.get(MODE_LABEL) == SYSTEM_MODE, capacity, "")


def line_note(membership: Membership, machine_type: Optional[str], oses: Sequence[Optional[str]]) -> str:
    """Say why a line's machines have no price, or "" when the price list may have one."""
    if membership.note:
        return membership.note
    if machine_type is None:
        return "its nodes don't name their machine type"
    if any(os not in (LINUX, WINDOWS) for os in oses):
        return "only Linux and Windows machines are priced"
    return ""


def attach_counts(csi_nodes: Sequence[CsiNode]) -> Dict[str, Dict[str, int]]:
    """Give how many volumes each CSI driver of a node can attach there, by the node's name."""
    return {
        csi.name: {driver: UNBOUNDED if count is None else count for driver, count in csi.drivers.items()}
        for csi in csi_nodes
    }


def machines_and_pools(cluster: ClusterId, read: ClusterRead) -> Tuple[Tuple[Machine, ...], Tuple[Pool, ...]]:
    """Give the cluster's machines and their pools; a pool is a system pool when any of its machines says so."""
    memberships = Memberships(cluster.cloud, read)
    lines: Dict[Tuple[str, Optional[str], Optional[Capacity]], List[Tuple[Node, Membership]]] = {}
    for node in read.snapshot.nodes:
        if not not_machine(cluster, node):
            membership = memberships.of(node)
            key = (membership.pool, node.labels.get(TYPE_LABEL), membership.capacity)
            lines.setdefault(key, []).append((node, membership))
    system = {each.pool for members in lines.values() for _, each in members if each.system}
    attach = attach_counts(read.snapshot.storage.csi_nodes)
    machines: List[Machine] = []
    pools: Dict[str, Pool] = {}
    for (pool, machine_type, capacity), members in lines.items():
        membership = members[0][1]
        note = line_note(membership, machine_type, [node.labels.get(OS_LABEL) for node, _ in members])
        pools.setdefault(pool, Pool(pool, membership.name, membership.kind))
        machines.extend(
            Machine(
                name=node.name,
                pool=pool,
                machine_type=machine_type,
                capacity=capacity,
                zone=node.labels.get(ZONE_LABEL, ""),
                labels=node.labels,
                taints=node.taints,
                allocatable=node.allocatable,
                attach=attach.get(node.name, {}),
                gives=frozenset(),
                system=pool in system,
                note=note,
            )
            for node, _ in members
        )
    by_name = sorted(machines, key=lambda machine: machine.name)
    return tuple(by_name), tuple(pools[pool] for pool in sorted(pools))


def owners_of(snapshot: Snapshot) -> Owners:
    """Give the controller of each ReplicaSet and Job that has one."""
    return {(owned.kind, owned.namespace, owned.name): owned.controller for owned in snapshot.owners}


def workload_of(pod: ApiPod, owners: Owners) -> Workload:
    """Give the pod's workload: the controller above its ReplicaSet or Job, else its own controller, else itself."""
    controller = pod.controller
    if controller is None or pod.static:
        return Workload(BARE, pod.namespace, pod.name)
    if controller.kind in TOP_KINDS:
        above = owners.get((controller.kind, pod.namespace, controller.name))
        if above is not None:
            return Workload(above.kind, pod.namespace, above.name)
    return Workload(controller.kind, pod.namespace, controller.name)


def volumes_of(storage: Storage) -> Callable[[ApiPod], Bound]:
    """Give what tells the volume that each of a pod's claims is bound to; None for one that isn't, or isn't read."""
    claims = {(claim.namespace, claim.name): claim.volume_name for claim in storage.claims}
    volumes = {volume.name: volume for volume in storage.volumes}

    def of(pod: ApiPod) -> Bound:
        names = (claims.get((pod.namespace, claim)) for claim in pod.claims)
        return tuple(None if name is None else volumes.get(name) for name in names)

    return of


def stays(pod: ApiPod, bound: Bound) -> Optional[str]:
    """Say why a pod stays on its node, by what its claims are bound to; None for a pod that may move."""
    if None in bound:
        return VOLUME_UNKNOWN
    if any(volume is not None and bound_to_one_node(volume) for volume in bound):
        return LOCAL_VOLUME
    if selects_namespaces_by_label(pod):
        return NAMESPACES_BY_LABEL
    if pod.device_claims:
        return DEVICE_CLAIM
    return NO_CONTROLLER if pod.controller is None else None


def known_slots(machine: Machine, pods: Sequence[Pod]) -> Machine:
    """Give a machine attach limits of the volumes known on it today, those of its overhead left out."""
    on_it = (pod for pod in pods if pod.node == machine.name and not pod.overhead)
    known = {volume.name: volume.driver for pod in on_it for volume in pod.volumes}
    taken = Counter(known.values())
    attach = {
        driver: limit if limit == UNBOUNDED else min(limit, taken[driver]) for driver, limit in machine.attach.items()
    }
    return replace(machine, attach=attach)


def with_disks(machines: Sequence[Machine], pods: Sequence[Pod]) -> Tuple[Machine, ...]:
    """Give machines with the kinds of Azure disk they take, as a pod on a machine of their pool and type shows."""
    kinds = {machine.name: (machine.pool, machine.machine_type) for machine in machines}
    used: Dict[Tuple[str, Optional[str]], Set[str]] = {}
    for pod in pods:
        used.setdefault(kinds[pod.node], set()).update(pod.needs)
    return tuple(replace(machine, gives=frozenset(used.get(kinds[machine.name], ()))) for machine in machines)


def collect(cluster: ClusterId, read: ClusterRead) -> Collected:
    """Give the cluster's pools, machines and placed pods as the steps see them."""
    snapshot = read.snapshot
    machines, pools = machines_and_pools(cluster, read)
    by_name = {machine.name: machine for machine in machines}
    owners = owners_of(snapshot)
    bound_to = volumes_of(snapshot.storage)
    pods: List[Pod] = []
    # The machines with a pod whose claim the run can't follow to a volume.
    unknown: Set[str] = set()
    for source in snapshot.pods:
        machine = None if source.node is None else by_name.get(source.node)
        if machine is None:
            # A pod not placed yet, or on a node that is not a machine, holds no machine's room.
            continue
        bound = bound_to(source)
        if None in bound:
            unknown.add(machine.name)
        known = tuple(volume for volume in bound if volume is not None)
        requests = requests_of(source)
        pods.append(
            Pod(
                source=source,
                workload=workload_of(source, owners),
                node=machine.name,
                pool=machine.pool,
                request=pod_request(source, requests, source.requests),
                requests=requests,
                level=source.requests,
                volumes=known,
                needs=disk_needs(known),
                os=machine.labels.get(OS_LABEL),
                archs=frozenset({machine.labels.get(ARCH_LABEL)}),
                build=machine.labels.get(BUILD_LABEL),
                stays=stays(source, bound),
                sized=False,
                raised=False,
                held=False,
            )
        )
    machines = tuple(known_slots(each, pods) if each.name in unknown else each for each in machines)
    not_machines = sum(1 for node in snapshot.nodes if not_machine(cluster, node))
    placed = tuple(sorted(pods, key=lambda pod: pod.key))
    return Collected(ClusterState(pools, with_disks(machines, placed), placed), not_machines)
