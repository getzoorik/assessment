"""Step 4, cheaper machine types: each part of the cluster moves to the cheapest mix of types that the search finds.

A part is the cluster's open machines of one CPU architecture that are bought one way. A candidate type has the part's
architecture, doesn't burst, has no GPU, is offered to the subscription or account in one of the part's zones, and is
one that the cloud takes for the nodes of the part. Its new machines go only in the zones it is offered in. A new
machine gives pods the least that any of the part's pools would leave on it, as their nodes show, and runs every
DaemonSet of the cluster.
"""

from dataclasses import dataclass, field, replace
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, Union

from zoorik.kubernetes.allocatable import ClusterNodes, PoolModel, TypeRoom, part_room, pool_model
from zoorik.kubernetes.catalogue import (
    AUTO_MODE_NODE,
    NODE,
    PREMIUM,
    PROVISIONED_NODE,
    ULTRA,
    MachineType,
)
from zoorik.kubernetes.collect import AUTO_MODE, COMPUTE_TYPE_LABEL, NODE_POOL
from zoorik.kubernetes.model import ONE_POOL, ClusterState, Machine, Pool
from zoorik.kubernetes.one_pool import special
from zoorik.kubernetes.placement import ARCH_LABEL
from zoorik.kubernetes.steps.packed import moved
from zoorik.kubernetes.steps.part_search import Made, Offer, Outcome, Part, PartSearch, search_of
from zoorik.savings import DIRECT

ROW = "cheaper machine types"


@dataclass(frozen=True)
class Candidate:
    """A machine type a part may move to, what a new machine of it gives pods, and where."""

    kind: MachineType
    room: TypeRoom
    # The part's zones it is offered in, each with the kinds of Azure disk a machine of it takes there.
    zones: Mapping[str, FrozenSet[str]]


@dataclass(frozen=True)
class Planned:
    """A cluster's candidates by part, and why other parts have none: each reason once, naming machine types only."""

    candidates: Mapping[Part, Tuple[Candidate, ...]]
    reasons: Tuple[str, ...]
    # The candidates of its GPU machines, for the customer's own step, by machine.
    gpus: Mapping[str, Tuple[Candidate, ...]] = field(default_factory=dict)
    # The ARM machine types of its amd64 parts, for another of the customer's own steps.
    arm: Mapping[Part, Tuple[Candidate, ...]] = field(default_factory=dict)


def part_of(machine: Machine, types: Mapping[str, MachineType]) -> Optional[Part]:
    """Give the part a machine is in, as far as the cluster alone tells; None for one that can't be in any."""
    architecture = machine.labels.get(ARCH_LABEL)
    if machine.note or machine.machine_type is None or machine.capacity is None or architecture is None:
        return None
    return None if special(machine, types) else Part(machine.capacity, architecture)


def parts_of(state: ClusterState, types: Mapping[str, MachineType]) -> Dict[Part, List[Machine]]:
    """Give the machines of each part of a cluster."""
    parts: Dict[Part, List[Machine]] = {}
    for machine in state.machines:
        part = part_of(machine, types)
        if part is not None:
            parts.setdefault(part, []).append(machine)
    return parts


def nodes_of(machines: Sequence[Machine], pools: Sequence[Pool]) -> FrozenSet[str]:
    """Name the nodes a new machine of a part must be able to be, whichever of the part's pools it joins."""
    nodes: Set[str] = {NODE}
    if any(pool.kind == NODE_POOL for pool in pools):
        nodes.add(PROVISIONED_NODE)
    if any(machine.labels.get(COMPUTE_TYPE_LABEL) == AUTO_MODE for machine in machines):
        nodes.add(AUTO_MODE_NODE)
    return frozenset(nodes)


