"""The cost rules and the pipeline: rates, lines, the hours of the week, and a tail, each figure worked out by hand."""

import unittest
from dataclasses import replace
from itertools import permutations
from typing import List

from tests.unit.fleet import TYPE, machine, pool, state
from zoorik.kubernetes.model import ClusterState, Machine, Phase, Rate, StepResult
from zoorik.kubernetes.steps import Pipeline, Step, fleet_month, line_months, month
from zoorik.pricing.machines import Capacity
from zoorik.savings import DIRECT

# $158.30 a month: 730 x (0.20 + 0.01) + 5.
WHOLE = Rate(0.2, fee=0.01, disk=5, spot=0.05)


def fleet(number: int, rate: Rate) -> ClusterState:
    """Make a pool of machines m0 and on at rate."""
    return state([pool()], [machine(f"m{index}", rate=rate) for index in range(number)], [])


def on_spot(each: Machine) -> Machine:
    """Give a machine on spot all its hours, with its fee and its disk; one with no spot price as it was."""
    if each.rate is None or each.rate.spot is None:
        return each
    return replace(each, capacity=Capacity.SPOT, rate=replace(each.rate, hourly=each.rate.spot, spot=None))


class FirstOnSpot:
    """A step of a tail: the first machine runs on spot."""

    name = row = "Spot"
    assumption = ""
    todo = DIRECT

    def apply(self, before: ClusterState) -> ClusterState:
        """Give the state with its first machine on spot."""
        first, *rest = before.machines
        return replace(before, machines=(on_spot(first), *rest))


class Without:
    """A step that takes the last machine away."""

    name = row = "Fewer machines"
    assumption = ""
    todo = DIRECT

    def apply(self, before: ClusterState) -> ClusterState:
        """Give the state without its last machine."""
        return without(before, 1)


class DownTo:
    """A step that takes the last machine away until so many are left."""

    name = row = "Down"
    assumption = ""
    todo = DIRECT

    def __init__(self, number: int) -> None:
        """Leave number machines."""
        self._number = number

    def apply(self, before: ClusterState) -> ClusterState:
        """Give the state without its last machine, unless it has no more than the number."""
        return before if len(before.machines) <= self._number else without(before, 1)


def without(before: ClusterState, number: int) -> ClusterState:
    """Give the state without its last machines."""
    return replace(before, machines=before.machines[:-number])


class Same:
    """A step that changes nothing."""

    name = row = "Same"
    assumption = ""
    todo = DIRECT

    def apply(self, before: ClusterState) -> ClusterState:
        """Give the state it was given."""
        return before


class Counted(FirstOnSpot):
    """A step of a tail that counts how often it runs."""

    runs = 0

    def apply(self, before: ClusterState) -> ClusterState:
        """Give the state with its first machine on spot."""
        self.runs += 1
        return super().apply(before)


class At:
    """A step that gives every machine another price and no spot price, as a commitment does."""

    name = row = "Commitment"
    assumption = ""
    todo = DIRECT

    def __init__(self, hourly: float) -> None:
        """Price each machine at hourly."""
        self._rate = Rate(hourly)

    def apply(self, before: ClusterState) -> ClusterState:
        """Give the state with every machine at that price."""
        return replace(before, machines=tuple(replace(each, rate=self._rate) for each in before.machines))


