"""The one placement checker every step uses: where Kubernetes would let a pod run, and what each machine holds.

A pod fits a machine when its request fits what the machine has left, its node selection and tolerations allow the
machine, its DoNotSchedule spread holds as the scheduler counts it, its volumes reach the machine, which has their
drivers and takes their kinds of disk, its required pod affinity and anti-affinity hold both ways, its host ports are
free, and the machine runs the OS and Windows build of the pod's machine today, and a CPU architecture that the pod's
images run on: that machine's, unless a step adds another. A machine that a step makes takes no pod whose rules read a
label it may have or not.
"""

from collections import Counter
from dataclasses import dataclass, field, replace
from typing import AbstractSet, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, Union

from zoorik.cloud.keys import TOPOLOGY_DOMAINS
from zoorik.kubectl.objects import (
    DO_NOT_SCHEDULE,
    AffinityTerm,
    Container,
    HostPort,
    InitContainer,
    LabelSelector,
    NodeSelectorTerm,
    PersistentVolume,
    Requirement,
    SpreadConstraint,
    Taint,
    Toleration,
)
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.quantity import CPU
from zoorik.kubernetes.model import MEMORY, ONE_POOL, PODS, ClusterState, Machine, Pod, Resources, Workload

HOSTNAME = "kubernetes.io/hostname"
OS_LABEL = "kubernetes.io/os"
ARCH_LABEL = "kubernetes.io/arch"
# Only a Windows machine has one.
BUILD_LABEL = "node.kubernetes.io/windows-build"
ZONE_LABEL = "topology.kubernetes.io/zone"
# The labels that come from a machine's type, by key and by key prefix.
TYPE_LABEL_KEYS = (
    "node.kubernetes.io/instance-type",
    "beta.kubernetes.io/instance-type",
    "kubernetes.azure.com/accelerator",
    "kubernetes.azure.com/sku-cpu",
    "kubernetes.azure.com/sku-memory",
)
TYPE_LABEL_PREFIXES = (
    "karpenter.k8s.aws/instance-",
    "eks.amazonaws.com/instance-",
    "karpenter.azure.com/sku-",
    "feature.node.kubernetes.io/",
)
# Those of them that only a machine with a GPU has.
GPU_LABELS = (
    "kubernetes.azure.com/accelerator",
    "karpenter.k8s.aws/instance-gpu-",
    "eks.amazonaws.com/instance-gpu-",
    "karpenter.azure.com/sku-gpu-name",
    "karpenter.azure.com/sku-gpu-manufacturer",
)
# What the names of the labels that say where a machine is start with, such as zone and zone-id.
ZONE_NAMES = ("zone", "region")
# Only these taint effects keep a pod off a machine; PreferNoSchedule is a preference.
BLOCKING_EFFECTS = ("NoSchedule", "NoExecute")
# The one field a node selector term's matchFields may name.
NODE_NAME_FIELD = "metadata.name"
# A spread constraint's node policies: nodeAffinityPolicy is Honor unless set to Ignore, nodeTaintsPolicy the other way.
IGNORE = "Ignore"
HONOR = "Honor"
# The resources a pod-level request may set, standing in for its containers' total.
POD_LEVEL_RESOURCES = (CPU, MEMORY)


# ---------------------------------------------------------------- a pod's request, as the scheduler counts it


def added(first: Resources, second: Resources) -> Dict[str, int]:
    """Add two resource lists."""
    return {key: first.get(key, 0) + second.get(key, 0) for key in {*first, *second}}


def largest(first: Resources, second: Resources) -> Dict[str, int]:
    """Keep the larger of two resource lists, resource by resource."""
    return {key: max(first.get(key, 0), second.get(key, 0)) for key in {*first, *second}}


def demand_of(pods: Sequence[Pod]) -> Dict[str, int]:
    """Total the pods' requests."""
    total: Dict[str, int] = {}
    for pod in pods:
        total = added(total, pod.request)
    return total


def every_container(pod: ApiPod) -> Tuple[Union[Container, InitContainer], ...]:
    """Give the pod's containers and init containers."""
    return (*pod.containers, *pod.init_containers)


def requests_of(pod: ApiPod) -> Dict[str, Resources]:
    """Give the requests of each of the pod's containers and init containers, by name, as the API server stores them."""
    return {container.name: container.requests for container in every_container(pod)}


def limits_of(pod: ApiPod) -> Dict[str, Resources]:
    """Give the limits of each of the pod's containers and init containers, by name."""
    return {container.name: container.limits for container in every_container(pod)}