def disks_in(kind: MachineType, zone: str, zonal: FrozenSet[str]) -> Optional[FrozenSet[str]]:
    """Name the kinds of Azure disk a machine of a type takes in a zone; None where the type isn't offered.

    A zone the region's types don't list, such as that of a machine in no zone, needs the type offered in the region.
    """
    listed = zone in zonal
    if not (zone in kind.zones if listed else kind.regional):
        return None
    ultra = zone in kind.ultra_zones if listed else kind.ultra_regional
    return frozenset({*([PREMIUM] if kind.premium_io else []), *([ULTRA] if ultra else [])})


def plans(cluster: ClusterNodes, types: Mapping[str, MachineType]) -> Planned:
    """Give each part's candidates, or why its nodes don't show what a new machine gives."""
    found: Dict[Part, Tuple[Candidate, ...]] = {}
    reasons: Set[str] = set()
    for part, machines in parts_of(cluster.state, types).items():
        each = candidates_of(cluster, machines, part.architecture, types)
        if isinstance(each, tuple):
            found[part] = each
        else:
            reasons |= each
    return Planned(found, tuple(sorted(reasons)))


def candidates_of(
    cluster: ClusterNodes, machines: Sequence[Machine], architecture: str, types: Mapping[str, MachineType]
) -> Union[Tuple[Candidate, ...], FrozenSet[str]]:
    """Give a part's candidates of an architecture, or why none of its pools' nodes show what a new machine gives."""
    ids = {machine.pool for machine in machines}
    pools = [pool for pool in cluster.state.pools if pool.id in ids]
    read = [pool_model(cluster, pool, types) for pool in pools]
    models = [model for model in read if isinstance(model, PoolModel)]
    if not models:
        return frozenset(reason for model in read if not isinstance(model, PoolModel) for reason in model)
    zonal = frozenset(zone for kind in types.values() for zone in kind.zones)
    zones = {machine.zone for machine in machines}
    nodes = nodes_of(machines, pools)
    candidates = []
    for kind in types.values():
        if kind.architecture != architecture or kind.burstable or kind.gpu or kind.lacks & nodes:
            continue
        disks = {zone: disks_in(kind, zone, zonal) for zone in zones}
        where = {zone: given for zone, given in disks.items() if given is not None}
        room = part_room(models, kind)
        if where and room is not None:
            candidates.append(Candidate(kind, room, where))
    return tuple(candidates)


class CheaperTypes:
    """Moves each part with offers to the cheapest mix of types the search finds, when that costs less."""

    name = "Cheaper machine types"
    row = ROW
    assumption = ""
    todo = DIRECT

    def __init__(
        self, today: ClusterState, offers: Mapping[Part, Sequence[Offer]], made: Optional[Made] = None
    ) -> None:
        """Search each part that has offers, in the zones where today's machines of it are.

        Its new machines are what made says; without it, those of the part's architecture, which may be System ones
        where one of today's is.
        """
        system = {machine.labels.get(ARCH_LABEL) for machine in today.machines if machine.system}
        self._searches = {
            part: search_of(today, part, found, made or Made(part.architecture, part.architecture in system))
            for part, found in offers.items()
            if any(part.has(machine) for machine in today.machines)
        }

    def apply(self, state: ClusterState) -> ClusterState:
        """Search each part in turn, by how it is bought and its architecture."""
        for part in sorted(self._searches, key=lambda each: (each.capacity.value, each.architecture)):
            outcome = PartSearch(state, part, self._searches[part]).best()
            if outcome is not None:
                state = applied(state, part, outcome)
        return state


def applied(state: ClusterState, part: Part, outcome: Outcome) -> ClusterState:
    """Give the state with a part's machines and pods as the outcome has them, new machines in their own pool."""
    others = [machine for machine in state.machines if not part.has(machine)]
    made = any(machine.pool == ONE_POOL.id for machine in outcome.machines)
    pools = (*state.pools, ONE_POOL) if made and ONE_POOL not in state.pools else state.pools
    return moved(replace(state, pools=pools), (*others, *outcome.machines), outcome.where)
