"""Step 10, spot: 20% of the cluster's machines, rounded up, run on spot all month: the ones where it saves the most.

A machine saves the difference of its two prices in the hours it runs; its disk and its fee stay. All of the cluster's
machines count but those that a scheduled job has to itself, and those on spot today are among the 20%. Another machine
takes the place of one that moves, so one with a pod that couldn't go there isn't chosen, nor is a closed one, one with
no spot price below its own, one that is charged for without running, or the last regular machine of an AKS cluster's
System pools, at quiet times too. An app that has to spread, join or keep apart by how machines are bought keeps them
all as they are.
"""

from dataclasses import replace
from typing import Dict, FrozenSet, Mapping, Sequence, Set

from zoorik.cloud.keys import SPOT_LABELS
from zoorik.kubectl.objects import DO_NOT_SCHEDULE
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubernetes.collect import NO_CONTROLLER
from zoorik.kubernetes.model import JOBS_POOL, ClusterState, Machine, Pod
from zoorik.kubernetes.placement import board_of, name_labels, node_selected, volumes_reach
from zoorik.kubernetes.steps import everywhere
from zoorik.pricing.machines import Capacity
from zoorik.savings import DIRECT

ROW = "spot"
ASSUMPTION = "20% of the machines, rounded up, run on spot: the ones where it saves the most"
# One machine in so many runs on spot.
SPOT_PART = 5


class Spot:
    """Moves to spot the machines where that saves the most, until 20% of all machines run on it."""

    name = "Spot"
    row = ROW
    assumption = ASSUMPTION
    todo = DIRECT

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state with the chosen machines on spot, in every hour they run."""
        names = chosen(state, worths(state))
        return everywhere(state, lambda machine: on_spot(machine) if machine.name in names else machine)


def may_move(machine: Machine) -> bool:
    """Tell whether a machine may move to spot: it is open, and charged for only while it runs."""
    return machine.open and not machine.charged_anyway


def worths(state: ClusterState) -> Dict[str, float]:
    """Give what each machine that has a lower spot price saves at it, over the hours of the week it runs."""
    found: Dict[str, float] = {}
    for phase in state.times():
        for machine in phase.machines:
            rate = machine.rate
            if may_move(machine) and rate is not None and rate.spot is not None and rate.spot < rate.hourly:
                found[machine.name] = found.get(machine.name, 0.0) + phase.hours * (rate.hourly - rate.spot)
    return found


def unpriced(state: ClusterState) -> FrozenSet[str]:
    """Name the regular machines that would be among the 20% if their types had a spot price."""
    worth = {
        machine.name: 0.0
        for machine in state.machines
        if may_move(machine) and machine.rate is not None and machine.rate.spot is None
    }
    return chosen(state, worth)


def chosen(state: ClusterState, worth: Mapping[str, float]) -> FrozenSet[str]:
    """Name the machines to move to spot: those of worth that are worth the most, until 20% of all run on it."""
    spot = {machine.name for machine in state.machines if machine.capacity is Capacity.SPOT}
    count = sum(1 for machine in state.machines if machine.pool != JOBS_POOL)
    wanted = -(-count // SPOT_PART) - len(spot)
    held = kept(state)
    systems = [
        {machine.name for machine in phase.machines if machine.system and machine.name not in spot}
        for phase in state.times()
    ]
    names: Set[str] = set()
    for name in sorted(worth.keys() - held - spot, key=lambda each: (-worth[each], each)):
        if len(names) < wanted and not any(name in each and each <= names | {name} for each in systems):
            names.add(name)
    return frozenset(names)


def kept(state: ClusterState) -> FrozenSet[str]:
    """Name the machines that stay as they are for a pod that is on them at some hours of the week."""
    names: Set[str] = set()
    for phase in state.times():
        pods = [pod for pod in phase.pods if not pod.overhead]
        if any(goes_by_capacity(pod.source) for pod in pods):
            return frozenset(machine.name for machine in state.machines)
        labels = {machine.name: in_its_place(machine) for machine in phase.machines}
        names.update(pod.node for pod in pods if stuck(pod) or not follows(pod, labels[pod.node]))
        names.update(pod.node for pod in alone(replace(state, machines=phase.machines, pods=phase.pods)))
    return frozenset(names)


def in_its_place(machine: Machine) -> Dict[str, str]:
    """Give the labels a pod finds on the spot machine in a machine's place: its own, but the name can't be known."""
    return {**machine.labels, **SPOT_LABELS, **{key: "" for key in name_labels(machine)}}


def follows(pod: Pod, labels: Mapping[str, str]) -> bool:
    """Tell whether a pod's node selection and its volumes allow the spot machine in its machine's place, by labels."""
    return node_selected(pod.source, labels, "") and volumes_reach(pod.volumes, labels, "")


def alone(state: ClusterState) -> Sequence[Pod]:
    """Give the pods whose required affinity no other pod meets where they are: nothing would put them there again."""
    joined = [pod for pod in state.pods if pod.source.affinity and not pod.overhead]
    if not joined:
        return []
    machines = {machine.name: machine for machine in state.machines}
    board = board_of(state)

    def met(pod: Pod) -> bool:
        machine = machines[pod.node]
        return board.affinity(pod.source, machine).allows(machine.labels)

    return [pod for pod in joined if not met(pod)]


def goes_by_capacity(pod: ApiPod) -> bool:
    """Tell whether a pod has to spread, join or keep apart by how machines are bought."""
    keys = {term.topology_key for term in (*pod.affinity, *pod.anti_affinity)}
    keys.update(each.topology_key for each in pod.spread if each.when_unsatisfiable == DO_NOT_SCHEDULE)
    return not keys.isdisjoint(SPOT_LABELS)


def stuck(pod: Pod) -> bool:
    """Tell whether a pod can't leave its machine, such as one with a local volume; one that nothing recreates can."""
    return pod.stays not in (None, NO_CONTROLLER)


def on_spot(machine: Machine) -> Machine:
    """Give a machine on spot; in the hours it is stopped it has no price to change."""
    rate = machine.rate
    if rate is not None and rate.spot is not None:
        rate = replace(rate, hourly=rate.spot, spot=None)
    return replace(machine, capacity=Capacity.SPOT, rate=rate)