def pod_total(pod: ApiPod, lists: Mapping[str, Resources], pod_level: Optional[Resources]) -> Dict[str, int]:
    """Total one list of each container's resources, by name, as Kubernetes totals a pod's requests or limits.

    It is the larger of what the containers and sidecars run with and what each init container starts with, beside the
    sidecars started before it. Pod-level resources stand in for the resources they set.
    """
    total: Dict[str, int] = {}
    for container in pod.containers:
        total = added(total, lists[container.name])
    sidecars: Dict[str, int] = {}
    starting: Dict[str, int] = {}
    for init in pod.init_containers:
        if init.sidecar:
            total = added(total, lists[init.name])
            sidecars = added(sidecars, lists[init.name])
            starting = largest(starting, sidecars)
        else:
            starting = largest(starting, added(lists[init.name], sidecars))
    total = largest(total, starting)
    if pod_level is not None:
        total.update({key: value for key, value in pod_level.items() if key in POD_LEVEL_RESOURCES})
    return total


def pod_request(pod: ApiPod, requests: Mapping[str, Resources], pod_level: Optional[Resources]) -> Dict[str, int]:
    """Give the pod's request as the scheduler counts it: its total, its overhead, and one pod slot."""
    return added(added(pod_total(pod, requests, pod_level), pod.overhead), {PODS: 1})


# ---------------------------------------------------------------- machine labels


def type_label(key: str) -> bool:
    """Tell whether a label comes from the machine's type."""
    return key in TYPE_LABEL_KEYS or key.startswith(TYPE_LABEL_PREFIXES)


def gpu_label(key: str) -> bool:
    """Tell whether a label is one that only a machine with a GPU has."""
    return key.startswith(GPU_LABELS)


def zone_label(key: str) -> bool:
    """Tell whether a label says which zone or region a machine is in, the platform's way or a CSI driver's."""
    domain, _, name = key.partition("/")
    return domain.startswith(TOPOLOGY_DOMAINS) and name.startswith(ZONE_NAMES)


def name_labels(machine: Machine) -> FrozenSet[str]:
    """Name the labels that hold a machine's name, such as a local volume driver's: another machine has its own."""
    names = (machine.name, machine.labels.get(HOSTNAME))
    return frozenset(key for key, value in machine.labels.items() if value in names)


# ---------------------------------------------------------------- selectors


def requirement_holds(requirement: Requirement, value: Optional[str]) -> bool:
    """Tell whether a label's value, None when the label is missing, meets one requirement."""
    operator = requirement.operator
    if operator in ("In", "NotIn"):
        found = value is not None and value in requirement.values
        return found if operator == "In" else not found
    if operator in ("Exists", "DoesNotExist"):
        return (value is not None) == (operator == "Exists")
    if operator in ("Gt", "Lt") and value is not None and len(requirement.values) == 1:
        return compares(operator, value, requirement.values[0])
    return False


def compares(operator: str, value: str, bound: str) -> bool:
    """Tell whether a label's value is greater (Gt) or less (Lt) than a bound, both as whole numbers."""
    try:
        number, limit = int(value), int(bound)
    except ValueError:
        # A value that is not a whole number meets neither comparison, as the API server decides.
        return False
    return number > limit if operator == "Gt" else number < limit


@dataclass(frozen=True)
class Selector:
    """A label selector, in a form that can key the counts a board keeps."""

    labels: Tuple[Tuple[str, str], ...]
    expressions: Tuple[Requirement, ...]

    def selects(self, labels: Mapping[str, str]) -> bool:
        """Tell whether the selector selects labels; an empty selector selects every set of labels."""
        if any(labels.get(key) != value for key, value in self.labels):
            return False
        return all(requirement_holds(item, labels.get(item.key)) for item in self.expressions)


# The selector that selects every pod.
EVERY_POD = Selector((), ())


def selector_of(
    selector: Optional[LabelSelector], match: Sequence[str], mismatch: Sequence[str], owner: Mapping[str, str]
) -> Optional[Selector]:
    """Read a label selector with its owner's values of matchLabelKeys added and of mismatchLabelKeys excluded.

    None selects no pods. A key the owner has no label for is left out, as the scheduler leaves it out.
    """
    if selector is None:
        return None
    added_keys = tuple(Requirement(key, "In", (owner[key],)) for key in match if key in owner)
    excluded = tuple(Requirement(key, "NotIn", (owner[key],)) for key in mismatch if key in owner)
    return Selector(tuple(sorted(selector.match_labels.items())), (*selector.match_expressions, *added_keys, *excluded))


def selected(selector: Optional[Selector], labels: Mapping[str, str]) -> bool:
    """Tell whether a selector, which may select nothing, selects labels."""
    return selector is not None and selector.selects(labels)


# ---------------------------------------------------------------- the rules that need no other pod


