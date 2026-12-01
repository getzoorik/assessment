"""The search for the cheapest mix of machine types that holds a part's pods: the figures worked out by hand.

What an offer can't take, the labels a new machine may have or not, zones and disks, the mixes, the System machine, the
overhead of a new machine, and the search on a large cluster. A type is priced an hour; $0.20 is $146 a month.
"""

import time
import unittest
from dataclasses import replace
from typing import Any, Dict, FrozenSet, List, Mapping, Sequence, Tuple
from unittest import mock

from tests.unit.fleet import APPS, GIB, TYPE, api_pod, disk, local_volume, machine, placed, pool, state, taint
from zoorik.format import MEBIBYTE
from zoorik.kubectl.objects import (
    AffinityTerm,
    Container,
    HostPort,
    LabelSelector,
    NodeSelectorTerm,
    Requirement,
    SpreadConstraint,
    Toleration,
)
from zoorik.kubernetes import packing
from zoorik.kubernetes.catalogue import AZURE_DISK, PREMIUM, ULTRA
from zoorik.kubernetes.collect import AGENT_POOL_LABEL, NO_CONTROLLER, NODE_GROUP, NODE_POOL, TYPE_LABEL
from zoorik.kubernetes.model import ONE_POOL, UNBOUNDED, ClusterState, Hold, Machine, Pod, Rate, Workload
from zoorik.kubernetes.one_pool import one_pool, read_labels
from zoorik.kubernetes.packing import Job, pack
from zoorik.kubernetes.placement import ARCH_LABEL, HOSTNAME, ZONE_LABEL
from zoorik.kubernetes.steps import Pipeline, month, part_search
from zoorik.kubernetes.steps.cheaper_types import CheaperTypes
from zoorik.kubernetes.steps.packed import OneBigPool
from zoorik.kubernetes.steps.part_search import Offer, Part, Zone, covers, front, machines_needed, zones_of
from zoorik.pricing.machines import Capacity

REGULAR = Part(Capacity.REGULAR, "amd64")
SPOT = Part(Capacity.SPOT, "amd64")
D8S = "Standard_D8s_v5"
# Types of 4 cores and 16 GiB at $0.30, $0.20 and $0.15 an hour: $219, $146 and $109.50 a month.
TYPE_B, TYPE_A, TYPE_C = "b.xlarge", "a.xlarge", "c.xlarge"
NEAR_DB = AffinityTerm(LabelSelector({"app": "db"}, ()), (), None, HOSTNAME, (), ())


def offer(
    name: str, hourly: float, cores: float, memory_gib: float = 16, zones: Sequence[str] = ("zone-1",), **changes: Any
) -> Offer:
    """Make an offer in zones at its hourly price, giving pods its cores, its GiB and 110 pod slots."""
    room = {"cpu": round(cores * 1000), "memory": round(memory_gib * GIB), "pods": 110}
    made = Offer(name, Rate(hourly), room, {}, {zone: frozenset() for zone in zones})
    return replace(made, **changes)


def in_zones(made: Offer, zones: Mapping[str, FrozenSet[str]]) -> Offer:
    """Give an offer in other zones, each with the kinds of disk it takes there."""
    return replace(made, zones=zones)


def cheaper(before: ClusterState, offers: Sequence[Offer], part: Part = REGULAR) -> CheaperTypes:
    """Give the step that moves one part among offers, in the zones where before has its machines."""
    return CheaperTypes(before, {part: offers})


def moved_to(before: ClusterState, *offers: Offer) -> ClusterState:
    """Give the cluster, as one big pool, after its regular amd64 machines moved among offers."""
    today = one_pool(before, {})
    return Pipeline([cheaper(today, offers)]).run(today)[0]


def types_of(after: ClusterState) -> List[str]:
    """Name each machine's type, in order."""
    return sorted(each.machine_type or "" for each in after.machines)


def on_types(after: ClusterState) -> Dict[str, str]:
    """Give the machine type each pod but the DaemonSets' runs on, by its name."""
    kinds = {each.name: each.machine_type or "" for each in after.machines}
    return {pod.source.name: kinds[pod.node] for pod in after.pods if not pod.overhead}


def on_b(number: int, **changes: Any) -> List[Machine]:
    """Make machines m0, m1 and so on of type b.xlarge, with its name label and the changes."""
    made = machine("m", hourly=0.3, machine_type=TYPE_B, labels={TYPE_LABEL: TYPE_B})
    return [renamed(replace(made, **changes), f"m{index}") for index in range(number)]


def renamed(each: Machine, name: str) -> Machine:
    """Give a machine by another name."""
    return replace(each, name=name, labels={**each.labels, HOSTNAME: name})


def one_each(number: int, cpu: int = 3000, **changes: Any) -> List[Pod]:
    """Make pods p0, p1 and so on of cpu and 2 GiB, one on each of m0, m1 and so on, with the changes."""
    return [placed(api_pod(f"p{index}", cpu, 2 * GIB, **changes), f"m{index}") for index in range(number)]


def with_rules(pod: Pod, **rules: Any) -> Pod:
    """Give a pod with rules of its own."""
    return replace(pod, source=replace(pod.source, **rules))


def spread_over(key: str) -> SpreadConstraint:
    """Make a DoNotSchedule spread of web over a topology key."""
    return SpreadConstraint(1, key, "DoNotSchedule", LabelSelector({"app": "web"}, ()), None, None, None, ())


class WorkedFigureTest(unittest.TestCase):
    """The figure worked out by hand, and what the step leaves."""

    def test_two_machines_at_020_become_one_at_030(self) -> None:
        """Two D4s v5 at $0.20 hold two pods of 2.5 cores, and so does one of 7.8 cores at $0.30: $292 to $219."""
        before = state([pool()], [machine("m1"), machine("m2")], one_each(3, 2500)[1:])
        after, results = Pipeline([cheaper(before, [offer(D8S, 0.3, 7.8, 32)])]).run(before)
        figures = [(each.name, each.row, each.assumption, each.before, each.after) for each in results]
        self.assertEqual(figures, [("Cheaper machine types", "cheaper machine types", "", 292, 219)])
        self.assertEqual([(each.pool, each.machine_type) for each in after.machines], [(ONE_POOL.id, D8S)])
        self.assertEqual({(pod.node, pod.pool) for pod in after.pods}, {(after.machines[0].name, ONE_POOL.id)})
        self.assertEqual(after.pools, (pool(), ONE_POOL))

    def test_a_packing_that_takes_too_many_rounds_is_not_applied(self) -> None:
        """One round where none is the most: the machines stay, at $292, with a System one among them or without."""
        for system in (False, True):
            with self.subTest(system=system), mock.patch.object(packing, "ROUNDS", 0):
                machines = [machine("m1", system=system), machine("m2")]
                before = state([pool()], machines, one_each(3, 2500)[1:])
                self.assertEqual(month(moved_to(before, offer(D8S, 0.3, 7.8, 32))), 292)

    def test_a_new_machine_is_as_its_part_its_zone_and_its_type_are(self) -> None:
        """It has the zone's labels and the part's taints, and the name, type, disks, slots and price of its own."""
        dedicated = taint("example.test/dedicated", value="shop")
        tolerates = (Toleration("example.test/dedicated", "Equal", "shop", "NoSchedule"),)
        machines = [
            machine(name, labels={"team": "shop", TYPE_LABEL: TYPE, AGENT_POOL_LABEL: "apps"}, taints=(dedicated,))
            for name in ("m1", "m2")
        ]
        before = state([pool()], machines, one_each(3, 2500, tolerations=tolerates)[1:])
        found = in_zones(offer(D8S, 0.3, 8, 32, attach={AZURE_DISK: 16}), {"zone-1": frozenset({PREMIUM})})
        [made] = cheaper(before, [found]).apply(before).machines
        self.assertEqual(
            made,
            Machine(
                name=f"new/1/{D8S}/zone-1/1/1",
                pool="one big pool",
                machine_type=D8S,
                capacity=Capacity.REGULAR,
                zone="zone-1",
                labels={
                    **{key: machines[0].labels[key] for key in (ZONE_LABEL, ARCH_LABEL, "kubernetes.io/os", "team")},
                    "beta.kubernetes.io/arch": "amd64",
                    AGENT_POOL_LABEL: "apps",
                    HOSTNAME: f"new/1/{D8S}/zone-1/1/1",
                    TYPE_LABEL: D8S,
                    "beta.kubernetes.io/instance-type": D8S,
                },
                taints=(dedicated,),
                allocatable=found.allocatable,
                attach={AZURE_DISK: 16},
                gives=frozenset({PREMIUM}),
                system=False,
                rate=Rate(0.3),
            ),
        )

    def test_a_second_search_names_its_machines_apart(self) -> None:
        """The machines of earlier searches stay under their names, and a search's are numbered after all of them."""
        before = state([pool()], on_b(2), one_each(2))
        first = cheaper(before, [offer(TYPE_A, 0.2, 4)]).apply(before)
        second = cheaper(before, [offer(TYPE_C, 0.15, 4)]).apply(first)
        self.assertEqual([each.name for each in first.machines], [f"new/1/a.xlarge/zone-1/1/{n}" for n in (1, 2)])
        self.assertEqual([each.name for each in second.machines], [f"new/2/c.xlarge/zone-1/1/{n}" for n in (1, 2)])
        self.assertEqual(second.pools, (pool(), ONE_POOL))
        machines = (first.machines[0], second.machines[1])
        pods = tuple(replace(pod, node=each.name) for pod, each in zip(second.pods, machines))
        third = cheaper(before, [offer("d.xlarge", 0.1, 4)]).apply(replace(second, machines=machines, pods=pods))
        self.assertEqual([each.name for each in third.machines], [f"new/3/d.xlarge/zone-1/1/{n}" for n in (1, 2)])

    def test_a_part_with_no_cheaper_type_stays_as_it_is(self) -> None:
        """An offer at the same price saves nothing, and no pool is added for it."""
        before = state([pool()], on_b(2), one_each(2))
        self.assertEqual(moved_to(before, offer(TYPE_A, 0.3, 4)), one_pool(before, {}))


