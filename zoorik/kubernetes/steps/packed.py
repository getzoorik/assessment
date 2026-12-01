"""Steps 2 and 3: pods packed onto as few of a set of machines as hold them, when that costs less.

Spare machines packs each pool's pods onto its own machines. One big pool packs the pods of every open machine onto the
open machines of the whole cluster, with those that an earlier step removed among them. A pod that may not move keeps
its machine, and so does one that finds no other. The pods are packed again with the dearest machine that opened as the
last to open, for as long as that costs less. A packing that breaks the spread of a pod that an earlier one moved, and
that it doesn't move again, is left out. A cluster with machines in System pools keeps at least one of them, which opens
first. So does every machine that is charged for without its pods: on reserved capacity, or on a dedicated host.
"""

from dataclasses import dataclass, replace
from fractions import Fraction
from typing import AbstractSet, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from zoorik.kubectl.quantity import CPU
from zoorik.kubernetes.model import MEMORY, ClusterState, Machine, Phase, Pod, Resources
from zoorik.kubernetes.packing import Job, Packing, checks, pack, spreads
from zoorik.kubernetes.placement import Placed, board_of, daemons_of, demand_of, empty_room, overheads
from zoorik.kubernetes.steps import SHARED_ASSUMPTION, SHARED_ROW, fleet_month, grows
from zoorik.savings import DIRECT

# Cheapest first: a machine's month per share of the pods' demand, or, for a machine with no room for that demand, last.
Rank = Tuple[int, Fraction, str]

# No packing of a set of machines starts once those before it have made so many checks of a pod against a machine.
WORK = 10_000_000


def per_share(machine: Machine, room: Resources, demand: Resources) -> Rank:
    """Rank a machine by its month over the share of the pods' demand it has room for: CPU's or memory's, up to all."""
    shares = [Fraction(room.get(key, 0), demand[key]) for key in (CPU, MEMORY) if demand.get(key, 0) > 0]
    smallest = min([Fraction(1), *shares])
    if smallest <= 0:
        return (1, Fraction(0), machine.name)
    return (0, Fraction(fleet_month([machine])) / smallest, machine.name)


@dataclass(frozen=True)
class Sides:
    """A state as a packing of some of its machines sees it: the pods that may move, those that stay, and the rest."""

    moving: Tuple[Pod, ...]
    # Those on the other machines, and those that keep their machine.
    fixed: Tuple[Placed, ...]
    # The machines outside the packing.
    others: Tuple[Machine, ...]


def sides(state: ClusterState, machines: Sequence[Machine]) -> Sides:
    """Give a state as a packing of machines sees it."""
    names = {machine.name for machine in machines}
    running = {machine.name: machine for machine in state.machines}
    pods = [pod for pod in state.pods if not pod.overhead]
    return Sides(
        moving=tuple(pod for pod in pods if pod.node in names and pod.stays is None),
        fixed=tuple(Placed(pod, running[pod.node]) for pod in pods if pod.node not in names or pod.stays is not None),
        others=tuple(machine for machine in state.machines if machine.name not in names),
    )


def packed(state: ClusterState, machines: Sequence[Machine]) -> ClusterState:
    """Give the state with machines' pods on as few of machines as hold them; as it was when that doesn't cost less."""
    among = sides(state, machines)
    running = {machine.name: machine for machine in state.machines}
    overhead = overheads(state)
    demand = demand_of(among.moving)
    ranked = sorted(machines, key=lambda each: per_share(each, empty_room(each, overhead[each.pool]).free, demand))
    stay = {placed.machine.name for placed in among.fixed} | {each.name for each in machines if each.charged_anyway}
    opened = first_opened(ranked, stay, among.others)
    first = {machine.name for machine in opened}
    packing = cheapest(
        Job(
            pods=among.moving,
            homes={pod.key: running[pod.node] for pod in among.moving},
            fixed=among.fixed,
            opened=tuple(opened),
            candidates=tuple(machine for machine in ranked if machine.name not in first),
            templates=(),
            others=among.others,
            overheads=overhead,
            daemons=daemons_of(state),
        )
    )
    if packing is None:
        return state
    left = (*among.others, *packing.machines)
    after = moved(state, left, packing.where)
    return after if costs_less(left, state.machines) and keeps_spread(state, after, packing.placed) else state