def term_matches(term: NodeSelectorTerm, labels: Mapping[str, str], name: str) -> bool:
    """Tell whether a machine meets one node selector term; an empty term meets nothing."""
    if not term.match_expressions and not term.match_fields:
        return False
    fields_hold = all(
        requirement_holds(item, name if item.key == NODE_NAME_FIELD else None) for item in term.match_fields
    )
    return fields_hold and all(requirement_holds(item, labels.get(item.key)) for item in term.match_expressions)


def node_selected(pod: ApiPod, labels: Mapping[str, str], name: str) -> bool:
    """Tell whether the pod's node selector and required node affinity allow a machine."""
    if any(labels.get(key) != value for key, value in pod.node_selector.items()):
        return False
    return pod.node_affinity is None or any(term_matches(term, labels, name) for term in pod.node_affinity)


def tolerates(toleration: Toleration, taint: Taint) -> bool:
    """Tell whether one toleration tolerates one taint, as the scheduler decides."""
    if toleration.effect and toleration.effect != taint.effect:
        return False
    if toleration.key and toleration.key != taint.key:
        return False
    if toleration.operator == "Exists":
        return True
    # A missing operator means Equal, and a missing value is the empty value.
    return toleration.operator in (None, "Equal") and (toleration.value or "") == (taint.value or "")


def tolerated(tolerations: Sequence[Toleration], taints: Sequence[Taint]) -> bool:
    """Tell whether the tolerations cover every NoSchedule and NoExecute taint."""
    blocking = (taint for taint in taints if taint.effect in BLOCKING_EFFECTS)
    return all(any(tolerates(toleration, taint) for toleration in tolerations) for taint in blocking)


def volumes_reach(volumes: Sequence[PersistentVolume], labels: Mapping[str, str], name: str) -> bool:
    """Tell whether every volume's required node affinity, a zone or a node, allows the machine."""
    return all(
        volume.node_affinity is None or any(term_matches(term, labels, name) for term in volume.node_affinity)
        for volume in volumes
    )


def same_platform(pod: Pod, labels: Mapping[str, str]) -> bool:
    """Tell whether the machine runs the OS, CPU architecture and Windows build that the pod's images need."""
    system = (labels.get(OS_LABEL), labels.get(BUILD_LABEL)) == (pod.os, pod.build)
    return system and labels.get(ARCH_LABEL) in pod.archs


def host_ports(pod: ApiPod) -> FrozenSet[HostPort]:
    """Name the host ports the pod's containers and sidecars take on their machine, as the scheduler counts them."""
    ports = {port for container in pod.containers for port in container.host_ports}
    ports.update(port for init in pod.init_containers if init.sidecar for port in init.host_ports)
    return frozenset(ports)


@dataclass
class Room:
    """What a machine has left for pods: its free resources, the host ports taken, and its volumes by CSI driver."""

    free: Dict[str, int]
    ports: Set[HostPort]
    volumes: Dict[str, Set[str]] = field(default_factory=dict)

    def take(self, pod: Pod) -> None:
        """Give the machine's room to a pod."""
        for resource, amount in pod.request.items():
            self.free[resource] = self.free.get(resource, 0) - amount
        self.ports.update(host_ports(pod.source))
        for volume in pod.volumes:
            if volume.driver is not None:
                self.volumes.setdefault(volume.driver, set()).add(volume.name)


def resources_fit(request: Resources, room: Room) -> bool:
    """Tell whether a request fits the machine's free resources; a resource it asks nothing of never refuses it."""
    return all(amount <= max(0, room.free.get(resource, 0)) for resource, amount in request.items())


def attach_fits(volumes: Sequence[PersistentVolume], attach: Mapping[str, int], room: Room) -> bool:
    """Tell whether the volumes the pod adds fit each CSI driver's attach limit on the machine, a shared volume once.

    The scheduler never refuses a pod for the limit of a driver it adds no volume of. A machine without a volume's
    driver can't mount it.
    """
    new: Dict[str, Set[str]] = {}
    for volume in volumes:
        if volume.driver is not None and volume.name not in room.volumes.get(volume.driver, ()):
            new.setdefault(volume.driver, set()).add(volume.name)
    return all(len(room.volumes.get(driver, ())) + len(names) <= attach.get(driver, 0) for driver, names in new.items())


def allows(machine: Machine, pod: Pod) -> bool:
    """Tell whether the machine takes the pod by its labels and taints alone, whatever room and disks it has."""
    return (
        machine.unsure.isdisjoint(pod.reads)
        and node_selected(pod.source, machine.labels, machine.name)
        and tolerated(pod.source.tolerations, machine.taints)
        and volumes_reach(pod.volumes, machine.labels, machine.name)
        and same_platform(pod, machine.labels)
    )


