"""Step 10, spot: the figures worked out by hand, the machines that stay regular, and all the steps in order."""

import unittest
from dataclasses import replace
from typing import List, Sequence

from tests.unit.fleet import GIB, TYPE, api_pod, machine, peaks, placed, pool, state
from tests.unit.test_part_search import cheaper, offer
from tests.unit.test_quiet_times import NOTHING, WEB, app
from zoorik.kubernetes.assessment import app_results, line_results
from zoorik.kubernetes.collect import NO_CONTROLLER, NODE_GROUP
from zoorik.kubernetes.model import ClusterState, Rate
from zoorik.kubernetes.placement import empty_room, overheads
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.bare_pods import BarePods
from zoorik.kubernetes.steps.packed import OneBigPool, SpareMachines
from zoorik.kubernetes.steps.part_search import Offer
from zoorik.kubernetes.steps.quiet_times import COPIES_ASSUMPTION, COPIES_ROW, Autoscalers, FewerCopies
from zoorik.kubernetes.steps.smaller_pods import SmallerPods
from zoorik.kubernetes.steps.spot import ASSUMPTION, ROW, Spot
from zoorik.kubernetes.steps.startup import StartUp
from zoorik.pricing.machines import Capacity

NO_SPOT_PRICE = f"no spot price for {TYPE} in westeurope"
# A and D give 4 cores and 16 GiB, B 8 cores and 32 GiB.
TYPE_A = "a.xlarge"
TYPE_D = "d.xlarge"
TYPE_B = "b.2xlarge"


def over_full(after: ClusterState) -> List[str]:
    """Name the machines, busy or at quiet times, whose pods ask for more than they have after their pool's overhead."""
    overhead = overheads(after)
    names = []
    for phase in after.times():
        for each in phase.machines:
            room = empty_room(each, overhead[each.pool])
            for pod in phase.pods:
                if pod.node == each.name and not pod.overhead:
                    room.take(pod)
            if any(free < 0 for free in room.free.values()):
                names.append(each.name)
    return names


def groups_on_a() -> ClusterState:
    """Make node groups p (5 machines) and q (3) of A at $0.20 an hour, with a pod of web's, 1 core, on each machine."""
    groups = [pool(name, NODE_GROUP) for name in "pq"]
    machines = []
    pods = []
    for group, number in zip(groups, (5, 3)):
        for index in range(1, number + 1):
            name = f"{group.name}{index}"
            machines.append(machine(name, pool=group.id, machine_type=TYPE_A))
            pods.append(placed(api_pod(f"{name}-pod", 1000, 2 * GIB), name, group.id, workload=WEB))
    return state(groups, machines, pods)


def with_spot(before: ClusterState, spot: float) -> ClusterState:
    """Give the state with machines that may run at the hourly spot price, at $0.20 an hour otherwise."""
    return replace(before, machines=tuple(replace(each, rate=Rate(0.2, spot=spot)) for each in before.machines))


def all_steps(today: ClusterState, smaller: SmallerPods, offers: Sequence[Offer]) -> List[Step]:
    """Give the steps in their order, with smaller as the first and offers to move to."""
    big_pool, types = OneBigPool(today.machines), cheaper(today, offers)
    again: List[Step] = [big_pool, types, big_pool]
    bare_pods = BarePods([StartUp((), []), *again])
    tail: List[Step] = [FewerCopies(NOTHING), Autoscalers(NOTHING), Spot()]
    return [smaller, SpareMachines(), *again, StartUp((), again), bare_pods, *tail]


class WorkedFigureTest(unittest.TestCase):
    """The figures worked out by hand."""

    def test_the_machine_left_at_quiet_times_runs_spot_then(self) -> None:
        """After step 7's $219, the one machine of the quiet hours at $0.08: 730 x (0.5 x 2 x 0.2 + 0.5 x 1 x 0.08).

        That is $175, a saving of $44.
        """
        today = with_spot(app(4), 0.08)
        after, results = Pipeline([FewerCopies(NOTHING), Spot()]).run(today)
        figures = [(each.row, each.assumption, each.before, each.after) for each in results]
        self.assertEqual(figures, [(COPIES_ROW, COPIES_ASSUMPTION, 292, 219), (ROW, ASSUMPTION, 219, 175)])
        line = line_results(today, after, {TYPE: 0.08})[0]
        self.assertEqual((line.today, line.after, line.quiet, line.spot, line.cost_after), (2, 2, 1, 0.08, 175))
        self.assertEqual((line.hourly, line.spot_note), (0.2, ""))
        self.assertEqual(ASSUMPTION, "the machines running at quiet times, 12 h a day, on spot")

    def test_without_fewer_copies_the_same_machines_run_spot_at_quiet_times(self) -> None:
        """With no app to drop, both machines run spot 12 hours a day: 730 x (0.5 x 2 x 0.2 + 0.5 x 2 x 0.08), $204."""
        today = with_spot(app(2, per_machine=1), 0.08)
        after = Spot().apply(today)
        self.assertEqual((month(today), month(after)), (292, 204))
        self.assertEqual([each.rate for each in after.phases[0].machines], [Rate(0.08)] * 2)
        self.assertEqual(app_results(after), ())