def cheapest(job: Job) -> Optional[Packing]:
    """Pack a job, and again with a machine that the packing opened as the last to open, for as long as that costs less.

    It is the last opened machine of the dearest type, until that doesn't cost less, and then of the next type.
    """
    best = pack(job)
    work = checks(job, best, len(job.candidates))
    waiting = {machine.name for machine in job.candidates}
    kept: Set[Optional[str]] = set()
    while best is not None and work < WORK:
        opened = [each for each in best.machines if each.name in waiting and each.machine_type not in kept]
        if not opened:
            break
        last = {each.machine_type: each for each in opened}
        dearest = max(last.values(), key=lambda each: (fleet_month([each]), each.name))
        others = tuple(each for each in job.candidates if each.name != dearest.name)
        again = replace(job, candidates=(*others, dearest))
        packing = pack(again)
        work += checks(again, packing, len(again.candidates))
        if packing is not None and costs_less(packing.machines, best.machines):
            job, best = again, packing
        else:
            kept.add(dearest.machine_type)
    return best


def cost_of(machines: Iterable[Machine]) -> float:
    """Give what machines cost a month, to the millionth of a dollar, so that equal costs compare as equal."""
    return round(fleet_month(machines), 6)


def costs_less(new: Sequence[Machine], old: Sequence[Machine]) -> bool:
    """Tell whether machines cost less than others, and have no more of a cost the run can't price."""
    return cost_of(new) < cost_of(old) and not grows(new, old)


def first_opened(ranked: Sequence[Machine], kept: AbstractSet[str], others: Sequence[Machine]) -> List[Machine]:
    """Give the machines a packing has from the start: those that are kept, and a System one when no other is."""
    opened = [machine for machine in ranked if machine.name in kept]
    if not any(machine.system for machine in (*opened, *others)):
        opened += [machine for machine in ranked if machine.system][:1]
    return opened


def moved(state: ClusterState, machines: Sequence[Machine], where: Mapping[str, str]) -> ClusterState:
    """Give the state with machines, and each pod that where names on its machine, in that machine's pool."""
    pools = {machine.name: machine.pool for machine in machines}
    return replace(
        state,
        machines=tuple(sorted(machines, key=lambda machine: machine.name)),
        pods=tuple(
            replace(pod, node=where[pod.key], pool=pools[where[pod.key]]) if pod.key in where else pod
            for pod in state.pods
        ),
    )


def keeps_spread(before: ClusterState, after: ClusterState, placed: AbstractSet[str]) -> bool:
    """Tell whether no skew grows past its maximum for a pod that isn't where it is today, other than those placed last.

    Such a pod isn't placed again, and a machine more or a pod less in the domains it spreads over may break its spread.
    """
    moving = [pod for pod in after.pods if pod.node != pod.source.node and spreads(pod) and not pod.overhead]
    kept = {pod.key for pod in moving} - placed
    if not kept:
        return True
    was, now = excesses(before, kept), excesses(after, kept)
    return all(now[key] <= was[key] for key in kept)


def excesses(state: ClusterState, keys: AbstractSet[str]) -> Dict[str, int]:
    """Give how far the skew of each pod of keys is past its maximum where it is."""
    machines = {machine.name: machine for machine in state.machines}
    board = board_of(state)
    return {pod.key: board.excess(pod, machines[pod.node]) for pod in state.pods if pod.key in keys}


def open_machines(machines: Iterable[Machine]) -> List[Machine]:
    """Give the machines that take pods, and whose pods may move."""
    return [machine for machine in machines if machine.open]


def phase(state: ClusterState, hours: int) -> Phase:
    """Give hours of the week in which a state's pods need only as few of its machines as hold them."""
    left = packed(replace(state, phases=()), open_machines(state.machines))
    return Phase(hours, left.machines, left.pods)


class SpareMachines:
    """Packs each pool's pods onto as few of its open machines as hold them."""

    name = "Spare machines"
    row = SHARED_ROW
    assumption = SHARED_ASSUMPTION
    todo = DIRECT

    def apply(self, state: ClusterState) -> ClusterState:
        """Pack each pool in turn, by pool id."""
        for pool in sorted({machine.pool for machine in state.machines}):
            state = packed(state, [machine for machine in open_machines(state.machines) if machine.pool == pool])
        return state


class OneBigPool:
    """Packs the pods of every open machine onto as few open machines of the whole cluster as hold them."""

    name = "One big pool"
    row = SHARED_ROW
    assumption = SHARED_ASSUMPTION
    todo = DIRECT

    def __init__(self, today: Sequence[Machine]) -> None:
        """Pack onto today's open machines too, some of which an earlier step may have removed."""
        self._today = open_machines(today)

    def apply(self, state: ClusterState) -> ClusterState:
        """Pack the whole cluster."""
        machines = {machine.name: machine for machine in (*self._today, *open_machines(state.machines))}
        return packed(state, list(machines.values()))