def fits_machine(pod: Pod, machine: Machine, room: Room) -> bool:
    """Tell whether the pod fits the machine by the rules that need no other pod: all but spread and pod affinity."""
    return (
        resources_fit(pod.request, room)
        and attach_fits(pod.volumes, machine.attach, room)
        and pod.needs <= machine.gives
        and not host_ports(pod.source) & room.ports
        and allows(machine, pod)
    )


# ---------------------------------------------------------------- machine overhead


@dataclass(frozen=True)
class Overhead:
    """What every machine of a pool gives its DaemonSets and static pods: resources, pod slots, host ports and disks."""

    requests: Resources
    ports: FrozenSet[HostPort]
    # How many volumes of each CSI driver its DaemonSets' pods attach.
    volumes: Mapping[str, int]


def pool_overhead(pods: Sequence[Pod]) -> Overhead:
    """Work out a pool's machine overhead from its DaemonSet and static pods.

    It is the request of every DaemonSet with a pod in the pool (its largest pod's), plus the largest static-pod total
    on one machine; each pod's request holds its pod slot. It is as many volumes as each DaemonSet's pod attaches too.
    """
    daemons: Dict[Tuple[str, str], Resources] = {}
    disks: Dict[Tuple[str, str], Mapping[str, int]] = {}
    statics: Dict[str, Resources] = {}
    ports: Set[HostPort] = set()
    for pod in pods:
        if pod.source.static:
            statics[pod.node] = added(statics.get(pod.node, {}), pod.request)
        else:
            key = (pod.workload.namespace, pod.workload.name)
            daemons[key] = largest(daemons.get(key, {}), pod.request)
            attached = Counter(volume.driver for volume in pod.volumes if volume.driver is not None)
            disks[key] = largest(disks.get(key, {}), attached)
        ports.update(host_ports(pod.source))
    total: Resources = {}
    for request in daemons.values():
        total = added(total, request)
    static_most: Resources = {}
    for request in statics.values():
        static_most = largest(static_most, request)
    volumes: Mapping[str, int] = {}
    for most in disks.values():
        volumes = added(volumes, most)
    return Overhead(added(total, static_most), frozenset(ports), volumes)


def overheads(state: ClusterState) -> Dict[str, Overhead]:
    """Give each pool's machine overhead; the machines a step makes run the DaemonSets of every open machine."""
    closed = {machine.name for machine in state.machines if not machine.open}
    pods: Dict[str, List[Pod]] = {}
    for pod in state.pods:
        if pod.overhead:
            pods.setdefault(pod.pool, []).append(pod)
            if pod.node not in closed:
                pods.setdefault(ONE_POOL.id, []).append(pod)
    return {each: pool_overhead(pods.get(each, ())) for each in (ONE_POOL.id, *(pool.id for pool in state.pools))}


def empty_room(machine: Machine, overhead: Overhead) -> Room:
    """Give an empty machine's room: its allocatable, less its pool's overhead."""
    free = {resource: amount - overhead.requests.get(resource, 0) for resource, amount in machine.allocatable.items()}
    # Each stands for a disk of a DaemonSet's pod, under a name that no volume may have.
    volumes = {driver: {f"{driver}/{each}" for each in range(count)} for driver, count in overhead.volumes.items()}
    return Room(free, set(overhead.ports), volumes)


# ---------------------------------------------------------------- what keeps a pod on its node


def selects_namespaces_by_label(pod: ApiPod) -> bool:
    """Tell whether a required pod affinity term selects namespaces by their labels, which the run doesn't read.

    An anti-affinity term that does is taken to cover every namespace, which only keeps its pod off more machines.
    """
    return any(
        term.namespace_selector is not None
        and bool(term.namespace_selector.match_labels or term.namespace_selector.match_expressions)
        for term in pod.affinity
    )


def bound_to_one_node(volume: PersistentVolume) -> bool:
    """Tell whether a volume's required node affinity names a node, as a local volume's does."""
    return volume.node_affinity is not None and any(
        item.key == HOSTNAME for term in volume.node_affinity for item in term.match_expressions
    )


# ---------------------------------------------------------------- the rules that count the pods already placed


@dataclass(frozen=True)
class Term:
    """A required affinity term as it applies: the pods it selects, the namespaces it covers, and its topology key."""

    selector: Optional[Selector]
    # None covers every namespace.
    namespaces: Optional[FrozenSet[str]]
    key: str

    def covers(self, pod: ApiPod) -> bool:
        """Tell whether the term selects a pod."""
        return (self.namespaces is None or pod.namespace in self.namespaces) and selected(self.selector, pod.labels)