class StaysRegularTest(unittest.TestCase):
    """The machines that keep their price at quiet times."""

    def test_a_system_pool_a_machine_on_spot_and_a_closed_machine_stay_as_they_are(self) -> None:
        """An AKS system pool stays regular, a machine on spot keeps its price, and so does a closed one, if it has any.

        Nothing is said of their spot prices, since none of them could run spot.
        """
        machines = [
            machine("m1", pool=pool("system").id, rate=Rate(0.2, spot=0.08), system=True),
            machine("m2", pool=pool("spot").id, hourly=0.04, capacity=Capacity.SPOT),
            machine("m3", pool=pool("win").id, hourly=None, note="only Linux machines are priced", open=False),
            machine("m4", pool=pool("gpu").id, rate=Rate(0.9, spot=0.3), open=False),
        ]
        before = state([pool("system"), pool("spot"), pool("win"), pool("gpu")], machines, [])
        after = Spot().apply(before)
        self.assertEqual(after.phases[0].machines, before.machines)
        self.assertEqual(month(after), month(before))
        lines = line_results(before, after, {TYPE: NO_SPOT_PRICE})
        self.assertEqual([(line.spot, line.spot_note) for line in lines], [(None, "")] * 4)

    def test_a_type_with_no_spot_price_stays_regular_with_the_reason(self) -> None:
        """The line keeps its regular price at quiet times too, and says why it has no spot price."""
        today = app(4)
        after = Spot().apply(today)
        self.assertEqual((month(today), month(after)), (292, 292))
        line = line_results(today, after, {TYPE: NO_SPOT_PRICE})[0]
        self.assertEqual((line.spot, line.spot_note), (None, NO_SPOT_PRICE))


class AllStepsTest(unittest.TestCase):
    """The steps in order, each on what the one before left."""

    def test_all_the_steps_go_from_1168_to_153(self) -> None:
        """Steps 2 and 3 pack the 8 pods onto two A machines, $292: q3, which its bare pod keeps, and one of p.

        Step 4 moves the 4 pods of p's to one of D, 146 + 131 = $277, and step 6 the 4 of q3's to another, $263. The 7
        copies drop to 2 at quiet times, which the bare pod's machine holds: 730 x (0.5 x 2 + 0.5) x 0.18, $197. It
        costs $0.06 an hour on spot, 730 x (0.5 x 2 x 0.18 + 0.5 x 0.06), $153. The steps add up to $1,015, the cost
        today less the cost after.
        """
        before = with_spot(groups_on_a(), 0.07)
        bare = placed(api_pod("q3-pod", 1000, 2 * GIB, controller=None), "q3", pool("q").id, stays=NO_CONTROLLER)
        today = replace(before, pods=(*before.pods[:-1], bare))
        spot = {TYPE_A: 0.07, TYPE_D: 0.06, TYPE_B: 0.13}
        offers = [offer(TYPE_A, 0.2, 4), offer(TYPE_D, 0.18, 4), offer(TYPE_B, 0.38, 8, 32)]
        offers = [replace(each, rate=replace(each.rate, spot=spot[each.machine_type])) for each in offers]
        after, results = Pipeline(all_steps(today, SmallerPods({}, ()), offers)).run(today)
        figures = [(each.name, each.before, each.after, each.saving) for each in results]
        self.assertEqual(
            figures,
            [
                ("Smaller pods", 1168, 1168, 0),
                ("Spare machines", 1168, 438, 730),
                ("One big pool", 438, 292, 146),
                ("Cheaper machine types", 292, 277, 15),
                ("One big pool", 277, 277, 0),
                ("Start-up containers", 277, 277, 0),
                ("Pods that nothing recreates", 277, 263, 14),
                ("Fewer copies at quiet times", 263, 197, 66),
                ("Autoscalers at quiet times", 197, 197, 0),
                ("Spot", 197, 153, 44),
            ],
        )
        self.assertEqual(sum(each.saving for each in results), month(today) - month(after))
        self.assertEqual(sum(each.cost_after for each in line_results(today, after, spot)), month(after))

    def test_every_machine_of_every_step_and_of_the_quiet_hours_holds_its_pods(self) -> None:
        """Six copies of 1000m peak at 1500m, so would ask 1650m: three on a machine is 4950m of 4000m, so web is held.

        At today's requests the two machines stay; at quiet times 2 copies need one, $219, on spot $175. Each state,
        busy and quiet, fits its machines.
        """
        today = with_spot(app(6, cpu=1000, per_machine=3), 0.08)
        steps = all_steps(today, SmallerPods(peaks(today.pods, 1500, GIB // 2), ()), [offer(TYPE, 0.2, 4)])
        states = [today]
        for step in steps:
            after, _ = Pipeline([step]).run(states[-1])
            states.append(after)
        self.assertEqual([over_full(each) for each in states], [[]] * 11)
        self.assertTrue(all(pod.held for pod in states[-1].pods))
        self.assertEqual([month(each) for each in states], [292] * 8 + [219, 219, 175])
