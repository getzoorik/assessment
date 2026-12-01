"""Step 10, spot: the figures worked out by hand, the machines that stay regular, and all the steps in order."""

import unittest
from dataclasses import replace
from typing import Any, List, Optional, Sequence, Tuple

from tests.unit.fleet import GIB, TYPE, api_pod, local_volume, machine, peaks, placed, pool, state
from tests.unit.test_part_search import cheaper, offer
from tests.unit.test_quiet_times import NOTHING, WEB, app
from zoorik.kubectl.objects import AffinityTerm, LabelSelector, NodeSelectorTerm, Requirement, SpreadConstraint
from zoorik.kubernetes.assessment import line_results
from zoorik.kubernetes.collect import DEVICE_CLAIM, LOCAL_VOLUME, NO_CONTROLLER, NODE_GROUP, VOLUME_UNKNOWN
from zoorik.kubernetes.model import ClusterState, Hold, Machine, Phase, Pod, Rate, Workload
from zoorik.kubernetes.placement import HOSTNAME, ZONE_LABEL, empty_room, overheads
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.bare_pods import BarePods
from zoorik.kubernetes.steps.gp3_disks import Gp3Disks
from zoorik.kubernetes.steps.packed import OneBigPool, SpareMachines
from zoorik.kubernetes.steps.part_search import Offer
from zoorik.kubernetes.steps.quiet_times import Autoscalers, FewerCopies
from zoorik.kubernetes.steps.smaller_pods import SmallerPods
from zoorik.kubernetes.steps.spot import Spot, chosen, unpriced, worths
from zoorik.kubernetes.steps.startup import StartUp
from zoorik.pricing.machines import Capacity
from zoorik.savings import DIRECT

# $146 a month, and $36.50 on spot.
RATE = Rate(0.2, spot=0.05)
CAPACITY = "karpenter.sh/capacity-type"
# A and D give 4 cores and 16 GiB, B 8 cores and 32 GiB.
TYPE_A = "a.xlarge"
TYPE_D = "d.xlarge"
TYPE_B = "b.2xlarge"


def fleet(number: int, **changes: Any) -> ClusterState:
    """Make machines m01, m02 and so on at RATE, unless changes say otherwise."""
    names = [f"m{index:02d}" for index in range(1, number + 1)]
    return state([pool()], [machine(name, **{"rate": RATE, **changes}) for name in names], [])


def on(node: str, stays: Optional[str] = None, **changes: Any) -> Pod:
    """Place a small pod on a machine, which stays there for a reason or may move."""
    return placed(api_pod(f"pod-on-{node}", **changes), node, workload=WEB, stays=stays)


def moved(before: ClusterState) -> List[str]:
    """Name the machines that the step moves to spot."""
    return sorted(chosen(before, worths(before)))


def asks(key: str, operator: str, *values: str) -> Tuple[NodeSelectorTerm, ...]:
    """Make a required node affinity of one requirement."""
    return (NodeSelectorTerm((Requirement(key, operator, values),), ()),)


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
    tail: List[Step] = [FewerCopies(NOTHING), Autoscalers(NOTHING), Gp3Disks(), Spot()]
    return [smaller, SpareMachines(), *again, StartUp((), again), bare_pods, *tail]


