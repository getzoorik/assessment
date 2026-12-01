"""What the customer can save on a cluster with steps of their own, worked out on what the saving steps leave.

They run on the fleet as it is before the tail, one after another, and the same tail settles it before and after each
one. So a step is measured by what the steps before it leave, no dollar counts twice, and the rows add up exactly. A
step's saving is split between the things it changes, by the CPU and memory each frees, and where it names none, or they
free none, it is the cluster's.

Packing and searching the machines again can save more on a fleet that nothing changed. So that is done first, until it
saves nothing more, and a step that packs and searches does so too: no step counts what it saves without its change.
Each packing and each search is kept only where the fleet costs no more once the tail has settled it.
"""

from dataclasses import dataclass
from typing import Iterator, List, Mapping, Protocol, Sequence, Tuple

from zoorik.kubernetes.model import ClusterId, ClusterState, Workload
from zoorik.kubernetes.shares import Freed, split
from zoorik.kubernetes.steps import Pipeline, Step
from zoorik.savings import Item, Kind, Place, Saving, joined


@dataclass(frozen=True)
class Changed:
    """A thing a step changes: the kind of its name, what changes on it, and what that frees."""

    kind: Kind
    change: str
    freed: Freed


class ManualStep(Step, Protocol):
    """A step of the customer's own: what it changes, too, and what couldn't be read for it."""

    @property
    def unread(self) -> Tuple[str, ...]:
        """Say what couldn't be read for the step, each reason once."""

    def changed(self, before: ClusterState, left: ClusterState) -> Mapping[Workload, Changed]:
        """Give the things the step changes between two states; none when it changes the cluster's own machines."""


def fleet_rows(
    cluster: ClusterId, fleet: ClusterState, again: Pipeline, steps: Sequence[ManualStep], tail: Sequence[Step]
) -> Tuple[Tuple[Saving, ...], ClusterState]:
    """Run the customer's steps on the fleet, with the tail that settles it, and give each row with what it saves.

    Again, with the same tail, packs and searches the fleet's machines, and what it saves alone is in no row. The state
    that the steps leave is given too, settled.
    """
    rows: List[Saving] = []
    before = again.repeated(fleet)
    for step, (result, left) in zip(steps, Pipeline(steps, tail).stages(before)):
        items = tuple(named(cluster, result.saving, step.changed(before, left)))
        rows.append(Saving(step.row, step.assumption, step.todo, items, step.unread))
        before = left
    return joined(rows), Pipeline((), tail).settled(before)


def named(cluster: ClusterId, saving: int, changed: Mapping[Workload, Changed]) -> Iterator[Item]:
    """Split a step's saving between the things it changes, in whole dollars that add up to it exactly."""
    freed = {each: changed[each].freed for each in changed}
    if not any(each.cpu or each.memory for each in freed.values()):
        place = Place(cluster.cloud, cluster.account, cluster.region, cluster.name)
        yield Item(Kind.CLUSTER, cluster.name, place, "", saving)
        return
    for each, dollars in split(saving, freed).items():
        place = Place(cluster.cloud, cluster.account, cluster.region, cluster.name, each.namespace)
        yield Item(changed[each].kind, each.name, place, changed[each].change, dollars)