def term_of(term: AffinityTerm, owner: ApiPod) -> Term:
    """Read a pod's affinity term, its owner's matchLabelKeys and mismatchLabelKeys applied.

    A term with a namespace selector covers every namespace: an empty selector selects them all, and the run can't read
    a non-empty one, so it is taken to cover them all, which for anti-affinity only rules out more (a pod with such an
    affinity stays on its node).
    """
    selector = selector_of(term.label_selector, term.match_label_keys, term.mismatch_label_keys, owner.labels)
    if term.namespace_selector is not None:
        return Term(selector, None, term.topology_key)
    return Term(selector, frozenset(term.namespaces or (owner.namespace,)), term.topology_key)


@dataclass(frozen=True)
class Placed:
    """A pod and the machine it is on."""

    pod: Pod
    machine: Machine
    # Whether it surely is, as a DaemonSet's pod on a machine a step makes may not be.
    sure: bool = True


def domain(machine: Machine, key: str) -> Tuple[Optional[str], ...]:
    """Give the value of a topology key on a machine, None where it may be any; nothing where the key isn't on it."""
    if key in machine.unsure:
        return (None,)
    return (machine.labels[key],) if key in machine.labels else ()


def domains(terms: Sequence[Term], machine: Machine) -> Set[Tuple[str, str]]:
    """Give the domains of terms that a machine is in, each with its topology key."""
    return {(term.key, machine.labels[term.key]) for term in terms if term.key in machine.labels}


# A key the board keeps counts under: one label a selector names by its value, or None for a selector that names none.
Mark = Optional[Tuple[str, str]]


def marks(pod: ApiPod) -> Tuple[Mark, ...]:
    """Give the marks a pod is kept under: every selector that selects it is under one of them."""
    return (None, *pod.labels.items())


def mark_of(selector: Optional[Selector]) -> Mark:
    """Give a selector's mark: a label every pod it selects carries, or None when it names none by its value."""
    return selector.labels[0] if selector is not None and selector.labels else None


@dataclass(frozen=True)
class Daemons:
    """The DaemonSet and static pods that other pods' rules count, or whose own rules count other pods."""

    # Those of each machine of the cluster, by its name.
    running: Mapping[str, Sequence[Pod]]
    # One of each DaemonSet of the open machines, which a machine that a step makes may run.
    new: Sequence[Pod]
    # The DaemonSets that every open machine runs, so that a new one surely does, if its labels allow it.
    everywhere: AbstractSet[Workload]

    def on(self, machine: Machine) -> Sequence[Placed]:
        """Give those on a machine."""
        if machine.pool == ONE_POOL.id:
            return [Placed(pod, machine, pod.workload in self.everywhere and allows(machine, pod)) for pod in self.new]
        return [Placed(pod, machine) for pod in self.running.get(machine.name, ())]


def daemons_of(state: ClusterState) -> Daemons:
    """Give a state's DaemonSet and static pods as the packings count them."""
    terms: Set[Term] = set()
    for source in (pod.source for pod in state.pods):
        terms.update(term_of(item, source) for item in (*source.affinity, *source.anti_affinity))
        for item in source.spread:
            selector = selector_of(item.label_selector, item.match_label_keys, (), source.labels)
            terms.add(Term(selector, frozenset({source.namespace}), item.topology_key))
    closed = {machine.name for machine in state.machines if not machine.open}
    today = {pod.node for pod in state.pods if pod.overhead} - closed
    today.update(machine.name for machine in state.machines if machine.open and machine.pool != ONE_POOL.id)
    counted: Dict[Workload, bool] = {}
    running: Dict[str, List[Pod]] = {}
    nodes: Dict[Workload, Set[str]] = {}
    new: Dict[Workload, Pod] = {}
    for pod in (pod for pod in state.pods if pod.overhead):
        if pod.workload not in counted:
            rules = bool(pod.source.anti_affinity)
            counted[pod.workload] = rules or any(term.covers(pod.source) for term in terms)
        if counted[pod.workload]:
            running.setdefault(pod.node, []).append(pod)
            nodes.setdefault(pod.workload, set()).add(pod.node)
            if pod.node not in closed and not pod.source.static:
                new.setdefault(pod.workload, for_any_machine(pod))
    everywhere = frozenset(workload for workload, names in nodes.items() if today <= names)
    return Daemons(running, tuple(new.values()), everywhere)


def for_any_machine(pod: Pod) -> Pod:
    """Give a DaemonSet's pod without its machine's name, which its controller adds to its node affinity."""
    terms = [replace(term, match_fields=()) for term in pod.source.node_affinity or () if term.match_expressions]
    return replace(pod, source=replace(pod.source, node_affinity=tuple(terms) or None))


@dataclass
class Count:
    """One spread constraint's eligible machines, their domains, and the matching pods in each, kept as pods go."""

    names: Set[str]
    domains: Set[str]
    # A domain no matching pod is in holds none.
    pods: Dict[str, int]