class WorkedFigureTest(unittest.TestCase):
    """The figures worked out by hand."""

    def test_of_the_machines_20_percent_rounded_up_run_on_spot(self) -> None:
        """Each is $146, and $36.50 on spot: 146 to 37; 4 to 438 + 37; 5 to 584 + 37; 6 to 584 + 73.

        10 to 1,168 + 73; and 11 to 1,168 + 109.50, which is $110.
        """
        figures = {1: (146, 37), 4: (584, 475), 5: (730, 621), 6: (876, 657), 10: (1460, 1241), 11: (1606, 1278)}
        for number, (before, after) in figures.items():
            with self.subTest(number):
                left, (result,) = Pipeline([Spot()]).run(fleet(number))
                self.assertEqual((result.before, result.after, month(left)), (before, after, after))
                spot = [each for each in left.machines if each.capacity is Capacity.SPOT]
                self.assertEqual([each.name for each in spot], [f"m{index:02d}" for index in range(1, len(spot) + 1)])
                self.assertEqual({each.rate for each in spot}, {Rate(0.05)})

    def test_its_row_and_what_it_rests_on(self) -> None:
        """The row as page 1 has it."""
        _, (result,) = Pipeline([Spot()]).run(fleet(1))
        assumption = "20% of the machines, rounded up, run on spot: the ones where it saves the most"
        self.assertEqual((result.name, result.row), ("Spot", "spot"))
        self.assertEqual((result.assumption, result.todo), (assumption, DIRECT))

    def test_the_machines_where_it_saves_the_most_are_chosen(self) -> None:
        """m02 has the largest difference, $0.17, though m03 costs the most and m01 has the lowest spot price."""
        rates = [Rate(0.15, spot=0.01), Rate(0.2, spot=0.03), Rate(0.3, spot=0.2)]
        machines = [machine(f"m0{index}", rate=rate) for index, rate in enumerate(rates, 1)]
        self.assertEqual(moved(state([pool()], machines, [])), ["m02"])

    def test_a_machine_counts_for_the_hours_it_runs(self) -> None:
        """Web's 3 copies of 3 cores run on m01 and m03 at $146 and m02 at $292, $584; 2 at quiet times, on those two.

        So m02 runs 84 hours: 146 + 146 + 146 = $438. On spot m01 saves 168 x 0.15 a week and m02 84 x 0.30, as much:
        m01, the first by name, at $36.50, so 37 + 146 + 146 = $329.
        """
        rates = [RATE, Rate(0.4, spot=0.1), RATE]
        machines = [machine(f"m0{index}", rate=rate) for index, rate in enumerate(rates, 1)]
        pods = [placed(api_pod(f"web-{index}", 3000), f"m0{index}", workload=WEB) for index in (1, 2, 3)]
        today = state([pool()], machines, pods)
        after, results = Pipeline([FewerCopies(NOTHING), Spot()]).run(today)
        self.assertEqual([(each.before, each.after) for each in results], [(584, 438), (438, 329)])
        self.assertEqual([each.name for each in after.machines if each.capacity is Capacity.SPOT], ["m01"])
        regular, spot = line_results(today, after)
        self.assertEqual((regular.capacity, regular.today, regular.after, regular.quiet), ("regular", 3, 2, 1))
        self.assertEqual((spot.capacity, spot.today, spot.after, spot.quiet), ("spot", 0, 1, 1))
        self.assertEqual((spot.hourly, regular.cost_after, spot.cost_after), (0.05, 292, 37))

    def test_each_hour_it_runs_counts_once(self) -> None:
        """m02 saves the most an hour, $0.35, but runs 60 hours, which is 21.00, where m01's 168 x 0.15 is 25.20."""
        machines = [machine("m01", rate=RATE), machine("m02", rate=Rate(0.4, spot=0.05))]
        before = state([pool()], machines, [])
        self.assertEqual(moved(before), ["m02"])
        self.assertEqual(moved(replace(before, phases=(Phase(108, (machines[0],), ()),))), ["m01"])
        # 108 hours of the week at $0.35 are 37.80.
        self.assertEqual(moved(replace(before, phases=(Phase(60, (machines[0],), ()),))), ["m02"])

    def test_a_machine_off_part_of_the_week_moves_with_what_it_costs_then(self) -> None:
        """Of five machines with a $10 disk, all off for 84 hours but for their disks: 5 x (73 + 10) = $415.

        m01 runs on spot: 18.25 + 10 = 28.25, $28, and the others 4 x 83 = $332.
        """
        five = fleet(5, rate=Rate(0.2, disk=10.0, spot=0.05))
        off = [replace(each, rate=Rate(0.0, disk=10.0)) for each in five.machines]
        before = replace(five, phases=(Phase(84, tuple(off), ()),))
        after = Spot().apply(before)
        self.assertEqual((month(before), month(after)), (415, 360))
        self.assertEqual(after.phases[0].machines[0].rate, Rate(0.0, disk=10.0))
        self.assertIs(after.phases[0].machines[0].capacity, Capacity.SPOT)

    def test_its_disk_and_its_fee_stay(self) -> None:
        """146 + 730 x 0.01 + 5 = 158.30; on spot 36.50 + 7.30 + 5 = 48.80."""
        before = fleet(1, rate=Rate(0.2, 0.01, 5.0, 0.05))
        self.assertEqual((month(before), month(Spot().apply(before))), (158, 49))