class PartTest(unittest.TestCase):
    """The part: the cluster's open machines of one architecture that are bought one way, in whatever pool."""

    def test_pods_of_two_pools_share_a_new_machine(self) -> None:
        """A pod of 2.5 cores in each of two pools: $292 to one machine of 8 cores, $219."""
        other = pool("other")
        machines = [machine("m1"), machine("m2", pool=other.id)]
        pods = [placed(api_pod("p-1", 2500), "m1"), placed(api_pod("p-2", 2500), "m2", other.id)]
        self.assertEqual(month(moved_to(state([pool(), other], machines, pods), offer(D8S, 0.3, 8))), 219)

    def test_regular_and_spot_machines_move_apart(self) -> None:
        """One b.xlarge at $0.30 and one on spot at $0.10, 219 + 73 = $292, become two a.xlarge: 146 + 44 = $190.

        The spot one costs 0.06 x 730 = $43.80. Each machine is bought as the ones it stands for.
        """
        machines = [*on_b(1), machine("s1", hourly=0.1, machine_type=TYPE_B, capacity=Capacity.SPOT)]
        before = state([pool()], machines, [*one_each(1), placed(api_pod("s", 3000), "s1")])
        step = CheaperTypes(before, {REGULAR: [offer(TYPE_A, 0.2, 4)], SPOT: [offer(TYPE_A, 0.06, 4)]})
        after, [result] = Pipeline([step]).run(before)
        self.assertEqual((result.before, result.after), (292, 190))
        self.assertEqual(
            [(each.capacity, each.rate) for each in after.machines],
            [(Capacity.REGULAR, Rate(0.2)), (Capacity.SPOT, Rate(0.06))],
        )

    def test_each_architecture_moves_to_its_own_types(self) -> None:
        """A b.xlarge at $0.30 and an arm64 machine at $0.25, 219 + 182.5, become 146 + 109.5: $402 to $256."""
        machines = [*on_b(1), machine("g1", labels={ARCH_LABEL: "arm64"}, hourly=0.25, machine_type="g.xlarge")]
        before = state([pool()], machines, [*one_each(1), placed(api_pod("g", 3000), "g1", archs=frozenset({"arm64"}))])
        arm64 = Part(Capacity.REGULAR, "arm64")
        step = CheaperTypes(before, {REGULAR: [offer(TYPE_A, 0.2, 4)], arm64: [offer("h.xlarge", 0.15, 4)]})
        after, [result] = Pipeline([step]).run(before)
        self.assertEqual((result.before, result.after), (402, 256))
        self.assertEqual(on_types(after), {"p0": TYPE_A, "g": "h.xlarge"})

    def test_a_closed_machine_keeps_its_pods_and_takes_no_other(self) -> None:
        """A machine with no price beside two b.xlarge: $438 to $292, with its pod where it was and no other on it."""
        machines = [*on_b(2), machine("odd", hourly=None, machine_type="odd.metal", allocatable={"cpu": 64000})]
        before = state([pool()], machines, [*one_each(2), placed(api_pod("odd", 1000), "odd")])
        after = moved_to(before, offer(TYPE_A, 0.2, 4))
        self.assertEqual((month(before), month(after)), (438, 292))
        self.assertEqual(on_types(after), {"p0": TYPE_A, "p1": TYPE_A, "odd": "odd.metal"})

    def test_a_machine_that_is_charged_for_all_the_same_keeps_its_type(self) -> None:
        """Of two b.xlarge one is on reserved capacity or a dedicated host: only the other, $219, goes to $146."""
        for hold, left in ((Hold.RESERVATION, TYPE_B), (Hold.HOST, TYPE_B), (Hold.TENANCY, TYPE_A)):
            with self.subTest(hold):
                machines = [renamed(replace(each, hold=hold), each.name) for each in on_b(1)]
                before = state([pool()], [*machines, on_b(2)[1]], one_each(2))
                self.assertEqual(types_of(moved_to(before, offer(TYPE_A, 0.2, 4))), sorted([TYPE_A, left]))

    def test_a_part_with_no_machine_is_left_as_it_is(self) -> None:
        """Its only machine has no price, so it is closed; or an earlier step has emptied it."""
        unpriced = one_pool(state([pool()], [machine("m1", hourly=None)], []), {})
        self.assertEqual(cheaper(unpriced, [offer(TYPE_A, 0.2, 4)]).apply(unpriced), unpriced)
        before = state([pool()], on_b(1), [])
        gone = replace(before, machines=())
        self.assertEqual(cheaper(before, [offer(TYPE_A, 0.2, 4)]).apply(gone), gone)

    def test_a_taint_that_only_some_of_its_machines_carry_is_not_a_new_ones(self) -> None:
        """P0's machine alone is tainted; a new machine isn't, so it takes both pods: $292 to $219."""
        tolerates = (Toleration("dedicated", "Exists", None, None),)
        machines = [machine("m0", taints=(taint("dedicated"),)), machine("m1")]
        pods = [placed(api_pod("p0", 2500, tolerations=tolerates), "m0"), placed(api_pod("p1", 2500), "m1")]
        before = state([pool()], machines, pods)
        self.assertEqual(month(cheaper(before, [offer(D8S, 0.3, 8)]).apply(before)), 219)

    def test_the_new_machines_of_a_spot_part_carry_its_taint(self) -> None:
        """Two tainted spot machines, $73 each, become one spot machine of 8 cores at $0.12, $88: $292 to $234.

        One big pool run again leaves m1's pod on m1, since a new spot machine has the taint too.
        """
        spot = taint("kubernetes.azure.com/scalesetpriority", value="spot")
        tolerates = (Toleration("kubernetes.azure.com/scalesetpriority", "Equal", "spot", "NoSchedule"),)
        other = pool("spot")
        machines = [
            machine("m1"),
            *(
                machine(name, pool=other.id, hourly=0.1, capacity=Capacity.SPOT, taints=(spot,))
                for name in ("s1", "s2")
            ),
        ]
        pods = [
            placed(api_pod("p", 1000), "m1"),
            *(placed(api_pod(f"on-{name}", 3000, tolerations=tolerates), name, other.id) for name in ("s1", "s2")),
        ]
        today = one_pool(state([pool(), other], machines, pods), {})
        found = cheaper(today, [offer("SP8", 0.12, 8)], SPOT).apply(today)
        after = OneBigPool(today.machines).apply(found)
        self.assertEqual([month(each) for each in (today, found, after)], [292, 234, 234])
        self.assertEqual(on_types(after), {"p": TYPE, "on-s1": "SP8", "on-s2": "SP8"})