@dataclass(frozen=True)
class Eligible:
    """The machines a spread constraint counts: the test of one, and those of the universe, added as it grows."""

    accepts: Callable[[Machine], bool]
    machines: List[Machine]


@dataclass(frozen=True)
class Spread:
    """One DoNotSchedule constraint as it stands for a pod: the matching pods per domain, and the global minimum."""

    key: str
    max_skew: int
    pods: Mapping[str, int]
    lowest: int
    # 1 when the pod's own labels match the constraint, so placing it adds to its domain.
    own: int

    def allows(self, labels: Mapping[str, str]) -> bool:
        """Tell whether placing the pod on a machine with labels keeps the skew within its maximum."""
        value = labels.get(self.key)
        return value is not None and self.pods.get(value, 0) + self.own - self.lowest <= self.max_skew

    def excess(self, labels: Mapping[str, str]) -> int:
        """Give how far the skew is past its maximum with the pod placed on a machine with labels."""
        value = labels.get(self.key)
        return 0 if value is None else max(0, self.pods.get(value, 0) - self.lowest - self.max_skew)


@dataclass(frozen=True)
class Affinity:
    """The pod's required pod affinity as it stands: the domains where a pod matching all its terms runs."""

    keys: Tuple[str, ...]
    pairs: AbstractSet[Tuple[str, str]]
    # No pod matches all its terms and the pod matches them itself, so the first pod of a group may go anywhere.
    first: bool

    def allows(self, labels: Mapping[str, str]) -> bool:
        """Tell whether a machine with labels is in a domain of every term."""
        if any(key not in labels for key in self.keys):
            return False
        return self.first or all((key, labels[key]) in self.pairs for key in self.keys)


@dataclass(frozen=True)
class Rules:
    """The rules that count placed pods, as they stand for one pod."""

    spreads: Tuple[Spread, ...]
    affinity: Optional[Affinity]
    # The domains the pod may not join: by topology key, the values its anti-affinity or a placed pod's rules out, and
    # None where that may be any of them.
    forbidden: Mapping[str, AbstractSet[Optional[str]]]

    def allow(self, machine: Machine) -> bool:
        """Tell whether these rules allow the machine."""
        labels = machine.labels
        for key, values in self.forbidden.items():
            if values and key in machine.unsure:
                return False
            if key in labels and (labels[key] in values or None in values):
                return False
        if self.affinity is not None and not self.affinity.allows(labels):
            return False
        return all(spread.allows(labels) for spread in self.spreads)


# A spread count's key: the pod's namespace, the constraint's selector and topology key, and who is eligible.
SpreadKey = Tuple[str, Optional[Selector], str, Tuple[object, ...]]


