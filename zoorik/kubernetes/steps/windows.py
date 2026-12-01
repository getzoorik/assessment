"""The customer's own step on Windows machines: each Windows pool packed, then all of them together.

The steps before leave a Windows machine as it is, and here too it takes only the pods of other Windows machines of its
own build, which is all that their images run on. So these are packed by the rules of spare machines and of one big pool
onto as few of today's as hold them. One with a GPU stays as it is, and none moves to another type or to spot.
"""

from dataclasses import replace
from typing import Dict, FrozenSet, Mapping, Sequence, Tuple

from zoorik.format import count
from zoorik.kubectl.quantity import CPU
from zoorik.kubernetes.catalogue import MachineType
from zoorik.kubernetes.extras import NO_LICENCE, runs_windows
from zoorik.kubernetes.manual import Changed
from zoorik.kubernetes.model import MEMORY, ClusterState, Machine, Workload
from zoorik.kubernetes.one_pool import has_gpu
from zoorik.kubernetes.shares import Freed
from zoorik.kubernetes.steps.packed import OneBigPool, SpareMachines
from zoorik.savings import Kind

UNREAD = "Windows machines: their licence isn't priced"


def windows_machines(today: ClusterState, types: Mapping[str, MachineType]) -> FrozenSet[str]:
    """Name a cluster's priced Windows machines with no GPU; types are its region's, by name in lowercase."""
    return frozenset(
        machine.name
        for machine in today.machines
        if machine.rate is not None and runs_windows(machine) and not has_gpu(machine, types)
    )


def unread_windows(today: ClusterState) -> Tuple[str, ...]:
    """Say why some of a cluster's Windows machines aren't packed: what is charged for them isn't known to be priced."""
    return (UNREAD,) if any(machine.note == NO_LICENCE for machine in today.machines) else ()


class WindowsMachines:
    """Packs the pods of the Windows machines onto as few of them as hold them."""

    name = "Spare Windows machines"
    row = "Spare Windows machines"
    assumption = ""
    todo = "Scale the Windows pools down."

    def __init__(self, names: FrozenSet[str], unread: Tuple[str, ...]) -> None:
        """Pack the machines of these names; unread says what keeps others from being packed."""
        self._names = names
        self.unread = unread

    def apply(self, state: ClusterState) -> ClusterState:
        """Pack each pool, then all of them; only these machines take pods, or give theirs up, meanwhile."""
        was = {machine.name: machine.open for machine in state.machines}
        alone = replace(
            state, machines=tuple(replace(machine, open=machine.name in self._names) for machine in state.machines)
        )
        left = OneBigPool(alone.machines).apply(SpareMachines().apply(alone))
        if left is alone:
            return state
        return replace(left, machines=tuple(replace(each, open=was[each.name]) for each in left.machines))

    def changed(self, before: ClusterState, left: ClusterState) -> Mapping[Workload, Changed]:
        """Give the pools that some of these machines leave, and the room that goes with those."""
        kept = {machine.name for machine in left.machines}
        found: Dict[Workload, Changed] = {}
        for pool in before.pools:
            machines = [each for each in before.machines if each.pool == pool.id and each.name in self._names]
            gone = [each for each in machines if each.name not in kept]
            if gone:
                change = f"{count(len(machines), 'machine')} to {len(machines) - len(gone)}"
                found[Workload(pool.kind, "", pool.name)] = Changed(Kind.POOL, change, room(gone))
        return found


def room(machines: Sequence[Machine]) -> Freed:
    """Give the room that machines have for pods."""
    total = [sum(machine.allocatable.get(resource, 0) for machine in machines) for resource in (CPU, MEMORY)]
    return Freed(*total)
