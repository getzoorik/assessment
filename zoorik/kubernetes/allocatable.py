"""What a machine type gives pods as a new machine of a pool: the model of the pool, from what its nodes show.

CPU capacity is the type's vCPUs, less what the pool's nodes have turned off; memory capacity is its listed memory, less
what they lack of theirs. Where each node keeps exactly what a rule of its platform says, a new machine keeps what that
says for its type. Where none is followed, it keeps the most any of the nodes shows, scaled up with its size. Pods are
the fewest the nodes show, or the VPC CNI's figure for the type where they follow one. A CSI driver's attach limit is
the type's slots less the most the nodes hold back.

A node whose type the region doesn't list, or that doesn't give its capacity, is left out of the model. A pool with no
other node has none, for a reason that names machine types and never a node or a pool.
"""

import re
from dataclasses import dataclass
from fractions import Fraction
from math import ceil
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from zoorik.kubectl.objects import Node
from zoorik.kubectl.quantity import CPU
from zoorik.kubectl.usage import MEBIBYTE
from zoorik.kubernetes.catalogue import DATA_DISKS, SHARED, MachineType, Slots
from zoorik.kubernetes.kubelet import KUBELETS, MILLICORES, Kubelet, Rule, Size
from zoorik.kubernetes.model import MEMORY, PODS, UNBOUNDED, ClusterState, Pool, Resources

EPHEMERAL_STORAGE = "ephemeral-storage"
VERSION = re.compile(r"v?(\d+)\.(\d+)")
# From 30 vCPUs a managed node group gives a machine up to 250 pods, below it up to 110.
LARGE_VCPUS = 30
LARGE_PODS = 250
CAPPED_PODS = 110
# The VPC CNI's figure as nodes may show it, by the interfaces left unused and the pods set apart: AWS's default, with
# custom networking or an interface kept for something else, and EKS Auto Mode's.
FORMS = ((0, 0), (1, 0), (0, 2))

NO_TYPE = "the region's list of machine types has no {type}"
NO_CAPACITY = "its {type} nodes don't give their capacity"


@dataclass(frozen=True)
class TypeRoom:
    """What a new machine of a type gives a pool's pods: its allocatable, and each CSI driver's attach limit."""

    allocatable: Resources
    attach: Mapping[str, int]


@dataclass(frozen=True)
class ClusterNodes:
    """A cluster as its pools' models are made from it: its cloud, its state, and its nodes' records and limits."""

    cloud: str
    state: ClusterState
    nodes: Mapping[str, Node]
    # Each CSI driver's attach limit as the node's CSINode gives it.
    attach: Mapping[str, Mapping[str, int]]


@dataclass(frozen=True)
class Observed:
    """A node a pool's model is made from: its record, its type, and its CSI drivers' attach limits."""

    node: Node
    kind: MachineType
    attach: Mapping[str, int]

    @property
    def pods(self) -> int:
        """Give its max pods."""
        return self.node.allocatable[PODS]

    @property
    def size(self) -> Size:
        """Give what the platform's rules reckon with."""
        return Size(self.node.capacity[CPU], self.kind.memory_mib, eni_pods(self.kind))


def eni_pods(kind: MachineType, form: Tuple[int, int] = FORMS[0]) -> int:
    """Give a form of the VPC CNI's max pods on a type, AWS's default unless another is named; 0 where it has none."""
    return 0 if kind.pods is None else kind.pods.figure(*form)


# ---------------------------------------------------------------- what a new machine keeps


