"""The saving steps, in order, each on what the step before left, and the cost rules they are measured by.

A machine costs its rate for the hours of the week it runs, and a line is rounded to whole dollars a month: the state's
machines run every hour, but those of a phase, whose own machines run then. A state costs the sum of its priced lines. A
step's saving is the cost before it less the cost after it, and a step that would cost more is not applied, so no step
is negative and the steps add up exactly to the cost today less the cost after. Nor does a step leave more of a cost
that the run can't price, so what isn't counted can only fall.

A pipeline may have a tail: steps that read the whole fleet the others leave, such as spot. The state before and after
each step is settled, which is to run the tail on it, so a step is measured by what the fleet costs after the tail.
"""

from dataclasses import replace
from math import fsum
from typing import AbstractSet, Callable, Dict, Iterable, Iterator, Protocol, Sequence, Tuple

from zoorik.format import half_up
from zoorik.kubernetes.model import WEEK, ClusterState, LineKey, Machine, Rate, StepResult, line_of

# The page-1 row smaller pods, spare machines and one big pool count in, whose saving the workload table splits, and
# what it rests on.
SHARED_ROW = "smaller pods, spare machines and one big pool"
SHARED_ASSUMPTION = "an app may run in any pool: a selector or a taint that names a pool ties no app to it"


class Step(Protocol):
    """A saving step: its name, the row it counts in, what that assumes and asks for, and the state it leaves."""

    @property
    def name(self) -> str:
        """Name the step."""

    @property
    def row(self) -> str:
        """Name the page-1 row the step's saving counts in."""

    @property
    def assumption(self) -> str:
        """State the assumption the step's figure rests on, for the report to show beside it; "" for none."""

    @property
    def todo(self) -> str:
        """Say how the row is saved, for the report to show beside its figure: DIRECT or INDIRECT."""

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state the step leaves."""


def fleet_month(machines: Iterable[Machine]) -> float:
    """Give what priced machines that run every hour cost a month, unrounded: the same in whatever order they are."""
    counts: Dict[Rate, int] = {}
    for machine in machines:
        if machine.rate is not None:
            counts[machine.rate] = counts.get(machine.rate, 0) + 1
    return fsum(number * rate.month for rate, number in counts.items())


def uncounted(machines: Iterable[Machine]) -> Tuple[int, int]:
    """Give how many disks, and how many vCPUs with a fee, machines have that the run can't price."""
    found = [machine.rate.uncounted for machine in machines if machine.rate is not None]
    return sum(disks for disks, _ in found), sum(vcpus for _, vcpus in found)


def grows(new: Iterable[Machine], old: Iterable[Machine]) -> bool:
    """Tell whether machines have more of a cost the run can't price than others do."""
    return any(more > less for more, less in zip(uncounted(new), uncounted(old)))


def everywhere(state: ClusterState, change: Callable[[Machine], Machine]) -> ClusterState:
    """Give the state with a change made to each of its machines, in every phase."""
    phases = tuple(replace(each, machines=tuple(map(change, each.machines))) for each in state.phases)
    return replace(state, machines=tuple(map(change, state.machines)), phases=phases)


def without(state: ClusterState, keys: AbstractSet[str]) -> ClusterState:
    """Give the state without some pods, and without the priced closed machines that these leave with no app.

    A closed machine takes no other pods, so it goes with its own, but for one of an AKS cluster's System pools and one
    that is charged for all the same.
    """
    freed = {pod.node for pod in state.pods if pod.key in keys and not pod.overhead}
    busy = {pod.node for pod in state.pods if pod.key not in keys and not pod.overhead}
    gone = {
        machine.name
        for machine in state.machines
        if machine.name in freed - busy
        and not (machine.open or machine.system or machine.charged_anyway or machine.rate is None)
    }
    return replace(
        state,
        machines=tuple(machine for machine in state.machines if machine.name not in gone),
        pods=tuple(pod for pod in state.pods if pod.key not in keys and pod.node not in gone),
    )


def line_months(state: ClusterState) -> Dict[LineKey, int]:
    """Give each priced line's cost a month in whole dollars, over every hour of the week."""
    hours: Dict[LineKey, Dict[Rate, int]] = {}
    for phase in state.times():
        for machine in phase.machines:
            if machine.rate is not None:
                rates = hours.setdefault(line_of(machine), {})
                rates[machine.rate] = rates.get(machine.rate, 0) + phase.hours
    return {
        line: half_up(sum(rate.month * number for rate, number in rates.items()) / WEEK)
        for line, rates in hours.items()
    }


def month(state: ClusterState) -> int:
    """Give a state's cost a month: the sum of its priced lines; a machine with no price counts in no total."""
    return sum(line_months(state).values())


class Pipeline:
    """The steps in order: each works on what the one before left, and one that would cost more is not applied."""

    def __init__(self, steps: Sequence[Step], tail: Sequence[Step] = ()) -> None:
        """Run steps, in their order, and measure each state with the steps of tail run on it."""
        self._steps = tuple(steps)
        self._tail = tuple(tail)

    def settled(self, state: ClusterState) -> ClusterState:
        """Give the state the tail leaves, each of its steps applied unless it would cost more."""
        for step in self._tail:
            changed = step.apply(state)
            state = changed if month(changed) <= month(state) else state
        return state

    def run(self, state: ClusterState) -> Tuple[ClusterState, Tuple[StepResult, ...]]:
        """Run every step on state, and give the state the last one leaves, before its tail, and each step's costs."""
        results = []
        for result, left in self.stages(state):
            results.append(result)
            state = left
        return state, tuple(results)

    def repeated(self, state: ClusterState) -> ClusterState:
        """Run every step on state, and again for as long as that costs less, and give the state this leaves."""
        left, _ = self.run(state)
        while fleet_month(left.machines) < fleet_month(state.machines):
            state, (left, _) = left, self.run(left)
        return left

    def stages(self, state: ClusterState) -> Iterator[Tuple[StepResult, ClusterState]]:
        """Run every step on state, and give each one's costs and the state it leaves, before its tail."""
        before = month(self.settled(state))
        for step in self._steps:
            changed = step.apply(state)
            after = before if changed is state else month(self.settled(changed))
            if after > before:
                changed, after = state, before
            yield StepResult(step.name, step.row, step.assumption, step.todo, before, after), changed
            state, before = changed, after