class CountTest(unittest.TestCase):
    """How many machines move."""

    def test_the_machines_on_spot_today_are_among_the_20_percent(self) -> None:
        """One of five on spot is 20%: 584 + 37 = $621 stays. One of six takes another: 767 to 584 + 73 = $657."""
        spot = machine("a", hourly=0.05, capacity=Capacity.SPOT)
        for number, (before, after) in {4: (621, 621), 5: (767, 657)}.items():
            with self.subTest(number):
                regular = fleet(number)
                today = replace(regular, machines=(spot, *regular.machines))
                self.assertEqual((month(today), month(Spot().apply(today))), (before, after))

    def test_every_machine_counts_though_a_closed_one_is_never_chosen(self) -> None:
        """Four machines with a Windows one, which isn't priced, and a GPU one are six, so two of the four move."""
        closed = [
            machine("a-win", hourly=None, note="only Linux machines are priced", open=False),
            machine("b-gpu", rate=Rate(3.0, spot=0.5), open=False),
        ]
        four = fleet(4)
        self.assertEqual(moved(replace(four, machines=(*closed, *four.machines))), ["m01", "m02"])

    def test_a_machine_that_is_charged_for_all_the_same_counts_and_stays(self) -> None:
        """Of five machines one moves: the second, when the first is on reserved capacity or on a dedicated host."""
        for hold, name in ((Hold.RESERVATION, "m02"), (Hold.HOST, "m02"), (Hold.UNKNOWN, "m01")):
            with self.subTest(hold):
                (first, *others) = fleet(5).machines
                self.assertEqual(moved(replace(fleet(5), machines=(replace(first, hold=hold), *others))), [name])

    def test_a_machine_whose_spot_price_is_not_lower_stays_regular(self) -> None:
        """One at its own price, one above it and one with none."""
        for spot in (0.2, 0.25, None):
            with self.subTest(spot):
                self.assertEqual(moved(fleet(5, rate=Rate(0.2, spot=spot))), [])


class SystemTest(unittest.TestCase):
    """An AKS cluster keeps one regular machine of its System pools."""

    def test_the_last_regular_system_machine_stays(self) -> None:
        """One System machine stays at $146; of two one moves: 292 to 146 + 37 = $183."""
        self.assertEqual(month(Spot().apply(fleet(1, system=True))), 146)
        self.assertEqual(month(Spot().apply(fleet(2, system=True))), 183)

    def test_another_machine_moves_in_its_place(self) -> None:
        """The System machine would save $0.35 an hour, and m01 $0.15."""
        system = machine("a-system", rate=Rate(0.4, spot=0.05), system=True)
        before = fleet(4)
        self.assertEqual(moved(replace(before, machines=(system, *before.machines))), ["m01"])

    def test_the_one_that_runs_alone_at_quiet_times_stays(self) -> None:
        """m01 runs all week, so it would save the most, but alone at quiet times: m02, at 73 and 18.25 on spot."""
        two = fleet(2, system=True)
        before = replace(two, phases=(Phase(84, two.machines[:1], ()),))
        self.assertEqual(moved(before), ["m02"])
        self.assertEqual((month(before), month(Spot().apply(before))), (219, 146 + 18))

    def test_a_system_machine_on_spot_is_not_the_regular_one(self) -> None:
        """With m01 on spot today, of six machines one more moves, and m02 is the last regular System one: m03."""
        spot = machine("m01", hourly=0.05, capacity=Capacity.SPOT, system=True)
        system = machine("m02", rate=RATE, system=True)
        before = fleet(6)
        self.assertEqual(moved(replace(before, machines=(spot, system, *before.machines[2:]))), ["m03"])


