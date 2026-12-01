"""The customer's own steps on a cluster: each measured on what the one before left, and split between what it names."""

import unittest
from dataclasses import replace
from typing import Mapping, Sequence, Tuple

from tests.unit.fleet import machine, pool, state
from tests.unit.test_steps import FirstOnSpot
from zoorik.cloud.keys import AZURE
from zoorik.kubernetes.manual import Changed, fleet_rows
from zoorik.kubernetes.model import ClusterId, ClusterState, Rate, Workload
from zoorik.kubernetes.shares import Freed
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.savings import Item, Kind, Place, Saving

CLUSTER = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
HERE = Place(AZURE, "sub-one", "westeurope", "cluster-one")
A = Workload("Deployment", "shop", "a")
B = Workload("StatefulSet", "pay", "b")
# Five machines at $146 a month, one of which the tail puts on spot at 36.50: 584 + 37 = $621.
FIVE = state([pool()], [machine(f"m{index}", rate=Rate(0.2, spot=0.05)) for index in range(5)], [])
TAIL: Sequence[Step] = (FirstOnSpot(),)


class Less:
    """A step that takes the last machines away, and says what that frees."""

    name = "Less"

    def __init__(
        self, number: int, changed: Mapping[Workload, Changed], row: str = "less", unread: Tuple[str, ...] = ()
    ) -> None:
        """Take number machines away, or add as many as it is below 0."""
        self._number = number
        self._changed = changed
        self.row = row
        self.assumption = f"{row} will do"
        self.todo = f"Make it {row}."
        self.unread = unread

    def apply(self, before: ClusterState) -> ClusterState:
        """Give the state with as many machines fewer, or more."""
        more = tuple(machine(f"n{index}", rate=Rate(0.2, spot=0.05)) for index in range(-self._number))
        return replace(before, machines=(*before.machines[: len(before.machines) - max(0, self._number)], *more))

    def changed(self, before: ClusterState, left: ClusterState) -> Mapping[Workload, Changed]:
        """Give what was said, when the step was applied."""
        return {} if left is before else self._changed


def workload(change: str, cpu: int, memory: int = 0) -> Changed:
    """Give a workload's change, and the CPU and memory it frees."""
    return Changed(Kind.WORKLOAD, change, Freed(cpu, memory))


class FleetRowsTest(unittest.TestCase):
    """The rows of a cluster."""

    def test_each_step_is_measured_on_what_the_one_before_left_and_they_add_up(self) -> None:
        """With a machine fewer, 438 + 37 = $475: $146. With one more gone, 292 + 37 = $329: $146 again, $292 in all.

        A dollar of the five's spot counts in neither, since each is settled by the tail before and after.
        """
        steps = [Less(1, {A: workload("gone", 1000)}, "less"), Less(1, {}, "fewer")]
        self.assertEqual(
            fleet_rows(CLUSTER, FIVE, steps, TAIL),
            (
                Saving(
                    "less",
                    "less will do",
                    "Make it less.",
                    (Item(Kind.WORKLOAD, "a", replace(HERE, namespace="shop"), "gone", 146),),
                ),
                Saving(
                    "fewer",
                    "fewer will do",
                    "Make it fewer.",
                    (Item(Kind.CLUSTER, "cluster-one", HERE, "", 146),),
                ),
            ),
        )
        settled = Pipeline([], TAIL).settled
        three = replace(FIVE, machines=FIVE.machines[:3])
        self.assertEqual((month(settled(FIVE)), month(settled(three))), (621, 329))

    def test_a_steps_saving_is_split_by_what_each_thing_frees(self) -> None:
        """Of 146, a frees two thirds of the CPU and b one, with no memory: 97.33 and 48.67, so 97 and 49."""
        changed = {B: workload("one", 1000), A: workload("two", 2000)}
        (row,) = fleet_rows(CLUSTER, FIVE, [Less(1, changed)], TAIL)
        self.assertEqual(
            row.items,
            (
                Item(Kind.WORKLOAD, "a", replace(HERE, namespace="shop"), "two", 97),
                Item(Kind.WORKLOAD, "b", replace(HERE, namespace="pay"), "one", 49),
            ),
        )

    def test_things_that_free_neither_cpu_nor_memory_leave_the_saving_to_the_cluster(self) -> None:
        """Pods that ask for nothing can hold a machine by their slots: the $146 are real, and the cluster's."""
        (row,) = fleet_rows(CLUSTER, FIVE, [Less(1, {A: workload("gone", 0)})], TAIL)
        self.assertEqual(row.items, (Item(Kind.CLUSTER, "cluster-one", HERE, "", 146),))

    def test_a_step_that_would_cost_more_is_not_applied_and_counts_nothing(self) -> None:
        """Two machines more cost 876 + 37 = $913, so the next step starts from the five again: $146.

        Its row keeps what couldn't be read for it.
        """
        steps = [Less(-2, {}, "more", ("jobs not read",)), Less(1, {}, "less")]
        more, less = fleet_rows(CLUSTER, FIVE, steps, TAIL)
        self.assertEqual((more.items, more.unread, less.month), ((), ("jobs not read",), 146))

    def test_steps_of_one_row_are_one_row(self) -> None:
        """The two save 146 each: one row of $292, with each reason once."""
        steps = [
            Less(1, {A: workload("gone", 1000)}, unread=("jobs not read",)),
            Less(1, {B: workload("gone", 1000)}, unread=("jobs not read", "pods not read")),
        ]
        (row,) = fleet_rows(CLUSTER, FIVE, steps, TAIL)
        self.assertEqual(([each.name for each in row.items], row.month), (["a", "b"], 292))
        self.assertEqual(row.unread, ("jobs not read", "pods not read"))

    def test_without_a_step_there_is_no_row(self) -> None:
        """Nothing runs, so nothing is said."""
        self.assertEqual(fleet_rows(CLUSTER, FIVE, [], TAIL), ())


if __name__ == "__main__":
    unittest.main()