class MisfitTest(unittest.TestCase):
    """What an offer can't take stays on its machine, and holds nothing else back."""

    def test_a_pod_that_selects_its_type_stays_on_it(self) -> None:
        """Ten b.xlarge, p0 selects b.xlarge by its label: nine move: $2,190 to 9 x 146 + 219 = $1,533."""
        pods = one_each(10)
        pods[0] = with_rules(pods[0], node_selector={TYPE_LABEL: TYPE_B})
        before = state([pool()], on_b(10), pods)
        after = moved_to(before, offer(TYPE_A, 0.2, 4))
        self.assertEqual((month(before), month(after), on_types(after)["p0"]), (2190, 1533, TYPE_B))

    def test_a_pod_that_allows_two_types_takes_the_cheaper_of_them(self) -> None:
        """P1 allows a.xlarge and b.xlarge, p2 any: p1 on a.xlarge, $146, and p2 on c.xlarge, $110: $438 to $256."""
        either = (NodeSelectorTerm((Requirement(TYPE_LABEL, "In", (TYPE_A, TYPE_B)),), ()),)
        pods = one_each(2)
        pods[1] = with_rules(pods[1], node_affinity=either)
        before = state([pool()], on_b(2), pods)
        offers = [offer(TYPE_A, 0.2, 4), offer(TYPE_B, 0.3, 4), offer(TYPE_C, 0.15, 4)]
        after = moved_to(before, *offers)
        self.assertEqual((month(before), month(after)), (438, 256))
        self.assertEqual(on_types(after), {"p0": TYPE_C, "p1": TYPE_A})

    def test_a_pod_that_allows_one_type_is_asked_about_each(self) -> None:
        """P0 allows a.xlarge and b.xlarge: c.xlarge, in the same zones, takes it no more for that: $219 to $146."""
        either = (NodeSelectorTerm((Requirement(TYPE_LABEL, "In", (TYPE_A, TYPE_B)),), ()),)
        before = state([pool()], on_b(1), one_each(1, node_affinity=either))
        first, second = offer(TYPE_A, 0.2, 4), offer(TYPE_C, 0.15, 4)
        for offers in ((first, second), (second, first)):
            with self.subTest([each.machine_type for each in offers]):
                self.assertEqual(month(moved_to(before, *offers)), 146)

    def test_a_pod_that_asks_for_what_comes_with_its_type_stays_on_it(self) -> None:
        """P1 asks for 1 GiB of hugepages, which no new machine gives: $657 to 2 x 146 + 219 = $511."""
        hugepages = Container("app", {"cpu": 3000, "hugepages-2Mi": GIB}, {}, ())
        machines = on_b(3)
        machines[1] = replace(machines[1], allocatable={**machines[1].allocatable, "hugepages-2Mi": 2 * GIB})
        pods = [
            placed(api_pod(f"p{n}", 3000, containers=(hugepages,)) if n == 1 else api_pod(f"p{n}", 3000), f"m{n}")
            for n in range(3)
        ]
        before = state([pool()], machines, pods)
        after = moved_to(before, offer(TYPE_A, 0.2, 4))
        self.assertEqual((month(before), month(after), on_types(after)["p1"]), (657, 511, TYPE_B))

    def test_a_pod_with_a_hostname_of_its_own_stays_there(self) -> None:
        """No new machine has the name that p0 selects: $438 to 146 + 219 = $365."""
        pods = one_each(2)
        pods[0] = with_rules(pods[0], node_selector={HOSTNAME: "m0"})
        before = state([pool()], on_b(2), pods)
        self.assertEqual(month(moved_to(before, offer(TYPE_A, 0.2, 4))), 365)

    def test_an_offer_that_takes_less_is_not_left_out_for_one_that_covers_it(self) -> None:
        """Two machines of 16 cores at $0.30, with pods of 12 cores and of 1: $438.

        big takes both at $0.50, $365. small, of 4 cores at $0.50, leaves the larger pod where it is, and the smaller
        one joins it there: $219.
        """
        room = {"cpu": 16000, "memory": 64 * GIB, "pods": 110}
        machines = [machine(name, hourly=0.3, allocatable=room) for name in ("m0", "m1")]
        before = state(
            [pool()], machines, [placed(api_pod(f"p{n}", cpu), f"m{n}") for n, cpu in ((0, 12000), (1, 1000))]
        )
        big, small = offer("big", 0.5, 16, 64), offer("small", 0.5, 4, 16)
        self.assertTrue(covers(big, small))
        after = moved_to(before, big, small)
        self.assertEqual((month(after), after.pools), (219, before.pools))

    def test_a_pod_that_a_staying_pod_needs_keeps_the_machine_they_are_on(self) -> None:
        """H stays on m1 and needs v there: v stays too, and w moves to a D4as v5 at $0.05: 146 + 36.5, $183."""
        near = AffinityTerm(LabelSelector({"app": "v"}, ()), (), None, HOSTNAME, (), ())
        pods = [
            placed(api_pod("h", 2000, controller=None, affinity=(near,)), "m1", stays=NO_CONTROLLER),
            placed(api_pod("v", 1000, labels={"app": "v"}), "m1"),
            placed(api_pod("w", 2000), "m2"),
        ]
        before = state([pool()], [machine("m1"), machine("m2")], pods)
        after = moved_to(before, offer("Standard_D4as_v5", 0.05, 4))
        self.assertEqual((month(before), month(after)), (292, 183))
        self.assertEqual({pod.source.name: pod.node for pod in after.pods if pod.node == "m1"}.keys(), {"h", "v"})

    def test_a_pod_beside_one_that_stays_keeps_its_machine_and_the_others_move(self) -> None:
        """P0 needs db, which stays on m0: $2,190 to 219 for m0 and 9 x 146, $1,533."""
        pods = one_each(10)
        pods[0] = with_rules(pods[0], affinity=(NEAR_DB,))
        db = placed(api_pod("db", 500, labels={"app": "db"}, controller=None), "m0", stays=NO_CONTROLLER)
        before = state([pool()], on_b(10), [*pods, db])
        after = moved_to(before, offer(TYPE_A, 0.2, 4))
        self.assertEqual((month(before), month(after), on_types(after)["p0"]), (2190, 1533, TYPE_B))

    def test_a_packing_moves_only_the_pods_its_offer_can_take(self) -> None:
        """Of two pods alike but for one rule, p0 moves to the one offer and p1 stays, without a round to find out."""
        zones = ("zone-1", "zone-2")
        selects = [{"node_selector": {ZONE_LABEL: zone}} for zone in zones]
        terms = [NodeSelectorTerm((Requirement(ZONE_LABEL, "In", (zone,)),), ()) for zone in zones]
        tolerates = (Toleration("dedicated", "Exists", None, None),)
        web, taken = {"app": "web"}, HostPort(9100, "TCP")
        apart = AffinityTerm(LabelSelector({"app": "other"}, ()), (), None, ZONE_LABEL, (), ())
        volume, slots = disk("pv"), {AZURE_DISK: 8}
        ports = (Container("app", {"cpu": 100}, {}, (taken,)), Container("app", {"cpu": 100}, {}, ()))
        # Each pod's own rules, and what the run knows of it.
        cases: Dict[str, Tuple[Sequence[Dict[str, Any]], Sequence[Dict[str, Any]]]] = {
            "node selector": (selects, ({}, {})),
            "node affinity": ([{"node_affinity": (term,)} for term in terms], ({}, {})),
            "tolerations": (({"tolerations": tolerates}, {}), ({}, {})),
            "reach": (({}, {}), [{"volumes": (replace(volume, node_affinity=(term,)),)} for term in terms]),
            "disks": (({}, {}), ({"volumes": (volume,)}, {"volumes": (volume,), "needs": frozenset({PREMIUM})})),
            "slots": (({}, {}), ({"volumes": (volume,)}, {"volumes": tuple(disk(f"pv-{n}") for n in range(9))})),
            "host port": (({}, {"containers": ports[:1]}), ({}, {})),
            "spread": (({"anti_affinity": (apart,)}, {"labels": web, "spread": (spread_over(ZONE_LABEL),)}), ({}, {})),
            "size": (({}, {"containers": (Container("app", {"cpu": 3800}, {}, ()),)}), ({}, {})),
        }
        for name, (rules, known) in cases.items():
            with self.subTest(name):
                tainted = (taint("dedicated"),) if name == "tolerations" else ()
                machines = [
                    replace(each, taints=tainted, attach={AZURE_DISK: 16})
                    for each in (machine("m0", zones[0], hourly=0.3), machine("m1", zones[1], hourly=0.3))
                ]
                # The agent, which every new machine runs, takes a host port and 0.5 cores.
                agent = api_pod("agent", controller=("DaemonSet", "agent"))
                agent = replace(agent, containers=(Container("agent", {"cpu": 500}, {}, (taken,)),))
                pods = [placed(api_pod(f"p{n}", **rules[n]), f"m{n}", **known[n]) for n in range(2)]
                before = state([pool()], machines, [*pods, placed(agent, "m1")])
                today = replace(before, pods=tuple(replace(pod, reads=read_labels(pod.source)) for pod in before.pods))
                jobs: List[Job] = []
                with recorded(jobs):
                    cheaper(today, [offer(TYPE_A, 0.2, 4, attach=slots)]).apply(today)
                self.assertEqual([pod.source.name for pod in jobs[0].pods], ["p0"])