class PodsTest(unittest.TestCase):
    """The machines that stay as they are for a pod's sake."""

    def moves_past(self, pod: Pod) -> bool:
        """Tell whether the pod, on the first of two machines as alike as can be, keeps it as it is."""
        names = moved(replace(fleet(2), pods=(pod,)))
        self.assertIn(names, (["m01"], ["m02"]))
        return names == ["m02"]

    def test_a_pod_that_asks_for_a_machine_not_on_spot_keeps_its_own(self) -> None:
        """By a node selector or a required affinity, with each platform's label; one that takes both doesn't."""
        keep = [
            on("m01", node_selector={CAPACITY: "on-demand"}),
            on("m01", node_affinity=asks(CAPACITY, "NotIn", "spot")),
            on("m01", node_affinity=asks("eks.amazonaws.com/capacityType", "NotIn", "SPOT")),
            on("m01", node_affinity=asks("kubernetes.azure.com/scalesetpriority", "NotIn", "spot")),
            on("m01", node_affinity=asks("kubernetes.azure.com/scalesetpriority", "DoesNotExist")),
        ]
        for pod in keep:
            with self.subTest(pod.source.node_affinity or pod.source.node_selector):
                self.assertTrue(self.moves_past(pod))
        self.assertFalse(self.moves_past(on("m01", node_affinity=asks(CAPACITY, "In", "spot", "on-demand"))))
        self.assertFalse(self.moves_past(on("m01", node_selector={"kubernetes.io/os": "linux"})))

    def test_a_pod_that_names_its_machine_keeps_it(self) -> None:
        """The spot machine in its place has another name; a pod kept off one by its name goes there."""
        self.assertTrue(self.moves_past(on("m01", node_selector={HOSTNAME: "m01"})))
        by_field = (NodeSelectorTerm((), (Requirement("metadata.name", "In", ("m01",)),)),)
        self.assertTrue(self.moves_past(on("m01", node_affinity=by_field)))
        self.assertFalse(self.moves_past(on("m01", node_affinity=asks(HOSTNAME, "NotIn", "m09"))))

    def test_a_pod_that_cannot_leave_its_machine_keeps_it(self) -> None:
        """A local volume, volumes that couldn't be read, a device; a pod that nothing recreates is created again."""
        for stays in (LOCAL_VOLUME, VOLUME_UNKNOWN, DEVICE_CLAIM):
            with self.subTest(stays):
                self.assertTrue(self.moves_past(on("m01", stays)))
        local = replace(on("m01", LOCAL_VOLUME), volumes=(local_volume("data", "m01"),))
        self.assertTrue(self.moves_past(local))
        self.assertFalse(self.moves_past(on("m01", NO_CONTROLLER)))

    def test_a_local_volume_bound_by_its_drivers_own_label_keeps_its_machine(self) -> None:
        """The label holds the machine's name, so the spot machine in its place has another value; a zone's stays."""
        key = "topology.example.test/node"
        pod = replace(on("m01"), volumes=(local_volume("data", "m01", key),))
        named = [machine(name, labels={key: name}, rate=RATE) for name in ("m01", "m02")]
        self.assertEqual(moved(state([pool()], named, [pod])), ["m02"])
        self.assertFalse(self.moves_past(replace(pod, volumes=(local_volume("data", "zone-1", ZONE_LABEL),))))

    def test_a_pod_that_no_pod_meets_the_affinity_of_keeps_its_machine(self) -> None:
        """Nothing would put it on the machine in its machine's place, unless what it wants to join is there too."""
        term = AffinityTerm(LabelSelector({"app": "cache"}, ()), (), None, HOSTNAME, (), ())
        pod = on("m01", affinity=(term,))
        self.assertTrue(self.moves_past(pod))
        self.assertFalse(self.moves_past(on("m01", affinity=(term,), labels={"app": "cache"})))
        cache = placed(api_pod("cache", labels={"app": "cache"}), "m01")
        self.assertEqual(moved(replace(fleet(2), pods=(pod, cache))), ["m01"])
        itself = on("m01", affinity=(term,), labels={"app": "cache"})
        self.assertEqual(moved(replace(fleet(2), pods=(itself, replace(cache, node="m02")))), ["m02"])
        self.assertEqual(moved(replace(fleet(2), pods=(itself, cache))), ["m01"])
        self.assertEqual(moved(replace(fleet(2), pods=(pod, replace(cache, node="m02")))), ["m02"])
        by_zone = replace(term, topology_key="topology.kubernetes.io/zone")
        zoned = (on("m01", affinity=(by_zone, term)), replace(cache, node="m02"))
        self.assertEqual(moved(replace(fleet(2), pods=zoned)), ["m02"])
        zoned = (on("m01", affinity=(by_zone,)), replace(cache, node="m02"))
        self.assertEqual(moved(replace(fleet(2), pods=zoned)), ["m01"])
        agent = replace(cache, workload=Workload("DaemonSet", "shop", "cache"))
        self.assertEqual(moved(replace(fleet(2), pods=(pod, agent))), ["m01"])
        self.assertEqual(moved(replace(fleet(2), pods=(pod, replace(agent, node="m02")))), ["m02"])

    def test_a_pod_that_comes_at_quiet_times_keeps_the_machine_too(self) -> None:
        """The pod is on m02 in the busy hours and on m01 at quiet times, which run 84 hours each on both machines."""
        two = fleet(6)
        pod = on("m02", node_selector={CAPACITY: "on-demand"})
        quiet = replace(pod, node="m01")
        before = replace(two, pods=(pod,), phases=(Phase(84, two.machines, (quiet,)),))
        self.assertEqual(moved(before), ["m03", "m04"])

    def test_a_daemon_sets_pod_keeps_no_machine(self) -> None:
        """A DaemonSet for machines on demand has no pod on the spot one."""
        agent = placed(
            api_pod("agent-1", node_selector={CAPACITY: "on-demand"}),
            "m01",
            workload=Workload("DaemonSet", "kube-system", "agent"),
        )
        self.assertFalse(self.moves_past(agent))

    def test_an_app_that_goes_by_how_machines_are_bought_keeps_them_all(self) -> None:
        """Spread over it, joined or kept apart by it: one spot machine more would change where its next pod may go."""
        app_label = LabelSelector({"app": "web"}, ())
        term = AffinityTerm(app_label, (), None, CAPACITY, (), ())
        spread = SpreadConstraint(1, CAPACITY, "DoNotSchedule", app_label, None, None, None, ())
        soft = replace(spread, when_unsatisfiable="ScheduleAnyway")
        by_zone = replace(spread, topology_key="topology.kubernetes.io/zone")
        pods = {
            "spread": (on("m05", spread=(spread,)), []),
            "joined": (on("m05", affinity=(term,)), []),
            "kept apart": (on("m05", anti_affinity=(term,)), []),
            "spread if it can be": (on("m05", spread=(soft,)), ["m01"]),
            "spread over zones": (on("m05", spread=(by_zone,)), ["m01"]),
            "kept apart by machine": (on("m05", anti_affinity=(replace(term, topology_key=HOSTNAME),)), ["m01"]),
        }
        for name, (pod, names) in pods.items():
            with self.subTest(name):
                self.assertEqual(moved(replace(fleet(5), pods=(pod,))), names)