class MonthTest(unittest.TestCase):
    """What a state costs a month."""

    def test_a_machine_costs_its_price_and_fee_for_730_hours_and_its_disk(self) -> None:
        """730 x 0.21 + 5 = 158.30 each: two are 316.60, $317 a month rounded."""
        self.assertAlmostEqual(WHOLE.month, 158.3)
        self.assertAlmostEqual(fleet_month(fleet(2, WHOLE).machines), 316.6)
        self.assertEqual(month(fleet(2, WHOLE)), 317)

    def test_a_fleet_costs_the_same_in_whatever_order_its_machines_are(self) -> None:
        """73 + 146 + 56.21 is 275.21: added up in one order as floating point, it would be a hair more."""
        machines = [machine(f"m{n}", hourly=hourly) for n, hourly in enumerate((0.1, 0.2, 0.077))]
        self.assertEqual({fleet_month(order) for order in permutations(machines)}, {275.21})

    def test_a_phase_counts_its_own_machines_for_its_hours(self) -> None:
        """Half the week one of two machines runs: (84 x 2 + 84 x 1) / 168 = 1.5 machines, 237.45, so $237."""
        both = fleet(2, WHOLE)
        self.assertEqual(month(replace(both, phases=(Phase(84, both.machines[:1], ()),))), 237)

    def test_the_machines_run_the_hours_no_phase_takes(self) -> None:
        """60 hours with one machine and 24 with none leave 84 with both: (84 x 2 + 60 x 1) / 168 machines.

        That is 1.357 machines at 158.30, 214.84, so $215.
        """
        both = fleet(2, WHOLE)
        phased = replace(both, phases=(Phase(60, both.machines[:1], ()), Phase(24, (), ())))
        self.assertEqual([each.hours for each in phased.times()], [84, 60, 24])
        self.assertEqual(month(phased), 215)

    def test_a_machine_on_spot_is_a_line_of_its_own_and_keeps_its_fee_and_disk(self) -> None:
        """One of two on spot: 158.30 is $158, and 730 x (0.05 + 0.01) + 5 = 48.80 is $49: $207."""
        both = FirstOnSpot().apply(fleet(2, WHOLE))
        lines = {(pool().id, TYPE, Capacity.REGULAR, ""): 158, (pool().id, TYPE, Capacity.SPOT, ""): 49}
        self.assertEqual((line_months(both), month(both)), (lines, 207))

    def test_a_stopped_machine_whose_disk_stays_costs_the_disk(self) -> None:
        """Both stopped for half the week: (84 x 2 x 158.30 + 84 x 2 x 5) / 168 = 163.30, so $163."""
        both = fleet(2, WHOLE)
        stopped = tuple(replace(each, rate=Rate(0, disk=5)) for each in both.machines)
        self.assertEqual(month(replace(both, phases=(Phase(84, stopped, ()),))), 163)

    def test_a_line_is_rounded_once_and_a_machine_with_no_price_counts_nothing(self) -> None:
        """730 x 0.0007 and 730 x (0.0005 + 0.0002) are 0.511 each, 1.022 in all: $1, where each alone would be $1."""
        machines = [
            machine("m0", hourly=0.0007),
            machine("m1", rate=Rate(0.0005, fee=0.0002)),
            machine("m2", pool=pool("gpu").id, hourly=None, note="no list price"),
        ]
        costs = line_months(state([pool(), pool("gpu")], machines, []))
        self.assertEqual(costs, {(pool().id, TYPE, Capacity.REGULAR, ""): 1})


class TailTest(unittest.TestCase):
    """A pipeline with a tail measures every state with the tail run on it."""

    FIVE = fleet(5, Rate(0.2, spot=0.05))

    def run_with_spot(self, step: Step) -> List[StepResult]:
        """Run a step on the five machines, with spot as the tail."""
        return list(Pipeline([step], [FirstOnSpot()]).run(self.FIVE)[1])

    def test_a_step_is_measured_on_what_the_tail_leaves(self) -> None:
        """Five at $146, one of them on spot at 36.50: 584 + 37 = $621. With four, 438 + 37 = $475: $146 saved."""
        self.assertEqual(
            self.run_with_spot(Without()), [StepResult("Fewer machines", "Fewer machines", "", DIRECT, 621, 475)]
        )

    def test_the_state_left_is_the_one_before_the_tail(self) -> None:
        """The four machines are regular, for the next pipeline to start from."""
        after, _ = Pipeline([Without()], [FirstOnSpot()]).run(self.FIVE)
        self.assertEqual(after, replace(self.FIVE, machines=self.FIVE.machines[:4]))

    def test_each_stage_gives_the_state_its_step_leaves(self) -> None:
        """Four machines after the first and three after the second, each before the tail."""
        stages = Pipeline([Without(), Without()], [FirstOnSpot()]).stages(self.FIVE)
        self.assertEqual(
            [(result.before, result.after, left) for result, left in stages],
            [(621, 475, without(self.FIVE, 1)), (475, 329, without(self.FIVE, 2))],
        )

    def test_a_step_that_changes_nothing_is_not_measured_again(self) -> None:
        """The tail runs once, on the state the step was given, and the step saves nothing."""
        tail = Counted()
        _, (result,) = Pipeline([Same()], [tail]).run(self.FIVE)
        self.assertEqual((result.before, result.after, tail.runs), (621, 621, 1))

    def test_steps_are_repeated_for_as_long_as_that_costs_less(self) -> None:
        """Down from five machines to two, a machine each time, and once more, which leaves the two."""
        self.assertEqual(Pipeline([DownTo(2)]).repeated(self.FIVE), without(self.FIVE, 3))
        self.assertEqual(Pipeline([DownTo(5)]).repeated(self.FIVE), self.FIVE)

    def test_a_step_that_costs_more_once_settled_is_not_applied(self) -> None:
        """Five at $0.17 cost 620.50, $621, which is no more than the $621 with one on spot, so the step is applied.

        At $0.171 they cost 624.15, $624: less than the $730 of all five regular, but more than $621.
        """
        for hourly, applied in ((0.17, True), (0.171, False)):
            with self.subTest(hourly):
                after, [result] = Pipeline([At(hourly)], [FirstOnSpot()]).run(self.FIVE)
                self.assertEqual((result.before, result.after), (621, 621))
                self.assertEqual(after != self.FIVE, applied)

    def test_a_step_of_the_tail_that_would_cost_more_is_left_out(self) -> None:
        """At a spot price of $0.30 one on spot would make it 584 + 219 = $803, where the five cost $730."""
        dear = fleet(5, Rate(0.2, spot=0.3))
        self.assertEqual(Pipeline([], [FirstOnSpot()]).settled(dear), dear)