class UnsureLabelTest(unittest.TestCase):
    """The labels that a new machine may have or not: a pod whose rules read one takes no new machine."""

    def test_a_hand_set_label_keeps_its_pod(self) -> None:
        """Only m0 carries disktype, and p0 selects it: 146 + an offer of 2.9 cores at $0.12, $88: $292 to $234."""
        machines = [machine("m0", labels={"disktype": "fast"}), machine("m1")]
        pods = one_each(2, 2500)
        pods[0] = with_rules(pods[0], node_selector={"disktype": "fast"})
        before = state([pool()], machines, pods)
        self.assertEqual(month(moved_to(before, offer("T3", 0.12, 2.9))), 234)

    def test_a_pod_kept_off_a_kind_of_pool_takes_no_new_machine(self) -> None:
        """P0 must be on no NodePool's machine, as Karpenter's pods must: it stays on m0, a node group's: $292 to $234.

        In a zone of its own m0 shows no NodePool's label, and p0 stays all the same.
        """
        for zone in ("zone-1", "zone-2"):
            with self.subTest(zone):
                pools = [pool("general", NODE_GROUP), pool("burst", NODE_POOL)]
                machines = [
                    machine("m0", zone, pools[0].id),
                    machine("m1", pool=pools[1].id, labels={"karpenter.sh/nodepool": "burst"}),
                ]
                pods = [placed(api_pod(f"p{n}", 2500), f"m{n}", pools[n].id) for n in range(2)]
                kept_off = Requirement("karpenter.sh/nodepool", "DoesNotExist", ())
                pods[0] = with_rules(pods[0], node_affinity=(NodeSelectorTerm((kept_off,), ()),))
                found = offer("T3", 0.12, 2.9, zones=("zone-1", "zone-2"))
                after = moved_to(state(pools, machines, pods), found)
                self.assertEqual((month(after), on_types(after)), (234, {"p0": TYPE, "p1": "T3"}))

    def test_the_labels_of_a_type_are_not_known_of_a_new_machine(self) -> None:
        """A pod that names one, or keeps apart by one, stays on its machine, whatever it asks of the label.

        So $438 stays $438, where a pod that names none moves both to $146 each, $292.
        """
        family, cpu = "karpenter.k8s.aws/instance-family", "kubernetes.azure.com/sku-cpu"
        old = Requirement("karpenter.k8s.aws/instance-generation", "NotIn", ("5",))
        apart = AffinityTerm(LabelSelector({"app": "web"}, ()), (), None, family, (), ())
        labels = {family: "m5", cpu: "4", "karpenter.k8s.aws/instance-generation": "6"}
        machines = [replace(each, labels={**each.labels, **labels}) for each in on_b(2)]
        machines[1] = replace(machines[1], labels={**machines[1].labels, family: "r5"})
        cases: Dict[str, Dict[str, Any]] = {
            "a selector": {"node_selector": {cpu: "4"}},
            "NotIn": {"node_affinity": (NodeSelectorTerm((old,), ()),)},
            "anti-affinity": {"labels": {"app": "web"}, "anti_affinity": (apart,)},
            "spread": {"labels": {"app": "web"}, "spread": (spread_over(family),)},
            "none": {},
        }
        for name, rules in cases.items():
            with self.subTest(name):
                before = state([pool()], machines, one_each(2, **rules))
                after = moved_to(before, offer(TYPE_A, 0.2, 4))
                self.assertEqual((month(before), month(after)), (438, 438 if rules else 292))

    def test_a_label_that_tells_of_a_gpu_is_known_to_be_missing(self) -> None:
        """A pod kept off GPU machines moves, $438 to $292, unless a machine of the part carries the label."""
        for key in ("kubernetes.azure.com/accelerator", "karpenter.k8s.aws/instance-gpu-name"):
            for carried, expected in ((False, 292), (True, 438)):
                with self.subTest(key=key, carried=carried):
                    without = NodeSelectorTerm((Requirement(key, "NotIn", ("nvidia",)),), ())
                    machines = [
                        replace(each, labels={**each.labels, **({key: "x"} if carried else {})}) for each in on_b(2)
                    ]
                    before = state([pool()], machines, one_each(2, node_affinity=(without,)))
                    self.assertEqual(month(moved_to(before, offer(TYPE_A, 0.2, 4))), expected)

    def test_a_staying_pod_keeps_pods_off_machines_whose_rack_is_not_known(self) -> None:
        """H stays on rack 1 and keeps v away from its rack; a new machine may be on it, so v stays: $292.

        Without the term v goes to an offer at $0.05: 146 + 36.5, $183.
        """
        away = AffinityTerm(LabelSelector({"app": "v"}, ()), (), None, "example.test/rack", (), ())
        for terms, expected in (((away,), 292), ((), 183)):
            with self.subTest(terms):
                pods = [
                    placed(api_pod("h", 3000, controller=None, anti_affinity=terms), "m1", stays=NO_CONTROLLER),
                    placed(api_pod("v", 2000, labels={"app": "v"}), "m2"),
                ]
                machines = [machine(f"m{rack}", labels={"example.test/rack": str(rack)}) for rack in (1, 2)]
                self.assertEqual(month(moved_to(state([pool()], machines, pods), offer("S", 0.05, 2))), expected)

    def test_a_pod_that_finds_no_machine_goes_back_to_its_own_which_takes_others(self) -> None:
        """Pods of 1 core, two on each of two machines: web has to be beside db, and the type holds one of them.

        So both go back to m1, which takes the other two as well: $146. Its other two on new machines would be 73 more.
        """
        sources = [api_pod("web", 1000, affinity=(NEAR_DB,)), api_pod("db", 1000, labels={"app": "db"})]
        sources += [api_pod(f"other-{index}", 1000) for index in (1, 2)]
        pods = [placed(source, on) for source, on in zip(sources, ("m1", "m1", "m2", "m2"))]
        before = state([pool()], [machine("m1"), machine("m2")], pods)
        after = cheaper(before, [offer("S", 0.05, 1)]).apply(before)
        self.assertEqual([each.name for each in after.machines], ["m1"])
        self.assertEqual({pod.node for pod in after.pods}, {"m1"})

    def test_a_pod_joins_no_rack_when_one_it_keeps_off_is_on_a_machine_whose_rack_is_not_known(self) -> None:
        """V is on a new machine, which may be on rack 1, and w keeps off v's rack: from m3, on none, it can't join u.

        U stays on m1, on rack 1. Without the term w goes there, $438 to 146 + 36.5 = $183; with it m3 stays, $329.
        """
        away = AffinityTerm(LabelSelector({"app": "v"}, ()), (), None, "example.test/rack", (), ())
        for terms, expected in (((away,), 329), ((), 183)):
            with self.subTest(terms):
                pods = [
                    placed(api_pod("u", 1000, controller=None), "m1", stays=NO_CONTROLLER),
                    placed(api_pod("v", 3500, labels={"app": "v"}), "m2"),
                    placed(api_pod("w", 2000, anti_affinity=terms), "m3"),
                ]
                racks = {"m1": {"example.test/rack": "1"}, "m2": {"example.test/rack": "2"}, "m3": {}}
                machines = [machine(name, labels=labels) for name, labels in racks.items()]
                machines[2] = replace(machines[2], allocatable={"cpu": 3000, "memory": 16 * GIB, "pods": 110})
                before = one_pool(state([pool()], machines, pods), {})
                after = OneBigPool([]).apply(cheaper(before, [offer("S", 0.05, 4)]).apply(before))
                self.assertEqual((month(before), month(after)), (438, expected))

    def test_a_new_machine_has_the_labels_all_of_its_part_carry_and_its_zones(self) -> None:
        """It is unsure of the others: a hand-set label, a pool's, a rack, a type's that its machines or pods name.

        A label of the platform's topology is the zone's when it tells a zone or a region. The architecture is the new
        machines' own, by both labels.
        """
        type_key, pool_key = "karpenter.k8s.aws/instance-family", "karpenter.sh/nodepool"
        disks, layer = "topology.disk.csi.azure.com/zone", "topology.k8s.aws/network-node-layer-1"
        own = {TYPE_LABEL: TYPE, type_key: "m5", "env": "test"}
        machines = [
            machine("m1", "zone-1", labels={**own, "team": "shop", "rack": "1", pool_key: "a", disks: "eastus-1"}),
            machine("m2", "zone-1", labels={**own, "team": "shop", "rack": "2", pool_key: "a", disks: "eastus-1"}),
            machine("m3", "zone-2", labels={"env": "test", "ssd": "yes", disks: "eastus-2", layer: "nn-1"}),
        ]
        shared = {"kubernetes.io/os": "linux", ARCH_LABEL: "arm64", "beta.kubernetes.io/arch": "arm64", "env": "test"}
        reads = frozenset({"karpenter.k8s.aws/instance-size", TYPE_LABEL, "kubernetes.azure.com/accelerator"})
        unsure = frozenset({"team", "rack", "ssd", layer, pool_key, type_key, "karpenter.k8s.aws/instance-size"})
        self.assertEqual(
            zones_of(machines, reads, "arm64"),
            (
                Zone("zone-1", {**shared, ZONE_LABEL: "zone-1", disks: "eastus-1"}, unsure),
                Zone("zone-2", {**shared, ZONE_LABEL: "zone-2", disks: "eastus-2"}, unsure),
            ),
        )

    def test_a_label_set_by_hand_on_the_one_machine_of_a_zone_is_no_new_machines(self) -> None:
        """One pool in two zones; only m0 carries the label that p0 asks for, so p0 and m0 stay: 219 + 146 = $365.

        Without the rule two new machines, at 2 x 146 = $292, hold the pods, and p0's runs where the label isn't.
        """
        machines = on_b(2)
        machines[0] = replace(machines[0], labels={**machines[0].labels, "disktype": "ssd"})
        machines[1] = replace(machines[1], zone="zone-2", labels={**machines[1].labels, ZONE_LABEL: "zone-2"})
        pods = one_each(2)
        pods[0] = with_rules(pods[0], node_selector={"disktype": "ssd"})
        after = moved_to(state([pool()], machines, pods), offer(TYPE_A, 0.2, 4, zones=("zone-1", "zone-2")))
        self.assertEqual(month(after), 365)
        self.assertEqual(on_types(after), {"p0": TYPE_B, "p1": TYPE_A})

    def test_a_label_that_holds_a_machines_name_is_not_another_machines(self) -> None:
        """Each machine is the only one of its zone, and a local volume driver's label holds its name.

        p0 stays with its volume on m0, at $219, and p1 goes to a new machine in zone 1: 219 + 146 = $365. Two new
        ones, at 2 x 146 = $292, hold the pods once p0 has no volume.
        """
        key = "topology.example.test/node"
        names = {"m0": "zone-1", "m1": "zone-2"}
        machines = [
            machine(name, zone, labels={key: name}, hourly=0.3, machine_type=TYPE_B) for name, zone in names.items()
        ]
        pods = one_each(2)
        pods[0] = replace(pods[0], volumes=(replace(local_volume("data", "m0", key), driver=None),))
        in_zone_1 = offer(TYPE_A, 0.2, 4)
        self.assertEqual(month(moved_to(state([pool()], machines, pods), in_zone_1)), 365)
        pods[0] = replace(pods[0], volumes=())
        self.assertEqual(month(moved_to(state([pool()], machines, pods), in_zone_1)), 292)
        [zone] = zones_of(machines[:1], frozenset(), "amd64")
        self.assertNotIn(key, zone.labels)
        self.assertEqual(zone.unsure, frozenset({key}))


class ZoneTest(unittest.TestCase):
    """A type's new machines go only in the zones it is offered in."""

    def test_pods_move_to_the_zones_a_type_is_offered_in(self) -> None:
        """a.xlarge is in zone 1 alone: $438 to $292 there; a pod with a disk of zone 2 stays: 146 + 219 = $365."""
        in_zone_2 = NodeSelectorTerm((Requirement(ZONE_LABEL, "In", ("zone-2",)),), ())
        volume = replace(disk("pv"), node_affinity=(in_zone_2,))
        for volumes, expected in (((), 292), ((volume,), 365)):
            with self.subTest(volumes):
                machines = [replace(each, attach={AZURE_DISK: 8}) for each in on_b(1)]
                machines.append(machine("m1", "zone-2", hourly=0.3, machine_type=TYPE_B, attach={AZURE_DISK: 8}))
                pods = one_each(2)
                pods[1] = replace(pods[1], volumes=volumes)
                found = offer(TYPE_A, 0.2, 4, attach={AZURE_DISK: 8})
                after = moved_to(state([pool()], machines, pods), found)
                self.assertEqual(month(after), expected)
                self.assertEqual({each.zone for each in after.machines if each.machine_type == TYPE_A}, {"zone-1"})

    def test_a_pod_that_spreads_over_zones_takes_a_type_offered_in_all_of_them(self) -> None:
        """Three copies of 1 core over three zones: a.xlarge in zone 1 alone holds none of them, $657; in all, $438."""
        zones = ("zone-1", "zone-2", "zone-3")
        machines = [machine(f"m{n}", zone, hourly=0.3, machine_type=TYPE_B) for n, zone in enumerate(zones)]
        pods = one_each(3, 1000, labels={"app": "web"}, spread=(spread_over(ZONE_LABEL),))
        before = state([pool()], machines, pods)
        found = [month(moved_to(before, offer(TYPE_A, 0.2, 4, zones=each))) for each in (zones[:1], zones)]
        self.assertEqual((month(before), found), (657, [657, 438]))

    def test_a_pod_that_must_spread_over_no_zones_takes_a_type_of_one(self) -> None:
        """The same three copies, spread over machines or over zones where that can be: one a.xlarge, $146."""
        zones = ("zone-1", "zone-2", "zone-3")
        machines = [machine(f"m{n}", zone, hourly=0.3, machine_type=TYPE_B) for n, zone in enumerate(zones)]
        soft = replace(spread_over(ZONE_LABEL), when_unsatisfiable="ScheduleAnyway")
        for constraint in (spread_over(HOSTNAME), soft):
            with self.subTest(constraint):
                pods = one_each(3, 1000, labels={"app": "web"}, spread=(constraint,))
                before = state([pool()], machines, pods)
                self.assertEqual((month(before), month(moved_to(before, offer(TYPE_A, 0.2, 4)))), (657, 146))

    def test_no_machine_is_made_in_a_zone_no_pod_may_run_in(self) -> None:
        """Two of web, spread over zones, have disks of zone 1, so zone 2 isn't one in their spread: one new machine.

        $292 becomes $36.50 at $0.05. With zone 2 counted, the second of web would be refused in zone 1 (1 + 1 - 0).
        """
        zones = {"m1": "zone-1", "m2": "zone-2"}
        in_zone_1 = NodeSelectorTerm((Requirement(ZONE_LABEL, "In", ("zone-1",)),), ())
        pods = [
            placed(
                api_pod(f"web-{n}", labels={"app": "web"}, spread=(spread_over(ZONE_LABEL),)),
                "m1",
                volumes=(replace(disk(f"pv-{n}"), node_affinity=(in_zone_1,)),),
            )
            for n in (1, 2)
        ]
        slots = {AZURE_DISK: 8}
        before = state([pool()], [machine(name, zone, attach=slots) for name, zone in zones.items()], pods)
        found = offer("Standard_D4as_v5", 0.05, 4, zones=("zone-1", "zone-2"), attach=slots)
        after = moved_to(before, found)
        self.assertEqual((month(before), [each.zone for each in after.machines], month(after)), (292, ["zone-1"], 37))

    def test_pods_whose_spread_no_new_machine_keeps_stay_and_the_others_move(self) -> None:
        """Three of db have disks of zone 1 and a spread over zones that other pods' zone 2 breaks: they stay.

        Eight b.xlarge, two of them in zone 2: $1,752 to 5 x 146 + 3 x 219 = $1,387.
        """
        in_zone_1 = NodeSelectorTerm((Requirement(ZONE_LABEL, "In", ("zone-1",)),), ())
        slots, zones = {AZURE_DISK: 8}, ["zone-1", "zone-1", "zone-1", "zone-2"] * 2
        machines = [
            machine(f"m{n}", zone, hourly=0.3, machine_type=TYPE_B, attach=slots) for n, zone in enumerate(zones)
        ]
        pods = one_each(8)
        for n in range(3):
            changed = with_rules(pods[n], labels={"app": "web"}, spread=(spread_over(ZONE_LABEL),))
            pods[n] = replace(changed, volumes=(replace(disk(f"pv-{n}"), node_affinity=(in_zone_1,)),))
        before = state([pool()], machines, pods)
        found = offer(TYPE_A, 0.2, 4, zones=("zone-1", "zone-2"), attach=slots)
        self.assertEqual((month(before), month(moved_to(before, found))), (1752, 1387))


