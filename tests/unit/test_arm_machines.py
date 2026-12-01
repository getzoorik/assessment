"""The customer's own step on ARM machines: the types it offers, the apps that move, and what that saves."""

import unittest
from dataclasses import replace
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from tests.unit.fleet import GIB, TYPE, Costs, api_pod, disk, machine, placed, pool, state, taint
from tests.unit.test_cheaper_types import (
    CLUSTER,
    REGULAR,
    SPOT,
    aks_cluster,
    aks_machine,
    apps_cluster,
    kind,
    listed,
    prices_of,
)
from tests.unit.test_collect import aks_read
from tests.unit.test_part_search import offer, one_each
from tests.unit.test_windows import win
from zoorik.cloud.keys import AZURE
from zoorik.format import MEBIBYTE
from zoorik.kubectl.objects import (
    DO_NOT_SCHEDULE,
    AffinityTerm,
    LabelSelector,
    NodeSelectorTerm,
    Requirement,
    SpreadConstraint,
)
from zoorik.kubernetes.allocatable import TypeRoom
from zoorik.kubernetes.assessment import candidate_keys, offers_of
from zoorik.kubernetes.catalogue import AZURE_DISK, NODE, PREMIUM, PROVISIONED_NODE, MachineType
from zoorik.kubernetes.manual import fleet_rows
from zoorik.kubernetes.model import ONE_POOL, ClusterState, Machine, Pod, Rate
from zoorik.kubernetes.one_pool import read_labels
from zoorik.kubernetes.placement import ARCH_LABEL, HONOR, HOSTNAME, IGNORE, OS_LABEL
from zoorik.kubernetes.steps import Pipeline, Step, month
from zoorik.kubernetes.steps.arm_machines import ARM, ArmMachines, arm_plans, less_room, unread_arm
from zoorik.kubernetes.steps.cheaper_types import Candidate, CheaperTypes, Planned
from zoorik.kubernetes.steps.packed import OneBigPool
from zoorik.kubernetes.steps.part_search import Offer, Part
from zoorik.kubernetes.steps.spot import Spot
from zoorik.pricing.machines import Capacity, System
from zoorik.savings import Item, Kind, Place, Saving

D4PS = "Standard_D4ps_v5"
BOTH = frozenset({"amd64", "arm64"})
NAME = "node.kubernetes.io/instance-type"
# An arm64 machine of 4 cores and 16 GiB at $0.15 an hour, $109.50 a month, beside amd64 ones at $0.20, $146.
CHEAPER = offer(D4PS, 0.15, 4)


def arm_type(name: str = D4PS, vcpus: int = 4, memory_gib: int = 16, **changes: Any) -> MachineType:
    """Make an arm64 VM size."""
    return replace(kind(name, vcpus, memory_gib, architecture="arm64"), **changes)


def machines_of(number: int, **changes: Any) -> List[Machine]:
    """Make amd64 machines m0, m1 and so on at $0.20 an hour, with changes."""
    return [machine(f"m{index}", **changes) for index in range(number)]


def arm_machine(name: str, hourly: float = 0.15) -> Machine:
    """Make an arm64 machine of 4 cores and 16 GiB that the cluster has today."""
    return machine(name, hourly=hourly, machine_type=D4PS, labels={ARCH_LABEL: "arm64"})


def step(
    today: ClusterState, *offers: Offer, tail: Sequence[Step] = (), part: Part = REGULAR, unread: Tuple[str, ...] = ()
) -> ArmMachines:
    """Make the step, which searches a part among arm64 offers, then packs the cluster as one big pool."""
    searched = CheaperTypes(today, {part: offers}, ARM)
    return ArmMachines(Pipeline([searched, OneBigPool(today.machines)], tail), unread)


def left(today: ClusterState, *offers: Offer, part: Part = REGULAR) -> ClusterState:
    """Give what the step leaves, by default among the one cheaper type."""
    return step(today, *(offers or (CHEAPER,)), part=part).apply(today)


def searched(today: ClusterState, *offers: Offer) -> ClusterState:
    """Give what the step's search alone leaves of a cluster whose apps may all run on either architecture."""
    either = replace(today, pods=tuple(replace(pod, archs=BOTH) for pod in today.pods))
    return CheaperTypes(today, {REGULAR: offers}, ARM).apply(either)


def types_of(found: ClusterState) -> Dict[str, int]:
    """Count the machines of each type."""
    names = [each.machine_type or "" for each in found.machines]
    return {name: names.count(name) for name in names}