@dataclass(frozen=True)
class Seen:
    """What one of a pool's nodes keeps of a resource: its capacity less its allocatable."""

    size: Size
    pods: int
    # What a bound scales with: its millicores, or its type's listed memory.
    scale: int
    amount: int
    allocatable: int

    def over(self, rule: Rule) -> int:
        """Give how much more it keeps than a rule says."""
        return self.amount - rule.total(self.size, self.pods)

    def follows(self, rule: Rule) -> bool:
        """Tell whether it keeps what a rule says."""
        return abs(self.over(rule)) <= max(rule.slack, self.allocatable * rule.percent // 100)


@dataclass(frozen=True)
class Keeping:
    """What a pool's nodes keep of a resource, by the rules they all follow, or by every rule when they follow none."""

    rules: Tuple[Rule, ...]
    followed: bool
    # The most that nodes of one size and max pods keep.
    seen: Tuple[Seen, ...]

    def most(self, size: Size, pods: int, scale: int) -> int:
        """Give what a new machine keeps: what the rules say of it, or an upper bound of what the nodes show.

        A rule's amount grows by what a node keeps beyond it. The bound is a node's whole amount, and what each rule
        says for the system with the rest of a node's amount; what is scaled grows with the machine and never shrinks.
        """
        found: List[Fraction] = []
        for each in self.seen:
            more = max(Fraction(1), Fraction(scale, each.scale))
            if self.followed:
                found += [rule.total(size, pods) + max(0, each.over(rule)) * more for rule in self.rules]
                continue
            found.append(each.amount * more)
            for rule in self.rules:
                rest = each.amount - rule.system(each.size, each.pods)
                if rest >= 0:
                    found.append(rule.system(size, pods) + rest * more)
        return ceil(max(found))


def keeping(rules: Sequence[Rule], seen: Sequence[Seen]) -> Keeping:
    """Give what a pool's nodes keep of a resource, and which of the rules they all follow."""
    followed = tuple(rule for rule in rules if all(each.follows(rule) for each in seen))
    most: Dict[Tuple[Size, int, int], Seen] = {}
    for each in sorted(seen, key=lambda each: each.amount):
        most[(each.size, each.pods, each.scale)] = each
    return Keeping(followed or tuple(rules), bool(followed), tuple(most.values()))


# ---------------------------------------------------------------- pods


@dataclass(frozen=True)
class PodsRule:
    """How many pods a pool's machine takes, as its nodes show it; on a type without a VPC CNI figure, the fewest."""

    fewest: int
    most: int
    # The form of the VPC CNI's figure that every node shows, within its cap; None when they show none.
    form: Optional[Tuple[int, int]]
    # A node shows its form's figure itself, not its cap.
    whole: bool
    # The most a node shows below 30 vCPUs (False) and from there (True), where the pool has one.
    shown: Mapping[bool, int]
    # A node shows more than its VPC CNI figure, so its interfaces take prefixes.
    beyond: bool
    # The pods that every node shows for each of its vCPUs; None when they differ.
    per_core: Optional[int]

    def figure(self, kind: MachineType) -> int:
        """Give the max pods of a new machine of the type."""
        if kind.pods is None:
            return self.fewest
        most = cap(kind, self.shown)
        if self.form is not None:
            return min(most, eni_pods(kind, self.form))
        figure = min(most, self.fewest, kind.pods.prefix if self.beyond else eni_pods(kind))
        return figure if self.per_core is None else min(figure, self.per_core * kind.vcpus)

    def reserved_for(self, kind: MachineType) -> int:
        """Give the most pods that a new machine of the type may keep memory for."""
        if kind.pods is None:
            return self.most
        if self.whole:
            return eni_pods(kind)
        return self.most if large(kind) in self.shown else max(LARGE_PODS, self.most)


def large(kind: MachineType) -> bool:
    """Tell whether a managed node group gives a machine of the type its larger max pods."""
    return kind.vcpus >= LARGE_VCPUS


def cap(kind: MachineType, shown: Mapping[bool, int]) -> int:
    """Give the most pods a machine of the type is given, whatever its interfaces: what nodes of its size show."""
    return max(CAPPED_PODS, shown.get(large(kind), 0))


def pods_rule(observed: Sequence[Observed]) -> PodsRule:
    """Give how many pods a pool's machine takes, from its nodes.

    One figure on every node can also be a set one, so it is only held against AWS's default form.
    """
    figures = sorted(each.pods for each in observed)
    shown: Dict[bool, int] = {}
    for each in observed:
        shown[large(each.kind)] = max(each.pods, shown.get(large(each.kind), 0))
    forms = FORMS if figures[0] < figures[-1] else FORMS[:1]
    showing = (
        form
        for form in forms
        if all(each.pods == min(eni_pods(each.kind, form), cap(each.kind, shown)) for each in observed)
    )
    form = next(showing, None)
    rates = {Fraction(each.pods, each.kind.vcpus) for each in observed}
    return PodsRule(
        fewest=figures[0],
        most=figures[-1],
        form=form,
        whole=form is not None and any(each.pods == eni_pods(each.kind, form) for each in observed),
        shown=shown,
        beyond=any(each.pods > eni_pods(each.kind) for each in observed),
        per_core=int(min(rates)) if len(rates) == 1 and min(rates).denominator == 1 else None,
    )


# ---------------------------------------------------------------- attach limits


@dataclass(frozen=True)
class Driver:
    """A CSI driver as every node of a pool has it."""

    # The fewest volumes one of the nodes attaches; UNBOUNDED when none of them has a limit.
    least: int
    # The most slots one of the nodes holds back, by how its type counts them.
    held: Mapping[str, int]

    def limit(self, slots: Optional[Slots], interfaces: int) -> int:
        """Give how many volumes a new machine attaches: its type's slots less those held back.

        A type that shares its slots with its interfaces, where no node's does, holds back all but its first one too.
        Only data disks go above what the nodes show: on EKS the driver may be set to one limit for every type.
        """
        if slots is None or self.least == UNBOUNDED:
            return self.least
        back = self.held.get(slots.kind, max(self.held.values(), default=0))
        if slots.kind == SHARED and SHARED not in self.held:
            back += interfaces - 1
        limit = min(slots.count, max(1, slots.count - back))
        return limit if slots.kind == DATA_DISKS and self.held else min(limit, self.least)


def drivers_of(observed: Sequence[Observed]) -> Dict[str, Driver]:
    """Give the CSI drivers that every one of a pool's nodes has."""
    names = set(observed[0].attach).intersection(*(each.attach for each in observed))
    found: Dict[str, Driver] = {}
    for name in names:
        held: Dict[str, int] = {}
        for each in observed:
            slots = each.kind.attach.get(name)
            if slots is not None and each.attach[name] != UNBOUNDED:
                held[slots.kind] = max(held.get(slots.kind, 0), slots.count - each.attach[name])
        found[name] = Driver(min(each.attach[name] for each in observed), held)
    return found


# ---------------------------------------------------------------- one pool's model


@dataclass(frozen=True)
class PoolModel:
    """What a new machine of one pool gives pods, from what the pool's nodes show."""

    kubelet: Kubelet
    # The smallest part of its type's vCPUs that a node has: less than 1 with hyper-threading or cores turned off.
    share: Fraction
    # The most bytes of its type's listed memory that a node lacks, by that memory in MiB.
    lost: Mapping[int, int]
    cpu: Keeping
    memory: Keeping
    pods: PodsRule
    # The least ephemeral storage the nodes show a machine of the pool has; None when none of them gives it.
    storage: Optional[int]
    drivers: Mapping[str, Driver]

    def room(self, kind: MachineType) -> Optional[TypeRoom]:
        """Give what a new machine of the type gives the pool's pods; None when it keeps all it has of a resource."""
        millicores = int(kind.vcpus * MILLICORES * self.share)
        memory = kind.memory_mib * MEBIBYTE - self._lost(kind)
        size = Size(millicores, kind.memory_mib, eni_pods(kind))
        pods = self.pods.reserved_for(kind)
        allocatable = {
            CPU: millicores - self.cpu.most(size, pods, millicores),
            MEMORY: memory - self.memory.most(size, pods, kind.memory_mib),
            PODS: self.pods.figure(kind),
        }
        if any(amount <= 0 for amount in allocatable.values()):
            return None
        if self.storage is not None:
            allocatable[EPHEMERAL_STORAGE] = least(self.storage, self.kubelet.storage(kind))
        interfaces = 0 if kind.pods is None else kind.pods.interfaces
        attach = {name: driver.limit(kind.attach.get(name), interfaces) for name, driver in self.drivers.items()}
        return TypeRoom(allocatable, attach)

    def _lost(self, kind: MachineType) -> int:
        """Give the bytes of its listed memory that a machine of the type lacks: no less than a pool's smaller one."""
        return ceil(min(lost * max(Fraction(1), Fraction(kind.memory_mib, mib)) for mib, lost in self.lost.items()))


def part_room(models: Sequence[PoolModel], kind: MachineType) -> Optional[TypeRoom]:
    """Give what a new machine of the type gives pods whichever of the models' pools it joins: the least of each."""
    rooms = [room for room in (model.room(kind) for model in models) if room is not None]
    if len(rooms) < len(models):
        return None
    return TypeRoom(common_least([room.allocatable for room in rooms]), common_least([room.attach for room in rooms]))


def common_least(amounts: Sequence[Mapping[str, int]]) -> Dict[str, int]:
    """Give the least of each amount that all of amounts have."""
    keys = set(amounts[0]).intersection(*amounts)
    return {key: min(each[key] for each in amounts) for key in keys}


def least(amount: int, other: Optional[int]) -> int:
    """Give the smaller of two amounts, of which the other may be none."""
    return amount if other is None else min(amount, other)


def kube_version(text: Optional[str]) -> Optional[Tuple[int, int]]:
    """Read a kubelet version, such as v1.30.4, as its major and minor numbers; None when it isn't given so."""
    found = None if text is None else VERSION.match(text)
    return None if found is None else (int(found.group(1)), int(found.group(2)))


def pool_model(
    cluster: ClusterNodes, pool: Pool, types: Mapping[str, MachineType]
) -> Union[PoolModel, Tuple[str, ...]]:
    """Give what a new machine of a pool gives pods, or why each of the pool's nodes is left out of it."""
    observed: List[Observed] = []
    reasons: Set[str] = set()
    for machine in cluster.state.machines:
        if machine.pool != pool.id:
            continue
        name = "" if machine.machine_type is None else machine.machine_type
        kind = types.get(name.lower())
        node = cluster.nodes[machine.name]
        if kind is None:
            reasons.add(NO_TYPE.format(type=name))
        elif any(key not in node.capacity or key not in node.allocatable for key in (CPU, MEMORY, PODS)):
            reasons.add(NO_CAPACITY.format(type=kind.name))
        else:
            observed.append(Observed(node, kind, cluster.attach.get(machine.name, {})))
    return modelled(KUBELETS[cluster.cloud], observed) if observed else tuple(sorted(reasons))


def modelled(kubelet: Kubelet, observed: Sequence[Observed]) -> PoolModel:
    """Make a pool's model from its nodes."""
    versions = [kube_version(each.node.kubelet_version) for each in observed]
    lost: Dict[int, int] = {}
    for each in observed:
        missing = each.kind.memory_mib * MEBIBYTE - each.node.capacity[MEMORY]
        lost[each.kind.memory_mib] = max(lost.get(each.kind.memory_mib, 0), missing)
    storage = [
        least(each.node.allocatable[EPHEMERAL_STORAGE], kubelet.storage(each.kind))
        for each in observed
        if EPHEMERAL_STORAGE in each.node.allocatable
    ]
    return PoolModel(
        kubelet=kubelet,
        share=min(
            [Fraction(1), *(Fraction(each.node.capacity[CPU], each.kind.vcpus * MILLICORES) for each in observed)]
        ),
        lost=lost,
        cpu=keeping(kubelet.cpu, [seen(each, CPU, each.node.capacity[CPU]) for each in observed]),
        memory=keeping(kubelet.memory(versions), [seen(each, MEMORY, each.kind.memory_mib) for each in observed]),
        pods=pods_rule(observed),
        storage=min(storage, default=None),
        drivers=drivers_of(observed),
    )


def seen(each: Observed, resource: str, scale: int) -> Seen:
    """Give what a node keeps of a resource, which a bound scales with scale."""
    capacity, allocatable = each.node.capacity[resource], each.node.allocatable[resource]
    return Seen(each.size, each.pods, scale, capacity - allocatable, allocatable)