class DiskTest(unittest.TestCase):
    """The disks a new machine takes: its CSI drivers, and its type's kinds of Azure disk in its zone."""

    def test_a_pods_kind_of_disk_is_its_own(self) -> None:
        """P0 has a Premium disk. The cheaper offer, $110, takes none: it takes p1, and p0 goes to the other, $146."""
        machines = on_b(2, attach={AZURE_DISK: 8}, gives=frozenset({PREMIUM}))
        pods = one_each(2)
        pods[0] = replace(pods[0], volumes=(disk("pv", "Premium_LRS"),), needs=frozenset({PREMIUM}))
        before = state([pool()], machines, pods)
        with_premium = in_zones(offer(TYPE_A, 0.2, 4, attach={AZURE_DISK: 8}), {"zone-1": frozenset({PREMIUM})})
        after = moved_to(before, with_premium, offer(TYPE_C, 0.15, 4, attach={AZURE_DISK: 8}))
        self.assertEqual((month(before), month(after)), (438, 256))
        self.assertEqual(on_types(after), {"p0": TYPE_A, "p1": TYPE_C})

    def test_each_offer_takes_the_pods_whose_disks_it_takes(self) -> None:
        """Both pods go to a.xlarge, 2 x 0.21 x 730, $307, and from there p1, without a Premium disk, to c.xlarge."""
        before = state([pool()], on_b(2, attach={AZURE_DISK: 8}, gives=frozenset({PREMIUM})), one_each(2))
        pods = (replace(before.pods[0], volumes=(disk("pv"),), needs=frozenset({PREMIUM})), before.pods[1])
        today = replace(before, pods=pods)
        both = in_zones(offer(TYPE_A, 0.21, 4, attach={AZURE_DISK: 8}), {"zone-1": frozenset({PREMIUM})})
        jobs: List[Job] = []
        with recorded(jobs):
            cheaper(today, [offer(TYPE_C, 0.15, 4, attach={AZURE_DISK: 8}), both]).apply(today)
        packed = [(job.templates[0].machine_type, [pod.source.name for pod in job.pods]) for job in jobs[:2]]
        self.assertEqual(packed, [(TYPE_A, ["p0", "p1"]), (TYPE_C, ["p1"])])

    def test_ultra_disk_is_asked_zone_by_zone(self) -> None:
        """The offer takes Ultra Disk in zone 2 alone, so a pod with one moves there, $438 to $292; in zone 1, $365."""
        kinds, slots = frozenset({PREMIUM, ULTRA}), {AZURE_DISK: 8}
        pods = one_each(2)
        pods[0] = replace(pods[0], volumes=(disk("pv", "UltraSSD_LRS"),), needs=kinds)
        for zone, expected in (("zone-2", 292), ("zone-1", 365)):
            with self.subTest(zone):
                machines = [
                    machine(f"m{n}", zone if n == 0 else "zone-1", hourly=0.3, machine_type=TYPE_B, attach=slots)
                    for n in range(2)
                ]
                machines[0] = replace(machines[0], gives=kinds)
                zones: Mapping[str, FrozenSet[str]] = {"zone-1": frozenset({PREMIUM}), "zone-2": kinds}
                found = in_zones(offer(TYPE_A, 0.2, 4, attach=slots), zones)
                in_zone = NodeSelectorTerm((Requirement(ZONE_LABEL, "In", (zone,)),), ())
                bound = with_rules(pods[0], node_affinity=(in_zone,))
                self.assertEqual(month(moved_to(state([pool()], machines, [bound, pods[1]]), found)), expected)

    def test_a_new_machine_must_have_the_driver_and_the_slots(self) -> None:
        """Two pods with a disk each: one D8s v5 at $0.30 holds them, $292 to $219, with the driver and two slots.

        A driver without a count attaches any number.
        """
        machines = [machine(name, attach={AZURE_DISK: 8}) for name in ("m0", "m1")]
        pods = [replace(pod, volumes=(disk(f"pv-{n}"),)) for n, pod in enumerate(one_each(2))]
        before = state([pool()], machines, pods)
        for attach, expected in (
            ({AZURE_DISK: 2}, 219),
            ({AZURE_DISK: UNBOUNDED}, 219),
            ({AZURE_DISK: 1}, 292),
            ({}, 292),
        ):
            with self.subTest(attach):
                self.assertEqual(month(moved_to(before, offer(D8S, 0.3, 8, 32, attach=attach))), expected)


def recorded(jobs: List[Job]) -> Any:
    """Give a packing that keeps each job it packs in jobs."""

    def packing(job: Job) -> Any:
        jobs.append(job)
        return pack(job)

    return mock.patch.object(part_search, "pack", packing)