class Board:
    """One pass of a packing: the machines it counts, the machines open to pods, and every pod placed so far.

    Spread counts the domains of every machine in the universe, empty ones included, but a waiting machine, which may
    never open, counts no hostname. Only opened machines take pods' room, each after its pool's overhead. The counts
    each rule needs are kept per domain and updated as pods are placed, under one mark each, so that a pod looks only at
    the selectors that may select it.
    """

    def __init__(
        self, universe: Sequence[Machine], overheads: Mapping[str, Overhead], waiting: AbstractSet[str]
    ) -> None:
        """Start with no machine open and no pod placed; waiting names the machines that may open."""
        self._universe = {machine.name: machine for machine in universe}
        self._overheads = overheads
        self._started: Set[str] = set()
        self._waiting = set(waiting)
        self._rooms: Dict[str, Room] = {}
        self._empty: Dict[str, Room] = {}
        self._placed: Dict[Mark, List[Placed]] = {}
        self._eligible: Dict[Tuple[object, ...], Eligible] = {}
        self._spreads: Dict[Mark, Dict[SpreadKey, Count]] = {}
        self._affinities: Dict[Mark, Dict[Tuple[Term, ...], Dict[Tuple[str, str], int]]] = {}
        self._anti: Dict[Mark, Dict[Term, Set[Optional[str]]]] = {}
        # The placed pods' own anti-affinity: each term, and the domains of the pods that have it.
        self._holders: Dict[Mark, Dict[Term, Set[Optional[str]]]] = {}
        self.where: Dict[str, str] = {}

    def open(self, machine: Machine) -> None:
        """Let pods go on machine, and count its hostname."""
        self._rooms[machine.name] = empty_room(machine, self._overheads[machine.pool])
        if machine.name in self._waiting:
            self._waiting.discard(machine.name)
            for counts in self._spreads.values():
                for (_, _, topology, _), count in counts.items():
                    if topology == HOSTNAME and machine.name in count.names:
                        count.domains.add(machine.labels[HOSTNAME])

    def add(self, machine: Machine) -> None:
        """Put machine in the universe, when it isn't there yet, and count its domains."""
        if machine.name in self._universe:
            return
        self._universe[machine.name] = machine
        for key, eligible in self._eligible.items():
            if eligible.accepts(machine):
                eligible.machines.append(machine)
                for counts in self._spreads.values():
                    for (_, _, topology, eligibility), count in counts.items():
                        if eligibility == key:
                            count.names.add(machine.name)
                            count.domains.add(machine.labels[topology])

    def start(self, machine: Machine, daemons: Daemons) -> None:
        """Count, once, the DaemonSet and static pods on machine; where it isn't in the universe, for it alone."""
        if machine.name in self._started:
            return
        self._started.add(machine.name)
        found = daemons.on(machine)
        if found and machine.name not in self._universe:
            name = {key: value for key, value in machine.labels.items() if key == HOSTNAME}
            own = replace(machine, labels=name, unsure=frozenset())
            found = [replace(placed, machine=own) for placed in found]
        for placed in found:
            self._put(placed)

    def place(self, pod: Pod, machine: Machine) -> None:
        """Put pod on machine, which takes its room if it is opened, and add it to every count it matches."""
        self._put(Placed(pod, machine))
        room = self._rooms.get(machine.name)
        if room is not None:
            room.take(pod)
        self.where[pod.key] = machine.name

    def fits(self, pod: Pod, machine: Machine, rules: Rules) -> bool:
        """Tell whether pod fits machine by every rule; a machine not opened is taken as empty."""
        room = self._rooms.get(machine.name)
        if room is None:
            room = self._empty.get(machine.name)
            if room is None:
                room = self._empty[machine.name] = empty_room(machine, self._overheads[machine.pool])
        return fits_machine(pod, machine, room) and rules.allow(machine)

    def rules(self, pod: Pod) -> Rules:
        """Work out the rules that count placed pods, as they stand now, for pod."""
        affinity = self.affinity(pod.source, None) if pod.source.affinity else None
        return Rules(self._spread_of(pod.source), affinity, self._forbidden(pod.source))

    def excess(self, pod: Pod, machine: Machine) -> int:
        """Give how far the skew of a pod placed on machine is past its maximum, the most of its constraints'."""
        return max(spread.excess(machine.labels) for spread in self._spread_of(pod.source))

    def affinity(self, pod: ApiPod, where: Optional[Machine]) -> Affinity:
        """Give pod's required affinity as it stands for it; where is the machine it is on, None when it has none yet.

        A pod that its own terms select isn't another one beside itself.
        """
        terms = tuple(term_of(item, pod) for item in pod.affinity)
        met, first = self._met(terms), all(term.covers(pod) for term in terms)
        pairs: AbstractSet[Tuple[str, str]] = met.keys()
        if first and where is not None:
            own = domains(terms, where)
            pairs = {pair for pair, count in met.items() if count > (pair in own)}
        return Affinity(tuple(term.key for term in terms), pairs, first and not pairs)

    def _met(self, terms: Tuple[Term, ...]) -> Mapping[Tuple[str, str], int]:
        """Count the placed pods that match every one of terms in each domain, with its topology key."""
        mark = mark_of(terms[0].selector)
        kept = self._affinities.setdefault(mark, {})
        if terms not in kept:
            kept[terms] = Counter(
                pair
                for placed in self._placed.get(mark, ())
                if placed.sure and all(term.covers(placed.pod.source) for term in terms)
                for pair in domains(terms, placed.machine)
            )
        return kept[terms]

    def _put(self, placed: Placed) -> None:
        """Keep a pod and its own anti-affinity under their marks, and add it to every count it matches."""
        source = placed.pod.source
        for mark in marks(source):
            self._placed.setdefault(mark, []).append(placed)
        self._count(placed)
        for term in (term_of(item, source) for item in source.anti_affinity):
            holders = self._holders.setdefault(mark_of(term.selector), {})
            holders.setdefault(term, set()).update(domain(placed.machine, term.key))

    def _count(self, placed: Placed) -> None:
        """Add a placed pod to every kept count it matches."""
        source, labels = placed.pod.source, placed.machine.labels
        for mark in marks(source):
            for (namespace, selector, key, _), count in self._spreads.get(mark, {}).items():
                counted = namespace == source.namespace and placed.machine.name in count.names
                if counted and selected(selector, source.labels):
                    count.pods[labels[key]] = count.pods.get(labels[key], 0) + 1
            for terms, met in self._affinities.get(mark, {}).items():
                if placed.sure and all(term.covers(source) for term in terms):
                    for pair in domains(terms, placed.machine):
                        met[pair] = met.get(pair, 0) + 1
            for term, values in self._anti.get(mark, {}).items():
                if term.covers(source):
                    values.update(domain(placed.machine, term.key))

    def _eligible_machines(
        self, pod: ApiPod, constraint: SpreadConstraint, keys: Tuple[str, ...]
    ) -> Tuple[Tuple[object, ...], Sequence[Machine]]:
        """Give the universe's machines a spread constraint counts, and the key they are kept under.

        A machine counts when it has every DoNotSchedule topology key of the pod and passes the constraint's node
        policies: the pod's node selection unless nodeAffinityPolicy is Ignore, and its tolerations when
        nodeTaintsPolicy is Honor.
        """
        honor_affinity = constraint.node_affinity_policy != IGNORE
        honor_taints = constraint.node_taints_policy == HONOR
        key = (
            keys,
            tuple(sorted(pod.node_selector.items())) if honor_affinity else None,
            pod.node_affinity if honor_affinity else None,
            pod.tolerations if honor_taints else None,
        )

        def accepts(machine: Machine) -> bool:
            return (
                all(name in machine.labels for name in keys)
                and (not honor_affinity or node_selected(pod, machine.labels, machine.name))
                and (not honor_taints or tolerated(pod.tolerations, machine.taints))
            )

        if key not in self._eligible:
            machines = [machine for machine in self._universe.values() if accepts(machine)]
            self._eligible[key] = Eligible(accepts, machines)
        return key, self._eligible[key].machines

    def _spread_of(self, pod: ApiPod) -> Tuple[Spread, ...]:
        """Give each of pod's DoNotSchedule constraints as it stands."""
        constraints = [item for item in pod.spread if item.when_unsatisfiable == DO_NOT_SCHEDULE]
        keys = tuple(sorted({item.topology_key for item in constraints}))
        return tuple(self._spread(pod, constraint, keys) for constraint in constraints)

    def _spread(self, pod: ApiPod, constraint: SpreadConstraint, keys: Tuple[str, ...]) -> Spread:
        """Give one DoNotSchedule constraint's counts for pod, counting them from the placed pods the first time."""
        selector = selector_of(constraint.label_selector, constraint.match_label_keys, (), pod.labels)
        if selector == EVERY_POD:
            # The scheduler counts no pod for a selector that selects them all.
            selector = None
        eligibility, machines = self._eligible_machines(pod, constraint, keys)
        topology, mark = constraint.topology_key, mark_of(selector)
        counts = self._spreads.setdefault(mark, {})
        key = (pod.namespace, selector, topology, eligibility)
        if key not in counts:
            names = {machine.name for machine in machines}
            matching = Counter(
                placed.machine.labels[topology]
                for placed in self._placed.get(mark, ())
                if placed.pod.source.namespace == pod.namespace
                and placed.machine.name in names
                and selected(selector, placed.pod.source.labels)
            )
            domains = {
                machine.labels[topology]
                for machine in machines
                if topology != HOSTNAME or machine.name not in self._waiting
            }
            counts[key] = Count(names, domains, matching)
        count = counts[key]
        min_domains = 1 if constraint.min_domains is None else constraint.min_domains
        # With fewer eligible domains than minDomains, the scheduler takes the global minimum as 0.
        lowest = 0
        if len(count.domains) >= min_domains:
            lowest = min((count.pods.get(domain, 0) for domain in count.domains), default=0)
        own = 1 if selected(selector, pod.labels) else 0
        return Spread(topology, constraint.max_skew, count.pods, lowest, own)

    def _forbidden(self, pod: ApiPod) -> Dict[str, Set[Optional[str]]]:
        """Give the domains pod may not join, by topology key.

        Those are the domains of the pods its own anti-affinity selects, and of the placed pods whose anti-affinity
        selects it.
        """
        forbidden: Dict[str, Set[Optional[str]]] = {}
        for term in (term_of(item, pod) for item in pod.anti_affinity):
            mark = mark_of(term.selector)
            kept = self._anti.setdefault(mark, {})
            if term not in kept:
                kept[term] = {
                    value
                    for placed in self._placed.get(mark, ())
                    if term.covers(placed.pod.source)
                    for value in domain(placed.machine, term.key)
                }
            forbidden.setdefault(term.key, set()).update(kept[term])
        for mark in marks(pod):
            for term, values in self._holders.get(mark, {}).items():
                if term.covers(pod):
                    forbidden.setdefault(term.key, set()).update(values)
        return forbidden


def board_of(state: ClusterState) -> Board:
    """Give a board with every pod of state where it is."""
    machines = {machine.name: machine for machine in state.machines}
    board, running = Board(state.machines, {}, frozenset()), daemons_of(state)
    for machine in state.machines:
        board.start(machine, running)
    for pod in state.pods:
        if not pod.overhead:
            board.place(pod, machines[pod.node])
    return board
