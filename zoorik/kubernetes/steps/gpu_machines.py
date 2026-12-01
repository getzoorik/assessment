"""The customer's own step on GPU machines: each becomes the cheapest type with the same GPUs that holds its pods.

A candidate has the machine's GPU, whole and as many of them, and its CPU architecture, is offered where the machine is,
and is one that the cloud takes for a node of its pool. The new machine is of that pool, is bought the same way, and
keeps the machine's pods and no others, so each machine is looked at alone.

A machine keeps its type where its GPUs are shared, so its node gives pods another number of them, where one of its pods
may not move or reads what the new type changes, where what a pod uses isn't known to be within what it asks for, and
where it is charged for all the same: on reserved capacity, or on a dedicated host.
"""

from collections import Counter
from dataclasses import replace
from typing import AbstractSet, Dict, Hashable, List, Mapping, Optional, Sequence, Tuple

from zoorik.format import count, half_up
from zoorik.kubectl.quantity import CPU
from zoorik.kubernetes.allocatable import ClusterNodes, PoolModel, TypeRoom, pool_model
from zoorik.kubernetes.catalogue import GPU_RESOURCES, MachineType
from zoorik.kubernetes.manual import Changed
from zoorik.kubernetes.model import MEMORY, ClusterState, Machine, Pod, Workload
from zoorik.kubernetes.one_pool import has_gpu, topologies
from zoorik.kubernetes.placement import (
    ARCH_LABEL,
    HOSTNAME,
    Overhead,
    empty_room,
    fits_machine,
    gpu_label,
    overheads,
    type_label,
)
from zoorik.kubernetes.shares import Freed
from zoorik.kubernetes.steps import grows
from zoorik.kubernetes.steps.cheaper_types import Candidate, disks_in, nodes_of
from zoorik.kubernetes.steps.part_search import (
    NAME_LABELS,
    NEW,
    TYPE_NAME_LABELS,
    Offer,
    shared_labels,
    shared_taints,
)
from zoorik.kubernetes.steps.smaller_pods import running
from zoorik.savings import Kind

UNREAD = "GPU machines: their GPU isn't known to be whole"
# The labels that tell of a machine's GPUs, besides those that only a machine with a GPU has, and the one of them that
# tells of the machine.
GPUS_LABELS = (
    "nvidia.com/",
    "amd.com/",
    "karpenter.azure.com/sku-gpu-",
    "feature.node.kubernetes.io/pci-10de",
    "feature.node.kubernetes.io/pci-0300_10de",
    "feature.node.kubernetes.io/pci-0302_10de",
)
GPU_MACHINE = "nvidia.com/gpu.machine"


def of_gpus(key: str) -> bool:
    """Tell whether a label tells of a machine's GPUs alone, so a type with the same ones has the same."""
    return key != GPU_MACHINE and (gpu_label(key) or key.startswith(GPUS_LABELS))


def of_type(key: str) -> bool:
    """Tell whether a label may change with a machine's type, although its GPUs stay the same."""
    return key == GPU_MACHINE or (type_label(key) and not of_gpus(key))


def gpu_type(machine: Machine, types: Mapping[str, MachineType]) -> Optional[MachineType]:
    """Give a machine's type when its GPUs are known to be whole, and it gives pods just as many; None otherwise."""
    kind = types.get((machine.machine_type or "").lower())
    given = [machine.allocatable[key] for key in GPU_RESOURCES if machine.allocatable.get(key)]
    return kind if kind is not None and kind.gpus is not None and given == [kind.gpus.count] else None


def gpu_plans(cluster: ClusterNodes, types: Mapping[str, MachineType]) -> Dict[str, Tuple[Candidate, ...]]:
    """Give the other types that each of a cluster's GPU machines may become, by its name, whatever they cost."""
    zonal = frozenset(zone for kind in types.values() for zone in kind.zones)
    pools = {pool.id: pool for pool in cluster.state.pools}
    owns = {machine.name: gpu_type(machine, types) for machine in cluster.state.machines}
    ids = {machine.pool for machine in cluster.state.machines if owns[machine.name] is not None}
    models = {each: pool_model(cluster, pools[each], types) for each in ids}
    found: Dict[str, Tuple[Candidate, ...]] = {}
    for machine in cluster.state.machines:
        own = owns[machine.name]
        model = models.get(machine.pool)
        if own is None or own.gpus is None or not isinstance(model, PoolModel):
            continue
        gpus = {key: amount for key, amount in machine.allocatable.items() if key in GPU_RESOURCES}
        nodes = nodes_of([machine], [pools[machine.pool]])
        candidates: List[Candidate] = []
        for kind in types.values():
            same = kind.gpus == own.gpus and kind.architecture == own.architecture and kind.name != own.name
            disks = disks_in(kind, machine.zone, zonal)
            room = model.room(kind) if same and disks is not None and not kind.lacks & nodes else None
            if room is not None and disks is not None:
                given = TypeRoom({**room.allocatable, **gpus}, room.attach)
                candidates.append(Candidate(kind, given, {machine.zone: disks}))
        found[machine.name] = tuple(candidates)
    return found


def unread_gpus(today: ClusterState, types: Mapping[str, MachineType]) -> Tuple[str, ...]:
    """Say why some of a cluster's priced GPU machines have no other type to become: their GPUs may be parts of one."""

    def unknown(machine: Machine) -> bool:
        kind = types.get((machine.machine_type or "").lower())
        return machine.rate is not None and has_gpu(machine, types) and (kind is None or kind.gpus is None)

    return (UNREAD,) if any(map(unknown, today.machines)) else ()