class MixTest(unittest.TestCase):
    """Mixes: where they beat each single type, what they start from, and where they end."""

    OFFERS = (offer(TYPE, 0.2, 4, 16), offer(D8S, 0.36, 8, 32))

    def test_a_mix_of_two_types_beats_every_single_type(self) -> None:
        """Three pods of 3500m need three D4s v5 ($438) or two D8s v5 ($526); one of each holds them: $409.

        They are on three machines at $0.25 today, 547.5: $548.
        """
        machines = [machine(f"m{n}", hourly=0.25, machine_type="Standard_D4as_v5") for n in range(3)]
        before = state([pool()], machines, one_each(3, 3500))
        after = moved_to(before, *self.OFFERS)
        self.assertEqual((month(before), month(after)), (548, 409))
        self.assertEqual(types_of(after), [TYPE, D8S])

    def test_mixes_start_from_the_part_as_it_is_when_no_single_type_is_cheaper(self) -> None:
        """Five machines at $0.166, $606, with four pods of 3 cores and 12 GiB and one of 1.5 and 3.

        Five D4as v5 at $0.172 cost $628. One F2as v6 at $0.08, of 2 cores and 4 GiB, takes the smaller pod: $543.
        """
        machines = [machine(f"m{n}", hourly=0.166, machine_type="Standard_B4ms") for n in range(5)]
        pods = [placed(api_pod(f"p{n}", 3000, 12 * GIB), f"m{n}") for n in range(4)]
        before = state([pool()], machines, [*pods, placed(api_pod("p4", 1500, 3 * GIB), "m4")])
        small = offer("Standard_F2as_v6", 0.08, 2, 4)
        for offers in ([offer("Standard_D4as_v5", 0.172, 4), small], [small]):
            with self.subTest(len(offers)):
                self.assertEqual((month(before), month(moved_to(before, *offers))), (606, 543))

    def test_a_part_of_many_types_changes_only_the_dear_one(self) -> None:
        """Pods of 0.9, 15.5 and 3.5 cores on machines of 1, 16 and 4: 37 + 365 + 219 = $621.

        Two a.xlarge beside the large machine cost more; one for the last pod alone gives 37 + 365 + 146 = $548.
        """
        sizes = {"m0": (1, 0.05, "s.large"), "m1": (16, 0.5, "l.4xlarge"), "m2": (4, 0.3, TYPE_B)}
        machines = [
            machine(
                name, hourly=hourly, machine_type=kind, allocatable={"cpu": cores * 1000, "memory": 64 * GIB, "pods": 9}
            )
            for name, (cores, hourly, kind) in sizes.items()
        ]
        pods = [placed(api_pod(f"p{n}", cpu), f"m{n}") for n, cpu in enumerate((900, 15500, 3500))]
        before = state([pool()], machines, pods)
        self.assertEqual((month(before), month(moved_to(before, offer(TYPE_A, 0.2, 4)))), (621, 548))

    def test_the_least_full_machines_are_emptied_first(self) -> None:
        """Pods of 0.9, 0.9 and 1.9 cores on three machines, $438, and an offer of 2 cores at $0.30.

        It needs two for all three, $438. One holds the pods of the two least-full machines: 219 + 146 = $365.
        """
        pods = [placed(api_pod(f"p{n}", cpu), f"m{n}") for n, cpu in enumerate((900, 900, 1900))]
        before = state([pool()], [machine(f"m{n}") for n in range(3)], pods)
        self.assertEqual((month(before), month(moved_to(before, offer("x", 0.3, 2)))), (438, 365))

    def test_a_third_type_joins_the_two(self) -> None:
        """Five D4s v5, $730: a pod that stays (3.8 cores), three of 3.5 and one of 0.9.

        m0 stays, $146; one machine of 8 cores at $0.30, $219, holds two of 3.5 and the 0.9; one of 4 at $0.17 the last,
        $124: $489.
        """
        stays = placed(api_pod("stays", 3800, controller=None), "m0", stays=NO_CONTROLLER)
        pods = [placed(api_pod(f"p{n}", cpu), f"m{n}") for n, cpu in ((1, 3500), (2, 3500), (3, 3500), (4, 900))]
        before = state([pool()], [machine(f"m{n}") for n in range(5)], [stays, *pods])
        after = moved_to(before, offer("x2", 0.3, 8, 32), offer("y", 0.17, 4))
        self.assertEqual((month(before), month(after)), (730, 489))
        self.assertEqual(types_of(after), [TYPE, "x2", "y"])

    def test_a_mix_is_the_next_ones_base_until_none_costs_less(self) -> None:
        """Three pods of 3.5 cores, mid (1.7) and low (0.7), which keep off each other's machine, on five b.xlarge.

        x (4 cores) for all is 5 x 146; y (2 cores) for the last two gives 438 + 160.6, $599; then z (1 core) for low
        gives 438 + 80.3 + 43.8, $562.
        """
        apart = AffinityTerm(LabelSelector({"app": "web"}, ()), (), None, HOSTNAME, (), ())
        rules: Dict[str, Any] = {"labels": {"app": "web"}, "anti_affinity": (apart,)}
        sizes = (3500, 3500, 3500, 1700, 700)
        pods = [placed(api_pod(f"p{n}", cpu, **rules), f"m{n}") for n, cpu in enumerate(sizes)]
        before = state([pool()], on_b(5), pods)
        after = moved_to(before, offer("x", 0.2, 4), offer("y", 0.11, 2), offer("z", 0.06, 1))
        self.assertEqual((month(before), month(after)), (1095, 562))

    def test_a_mix_leaves_the_pods_that_keep_their_machine_spread_as_they_must_be(self) -> None:
        """Five pods of 1.1 cores on five b.xlarge, $1,095. Two x (4 cores, $146) hold three and two of them, $292.

        One y of 2 cores at $65.70 for each of the last two gives 146 + 131.4, $277. Spread over machines, web may not
        be three on a machine beside two that hold one, so it stays on the two x; five y would cost $329.
        """
        for spread, expected in (((), 277), ((spread_over(HOSTNAME),), 292)):
            with self.subTest(spread):
                before = state([pool()], on_b(5), one_each(5, 1100, labels={"app": "web"}, spread=spread))
                after = moved_to(before, offer("x", 0.2, 4), offer("y", 0.09, 2))
                self.assertEqual((month(before), month(after)), (1095, expected))

    def test_in_a_mix_a_pods_home_is_its_machine_of_the_base(self) -> None:
        """By then the pods are on three new D4s v5, $438: the mix moves those of the last two to a D8s v5, $409.

        No D8s v5 is packed for one of them ($292 + $262.80), or for all three (two, $525.60).
        """
        machines = [machine(f"m{n}", hourly=0.25, machine_type="Standard_D4as_v5") for n in range(3)]
        jobs: List[Job] = []
        with recorded(jobs):
            moved_to(state([pool()], machines, one_each(3, 3500)), *self.OFFERS)
        homes = [sorted(home.name for home in job.homes.values()) for job in jobs]
        first = f"new/1/{TYPE}/zone-1/1"
        self.assertEqual(homes, [["m0", "m1", "m2"], [f"{first}/2", f"{first}/3"]])

    def test_a_mix_keeps_the_spread_of_the_pods_an_earlier_step_moved(self) -> None:
        """Web, spread over machines, has w0 and w1 on m0 at $0.05, beside p0, and w2 on m1 at $0.30, beside p1.

        Two machines of 3 cores at $0.12, 2 x 87.6, for p1 (3 cores) and w2 make $256 into 36.5 + 175.2 = $212. One of
        them has none of web, so w0 and w1 couldn't both be started on m0: they are there today, or it stays $256.
        """
        web: Dict[str, Any] = {"labels": {"app": "web"}, "spread": (spread_over(HOSTNAME),)}
        machines = [machine("m0", hourly=0.05, machine_type="small"), *on_b(2)[1:]]
        others = [placed(api_pod("p0", 2000), "m0"), placed(api_pod("p1", 3000), "m1")]
        for node, expected in (("m0", 212), ("gone", 256)):
            with self.subTest(node):
                pods = [placed(api_pod(f"w{n}", 1000, **web), f"m{n // 2}") for n in range(3)]
                pods[:2] = [with_rules(pod, node=node) for pod in pods[:2]]
                before = state([pool()], machines, [*others, *pods])
                after = cheaper(before, [offer("x", 0.12, 3)]).apply(before)
                self.assertEqual((month(before), month(after)), (256, expected))

    def test_a_pod_that_finds_no_machine_keeps_the_one_it_has(self) -> None:
        """V needs to be on h's rack, and no new machine has one: v keeps m2, w joins it there, and m3 goes: $292.

        Without v's affinity m1 stays with h, and v and w (2 cores each) go on one D4as v5 at $0.05: 146 + 36.5, $183.
        """
        racks = {"m1": {"example.test/rack": "1"}, "m2": {"example.test/rack": "1"}, "m3": {}}
        near = AffinityTerm(LabelSelector({"app": "h"}, ()), (), None, "example.test/rack", (), ())
        for affinity, expected in (((near,), 292), ((), 183)):
            with self.subTest(affinity):
                pods = [
                    placed(api_pod("h", 3000, labels={"app": "h"}, controller=None), "m1", stays=NO_CONTROLLER),
                    placed(api_pod("v", 2000, affinity=affinity), "m2"),
                    placed(api_pod("w", 2000), "m3"),
                ]
                before = state([pool()], [machine(name, labels=labels) for name, labels in racks.items()], pods)
                after = moved_to(before, offer("Standard_D4as_v5", 0.05, 4))
                self.assertEqual((month(before), month(after)), (438, expected))


class CoverTest(unittest.TestCase):
    """A type that another covers, at least as much room in the same zones for no more, is never packed."""

    def test_types_that_give_no_more_for_no_less_are_not_packed(self) -> None:
        """Three pods of 2500m pack onto three D4as v5 ($438), not the two their lower bound says, then one D8s v5.

        The D4s v5 gives the same room at the same price and the D4s v3 less memory, so neither is packed; the search
        stops at the dearer D4s v4, whose lower bound, 2 x 0.22 x 730, reaches the D8s v5's $299. To move its one
        machine's pods to D4as v5 again, whose bound is $292, would be no mix.
        """
        machines = [machine(f"m{n}", hourly=0.25, machine_type="Standard_D4ds_v5") for n in range(3)]
        before = state([pool()], machines, one_each(3, 2500))
        offers = [
            offer(TYPE, 0.2, 4, 16),
            offer("Standard_D4as_v5", 0.2, 4, 16),
            offer("Standard_D4s_v3", 0.2, 4, 14),
            offer("Standard_D4s_v4", 0.22, 4, 18),
            offer(D8S, 0.41, 8, 32),
        ]
        jobs: List[Job] = []
        with recorded(jobs):
            after = moved_to(before, *offers)
        self.assertEqual([job.templates[0].machine_type for job in jobs], ["Standard_D4as_v5", D8S])
        self.assertEqual((month(before), month(after), types_of(after)), (548, 299, [D8S]))

    def test_the_fewest_machines_that_hold_a_demand(self) -> None:
        """By its scarcest resource, beyond what is spare: 9 cores beside 1 need two of 4; no machine has a GPU."""
        cases = [
            (({"cpu": 9000, "memory": GIB}, {"cpu": 1000}, {"cpu": 4000, "memory": GIB}), 2),
            (({"cpu": 8001}, {}, {"cpu": 4000}), 3),
            (({"cpu": 1000, "gpu": 1}, {}, {"cpu": 4000}), None),
            (({"cpu": 1000, "gpu": 1}, {"gpu": 1}, {"cpu": 4000}), 1),
            (({}, {}, {}), 0),
        ]
        for (demand, spare, room), expected in cases:
            with self.subTest(demand=demand, spare=spare):
                self.assertEqual(machines_needed(demand, spare, room), expected)

    def test_what_stays_takes_its_room_from_the_bound(self) -> None:
        """P0 asks for 3 cores, and the staying pod leaves 1: the bound is 146 and one a.xlarge, today's $292.

        So nothing is packed.
        """
        stays = placed(api_pod("stays", 3000, controller=None), "m0", stays=NO_CONTROLLER)
        before = state([pool()], [machine("m0"), machine("m1")], [stays, placed(api_pod("p", 3000), "m1")])
        jobs: List[Job] = []
        with recorded(jobs):
            moved_to(before, offer(TYPE_A, 0.2, 4))
        self.assertEqual(jobs, [])

    def test_a_machine_that_holds_more_than_its_room_takes_nothing_from_the_others(self) -> None:
        """M0 keeps a pod of 5 cores and m1 one of 1: p's 3 cores fit m1, so no new machine is needed: $438 to $292."""
        stays = [
            placed(api_pod(f"stays-{n}", cpu, controller=None), f"m{n}", stays=NO_CONTROLLER)
            for n, cpu in enumerate((5000, 1000))
        ]
        machines = [machine(f"m{n}") for n in range(3)]
        before = state([pool()], machines, [*stays, placed(api_pod("p", 3000), "m2")])
        self.assertEqual((month(before), month(moved_to(before, offer(TYPE_A, 0.3, 4)))), (438, 292))

    def test_an_offer_covers_one_with_no_more_of_anything(self) -> None:
        """One that costs more, gives less of a resource, or lacks one, a slot, a zone or a disk there doesn't."""
        other = in_zones(offer(TYPE, 0.2, 4, attach={AZURE_DISK: 8}), {"zone-1": frozenset({PREMIUM})})
        both = frozenset({PREMIUM, ULTRA})
        changes: Dict[str, Tuple[Dict[str, Any], bool]] = {
            "the same": ({}, True),
            "cheaper": ({"rate": Rate(0.1)}, True),
            "dearer": ({"rate": Rate(0.21)}, False),
            "more memory": ({"allocatable": {**other.allocatable, "memory": 20 * GIB}}, True),
            "less memory": ({"allocatable": {**other.allocatable, "memory": 15 * GIB}}, False),
            "no pods": ({"allocatable": {"cpu": 4000, "memory": 16 * GIB}}, False),
            "more slots": ({"attach": {AZURE_DISK: 16, "files": 1}}, True),
            "fewer slots": ({"attach": {AZURE_DISK: 7}}, False),
            "no driver": ({"attach": {}}, False),
            "more zones and disks": ({"zones": {"zone-1": both, "zone-2": frozenset()}}, True),
            "another zone": ({"zones": {"zone-2": both}}, False),
            "fewer disks": ({"zones": {"zone-1": frozenset({ULTRA})}}, False),
        }
        found = {name: covers(replace(other, **change), other) for name, (change, _) in changes.items()}
        self.assertEqual(found, {name: expected for name, (_, expected) in changes.items()})
        self.assertFalse(covers(other, replace(other, zones={**other.zones, "zone-2": frozenset()})))

    def test_an_offer_covers_none_that_has_less_uncounted(self) -> None:
        """One that has more of a disk or of vCPUs the run can't price may not be taken where the other one may."""
        other = offer(TYPE, 0.2, 4, rate=Rate(0.2, uncounted=(1, 4)))
        cases = {(1, 4): True, (0, 4): True, (1, 3): True, (2, 4): False, (1, 5): False, (0, 5): False}
        found = {each: covers(replace(other, rate=Rate(0.1, uncounted=each)), other) for each in cases}
        self.assertEqual(found, cases)

    def test_the_front_has_what_no_other_covers(self) -> None:
        """Of two alike the first by name; a larger one of the same price puts out those it covers."""
        offers = [
            offer("d", 0.3, 8),
            offer("c", 0.2, 4),
            offer("b", 0.2, 4),
            offer("a", 0.2, 3),
            offer("e", 0.4, 8),
        ]
        self.assertEqual([each.machine_type for each in front(offers)], ["b", "d"])