class UnpricedTest(unittest.TestCase):
    """The machines that would run on spot too if their types had a spot price."""

    def test_those_of_the_20_percent_that_no_spot_price_leaves_out(self) -> None:
        """Of eleven machines three move: two have a spot price, so a third would, the first by name that has none."""
        before = fleet(11, rate=Rate(0.2))
        priced: List[Machine] = [replace(each, rate=RATE) for each in before.machines[:2]]
        after = Spot().apply(replace(before, machines=(*priced, *before.machines[2:])))
        self.assertEqual(unpriced(after), {"m03"})

    def test_none_when_enough_run_on_spot_or_another_reason_keeps_them(self) -> None:
        """Of five one moves. One whose spot price is higher, the last System one, a closed one, a local volume's stay.

        None of them stays for want of a price.
        """
        before = fleet(5, rate=Rate(0.2))
        one = replace(before, machines=(replace(before.machines[0], rate=RATE), *before.machines[1:]))
        self.assertEqual(unpriced(Spot().apply(one)), frozenset())
        self.assertEqual(unpriced(fleet(1, rate=Rate(0.2, spot=0.25))), frozenset())
        self.assertEqual(unpriced(fleet(1, rate=Rate(0.2), system=True)), frozenset())
        self.assertEqual(unpriced(fleet(1, rate=Rate(0.2), open=False)), frozenset())
        self.assertEqual(unpriced(fleet(1, rate=Rate(0.2), hold=Hold.RESERVATION)), frozenset())
        self.assertEqual(unpriced(replace(fleet(1, rate=Rate(0.2)), pods=(on("m01", LOCAL_VOLUME),))), frozenset())