def known(pod: Pod) -> bool:
    """Tell whether a pod's use is within what it asks for: step 1 measured it, or it asks for CPU and memory itself."""
    if pod.sized or pod.held:
        return pod.sized
    level = pod.level or {}
    asks = [pod.requests[name] for name in running(pod.source)]
    return all(level.get(key) or each.get(key) for each in asks for key in (CPU, MEMORY))


def became(machine: Machine, offer: Offer, alike: Sequence[Machine], reads: AbstractSet[str]) -> Machine:
    """Give a machine as one of an offer's type: it has its GPUs' labels, and what those like it, of its pool, share.

    It may have or not what only some of those carry, and the labels of its type among those that its pods read.
    """
    labels = {key: value for key, value in shared_labels(alike).items() if not of_type(key)}
    labels.update({key: value for key, value in machine.labels.items() if key == HOSTNAME or of_gpus(key)})
    labels.update(dict.fromkeys(TYPE_NAME_LABELS, offer.machine_type))
    carried = {key for each in alike for key in each.labels}
    return replace(
        machine,
        machine_type=offer.machine_type,
        labels=labels,
        taints=shared_taints(alike),
        allocatable=offer.allocatable,
        attach=offer.attach,
        gives=offer.zones[machine.zone],
        rate=offer.rate,
        unsure=frozenset(carried.difference(labels).union(filter(of_type, reads)) - NAME_LABELS),
    )


def holds(machine: Machine, pods: Sequence[Pod], overhead: Overhead) -> bool:
    """Tell whether a machine, under a name of its own, takes its DaemonSets' pods and the others beside them."""
    if any(amount > machine.allocatable.get(key, 0) for key, amount in overhead.requests.items()):
        return False
    unnamed = {key: value for key, value in machine.labels.items() if key != HOSTNAME}
    new = replace(machine, name=f"{NEW}/{machine.name}", labels=unnamed)
    room = empty_room(new, overhead)
    for pod in pods:
        if pod.stays is not None or not known(pod) or not fits_machine(pod, new, room):
            return False
        room.take(pod)
    return True


class GpuMachines:
    """Gives each GPU machine the cheapest type with the same GPUs that holds its pods, when that costs less."""

    name = "Cheaper GPU machines"
    row = "Cheaper GPU machines"
    assumption = ""
    todo = "Add a pool of the cheaper type and move the GPU apps to it."

    def __init__(self, offers: Mapping[str, Sequence[Offer]], unread: Tuple[str, ...]) -> None:
        """Look at the machines that have offers, by name; unread says what keeps others from having any."""
        self._offers = {
            name: sorted(found, key=lambda each: (each.rate.month, each.machine_type)) for name, found in offers.items()
        }
        self.unread = unread

    def apply(self, state: ClusterState) -> ClusterState:
        """Look at each machine alone; none changes where pods spread, or keep apart, by what a type changes."""
        if any(of_type(key) for pod in state.pods for key in topologies(pod.source)):
            return state
        pods: Dict[str, List[Pod]] = {}
        for pod in state.pods:
            if not pod.overhead:
                pods.setdefault(pod.node, []).append(pod)
        alike: Dict[Hashable, List[Machine]] = {}
        for machine in state.machines:
            alike.setdefault(likeness(machine), []).append(machine)
        overhead = overheads(state)
        machines = [
            self._cheapest(each, pods.get(each.name, ()), alike[likeness(each)], overhead[each.pool])
            if each.name in self._offers and not each.charged_anyway
            else each
            for each in state.machines
        ]
        same = all(new is old for new, old in zip(machines, state.machines))
        return state if same else replace(state, machines=tuple(machines))

    def _cheapest(self, machine: Machine, pods: Sequence[Pod], alike: Sequence[Machine], overhead: Overhead) -> Machine:
        """Give the machine as the cheapest type that holds its pods; as it is when none of them costs less."""
        reads = {key for pod in pods for key in pod.reads}
        for offer in self._offers[machine.name]:
            new = became(machine, offer, alike, reads)
            if month(new) < month(machine) and not grows([new], [machine]) and holds(new, pods, overhead):
                return new
        return machine

    def changed(self, before: ClusterState, left: ClusterState) -> Mapping[Workload, Changed]:
        """Give the pools of the machines that change, and to which types; each weighs what its machines cost less."""
        now = {machine.name: machine for machine in left.machines}
        found: Dict[Workload, Changed] = {}
        for pool in before.pools:
            pairs = [(each, now[each.name]) for each in before.machines if each.pool == pool.id and each.name in now]
            pairs = [(old, new) for old, new in pairs if old.machine_type != new.machine_type]
            if pairs:
                kinds = Counter(new.machine_type for _, new in pairs)
                change = ", ".join(f"{count(number, 'machine')} to {kind}" for kind, number in sorted(kinds.items()))
                cents = sum(half_up(100 * (month(old) - month(new))) for old, new in pairs)
                found[Workload(pool.kind, "", pool.name)] = Changed(Kind.POOL, change, Freed(cents, 0))
        return found


def likeness(machine: Machine) -> Hashable:
    """Give what a machine has in common with those that its pool would make in its place."""
    return (machine.pool, machine.zone, machine.capacity, machine.labels.get(ARCH_LABEL))


def month(machine: Machine) -> float:
    """Give what a machine costs a month."""
    return 0.0 if machine.rate is None else machine.rate.month