class CostTest(unittest.TestCase):
    """A machine's own disk and its fees are in its cost, and a cost that has no price may not grow."""

    def test_a_new_machines_disk_counts_against_it(self) -> None:
        """Two machines of 16 cores at $0.92 hold eight pods of 3.5: eight of 4 cores at $0.208 cost 1,214.72.

        That is less than 1,343.20. With a P10 of $21.68 each, 2 x 693.28 = 1,386.56 and 8 x 173.52 = 1,388.16: nothing
        moves.
        """
        room = {"cpu": 16000, "memory": 64 * GIB, "pods": 110}
        pods = [placed(api_pod(f"p{n}", 3500, 2 * GIB), f"m{n // 4}") for n in range(8)]
        for disk_month, expected in ((0.0, (1343, 1215)), (21.68, (1387, 1387))):
            with self.subTest(disk_month):
                rates = [Rate(hourly, disk=disk_month) for hourly in (0.92, 0.208)]
                machines = [machine(f"m{n}", machine_type=TYPE_B, rate=rates[0], allocatable=room) for n in (0, 1)]
                before = state([pool()], machines, pods)
                after = moved_to(before, offer("Standard_D4as_v5", 0.208, 4, rate=rates[1]))
                self.assertEqual((month(before), month(after)), expected)

    def test_a_new_machines_fee_counts_against_it(self) -> None:
        """Two machines of 4 vCPUs at $0.23, each with a pod of 3 cores, and $0.00941 an hour on each vCPU.

        Each is 730 x (0.23 + 4 x 0.00941) = $195.38, both $390.75. One of 8 vCPUs at $0.46 is 730 x 0.53528 = $390.75
        too, so nothing moves; at $0.45, 730 x 0.52528 = $383.45. One of 16 at $0.45 is 730 x 0.60056 = $438.41.
        """
        machines = [machine(f"m{n}", rate=Rate(0.23, 4 * 0.00941)) for n in (0, 1)]
        before = state([pool()], machines, one_each(2))
        for hourly, vcpus, expected in ((0.46, 8, 391), (0.45, 8, 383), (0.45, 16, 391)):
            with self.subTest(hourly, vcpus=vcpus):
                after = moved_to(before, offer(D8S, hourly, vcpus, 64, rate=Rate(hourly, vcpus * 0.00941)))
                self.assertEqual((month(before), month(after)), (391, expected))

    def test_a_cost_that_has_no_price_may_not_grow(self) -> None:
        """Two machines of 4 vCPUs at $0.30 ($438) with a fee on vCPUs that isn't counted, each with a pod of 3 cores.

        One of 8 vCPUs at $0.50 is taken, $365, and one of 16 isn't, nor one that has a disk uncounted besides.
        """
        machines = [machine(f"m{n}", rate=Rate(0.3, uncounted=(0, 4))) for n in (0, 1)]
        before = state([pool()], machines, one_each(2))
        for uncounted, expected in (((0, 8), 365), ((0, 16), 438), ((1, 8), 438)):
            with self.subTest(uncounted):
                after = moved_to(before, offer(D8S, 0.5, 8, 32, rate=Rate(0.5, uncounted=uncounted)))
                self.assertEqual((month(before), month(after)), (438, expected))

    def test_a_dearer_type_is_taken_where_the_cheaper_one_may_not_be(self) -> None:
        """Both hold the two pods: at $0.20 with a fee uncounted, which may not grow, and at $0.25 without: $182.50."""
        before = state([pool()], [machine(f"m{n}", hourly=0.3) for n in (0, 1)], one_each(2))
        offers = [offer(D8S, 0.2, 8, 32, rate=Rate(0.2, uncounted=(0, 8))), offer("Standard_D8as_v5", 0.25, 8, 32)]
        after = moved_to(before, *offers)
        self.assertEqual((month(before), month(after), types_of(after)), (438, 183, ["Standard_D8as_v5"]))


class SystemTest(unittest.TestCase):
    """A cluster with System machines keeps one, which may be a new one."""

    def test_a_new_regular_machine_of_a_cluster_with_system_machines_is_one(self) -> None:
        """A System machine and another, a pod of 2.5 cores on each: one of 8 cores for both, $292 to $219."""
        before = state([pool()], [machine("m0", system=True), machine("m1")], one_each(2, 2500))
        after = moved_to(before, offer(D8S, 0.3, 8))
        self.assertEqual((month(after), [each.system for each in after.machines]), (219, [True]))

    def test_system_machines_with_no_app_become_one(self) -> None:
        """Two at $0.20 with nothing on them, $292, become one at $0.10, $73; with m2's $146 outside the part, $219."""
        machines = [machine(name, system=True) for name in ("m0", "m1")]
        outside = machine("m2", labels={ARCH_LABEL: "arm64"})
        for others, expected in (([], 73), ([outside], 219), ([replace(outside, system=True)], 146)):
            with self.subTest(len(others)):
                after = moved_to(state([pool()], [*machines, *others], []), offer("Standard_D4as_v5", 0.1, 4))
                self.assertEqual(month(after), expected)

    def test_the_kept_system_machine_is_in_a_zone_its_type_is_offered_in(self) -> None:
        """System machines in zones 1 and 2 with nothing on them, and a type of zone 2."""
        before = state([pool()], [machine("m1", system=True), machine("m2", "zone-2", system=True)], [])
        after = moved_to(before, offer("Standard_D4as_v5", 0.1, 4, zones=("zone-2",)))
        self.assertEqual([(each.zone, each.system) for each in after.machines], [("zone-2", True)])

    def test_a_type_offered_only_where_the_part_has_no_priced_machine_is_not_searched(self) -> None:
        """Zone 2 has one machine, with no price; an empty System machine in zone 1 stays, at $146."""
        before = state([pool()], [machine("m1", system=True), machine("m2", "zone-2", hourly=None)], [])
        after = moved_to(before, offer("Standard_D4as_v5", 0.1, 4, zones=("zone-2",)))
        self.assertEqual((month(after), types_of(after)), (146, [TYPE, TYPE]))

    def test_a_kept_system_machine_is_enough(self) -> None:
        """M0, System, keeps its pod that stays and takes the other: $146 and no machine is added."""
        stays = placed(api_pod("stays", 500, controller=None), "m0", stays=NO_CONTROLLER)
        machines = [machine("m0", system=True), machine("m1")]
        before = state([pool()], machines, [stays, placed(api_pod("p", 500), "m1")])
        self.assertEqual(types_of(moved_to(before, offer("Standard_D4as_v5", 0.1, 4))), [TYPE])

    def test_the_kept_system_machine_is_one_of_those_a_spread_counts(self) -> None:
        """Web's four pods of 0.9 cores, spread over machines, are on m0, System, and on m1, with a pod that stays.

        M1 has the room for all four, but the System machine of 1 core that the cluster keeps then has none of them. So
        it has one, and one more new machine another: $292 to 146 + 2 x 36.5 = $219, where 146 + 36.5 is $183.
        """
        web: Dict[str, Any] = {"labels": {"app": "web"}, "spread": (spread_over(HOSTNAME),)}
        stays = placed(api_pod("stays", 100, controller=None), "m1", stays=NO_CONTROLLER)
        pods = [placed(api_pod(f"w{n}", 900, **web), f"m{n % 2}") for n in range(4)]
        before = state([pool()], [machine("m0", system=True), machine("m1")], [*pods, stays])
        after = moved_to(before, offer("small", 0.05, 1))
        self.assertEqual((month(before), month(after)), (292, 219))
        self.assertEqual(types_of(after), [TYPE, "small", "small"])

    def test_new_spot_machines_are_not_system_machines(self) -> None:
        """A System pool can't run spot, so the regular System machine outside the part stays the one kept."""
        machines = [machine("m0", system=True), machine("s", hourly=0.1, capacity=Capacity.SPOT)]
        before = state([pool()], machines, [placed(api_pod("p", 500), "m0"), placed(api_pod("q", 500), "s")])
        after = cheaper(before, [offer("S", 0.05, 2)], SPOT).apply(before)
        self.assertEqual([(each.machine_type, each.system) for each in after.machines], [(TYPE, True), ("S", False)])

    def test_new_machines_are_system_ones_of_todays_architectures_alone(self) -> None:
        """An arm64 machine at $0.10 takes a0's pod: $146 + $73 = $219. It is a System one only where a0 is."""
        pods = [placed(api_pod("p", 500), "m0"), placed(api_pod("q", 500), "a0", archs=frozenset({"arm64"}))]
        for system in (False, True):
            with self.subTest(system):
                arm = machine("a0", labels={ARCH_LABEL: "arm64"}, system=system)
                before = state([pool()], [machine("m0", system=True), arm], pods)
                after = cheaper(before, [offer("A", 0.1, 4)], Part(Capacity.REGULAR, "arm64")).apply(before)
                found = [(each.machine_type, each.system) for each in after.machines]
                self.assertEqual((month(after), found), (219, [(TYPE, True), ("A", system)]))