class AllStepsTest(unittest.TestCase):
    """The steps in order, each on what the one before left."""

    def test_all_the_steps_go_from_1168_to_110(self) -> None:
        """Steps 2 and 3 pack the 8 pods onto two A machines, $292: q3, which its bare pod keeps, and one of p.

        Step 4 moves the 4 pods of p's to one of D, 146 + 131 = $277, and step 6 the 4 of q3's to another, $263. The 7
        copies drop to 2 at quiet times, which the bare pod's machine holds: 730 x (0.5 x 2 + 0.5) x 0.18, $197. That
        one, which runs all week, moves to spot at $0.06 an hour: 730 x 0.5 x 0.18 + 730 x 0.06 = 66 + 44 = $110. The
        steps add up to $1,058, the cost today less the cost after.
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
                ("Machine disks on gp3", 197, 197, 0),
                ("Spot", 197, 110, 87),
            ],
        )
        self.assertEqual(sum(each.saving for each in results), month(today) - month(after))
        self.assertEqual(sum(each.cost_after for each in line_results(today, after)), month(after))

    def test_every_machine_of_every_step_and_of_the_quiet_hours_holds_its_pods(self) -> None:
        """Six copies of 1000m peak at 1500m, so would ask 1650m: three on a machine is 4950m of 4000m, so web is held.

        At today's requests the two machines stay; at quiet times 2 copies need one, $219. That one runs all week, and
        on spot at $0.08: 58 + 73 = $131. Each state, busy and quiet, fits its machines.
        """
        today = with_spot(app(6, cpu=1000, per_machine=3), 0.08)
        steps = all_steps(today, SmallerPods(peaks(today.pods, 1500, GIB // 2), ()), [offer(TYPE, 0.2, 4)])
        states = [today]
        for step in steps:
            after, _ = Pipeline([step]).run(states[-1])
            states.append(after)
        self.assertEqual([over_full(each) for each in states], [[]] * 12)
        self.assertTrue(all(pod.held for pod in states[-1].pods))
        self.assertEqual([month(each) for each in states], [292] * 8 + [219, 219, 219, 131])