def asks(pod: Pod, *terms: Requirement, **changes: Any) -> Pod:
    """Give a pod with required node affinity and changes, and the labels that its rules then read."""
    affinity = (NodeSelectorTerm(terms, ()),) if terms else None
    source = replace(pod.source, node_affinity=affinity, **changes)
    return replace(pod, source=source, reads=read_labels(source))


class PlansTest(unittest.TestCase):
    """The arm64 types that the parts of a cluster may move to."""

    def names(self, before: ClusterState, *types: MachineType) -> Dict[Part, List[str]]:
        """Name each part's candidates among types and the machines' own D4s v5."""
        found = arm_plans(aks_cluster(before), listed(*types))
        return {part: [each.kind.name for each in candidates] for part, candidates in found.items()}

    def test_each_amd64_part_has_the_arm64_types_of_its_zones(self) -> None:
        """Not one that bursts, has a GPU, is no node, or is offered in another zone, and not the amd64 ones."""
        others = [
            arm_type("Standard_B4pls_v2", burstable=True),
            arm_type("Standard_GB200", gpu=True),
            arm_type("Standard_E4pds_v5", lacks=frozenset({NODE})),
            arm_type("Standard_D4plds_v5", zones=frozenset({"westeurope-2"})),
            kind("Standard_D4as_v5"),
        ]
        before = apps_cluster(aks_machine("m1"), aks_machine("m2", "spot", capacity=Capacity.SPOT))
        self.assertEqual(self.names(before, arm_type(), *others), {REGULAR: [D4PS], SPOT: [D4PS]})

    def test_a_node_auto_provisioning_pool_takes_only_what_it_makes(self) -> None:
        """A type that it doesn't make is no candidate for a part with one of its pools."""
        other = arm_type(lacks=frozenset({PROVISIONED_NODE}))
        nap = pool("apps", "NodePool")
        before = state([nap], [replace(aks_machine("m1"), pool=nap.id)], [])
        self.assertEqual(self.names(before, other), {REGULAR: []})
        self.assertEqual(self.names(apps_cluster(), other), {REGULAR: [D4PS]})

    def test_an_arm64_part_has_none(self) -> None:
        """Step 4 moves its apps already, among the types of its architecture; nor has a Windows machine any."""
        arm = aks_machine("m3", "arm", labels={OS_LABEL: "linux", ARCH_LABEL: "arm64"}, machine_type=D4PS)
        before = apps_cluster(arm, replace(win("w1"), pool="node pool win"))
        self.assertEqual(self.names(before, arm_type()), {})

    def test_a_part_whose_nodes_dont_show_what_a_machine_gives_has_none(self) -> None:
        """The region's list has no type of theirs, which step 4 says."""
        before = apps_cluster(aks_machine("m1", machine_type="Standard_D4s_v9"))
        self.assertEqual(self.names(before, arm_type()), {})

    def test_an_arm64_machine_gives_less_memory(self) -> None:
        """A D4s v5 node has 13,986,964 KiB for pods of its 16 GiB, 13,659.14 MiB; an arm64 one of 16 GiB has 448 less.

        192 MiB, and a 64th of 16,384, 256. With 8 GiB it has 320 less: 8,192 MiB, less the 374.86 that a D4s v5 lacks
        of its 16 GiB, the 2,048 that AKS keeps (a quarter, under the 20 x 110 + 50 that it keeps of 16 GiB), and 100.
        """
        found = arm_plans(aks_cluster(apps_cluster()), listed(arm_type(), arm_type("Standard_D4pls_v5", 4, 8)))
        rooms = {each.kind.name: each.room.allocatable for each in found[REGULAR]}
        same = {"cpu": 3860, "memory": 13986964 * 1024 - 448 * MEBIBYTE, "pods": 110}
        self.assertEqual(rooms[D4PS], same)
        lost = 16 * GIB - 16393364 * 1024
        self.assertEqual(rooms["Standard_D4pls_v5"]["memory"], 8 * GIB - lost - 2148 * MEBIBYTE - 320 * MEBIBYTE)

    def test_it_has_the_rest_of_what_its_type_gives(self) -> None:
        """Its CPU, its pods and its disk slots, in the zones it is offered in."""
        room = TypeRoom({"cpu": 3860, "memory": 8 * GIB, "pods": 110}, {AZURE_DISK: 8})
        made = Candidate(arm_type("Standard_D4pls_v5", 4, 8), room, {"westeurope-1": frozenset({PREMIUM})})
        less = TypeRoom({"cpu": 3860, "memory": 8 * GIB - 320 * MEBIBYTE, "pods": 110}, {AZURE_DISK: 8})
        self.assertEqual(less_room(made), replace(made, room=less))

    def test_a_pod_that_fits_todays_machine_alone_stays(self) -> None:
        """Nodes of 16 GiB leave 13.5, so an arm64 one 13.5 - 0.1875 - 0.25 = 13.0625: 13 GiB move, 13.3 stay."""
        for memory, moves in ((13 * GIB, True), (133 * GIB // 10, False)):
            with self.subTest(memory):
                allocatable = {"cpu": 3860, "memory": 27 * GIB // 2, "pods": 110}
                before = state([pool()], [aks_machine("m1", allocatable=allocatable)], [])
                before = replace(before, pods=(placed(api_pod("p", 1000, memory), "m1"),))
                planned = arm_plans(aks_cluster(before), listed(arm_type()))
                offers = offers_of(CLUSTER, before, planned, prices_of({D4PS: 0.15}), Costs())
                self.assertEqual(types_of(left(before, *offers[REGULAR])), {D4PS if moves else TYPE: 1})

    def test_the_candidates_are_priced_as_their_part_is_bought(self) -> None:
        """Those of a spot part at spot prices."""
        before = apps_cluster(aks_machine("m1", "spot", capacity=Capacity.SPOT))
        planned = Planned({}, (), arm=arm_plans(aks_cluster(before), listed(arm_type())))
        self.assertEqual(candidate_keys(CLUSTER, planned), {(AZURE, CLUSTER.region, D4PS, Capacity.SPOT, System.LINUX)})
        offers = offers_of(CLUSTER, before, planned.arm, prices_of({D4PS: 0.15}, {D4PS: 0.03}), Costs())
        self.assertEqual([each.rate for each in offers[SPOT]], [Rate(0.03)])


class StepTest(unittest.TestCase):
    """The step on machines of 4 cores and 16 GiB, $146 each."""

    def test_four_machines_become_four_of_a_cheaper_arm64_type(self) -> None:
        """Four pods of 3 cores: 4 x 146 = 584 to 4 x 109.50 = 438, so $146."""
        today = state([pool()], machines_of(4), one_each(4))
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [step(today, CHEAPER)], [])
        place = Place(AZURE, "sub-one", "westeurope", "cluster-one")
        self.assertEqual(
            row,
            Saving(
                "ARM machines",
                "every app's images have an arm64 build",
                "Build the images for arm64 too, and add an ARM pool.",
                (Item(Kind.CLUSTER, "cluster-one", place, "", 146),),
            ),
        )
        after = left(today)
        self.assertEqual((month(today), month(after), types_of(after)), (584, 438, {D4PS: 4}))

    def test_a_mix_of_types_that_costs_less_is_taken(self) -> None:
        """Pods of 3.5, 3.5, 3.5 and 1 cores: three D4ps, $329, and one of 2 cores at $0.05, $37, not 438."""
        pods = [*one_each(3, 3500), placed(api_pod("p3", 1000, 2 * GIB), "m3")]
        today = state([pool()], machines_of(4), pods)
        after = left(today, CHEAPER, offer("Standard_D2ps_v5", 0.05, 1.9, 8))
        self.assertEqual((month(after), types_of(after)), (366, {D4PS: 3, "Standard_D2ps_v5": 1}))

    def test_what_costs_as_much_changes_nothing(self) -> None:
        """No arm64 machine is taken at the same price, at a higher one, or at 2 x 145.927, $292 as 2 x 146 is."""
        today = state([pool()], machines_of(2), one_each(2))
        for hourly in (0.2, 0.3, 0.1999):
            with self.subTest(hourly):
                self.assertIs(left(today, offer(D4PS, hourly, 4)), today)

    def test_what_costs_less_before_the_tail_and_as_much_after_it_changes_nothing(self) -> None:
        """One amd64 machine at $0.20 that runs on spot at $0.05 after it, 36.50; the arm64 one at 0.15 has no spot.

        So 109.50 after it is more than 36.50. With a spot price of $0.05 it is as much, and with $0.04, 29.20, less: 37
        to 29.
        """
        today = state([pool()], machines_of(1, rate=Rate(0.2, spot=0.05)), one_each(1))
        self.assertIs(step(today, CHEAPER, tail=[Spot()]).apply(today), today)
        same = replace(CHEAPER, rate=Rate(0.15, spot=0.05))
        self.assertIs(step(today, same, tail=[Spot()]).apply(today), today)
        spot = replace(CHEAPER, rate=Rate(0.15, spot=0.04))
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [step(today, spot, tail=[Spot()])], [Spot()])
        self.assertEqual([item.dollars for item in row.items], [8])

    def test_what_saves_without_an_arm64_machine_isnt_this_steps(self) -> None:
        """Two machines whose pods one holds, and an arm64 type that costs more: packing them isn't this step.

        Nor is it where an arm64 machine of the cluster's has an app of its own, and no room for another.
        """
        full = placed(api_pod("full", 4000), "a1", archs=frozenset({"arm64"}))
        for machines, pods in (([], []), ([arm_machine("a1")], [full])):
            today = state([pool()], [*machines_of(2), *machines], [*one_each(2, 1000), *pods])
            with self.subTest(month(today)):
                self.assertEqual(month(today) - month(OneBigPool(today.machines).apply(today)), 146)
                self.assertIs(left(today, offer(D4PS, 9.0, 4)), today)

    def test_a_cluster_with_no_amd64_machine_to_empty_is_left_as_it_is(self) -> None:
        """Its machines are arm64 ones, or have no price."""
        arm = state([pool()], [arm_machine("a1")], [placed(api_pod("p0", 3000), "a1", archs=frozenset({"arm64"}))])
        self.assertIs(left(arm), arm)
        unpriced = state([pool()], machines_of(1, rate=None, open=False), one_each(1))
        self.assertIs(left(unpriced), unpriced)

    def test_the_arm64_machines_the_cluster_has_take_apps_too(self) -> None:
        """An arm64 machine with room for the pod of an amd64 one, with no arm64 type to move to: 256 to 110."""
        today = state([pool()], [*machines_of(1), arm_machine("a1")], one_each(1, 1000))
        after = step(today).apply(today)
        self.assertEqual((month(today), month(after), types_of(after)), (256, 110, {D4PS: 1}))

    def test_an_app_may_then_run_on_either(self) -> None:
        """So a later step packs it on either; a pod of the cluster's arm64 machines runs on those alone, as it did."""
        pods = [*one_each(1), placed(api_pod("a", 3000), "a1", archs=frozenset({"arm64"}))]
        after = left(state([pool()], [*machines_of(1), arm_machine("a1")], pods))
        self.assertEqual([pod.archs for pod in after.pods], [BOTH, frozenset({"arm64"})])

    def test_machines_that_take_no_pods_keep_their_own(self) -> None:
        """A GPU machine's pod, a Windows machine's and that of one with no price stay amd64, on their machines."""
        closed = [machine("g1", hourly=1.0, open=False), win("w1"), machine("u1", rate=None, open=False)]
        there = [placed(api_pod(f"on-{each.name}", 1000), each.name) for each in closed]
        today = state([pool(), pool("win")], [*machines_of(1), *closed], [*one_each(1), *there])
        after = left(today)
        self.assertEqual(types_of(after)[D4PS], 1)
        self.assertEqual([pod for pod in after.pods if pod.source.name.startswith("on-")], there)

    def test_the_machines_it_makes(self) -> None:
        """They are of one new pool, bought as the part's are, no System ones, and arm64 by both labels."""
        mine = {ARCH_LABEL: "amd64", "beta.kubernetes.io/arch": "amd64", "team": "shop"}
        cordon = taint("node.kubernetes.io/unschedulable")
        today = state([pool()], [machine("m0", labels=mine, taints=(cordon,))], [])
        today = replace(today, pods=(asks(one_each(1)[0], tolerations=()),))
        self.assertIs(left(today), today)
        today = state([pool()], [machine("m0", labels=mine)], one_each(1))
        [made] = left(today).machines
        self.assertEqual((made.pool, made.capacity, made.system), (ONE_POOL.id, Capacity.REGULAR, False))
        found = {key: made.labels[key] for key in (*mine, NAME)}
        arm64 = {ARCH_LABEL: "arm64", "beta.kubernetes.io/arch": "arm64"}
        self.assertEqual(found, {**arm64, "team": "shop", NAME: D4PS})

    def test_a_spot_part_moves_to_spot_machines(self) -> None:
        """A spot machine at $0.05, $36.50, to an arm64 one at $0.03, $21.90."""
        today = state([pool()], machines_of(1, capacity=Capacity.SPOT, rate=Rate(0.05)), one_each(1))
        after = left(today, offer(D4PS, 0.03, 4), part=SPOT)
        self.assertEqual((month(today), month(after), types_of(after)), (37, 22, {D4PS: 1}))
        self.assertIs(after.machines[0].capacity, Capacity.SPOT)

    def test_what_nothing_prices_isnt_added(self) -> None:
        """An arm64 machine whose disk isn't known, in place of one whose disk is, changes nothing."""
        today = state([pool()], machines_of(1), one_each(1))
        self.assertIs(left(today, replace(CHEAPER, rate=Rate(0.15, uncounted=(1, 0)))), today)


class PodsTest(unittest.TestCase):
    """Which apps move to an arm64 machine."""

    def moves(self, pod: Pod, **changes: Any) -> bool:
        """Tell whether the pod's machine, with changes, becomes an arm64 one."""
        return types_of(left(state([pool()], [machine("m0", **changes)], [pod]))) == {D4PS: 1}

    def test_a_pod_that_asks_for_an_architecture_keeps_to_it(self) -> None:
        """By either label, with a selector or an affinity; one that takes both, or asks only that it has one, moves."""
        (pod,) = one_each(1)
        beta = "beta.kubernetes.io/arch"
        labels = {beta: "amd64"}
        self.assertFalse(self.moves(asks(pod, node_selector={ARCH_LABEL: "amd64"})))
        self.assertFalse(self.moves(asks(pod, node_selector={beta: "amd64"}), labels=labels))
        self.assertFalse(self.moves(asks(pod, Requirement(ARCH_LABEL, "In", ("amd64",)))))
        self.assertFalse(self.moves(asks(pod, Requirement(ARCH_LABEL, "NotIn", ("arm64",)))))
        self.assertTrue(self.moves(asks(pod, Requirement(ARCH_LABEL, "In", ("amd64", "arm64")))))
        self.assertTrue(self.moves(asks(pod, Requirement(ARCH_LABEL, "Exists", ()))))
        self.assertTrue(self.moves(asks(pod, node_selector={ARCH_LABEL: "arm64"})))

    def test_a_pod_that_reads_its_machines_type_stays(self) -> None:
        """Its name, or a label that comes with it."""
        (pod,) = one_each(1)
        family = "karpenter.k8s.aws/instance-family"
        labels = {NAME: TYPE, family: "m6i"}
        for key, value in labels.items():
            with self.subTest(key):
                self.assertFalse(self.moves(asks(pod, node_selector={key: value}), labels=labels))
        self.assertFalse(self.moves(asks(pod, Requirement(family, "DoesNotExist", ()))))

    def test_a_pod_that_may_not_move_or_is_bound_to_its_machine_stays(self) -> None:
        """Whatever its images are built for."""
        (pod,) = one_each(1)
        self.assertFalse(self.moves(replace(pod, stays="nothing recreates it")))
        self.assertFalse(self.moves(asks(pod, node_selector={HOSTNAME: "m0"})))

    def test_a_pod_whose_volumes_the_type_doesnt_take_stays(self) -> None:
        """An Azure disk needs a data-disk slot."""
        pod = replace(one_each(1)[0], volumes=(disk("d1"),))
        attach = {"disk.csi.azure.com": 8}
        self.assertFalse(self.moves(pod, attach=attach))
        today = state([pool()], [machine("m0", attach=attach)], [pod])
        self.assertEqual(types_of(left(today, replace(CHEAPER, attach=attach))), {D4PS: 1})

    def test_a_pod_that_is_too_large_stays(self) -> None:
        """One of 3.95 cores, where the arm64 machine has 3.9."""
        today = state([pool()], machines_of(1), one_each(1, 3950))
        self.assertIs(left(today, offer(D4PS, 0.15, 3.9)), today)
        self.assertTrue(self.moves(today.pods[0]))

    def test_daemon_sets_count_on_an_arm64_machine_as_on_any(self) -> None:
        """With a DaemonSet of 1 core, 3 cores and it fill the 4 of an arm64 machine, and 3.1 and it don't."""
        agent = placed(api_pod("agent", 1000, GIB, ("DaemonSet", "agent")), "m0")
        for cpu, moves in ((3000, True), (3100, False)):
            with self.subTest(cpu):
                room = {"cpu": 5000, "memory": 16 * GIB, "pods": 110}
                today = state([pool()], machines_of(1, allocatable=room), [*one_each(1, cpu), agent])
                self.assertEqual(types_of(left(today)), {D4PS if moves else TYPE: 1})

    def test_the_pods_that_cant_move_keep_a_machine_that_takes_others(self) -> None:
        """Pods of 1 core, one of them amd64 alone: it keeps m0, with two more, and three go to an arm64 machine.

        Six pods of 1 core on three machines of 3 cores: 438. m0 holds three, an arm64 one of 3 cores the others.
        """
        room = {"cpu": 3000, "memory": 16 * GIB, "pods": 110}
        pods = [placed(api_pod(f"p{index}", 1000, GIB), f"m{index % 3}") for index in range(6)]
        pods[0] = asks(pods[0], node_selector={ARCH_LABEL: "amd64"})
        today = state([pool()], machines_of(3, allocatable=room), pods)
        after = left(today, offer(D4PS, 0.15, 3))
        self.assertEqual((month(after), types_of(after)), (256, {TYPE: 1, D4PS: 1}))

    def test_pods_that_spread_over_machines_keep_spread(self) -> None:
        """Two that keep to two machines go to two arm64 ones, $219; they would fit one."""
        web = LabelSelector({"app": "web"}, ())
        spread = (SpreadConstraint(1, HOSTNAME, DO_NOT_SCHEDULE, web, 2, None, None, ()),)
        pods = [
            placed(api_pod(f"p{index}", 1000, GIB, labels={"app": "web"}, spread=spread), f"m{index}")
            for index in range(2)
        ]
        after = left(state([pool()], machines_of(2), pods))
        self.assertEqual((month(after), types_of(after)), (219, {D4PS: 2}))


class GatheredTest(unittest.TestCase):
    """Apps that ask for amd64, on more machines than hold them, beside others that move: the machines are $146 each."""

    AMD64 = MappingProxyType({ARCH_LABEL: "amd64"})
    # It holds what is left of two machines, at $138.70: 6 cores, or 4 at $109.50.
    LARGE = offer("Standard_D8ps_v5", 0.19, 6, 32)
    BESIDE_WEB = AffinityTerm(LabelSelector({"app": "web"}, ()), (), None, HOSTNAME, (), ())

    def kept(self, today: ClusterState) -> List[str]:
        """Name today's machines that the search leaves."""
        return [each.name for each in searched(today, self.LARGE).machines if each.machine_type == TYPE]

    def pods(self, cpu: int = 1000, **changes: Any) -> List[Pod]:
        """Place an app on m0 and on m1 that asks for amd64 and cpu, and one of 3 cores on each that may move."""
        tied = [api_pod(f"tied-{index}", cpu, GIB, node_selector=self.AMD64, **changes) for index in range(2)]
        free = [api_pod(f"free-{index}", 3000, GIB) for index in range(2)]
        return [placed(asked, f"m{index}") for pods in (tied, free) for index, asked in enumerate(pods)]

    def test_they_keep_as_few_machines_as_hold_them(self) -> None:
        """Two of 1 core go to m0 together, and the two of 3 to a machine of 6: 292 to 146 + 139 = 285."""
        after = left(state([pool()], machines_of(2), self.pods()), self.LARGE)
        self.assertEqual((month(after), types_of(after)), (285, {TYPE: 1, "Standard_D8ps_v5": 1}))
        on = {pod.source.name: pod.node for pod in after.pods}
        self.assertEqual((on["tied-0"], on["tied-1"]), ("m0", "m0"))

    def test_two_that_hold_a_machine_each_keep_both(self) -> None:
        """Two of 2.5 cores, 5 in all, with 1.5 each beside them that would move."""
        pods = [replace(pod, request={**pod.request, "cpu": 1500}) for pod in self.pods(2500)[2:]]
        today = state([pool()], machines_of(2), [*self.pods(2500)[:2], *pods])
        self.assertIs(left(today, self.LARGE), today)

    def test_the_cheapest_machines_hold_them(self) -> None:
        """At $0.30 and $0.20 they go to the second."""
        today = state([pool()], [machine("m0", hourly=0.3), machine("m1")], self.pods())
        self.assertEqual(self.kept(today), ["m1"])

    def test_a_machine_that_stays_anyway_holds_them(self) -> None:
        """The only System machine, at $0.30, takes the app of the other one, at $0.20."""
        today = state([pool()], [machine("m0", hourly=0.3, system=True), machine("m1")], self.pods())
        self.assertEqual(self.kept(today), ["m0"])

    def test_no_pod_goes_back_to_a_machine_they_have_filled(self) -> None:
        """Free-0 has to be beside one of web's, which are the two: m0 has room for both or for it, so m1 stays too.

        With both on m0, 2 cores, the 3 of free-0 fit neither there nor, with no web beside it, anywhere else.
        """
        pods = self.pods(labels={"app": "web"})
        pods[2] = replace(pods[2], source=replace(pods[2].source, affinity=(self.BESIDE_WEB,)))
        today = state([pool()], machines_of(2), pods)
        self.assertIs(left(today, self.LARGE), today)

    def test_one_that_has_to_be_beside_another_stays(self) -> None:
        """Tied-0 has to be beside web, which it is itself: it stays on m0, at $0.21, though m1 costs less.

        So tied-1 goes there too: 153.30 and 138.70, where it was 153.30 and 146.
        """
        pods = self.pods(labels={"app": "web"})
        pods[0] = replace(pods[0], source=replace(pods[0].source, affinity=(self.BESIDE_WEB,)))
        today = state([pool()], [machine("m0", hourly=0.21), machine("m1")], pods)
        self.assertEqual((month(today), month(searched(today, self.LARGE))), (299, 292))
        self.assertEqual(self.kept(today), ["m0"])

    def test_one_that_stays_so_takes_its_room(self) -> None:
        """Of 3 cores, it leaves 1 on m0, where tied-1's 2 don't fit, so m1 stays too, and nothing moves."""
        pods = self.pods(2000, labels={"app": "web"})
        beside = replace(pods[0].source, affinity=(self.BESIDE_WEB,))
        pods[0] = replace(pods[0], source=beside, request={**pods[0].request, "cpu": 3000})
        free = [replace(pod, request={**pod.request, "cpu": cpu}) for pod, cpu in zip(pods[2:], (1000, 2000))]
        today = state([pool()], machines_of(2), [*pods[:2], *free])
        self.assertEqual(searched(today, self.LARGE), searched(today))

    def test_the_clusters_other_machines_count_where_they_spread(self) -> None:
        """Both may not be on m0: they spread over machines, and the one with no price has none of them."""
        web = LabelSelector({"app": "web"}, ())
        spread = (SpreadConstraint(1, HOSTNAME, DO_NOT_SCHEDULE, web, None, None, None, ()),)
        pods = self.pods(labels={"app": "web"}, spread=spread)
        other = machine("u1", rate=None, open=False)
        today = state([pool()], [*machines_of(2), other], pods)
        self.assertEqual(self.kept(today), ["m0", "m1", "u1"])
        self.assertEqual(self.kept(replace(today, machines=today.machines[:2])), ["m0"])

    def test_the_new_machines_count_where_they_spread(self) -> None:
        """With both on m0 and none on the new machine the skew is 2, over 1, when a spread counts every machine.

        One that counts only those it may run on, the amd64 ones, has no skew.
        """
        web = LabelSelector({"app": "web"}, ())
        for policy, kept in ((IGNORE, ["m0", "m1"]), (HONOR, ["m0"])):
            with self.subTest(policy):
                spread = (SpreadConstraint(1, HOSTNAME, DO_NOT_SCHEDULE, web, None, policy, None, ()),)
                pods = self.pods(labels={"app": "web"}, spread=spread)
                self.assertEqual(self.kept(state([pool()], machines_of(2), pods)), kept)

    def test_step_4_leaves_a_pod_that_fits_no_new_machine_where_it_is(self) -> None:
        """Two machines of 8 cores, a pod of 3 and three of 1 on each: those of 3, too large for it, keep both."""
        room = {"cpu": 8000, "memory": 32 * GIB, "pods": 110}
        pods = [
            placed(api_pod(f"p{index}", cpu, GIB), f"m{index % 2}") for index, cpu in enumerate([3000] * 2 + [1000] * 6)
        ]
        today = state([pool()], machines_of(2, allocatable=room), pods)
        types = {REGULAR: [offer("Standard_D2s_v5", 0.05, 2, 8)]}
        self.assertIs(CheaperTypes(today, types).apply(today), today)


class SystemTest(unittest.TestCase):
    """An AKS cluster keeps a System machine of today's, since none of the new ones is one."""

    def kept(self, *machines: Machine, pods: Optional[Sequence[Pod]] = None) -> List[str]:
        """Name today's machines that the search leaves, of m0, m1 and so on, each with a pod of 3 cores."""
        today = state([pool()], machines, one_each(len(machines)) if pods is None else pods)
        return [each.name for each in searched(today, CHEAPER).machines if each.machine_type == TYPE]

    def test_the_only_system_machine_stays(self) -> None:
        """Of two machines the other goes; where none is a System one, both go."""
        self.assertEqual(self.kept(machine("m0", system=True), machine("m1")), ["m0"])
        self.assertEqual(self.kept(machine("m0"), machine("m1")), [])

    def test_the_cheapest_of_them_stays(self) -> None:
        """And of two that cost the same the first by name."""
        dear = machine("m0", hourly=0.3, system=True)
        self.assertEqual(self.kept(dear, machine("m1", system=True), machine("m2")), ["m1"])
        self.assertEqual(self.kept(machine("m0", system=True), machine("m1", system=True)), ["m0"])

    def test_one_that_a_pod_keeps_will_do(self) -> None:
        """The dearer one stays for its pod, so the other may go."""
        pods = one_each(2)
        pods[0] = replace(pods[0], stays="nothing recreates it")
        dear = machine("m0", hourly=0.3, system=True)
        self.assertEqual(self.kept(dear, machine("m1", system=True), pods=pods), ["m0"])

    def test_one_outside_the_part_will_do(self) -> None:
        """A System machine with no price, which stays as it is, or an arm64 one of the cluster's own."""
        closed = machine("s0", rate=None, open=False, system=True, machine_type="other")
        arm = replace(arm_machine("a0"), system=True)
        for other in (closed, arm):
            with self.subTest(other.name):
                self.assertEqual(self.kept(machine("m0", system=True), other, pods=one_each(1)), [])

    def test_a_cheaper_type_of_the_clusters_own_arm64_machines_is_none(self) -> None:
        """Two arm64 machines at $0.10 run m1's pod and a0's, and m0, the System one, its own: $146 + 2 x $73 = $292."""
        pods = [*one_each(2), placed(api_pod("q", 3000, GIB), "a0", archs=frozenset({"arm64"}))]
        today = state([pool()], [machine("m0", system=True), machine("m1"), arm_machine("a0")], pods)
        own = CheaperTypes(today, {Part(Capacity.REGULAR, "arm64"): [offer(D4PS, 0.1, 4)]})
        big = OneBigPool(today.machines)
        after = ArmMachines(Pipeline([CheaperTypes(today, {REGULAR: [CHEAPER]}, ARM), own, big]), ()).apply(today)
        self.assertEqual((month(after), types_of(after)), (292, {TYPE: 1, D4PS: 2}))

    def test_it_takes_pods_as_it_did(self) -> None:
        """Machines of 4 cores, pods of 2: the System one keeps its two, or takes two, and one arm64 one has the others.

        146 + 109.50 = 255.50, where it was 292.
        """
        pods = [placed(api_pod(f"p{index}", 2000, GIB), f"m{index % 2}") for index in range(4)]
        after = left(state([pool()], [machine("m0", system=True), machine("m1")], pods))
        self.assertEqual((month(after), types_of(after)), (256, {TYPE: 1, D4PS: 1}))


class UnreadTest(unittest.TestCase):
    """What keeps a cluster from ARM machines."""

    def test_the_reason_is_there_when_the_cluster_has_types_to_move_to(self) -> None:
        """Not without one, and not where the cluster takes them."""
        planned = Planned({}, (), arm=arm_plans(aks_cluster(apps_cluster()), listed(arm_type())))
        none = Planned({}, (), arm=arm_plans(aks_cluster(apps_cluster()), listed()))
        takes = aks_read([], [])
        refuses = replace(takes, no_arm="why")
        cases: Mapping[Tuple[str, ...], Sequence[Tuple[Any, Planned]]] = {
            ("why",): [(refuses, planned)],
            (): [(refuses, none), (refuses, Planned({}, ())), (takes, planned)],
        }
        for expected, each in cases.items():
            for source, plan in each:
                with self.subTest(source.no_arm, plan=plan.arm):
                    self.assertEqual(unread_arm(source, plan), expected)

    def test_the_row_has_it(self) -> None:
        """With nothing saved, and no item."""
        today = state([pool()], machines_of(1), one_each(1))
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [step(today, unread=("why",))], [])
        self.assertEqual((row.items, row.unread), ((), ("why",)))