class OverheadTest(unittest.TestCase):
    """A new machine runs every DaemonSet of the cluster's open machines."""

    def test_a_daemonset_of_one_pool_runs_on_every_new_machine(self) -> None:
        """Pods of 1 and 2.9 cores and a DaemonSet of 0.5: 4.4 cores hold them all on one machine, 4.399 don't."""
        other = pool("other")
        machines = [machine("m0"), machine("m1", pool=other.id)]
        daemons = Workload("DaemonSet", "kube-system", "agent")
        agent = placed(api_pod("agent", 500, controller=("DaemonSet", "agent")), "m1", other.id, workload=daemons)
        pods = [placed(api_pod("p0", 1000), "m0"), placed(api_pod("p1", 2900), "m1", other.id), agent]
        before = state([pool(), other], machines, pods)
        found = [month(moved_to(before, offer("T", 0.3, cores))) for cores in (4.4, 4.399)]
        self.assertEqual(found, [219, 292])

    def test_the_daemonsets_of_a_closed_machine_are_not_counted(self) -> None:
        """A DaemonSet of 2 cores that only a GPU machine runs takes nothing of a new machine: $146 to $73."""
        daemons = Workload("DaemonSet", "kube-system", "plugin")
        plugin = placed(api_pod("plugin", 2000, controller=("DaemonSet", "plugin")), "gpu", workload=daemons)
        gpu = machine(
            "gpu", hourly=1.0, allocatable={"cpu": 8000, "memory": 64 * GIB, "pods": 110, "nvidia.com/gpu": 1}
        )
        before = state([pool()], [machine("m0"), gpu], [placed(api_pod("p0", 3000), "m0"), plugin])
        self.assertEqual(month(moved_to(before, offer("T", 0.1, 4))), 730 + 73)

    def test_an_offer_without_room_for_the_daemonsets_is_left_out(self) -> None:
        """The agent asks for 2 GiB of ephemeral storage, which the offer doesn't give; one that gives it is taken."""
        daemons = Workload("DaemonSet", "kube-system", "agent")
        wants = Container("agent", {"cpu": 100, "ephemeral-storage": 2 * GIB}, {}, ())
        source = api_pod("agent", controller=("DaemonSet", "agent"), containers=(wants,))
        m0 = machine("m0")
        m0 = replace(m0, allocatable={**m0.allocatable, "ephemeral-storage": 100 * GIB})
        before = state([pool()], [m0], [placed(api_pod("p", 1000), "m0"), placed(source, "m0", workload=daemons)])
        plain = offer("T", 0.1, 4)
        stored = replace(plain, allocatable={**plain.allocatable, "ephemeral-storage": 50 * GIB})
        self.assertEqual([month(moved_to(before, each)) for each in (plain, stored)], [146, 73])

    def test_a_rule_that_counts_a_daemonsets_pod_counts_it_on_a_new_machine(self) -> None:
        """P0 needs the agent beside it, or keeps off it: the agent surely runs on a new machine, or it may.

        Where it surely does, p0 goes to one beside it, $438 to $292. Where it selects the type of m0 and m1, or m1 has
        none, p0 stays, 219 + 146 = $365. So does a p0 that keeps off an agent that m1 alone runs.
        """
        near = AffinityTerm(LabelSelector({"app": "agent"}, ()), (), None, HOSTNAME, (), ())
        everywhere: Mapping[str, str] = {}
        cases: Tuple[Tuple[Dict[str, Any], Mapping[str, str], Sequence[int], int], ...] = (
            ({"affinity": (near,)}, everywhere, (0, 1), 292),
            ({"affinity": (near,)}, {TYPE_LABEL: TYPE_B}, (0, 1), 365),
            ({"affinity": (near,)}, everywhere, (0,), 365),
            ({"anti_affinity": (near,)}, {"disktype": "ssd"}, (1,), 365),
        )
        for rules, selector, nodes, expected in cases:
            with self.subTest(rules=sorted(rules), nodes=nodes):
                machines = on_b(2)
                agents = []
                for n in nodes:
                    machines[n] = replace(machines[n], labels={**machines[n].labels, **selector})
                    by_name = NodeSelectorTerm((), (Requirement("metadata.name", "In", (f"m{n}",)),))
                    source = api_pod("agent", labels={"app": "agent"}, controller=("DaemonSet", "agent"))
                    source = replace(source, node_selector=selector, node_affinity=(by_name,))
                    agents.append(placed(source, f"m{n}"))
                pods = one_each(2)
                pods[0] = with_rules(pods[0], **rules)
                before = state([pool()], machines, [*pods, *agents])
                self.assertEqual((month(before), month(moved_to(before, offer(TYPE_A, 0.2, 4)))), (438, expected))

    def test_a_host_port_the_daemonsets_take_is_taken_on_a_new_machine(self) -> None:
        """P0's host port is the agent's on every new machine, so p0 stays on m0, where no agent runs."""
        port = HostPort(9100, "TCP")
        daemons = Workload("DaemonSet", "kube-system", "agent")
        used = api_pod("agent", controller=("DaemonSet", "agent"))
        used = replace(used, containers=(replace(used.containers[0], host_ports=(port,)),))
        other = pool("other")
        wants = api_pod("p0", 1000)
        wants = replace(wants, containers=(replace(wants.containers[0], host_ports=(port,)),))
        machines = [machine("m0"), machine("m1", pool=other.id)]
        pods = [placed(wants, "m0"), placed(api_pod("p1", 3500), "m1", other.id), placed(used, "m1", other.id, daemons)]
        after = moved_to(state([pool(), other], machines, pods), offer("T", 0.1, 4))
        self.assertEqual((month(after), on_types(after)["p0"]), (146 + 73, TYPE))


# ---------------------------------------------------------------- how far it goes

# Families of made-up machine types: a name, the GiB each vCPU has, and the price of a vCPU an hour.
FAMILIES = (
    ("c5", 2, 0.0425),
    ("c5a", 2, 0.0385),
    ("c6i", 2, 0.0425),
    ("c6a", 2, 0.0383),
    ("c7i", 2, 0.0446),
    ("m5", 4, 0.048),
    ("m5a", 4, 0.043),
    ("m6i", 4, 0.048),
    ("m6a", 4, 0.0432),
    ("m7i", 4, 0.0504),
    ("r5", 8, 0.063),
    ("r6i", 8, 0.063),
    ("r6a", 8, 0.0567),
)
SIZES = ("large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge", "24xlarge")
VCPUS = (2, 4, 8, 16, 32, 48, 64, 96)
# The requests the large cluster's pods ask for, in turn: millicores and MiB.
REQUESTS = ((100, 128), (250, 256), (250, 512), (500, 512), (500, 1024), (100, 256), (750, 1024), (1000, 2048))
ZONES = ("zone-a", "zone-b", "zone-c")


def type_offer(family: Tuple[str, int, float], size: int, generation: int) -> Offer:
    """Make a made-up type: its vCPUs less a reservation, 90% of its memory, and its price, 3% more each generation."""
    name, ratio, per_vcpu = family
    vcpus = VCPUS[size]
    hourly = round(vcpus * per_vcpu * (1 + 0.03 * generation), 4)
    cores, memory = (vcpus * 1000 - 70 - 10 * vcpus) / 1000, vcpus * ratio * 0.9
    return offer(f"{name}.{SIZES[size]}-g{generation}", hourly, cores, memory, ZONES)


def large_cluster() -> Tuple[ClusterState, List[Offer]]:
    """Make 3,000 pods of 30 workloads on 100 machines of 16 vCPUs in three zones, and 300 types.

    The types are FAMILIES in each of SIZES, in three generations.
    """
    today = type_offer(FAMILIES[5], 3, 0)
    machines = [
        machine(
            f"node-{index:03d}",
            ZONES[index % 3],
            machine_type=today.machine_type,
            allocatable=today.allocatable,
            rate=today.rate,
        )
        for index in range(100)
    ]
    pods = []
    for index in range(3000):
        cpu, memory = REQUESTS[index % len(REQUESTS)]
        workload = Workload("Deployment", "shop", f"app-{index % 30:02d}")
        source = api_pod(f"{workload.name}-{index:04d}", cpu, memory * MEBIBYTE, ("ReplicaSet", workload.name))
        pods.append(placed(source, machines[index % 100].name, APPS, workload))
    offers = [
        type_offer(family, size, generation)
        for generation in range(3)
        for family in FAMILIES
        for size in range(len(SIZES))
    ][:300]
    return state([pool()], machines, pods), offers


class WorkTest(unittest.TestCase):
    """The bound on what a search does, the same on every computer."""

    def test_no_packing_starts_once_the_work_is_done(self) -> None:
        """The mix of MixTest takes two packings; with a bound that the first reaches, $438 is what the search finds."""
        machines = [machine(f"m{n}", hourly=0.25, machine_type="Standard_D4as_v5") for n in range(3)]
        before = state([pool()], machines, one_each(3, 3500))
        for work, packings, expected in ((1, 1, 438), (part_search.WORK, 2, 409)):
            with self.subTest(work):
                jobs: List[Job] = []
                with recorded(jobs), mock.patch.object(part_search, "WORK", work):
                    after = moved_to(before, *MixTest.OFFERS)
                self.assertEqual((len(jobs), month(after)), (packings, expected))

    def test_a_packing_counts_its_rounds_pods_and_machines(self) -> None:
        """P0 and p1 keep off each other's zone, and y is in zone 1 alone, so p1 stays in a second round.

        Each round is 40 x 2 to place the pods and 2 x 2 for the two machines they need at the least: 2 x 84 = 168. A
        second packing starts with a bound of 169, and not with 168.
        """
        apart = AffinityTerm(LabelSelector({"app": "web"}, ()), (), None, ZONE_LABEL, (), ())
        machines = [machine(f"m{n}", zone, hourly=0.3) for n, zone in enumerate(("zone-1", "zone-2"))]
        before = state([pool()], machines, one_each(2, labels={"app": "web"}, anti_affinity=(apart,)))
        for work, several in ((168, False), (169, True)):
            with self.subTest(work):
                jobs: List[Job] = []
                with recorded(jobs), mock.patch.object(part_search, "WORK", work):
                    moved_to(before, offer("y", 0.2, 4), offer("x", 0.21, 4, 20))
                self.assertEqual(len(jobs) > 1, several)

    def test_3000_pods_and_300_types_take_at_most_60_seconds(self) -> None:
        """The search ends on mixes, with a cheaper way to hold the cluster, well within a minute."""
        before, offers = large_cluster()
        self.assertEqual((len(before.pods), len(offers)), (3000, 300))
        jobs: List[Job] = []
        with recorded(jobs):
            started = time.monotonic()
            after = moved_to(before, *offers)
            seconds = time.monotonic() - started
        self.assertTrue(any(len(job.pods) < len(before.pods) for job in jobs))
        self.assertLess(seconds, 60)
        self.assertLess(month(after), month(before))
