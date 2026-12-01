"""One big pool: an app may run on any of the cluster's machines, so nothing that only names a pool ties it to one.

A pod's requirement is its pool's when its key isn't one the platform puts on machines, and each pool's machines all
meet it or none does. A taint is its pool's when all the pool's machines carry it and its key isn't the platform's. Both
go. What holds is the machine's own: its architecture, OS, zone and machine type, how it is bought, and a label that
only some of a pool's machines carry. A machine with no price, with a GPU, or of another OS than Linux is closed: it
keeps its pods and takes no other.
"""

from dataclasses import replace
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from zoorik.cloud.keys import HELD_TAINTS, PLATFORM_DOMAINS, POOL_LABELS, ROLE_LABELS, TOPOLOGY_DOMAINS
from zoorik.kubectl.objects import DO_NOT_SCHEDULE, NodeSelectorTerm, Requirement, Taint
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubernetes.catalogue import GPU_RESOURCES, MachineType
from zoorik.kubernetes.collect import LINUX, LONE_NODE
from zoorik.kubernetes.model import ClusterState, Machine, Pod
from zoorik.kubernetes.placement import OS_LABEL, requirement_holds


def platforms(key: str) -> bool:
    """Tell whether a label or taint of this key says what a machine is, as the platform's do, and not its pool."""
    if key in POOL_LABELS or key.startswith(ROLE_LABELS):
        return False
    domain, slash, _ = key.partition("/")
    if not slash:
        return False
    return domain.startswith(TOPOLOGY_DOMAINS) or any(
        domain == each or domain.endswith(f".{each}") for each in PLATFORM_DOMAINS
    )


class Pools:
    """Tells what of the pods' requirements and the machines' taints is a pool's; nodes in no pool count as one pool."""

    def __init__(self, state: ClusterState) -> None:
        """Compare the machines of state, pool by pool."""
        lone = {pool.id for pool in state.pools if pool.kind == LONE_NODE}
        self._pools = {each.name: LONE_NODE if each.pool in lone else each.pool for each in state.machines}
        self._machines: Dict[str, List[Machine]] = {}
        for machine in state.machines:
            self._machines.setdefault(self._pools[machine.name], []).append(machine)
        self._ties: Dict[Requirement, bool] = {}

    def freed(self, pod: ApiPod) -> ApiPod:
        """Give the pod without its pools' requirements."""
        selector = {
            key: value for key, value in pod.node_selector.items() if not self._tied(Requirement(key, "In", (value,)))
        }
        return replace(pod, node_selector=selector, node_affinity=self._terms(pod.node_affinity))

    def taints(self, machine: Machine) -> Tuple[Taint, ...]:
        """Give a machine's own taints: the platform's, and those that not all of its pool's machines carry."""
        machines = self._machines[self._pools[machine.name]]
        return tuple(
            taint
            for taint in machine.taints
            if platforms(taint.key) or taint.key in HELD_TAINTS or not all(taint in each.taints for each in machines)
        )

    def _terms(self, terms: Optional[Sequence[NodeSelectorTerm]]) -> Optional[Tuple[NodeSelectorTerm, ...]]:
        """Give node affinity terms, of which one is enough, without the pools' requirements; None when any will do."""
        if terms is None:
            return None
        kept: List[NodeSelectorTerm] = []
        for term in terms:
            expressions = tuple(item for item in term.match_expressions if not self._tied(item))
            # A term that only named pools is met by every machine, unlike one that was empty.
            if term.match_expressions and not expressions and not term.match_fields:
                return None
            kept.append(NodeSelectorTerm(expressions, term.match_fields))
        return tuple(kept)

    def _tied(self, requirement: Requirement) -> bool:
        """Tell whether a requirement is a pool's."""
        if requirement not in self._ties:
            self._ties[requirement] = self._ties_to_pools(requirement)
        return self._ties[requirement]

    def _ties_to_pools(self, requirement: Requirement) -> bool:
        """Tell whether some pool's machines all meet a requirement, and no pool's only in part."""
        # A pod kept off every pool of a kind, as Karpenter's own pods are off its NodePools, has to stay off them.
        outside = requirement.operator == "DoesNotExist" and requirement.key in POOL_LABELS
        if outside or platforms(requirement.key):
            return False
        met = [
            {requirement_holds(requirement, machine.labels.get(requirement.key)) for machine in machines}
            for machines in self._machines.values()
        ]
        return {True} in met and {True, False} not in met


def read_labels(pod: ApiPod) -> FrozenSet[str]:
    """Name the node labels a pod's rules read: its node selection's, and what it must spread, join or keep apart by."""
    keys = set(pod.node_selector)
    keys.update(item.key for term in pod.node_affinity or () for item in term.match_expressions)
    return topologies(pod).union(keys)


def topologies(pod: ApiPod) -> FrozenSet[str]:
    """Name the node labels by which a pod must spread, join other pods or keep apart from them."""
    keys = {item.topology_key for item in pod.spread if item.when_unsatisfiable == DO_NOT_SCHEDULE}
    keys.update(item.topology_key for item in (*pod.affinity, *pod.anti_affinity))
    return frozenset(keys)


def has_gpu(machine: Machine, types: Mapping[str, MachineType]) -> bool:
    """Tell whether a machine has a GPU."""
    kind = None if machine.machine_type is None else types.get(machine.machine_type.lower())
    return (kind is not None and kind.gpu) or any(machine.allocatable.get(resource) for resource in GPU_RESOURCES)


def special(machine: Machine, types: Mapping[str, MachineType]) -> bool:
    """Tell whether a machine has a GPU, or runs another OS than Linux."""
    return machine.labels.get(OS_LABEL) != LINUX or has_gpu(machine, types)


def closed(machine: Machine, types: Mapping[str, MachineType]) -> bool:
    """Tell whether a machine stays as it is: one with no price, with a GPU, or of another OS than Linux."""
    return machine.rate is None or special(machine, types)


def one_pool(state: ClusterState, types: Mapping[str, MachineType]) -> ClusterState:
    """Give the cluster as one big pool: its closed machines marked, and its pods and machines free of their pools.

    types are the machine types of the cluster's region, by name in lowercase.
    """
    pools = Pools(state)

    def free(pod: Pod) -> Pod:
        source = pools.freed(pod.source)
        return replace(pod, source=source, reads=read_labels(source))

    return replace(
        state,
        machines=tuple(
            replace(machine, taints=pools.taints(machine), open=not closed(machine, types))
            for machine in state.machines
        ),
        pods=tuple(map(free, state.pods)),
    )
