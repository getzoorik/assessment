"""Steps 2 and 3, spare machines and one big pool, and the pipeline they run in: the figures worked out by hand."""

import unittest
from dataclasses import replace
from typing import Any, Dict, List, Sequence, Tuple
from unittest import mock

from tests.unit.fleet import GIB, TYPE, api_pod, disk, local_volume, machine, peaks, placed, pool, state, taint
from zoorik.format import MEBIBYTE
from zoorik.kubectl.objects import (
    AffinityTerm,
    LabelSelector,
    NodeSelectorTerm,
    PersistentVolume,
    Requirement,
    SpreadConstraint,
    Toleration,
    with_kept_labels,
)
from zoorik.kubernetes import packing
from zoorik.kubernetes.assessment import line_results
from zoorik.kubernetes.catalogue import AZURE_DISK, PREMIUM
from zoorik.kubernetes.collect import LOCAL_VOLUME, NAMESPACES_BY_LABEL, NO_CONTROLLER, TYPE_LABEL
from zoorik.kubernetes.model import UNBOUNDED, ClusterState, Hold, Machine, Pod, Rate, StepResult, Workload
from zoorik.kubernetes.placement import ARCH_LABEL, BUILD_LABEL, HOSTNAME, OS_LABEL, ZONE_LABEL
from zoorik.kubernetes.shares import workload_results
from zoorik.kubernetes.steps import SHARED_ASSUMPTION, SHARED_ROW, Pipeline, month, packed
from zoorik.kubernetes.steps.packed import OneBigPool, SpareMachines
from zoorik.kubernetes.steps.smaller_pods import SmallerPods
from zoorik.pricing.machines import Capacity
from zoorik.savings import DIRECT

A = Workload("Deployment", "shop", "a")
B = Workload("Deployment", "shop", "b")


def names(state_after: ClusterState) -> List[str]:
    """Name the machines a state keeps."""
    return [each.name for each in state_after.machines]


def where(state_after: ClusterState) -> Dict[str, str]:
    """Give each pod's machine, by pod name."""
    return {pod.source.name: pod.node for pod in state_after.pods}


def worked_figure() -> ClusterState:
    """Five machines at $0.20 an hour; A's eight pods ask 1160m and 1812 MiB each, B's four 1160m and 4372 MiB.

    Today three pods fit a machine: A1-A3, A4-A6, A7 A8 B1, B2 B3, and B4.
    """
    layout = {
        "m1": ["a-1", "a-2", "a-3"],
        "m2": ["a-4", "a-5", "a-6"],
        "m3": ["a-7", "a-8", "b-1"],
        "m4": ["b-2", "b-3"],
        "m5": ["b-4"],
    }
    pods = [
        placed(
            api_pod(name, 1160, (1812 if name.startswith("a") else 4372) * MEBIBYTE),
            node,
            workload=A if name.startswith("a") else B,
        )
        for node, pod_names in layout.items()
        for name in pod_names
    ]
    return state([pool()], [machine(node) for node in layout], pods)


def spread(key: str, app: str = "web") -> SpreadConstraint:
    """Make a DoNotSchedule spread constraint of maxSkew 1 over key, for the pods labelled app."""
    return SpreadConstraint(1, key, "DoNotSchedule", LabelSelector({"app": app}, ()), None, None, None, ())


def web(name: str, node: str, **changes: Any) -> Pod:
    """Place a replica of web, labelled app=web, with a spread constraint over machines."""
    source = api_pod(name, labels={"app": "web"}, spread=(spread(HOSTNAME),), **changes)
    return placed(source, node, workload=Workload("Deployment", "shop", "web"))


class WorkedFigureTest(unittest.TestCase):
    """The figure the plan works out by hand."""

    def test_smaller_pods_then_spare_machines_save_292_split_142_and_150(self) -> None:
        """Every pod peaks at 700m and 1000 MiB, so asks 770m and 1100 MiB: five fit a machine, and three do.

        $730 a month goes to $438. A frees 8 x 390m and 8 x 712 MiB, B 4 x 390m and 4 x 3272 MiB: A's weight is half of
        2/3 plus half of 5696/18784, so $141.61 of $292, and B's $150.39; the dollar left goes to A's larger remainder.
        """
        today = worked_figure()
        after, steps = Pipeline([SmallerPods(peaks(today.pods, 700, 1000 * MEBIBYTE), ()), SpareMachines()]).run(today)
        figures = [(step.name, step.before, step.after, step.saving) for step in steps]
        self.assertEqual(figures, [("Smaller pods", 730, 730, 0), ("Spare machines", 730, 438, 292)])
        self.assertEqual(names(after), ["m1", "m2", "m3"])
        shares = {
            (result.name, result.cpu, result.memory, result.share) for result in workload_results(today, after, 292)
        }
        self.assertEqual(shares, {("a", 3120, 5696 * MEBIBYTE, 142), ("b", 1560, 13088 * MEBIBYTE, 150)})


def large(name: str) -> Machine:
    """Make a machine of 8 cores at $0.30, $219 a month."""
    return machine(name, hourly=0.3, machine_type="large", allocatable={"cpu": 8000, "memory": 16 * GIB, "pods": 110})


class OrderTest(unittest.TestCase):
    """The machine that opens first, and the packings again with one that opened as the last to open."""

    @staticmethod
    def six_machines() -> ClusterState:
        """Make four machines of 3 cores at $0.13, $94.90, and two large ones, with two pods of 3 cores on each."""
        three = {"cpu": 3000, "memory": 16 * GIB, "pods": 110}
        machines = [machine(f"s{n}", hourly=0.13, machine_type="small", allocatable=three) for n in range(4)]
        machines += [large("l0"), large("l1")]
        return state([pool()], machines, [placed(api_pod(f"p{n}", 3000), f"l{n % 2}") for n in range(4)])

    def test_room_for_more_than_the_pods_ask_for_is_worth_nothing(self) -> None:
        """One pod of 2 cores: 4 cores at $146 open before 8 at $219, which cost less a core: $365 to $146."""
        before = state([pool()], [large("large"), machine("m")], [placed(api_pod("p", 2000), "large")])
        with mock.patch.object(packed, "WORK", 1):
            after = SpareMachines().apply(before)
        self.assertEqual((month(before), month(after)), (365, 146))

    def test_a_machine_goes_that_the_others_can_do_without(self) -> None:
        """Six pods of 1 core: a small machine (4 cores, $73) and a large one (8 cores, $219), which holds them all.

        The small one has 4/6 of their room, 73 / (4/6) = 109.5, and opens first; with it last, $292 becomes $219.
        """
        pods = [placed(api_pod(f"p{n}", 1000), "large" if n else "small") for n in range(6)]
        before = state([pool()], [large("large"), machine("small", hourly=0.1, machine_type="small")], pods)
        for work, expected in ((1, 292), (packed.WORK, 219)):
            with self.subTest(work), mock.patch.object(packed, "WORK", work):
                after = SpareMachines().apply(before)
                self.assertEqual((month(before), month(after)), (292, expected))

    def test_the_machines_of_a_type_go_one_by_one(self) -> None:
        """Four pods of 3 cores on two large machines at $219, and four machines of 3 cores at $0.13, $94.90: $818.

        A large one costs the least a core, 219 / 8, but holds two pods: 2 x 219 = $438. With one of them last it is
        219 + 2 x 94.9 = $408.80, and with the other last too 4 x 94.9, $380.
        """
        before = self.six_machines()
        after = SpareMachines().apply(before)
        self.assertEqual((month(before), month(after), names(after)), (818, 380, ["s0", "s1", "s2", "s3"]))

    def test_no_packing_starts_past_the_bound(self) -> None:
        """Those four pods and six machines: a packing takes 40 x 4 + 4 x 6 = 184 checks of a pod against a machine.

        The first leaves $438, the second 219 + 2 x 94.9 = $408.80 and the third $380: a bound lets the next one start
        only where those before it have made fewer.
        """
        before = self.six_machines()
        for work, expected in ((1, 438), (184, 438), (185, 409), (368, 409), (369, 380)):
            with self.subTest(work), mock.patch.object(packed, "WORK", work):
                self.assertEqual(month(SpareMachines().apply(before)), expected)

    def test_no_machine_goes_for_more_of_a_cost_with_no_price(self) -> None:
        """Two large machines, $438 and two disks with no price, or four small ones, $380 and four: the large two."""
        three = {"cpu": 3000, "memory": 16 * GIB, "pods": 110}
        machines = [machine(f"s{n}", rate=Rate(0.13, uncounted=(1, 0)), allocatable=three) for n in range(4)]
        machines += [replace(large(name), rate=Rate(0.3, uncounted=(1, 0))) for name in ("l0", "l1")]
        before = state([pool()], machines, [placed(api_pod(f"p{n}", 3000), f"l{n % 2}") for n in range(4)])
        self.assertEqual(names(SpareMachines().apply(before)), ["l0", "l1"])


class FitAndPinningTest(unittest.TestCase):
    """What keeps a machine: resources a pod needs, attach limits, and pods that stay on their node."""

    def test_two_one_gpu_pods_on_two_one_gpu_machines_keep_both(self) -> None:
        """Each machine holds one GPU, so the two pods can't share one, however little else they ask."""
        gpu = {"cpu": 4000, "memory": 16 * GIB, "pods": 110, "nvidia.com/gpu": 1}
        machines = [machine(name, allocatable=gpu) for name in ("m1", "m2")]
        pods = []
        for name, node in (("train-1", "m1"), ("train-2", "m2")):
            source = api_pod(name)
            container = replace(
                source.containers[0], requests={"cpu": 100, "memory": 128 * MEBIBYTE, "nvidia.com/gpu": 1}
            )
            pods.append(placed(replace(source, containers=(container,)), node))
        today = state([pool()], machines, pods)
        self.assertEqual(SpareMachines().apply(today), today)

    def test_an_attach_limit_keeps_a_machine(self) -> None:
        """Each machine attaches one disk, so the two pods with a disk each stay on two machines."""
        machines = [machine(name, attach={AZURE_DISK: 1}) for name in ("m1", "m2")]
        pods = [
            placed(api_pod(name), node, volumes=(disk(f"pv-{name}"),))
            for name, node in (("db-1", "m1"), ("db-2", "m2"))
        ]
        today = state([pool()], machines, pods)
        self.assertEqual(SpareMachines().apply(today), today)
        unlimited = state([pool()], [replace(each, attach={AZURE_DISK: UNBOUNDED}) for each in machines], pods)
        self.assertEqual(names(SpareMachines().apply(unlimited)), ["m1"])

    def test_a_daemonsets_disks_take_attach_slots(self) -> None:
        """Both machines have a db with a disk and the DaemonSet's pod with its own: one needs slots for 3 to hold all.

        With 2 slots a machine both stay, at $292; with 3 one goes: $146.
        """
        pods = [
            placed(api_pod(f"{app}-{number}", controller=(kind, app)), f"m{number}", volumes=(disk(f"{app}-{number}"),))
            for app, kind in (("db", "StatefulSet"), ("cache", "DaemonSet"))
            for number in (1, 2)
        ]
        for slots, expected in ((2, 292), (3, 146)):
            with self.subTest(slots):
                machines = [machine(name, attach={AZURE_DISK: slots}) for name in ("m1", "m2")]
                self.assertEqual(month(SpareMachines().apply(state([pool()], machines, pods))), expected)

    def test_a_driver_only_one_machine_has_keeps_it(self) -> None:
        """m1 (2 cores) has the driver of x's volume, m2 (4 cores) doesn't: x (1 core) and y (3) keep both: 2 x $146.

        With the driver on m2 too, it holds the 4 cores and m1 goes: $292 to $146.
        """
        two_cores = {"cpu": 2000, "memory": 16 * GIB, "pods": 110}
        m1 = machine("m1", allocatable=two_cores, attach={AZURE_DISK: 8})
        pods = [placed(api_pod("x", 1000), "m1", volumes=(disk("pv"),)), placed(api_pod("y", 3000), "m2")]
        for attach, expected in (({}, 292), ({AZURE_DISK: 8}, 146)):
            with self.subTest(attach):
                today = state([pool()], [m1, machine("m2", attach=attach)], pods)
                self.assertEqual((month(today), month(SpareMachines().apply(today))), (292, expected))

    def test_a_pod_with_no_controller_keeps_its_node(self) -> None:
        """Nothing would recreate the bare pod elsewhere, so its machine stays and the other pod joins it."""
        pods = [placed(api_pod("app-1"), "m1"), placed(api_pod("debug", controller=None), "m2", stays=NO_CONTROLLER)]
        after = SpareMachines().apply(state([pool()], [machine("m1"), machine("m2")], pods))
        self.assertEqual((names(after), where(after)), (["m2"], {"app-1": "m2", "debug": "m2"}))

    def test_a_local_volume_keeps_its_node(self) -> None:
        """A pod whose volume is bound to its node keeps that machine, and the other pod joins it."""
        volume = local_volume("pv-local", "m2")
        pods = [placed(api_pod("app-1"), "m1"), placed(api_pod("db-0"), "m2", volumes=(volume,), stays=LOCAL_VOLUME)]
        after = SpareMachines().apply(state([pool()], [machine("m1"), machine("m2")], pods))
        self.assertEqual((names(after), where(after)), (["m2"], {"app-1": "m2", "db-0": "m2"}))


class SpreadAndAffinityTest(unittest.TestCase):
    """Spread and pod affinity, counted as the scheduler counts them."""

    def test_replicas_with_hostname_spread_end_on_the_machines_that_stay(self) -> None:
        """Three replicas of 1 core, spread over machines, all run on m1 once it is the only machine: $438 to $146.

        With app-1 (3 cores) on m2, it and one replica fill m2, so the other two run on m1: 2 - 1 is within the skew of
        1: $438 to $292.
        """
        machines = [machine(f"m{n}") for n in (1, 2, 3)]
        replicas = [web(f"web-{n}", f"m{n}", cpu=1000) for n in (1, 2, 3)]
        after = SpareMachines().apply(state([pool()], machines, replicas))
        self.assertEqual((names(after), month(after)), (["m1"], 146))
        after = SpareMachines().apply(state([pool()], machines, [*replicas, placed(api_pod("app-1", 3000), "m2")]))
        self.assertEqual((names(after), month(after)), (["m1", "m2"], 292))
        self.assertEqual(where(after), {"app-1": "m2", "web-1": "m1", "web-2": "m2", "web-3": "m1"})

    def test_zone_spread_counts_an_empty_zone(self) -> None:
        """Two replicas spread over zones keep a machine in each zone: a third zone with no pod counts as 0."""
        zone_spread = (spread("topology.kubernetes.io/zone"),)
        pods = [
            placed(api_pod(name, labels={"app": "web"}, spread=zone_spread), node)
            for name, node in (("web-1", "m1"), ("web-2", "m2"))
        ]
        machines = [machine("m1", "zone-1"), machine("m2", "zone-2"), machine("m3", "zone-3")]
        after = SpareMachines().apply(state([pool()], machines, pods))
        self.assertEqual(len({after_machine.zone for after_machine in after.machines}), 2)
        self.assertEqual(len(after.machines), 2)

    def test_a_pools_packing_keeps_the_spread_of_the_pods_another_pools_moved(self) -> None:
        """Web's w1 is on a1 in zone 1, w2 on b2 in zone 2 and w3 on a3 in zone 3; v, of web too, spreads over nothing.

        V is on b3 in zone 3. A1, b2, and a5 in zone 3 have a pod that stays. The first pool's packing puts w3 on a1:
        two of web in zone 1, and one in zones 2 and 3. The second's, v on b2, would leave none in zone 3, where a5 is:
        so $730 becomes 4 x 146 = $584, and not $438.
        """
        zones = {"a1": "zone-1", "a3": "zone-3", "a5": "zone-3", "b2": "zone-2", "b3": "zone-3"}
        pools = {"a": pool(), "b": pool("other")}
        rules: Dict[str, Any] = {"labels": {"app": "web"}, "spread": (spread(ZONE_LABEL),)}
        nodes = {"w1": "a1", "w2": "b2", "w3": "a3"}
        pods = [placed(api_pod(name, **rules), node, pools[node[0]].id) for name, node in nodes.items()]
        pods.append(placed(api_pod("v", labels=rules["labels"]), "b3", pools["b"].id))
        pods += [
            placed(api_pod(f"stays-{node}", controller=None), node, pools[node[0]].id, stays=NO_CONTROLLER)
            for node in ("a1", "a5", "b2")
        ]
        machines = [machine(name, zone, pools[name[0]].id) for name, zone in zones.items()]
        before = state(list(pools.values()), machines, pods)
        after = SpareMachines().apply(before)
        self.assertEqual((month(before), month(after), names(after)), (730, 584, ["a1", "a5", "b2", "b3"]))

    def test_the_skew_of_a_moved_pod_may_grow_up_to_its_maximum(self) -> None:
        """Web-1 is on m1, in zone 1, and web-2 and web-3 on m2 and m3, in zone 2; web-2 joins web-1.

        When m2 goes, m1 has 2 and m3 1, a skew of 1: within the maximum. When m2 stays it has none, so m1's skew is 2:
        that breaks web-1's spread, over machines too, and not web-3's, over zones alone: 2 in zone 1 and 1 in zone 2.
        """
        both = (spread(ZONE_LABEL), spread(HOSTNAME))
        rules = {"web-1": both, "web-2": both, "web-3": both[:1]}
        machines = {"m1": machine("m1"), "m2": machine("m2", "zone-2"), "m3": machine("m3", "zone-2")}

        def webs(source: str, names: Sequence[str], nodes: Sequence[str]) -> ClusterState:
            """Place the webs, which came from source, on nodes, with the machines of names."""
            pods = [
                replace(placed(api_pod(name, labels={"app": "web"}, spread=rules[name]), source or node), node=node)
                for name, node in zip(rules, nodes)
            ]
            return state([pool()], [machines[name] for name in names], pods)

        left = ("m1", "m3")
        for source, names, kept, expected in (
            ("gone", left, ("web-1", "web-3"), True),
            ("gone", tuple(machines), ("web-1",), False),
            ("gone", tuple(machines), ("web-3",), True),
            ("gone", tuple(machines), ("web-1", "web-3"), False),
            ("gone", tuple(machines), (), True),
            ("", tuple(machines), ("web-1", "web-3"), True),
        ):
            with self.subTest(source=source, names=names, kept=kept):
                before = webs(source, tuple(machines), ("m1", "m2", "m3"))
                after = webs(source, names, ("m1", "m1", "m3"))
                since = {pod.key for pod in before.pods if pod.source.name not in kept}
                self.assertEqual(packed.keeps_spread(before, after, since), expected)

    def test_required_affinity_places_a_pod_after_its_target(self) -> None:
        """The larger pod needs the cache's machine, so it is placed after the cache, and lands beside it."""
        near = AffinityTerm(LabelSelector({"app": "cache"}, ()), (), None, HOSTNAME, (), ())
        pods = [
            placed(api_pod("cache-1", 100, labels={"app": "cache"}), "m2"),
            placed(api_pod("app-1", 2000, affinity=(near,)), "m1"),
        ]
        after = SpareMachines().apply(state([pool()], [machine("m1"), machine("m2")], pods))
        self.assertEqual(len(after.machines), 1)
        self.assertEqual(where(after)["app-1"], where(after)["cache-1"])

    def test_a_placed_pods_anti_affinity_blocks_a_move_onto_its_machine(self) -> None:
        """The guard's anti-affinity rules out web's machine, so the two pods keep two machines."""
        away = AffinityTerm(LabelSelector({"app": "web"}, ()), (), None, HOSTNAME, (), ())
        pods = [
            placed(api_pod("guard", 2000, anti_affinity=(away,)), "m1"),
            placed(api_pod("web-1", labels={"app": "web"}), "m2"),
        ]
        today = state([pool()], [machine("m1"), machine("m2")], pods)
        self.assertEqual(SpareMachines().apply(today), today)
        allowed = [replace(pods[0], source=replace(pods[0].source, anti_affinity=())), pods[1]]
        self.assertEqual(len(SpareMachines().apply(replace(today, pods=tuple(allowed))).machines), 1)

    def test_a_term_that_selects_namespaces_by_label_keeps_its_pod(self) -> None:
        """The run reads no namespace labels, so the pod whose term picks namespaces by label keeps its machine."""
        beside = AffinityTerm(
            LabelSelector({"app": "cache"}, ()), (), LabelSelector({"team": "one"}, ()), HOSTNAME, (), ()
        )
        pods = [
            placed(api_pod("web-1"), "m1"),
            placed(api_pod("app-1", affinity=(beside,)), "m2", stays=NAMESPACES_BY_LABEL),
        ]
        after = SpareMachines().apply(state([pool()], [machine("m1"), machine("m2")], pods))
        self.assertEqual((names(after), where(after)), (["m2"], {"web-1": "m2", "app-1": "m2"}))

    def test_placement_is_the_same_with_unused_labels_dropped(self) -> None:
        """Labels no placement term reads change nothing: the packing is the same with them dropped."""
        labels = {"app": "web", "team": "one", "version": "v2", "pod-template-hash": "5d8f"}
        pods = [
            placed(api_pod(f"web-{n}", 1500, labels=labels, spread=(spread(HOSTNAME),)), f"m{n}") for n in range(1, 4)
        ]
        pods.append(placed(api_pod("app-1", 300, labels={"app": "app", "tier": "front"}), "m4"))
        machines = [machine(f"m{n}") for n in range(1, 5)]
        narrowed = with_kept_labels([pod.source for pod in pods])
        dropped = [replace(pod, source=source) for pod, source in zip(pods, narrowed)]
        self.assertEqual(narrowed[0].labels, {"app": "web"})
        full = SpareMachines().apply(state([pool()], machines, pods))
        lean = SpareMachines().apply(state([pool()], machines, dropped))
        self.assertEqual((names(full), where(full)), (names(lean), where(lean)))


def zonal(name: str, zone: str) -> PersistentVolume:
    """Make an Azure disk of a zone."""
    return replace(disk(name), node_affinity=(NodeSelectorTerm((Requirement(ZONE_LABEL, "In", (zone,)),), ()),))


class DaemonSetTest(unittest.TestCase):
    """The pods of DaemonSets, which the rules of the other pods count on the machines they run on."""

    TERM = AffinityTerm(LabelSelector({"app": "agent"}, ()), (), None, HOSTNAME, (), ())

    def agent(self, node: str, **changes: Any) -> Pod:
        """Place the agent's pod on node."""
        return placed(api_pod("agent", labels={"app": "agent"}, controller=("DaemonSet", "agent"), **changes), node)

    def test_a_pod_goes_beside_the_daemonsets_pod_that_it_needs(self) -> None:
        """P needs the agent beside it: from m2, at $146, it goes to m1, at $73, when the agent runs there: $219."""
        machines = [machine("m1", hourly=0.1), machine("m2")]
        for nodes, expected in ((("m1", "m2"), 73), (("m2",), 146)):
            with self.subTest(nodes):
                pods = [placed(api_pod("p", affinity=(self.TERM,)), "m2"), *map(self.agent, nodes)]
                before = state([pool()], machines, pods)
                self.assertEqual((month(before), month(SpareMachines().apply(before))), (219, expected))

    def test_a_daemonsets_pod_keeps_a_pod_off_its_machine(self) -> None:
        """P keeps off the agent, the agent off p, or p spreads over machines with it: p stays on m2, at $146.

        The agent is on m1, at $73, and m3, which is closed, has none. P on m1 would be $146 + 73, and not 146 + 146.
        """
        machines = [machine("m1", hourly=0.1), machine("m2"), machine("m3", open=False)]
        off_p = replace(self.TERM, label_selector=LabelSelector({"app": "p"}, ()))
        cases: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {
            "p keeps off": ({"anti_affinity": (self.TERM,)}, {}),
            "the agent keeps off": ({}, {"anti_affinity": (off_p,)}),
            "spread": ({"labels": {"app": "agent"}, "spread": (spread(HOSTNAME, "agent"),)}, {}),
            "no rule": ({}, {}),
        }
        for name, (rules, own) in cases.items():
            with self.subTest(name):
                pods = [placed(api_pod("p", **{"labels": {"app": "p"}, **rules}), "m2"), self.agent("m1", **own)]
                before = state([pool()], machines, pods)
                expected = 219 if name == "no rule" else 292
                self.assertEqual((month(before), month(SpareMachines().apply(before))), (365, expected))


class StayingTest(unittest.TestCase):
    """A pod that finds no machine keeps its own, and the rest of the pool is packed again."""

    @staticmethod
    def zonal_pool() -> ClusterState:
        """Make m1 in zone 1 with d (2 cores, a disk of zone 1), and m2 (x, 2.4) and m3 (e, 0.4) in zone 2."""
        zones = {"m1": "zone-1", "m2": "zone-2", "m3": "zone-2"}
        pods = [
            placed(api_pod("d", 2000), "m1", volumes=(zonal("pv", "zone-1"),)),
            placed(api_pod("x", 2400), "m2"),
            placed(api_pod("e", 400), "m3"),
        ]
        machines = [machine(name, zone, attach={AZURE_DISK: 8}) for name, zone in zones.items()]
        return state([pool()], machines, pods)

    def test_the_pod_stays_and_the_rest_is_packed_again(self) -> None:
        """X goes first and opens m1; d finds 1.6 cores left there, and no other machine of zone 1.

        So d stays on m1, x opens m2, and e joins d: 2.4 of m1's 4 cores. m3 goes: $438 to $292.
        """
        after = SpareMachines().apply(self.zonal_pool())
        self.assertEqual((names(after), month(after)), (["m1", "m2"], 292))
        self.assertEqual(where(after), {"d": "m1", "x": "m2", "e": "m1"})

    def test_a_packing_that_takes_too_many_rounds_is_not_applied(self) -> None:
        """Two rounds where one is the most: the pool stays as it was, at $438."""
        today = self.zonal_pool()
        with mock.patch.object(packing, "ROUNDS", 1):
            self.assertEqual((SpareMachines().apply(today), month(today)), (today, 438))

    def test_a_pod_that_a_staying_pods_affinity_needs_stays_beside_it(self) -> None:
        """Q stays on m1 (1 core) and needs v (0.4) there, so y (2.8) doesn't fit m1's 2.6 left and keeps m2.

        W (0.4) joins m1: $438 to $292. Without q's affinity y joins q, and v and w go on m2, at the same $292.
        """
        near = AffinityTerm(LabelSelector({"app": "v"}, ()), (), None, HOSTNAME, (), ())
        for affinity, expected in (((near,), "m1"), ((), "m2")):
            with self.subTest(affinity):
                pods = [
                    placed(api_pod("q", 1000, controller=None, affinity=affinity), "m1", stays=NO_CONTROLLER),
                    placed(api_pod("v", 400, labels={"app": "v"}), "m1"),
                    placed(api_pod("y", 2800), "m2"),
                    placed(api_pod("w", 400), "m3"),
                ]
                after = SpareMachines().apply(state([pool()], [machine(f"m{n}") for n in (1, 2, 3)], pods))
                self.assertEqual((names(after), month(after), where(after)["v"]), (["m1", "m2"], 292, expected))

    def test_a_staying_pod_is_not_the_one_its_own_affinity_needs(self) -> None:
        """An earlier step moved x (2.5 cores), a db that keeps beside a db and off guard, beside d (1 core) on m1.

        D goes first and joins guard (3 cores) on m2, so x finds no machine and stays, and d with it: m1 has half a core
        left and m2 one, and p (1.2) keeps m3 at $438. Were d on m2, p would join x, at $292: nothing starts x there.
        """
        near = AffinityTerm(LabelSelector({"app": "db"}, ()), (), None, HOSTNAME, (), ())
        off = replace(near, label_selector=LabelSelector({"app": "guard"}, ()))
        x = placed(api_pod("x", 2500, labels={"app": "db"}, affinity=(near,), anti_affinity=(off,)), "gone")
        pods = [
            replace(x, node="m1"),
            placed(api_pod("d", 1000, labels={"app": "db"}), "m1"),
            placed(api_pod("guard", 3000, controller=None, labels={"app": "guard"}), "m2", stays=NO_CONTROLLER),
            placed(api_pod("p", 1200), "m3"),
        ]
        after = SpareMachines().apply(state([pool()], [machine(f"m{n}") for n in (1, 2, 3)], pods))
        self.assertEqual((month(after), where(after)), (438, {"x": "m1", "d": "m1", "guard": "m2", "p": "m3"}))

    def test_a_machine_the_last_pass_leaves_with_no_pod_goes(self) -> None:
        """Two of web's pods stay on m1 (zone 1), one on m2 (zone 2), which is full: $584 for the four machines.

        While m4 may open, zone 3 counts as one with none of them, so x, which spreads over zones from web, can't join
        m1 (2 - 0 is over the skew of 1) and opens m3 (1 - 0). With m4 gone the fewest is zone 2's one: m1 takes x
        (2 - 1), m3 is left with no pod, and it goes too: $292.
        """
        zones = {"m1": "zone-1", "m2": "zone-2", "m3": "zone-2", "m4": "zone-3"}
        pods = [
            placed(api_pod(f"web-{n}", cpu, labels={"app": "web"}, controller=None), node, stays=NO_CONTROLLER)
            for n, (node, cpu) in enumerate((("m1", 1000), ("m1", 1000), ("m2", 4000)))
        ]
        pods.append(placed(api_pod("x", 1000, spread=(spread(ZONE_LABEL),)), "m3"))
        today = state([pool()], [machine(name, zone) for name, zone in zones.items()], pods)
        after = SpareMachines().apply(today)
        self.assertEqual((month(today), names(after), month(after)), (584, ["m1", "m2"], 292))
        self.assertEqual(where(after)["x"], "m1")


class PoolsTest(unittest.TestCase):
    """Closed machines, and the System machine a cluster keeps."""

    def test_a_windows_pool_takes_no_pods_and_adds_nothing_to_cost_today(self) -> None:
        """The Windows pool has no price, so it counts in no total, keeps its machines and takes no Linux pod."""
        windows = pool("win")
        win_machines = [
            machine(name, pool=windows.id, labels={OS_LABEL: "windows"}, hourly=None, open=False)
            for name in ("w1", "w2")
        ]
        pods = [placed(api_pod("app-1"), "m1"), placed(api_pod("app-2"), "m2")]
        today = state([pool(), windows], [machine("m1"), machine("m2"), *win_machines], pods)
        after = SpareMachines().apply(today)
        self.assertEqual((month(today), month(after)), (292, 146))
        self.assertEqual(names(after), ["m1", "w1", "w2"])
        self.assertEqual(set(where(after).values()), {"m1"})

    def test_a_closed_machine_stays_beside_its_pools_open_ones(self) -> None:
        """m3, at $0.05, is closed: its pod stays on it, m1 takes m2's pod and not m3's: $329 to $183."""
        machines = [machine("m1"), machine("m2"), machine("m3", hourly=0.05, open=False)]
        pods = [placed(api_pod(f"app-{n}", 1000), f"m{n}") for n in (1, 2, 3)]
        today = state([pool()], machines, pods)
        after = SpareMachines().apply(today)
        self.assertEqual((month(today), month(after)), (329, 183))
        self.assertEqual(where(after), {"app-1": "m1", "app-2": "m1", "app-3": "m3"})

    def test_a_machine_that_is_charged_for_all_the_same_stays_and_takes_the_pods(self) -> None:
        """M3, the dearest, is on reserved capacity or a dedicated host: m1 and m2, $146 each, go, and not its $292."""
        pods = [placed(api_pod(f"app-{n}", 1000), f"m{n}") for n in (1, 2, 3)]
        for hold, left in ((Hold.RESERVATION, ["m3"]), (Hold.HOST, ["m3"]), (Hold.UNKNOWN, ["m1"]), (None, ["m1"])):
            with self.subTest(hold):
                today = state([pool()], [machine("m1"), machine("m2"), machine("m3", hourly=0.4, hold=hold)], pods)
                for after in (SpareMachines().apply(today), OneBigPool(today.machines).apply(today)):
                    self.assertEqual(names(after), left)
                    self.assertEqual(set(where(after).values()), set(left))
        empty = [machine(f"m{n}", hold=Hold.RESERVATION) for n in (1, 2)]
        self.assertEqual(names(SpareMachines().apply(state([pool()], empty, []))), ["m1", "m2"])

    def test_a_pod_of_another_pool_counts_in_affinity(self) -> None:
        """W needs cache in its zone, where another pool's m1 has it, so w may join y on q2, and q1 goes: $365 to $219.

        Were cache's pod not counted, w would find no machine, and y would join it on q1, at $146 rather than $73.
        """
        near = AffinityTerm(LabelSelector({"app": "cache"}, ()), (), None, ZONE_LABEL, (), ())
        other = pool("other")
        machines = [machine("m1"), machine("q1", pool=other.id), machine("q2", pool=other.id, hourly=0.1)]
        pods = [
            placed(api_pod("cache", 1000, labels={"app": "cache"}), "m1"),
            placed(api_pod("w", 1000, affinity=(near,)), "q1", other.id),
            placed(api_pod("y", 1000), "q2", other.id),
        ]
        today = state([pool(), other], machines, pods)
        after = SpareMachines().apply(today)
        self.assertEqual((month(today), month(after), where(after)["w"]), (365, 219, "q2"))

    def test_a_system_pool_keeps_one_machine_and_a_user_pool_reaches_none(self) -> None:
        """Pools with only machine overhead on them: the system pool keeps one machine, the user pool none."""
        system, user = pool("system"), pool("user")
        daemons = [
            placed(api_pod(f"agent-{node}", controller=("DaemonSet", "agent")), node, pool=pool_id)
            for node, pool_id in (("s1", system.id), ("s2", system.id), ("u1", user.id), ("u2", user.id))
        ]
        machines = [
            machine("s1", pool=system.id, system=True),
            machine("s2", pool=system.id, system=True),
            machine("u1", pool=user.id),
            machine("u2", pool=user.id),
        ]
        after = SpareMachines().apply(state([system, user], machines, daemons))
        self.assertEqual(names(after), ["s1"])


def big_pool(today: ClusterState) -> ClusterState:
    """Pack a cluster as one big pool."""
    return OneBigPool(today.machines).apply(today)


def on(name: str, node: Machine, source_changes: Dict[str, Any], **changes: Any) -> Pod:
    """Place a pod of 1 core and 1 GiB called name on node, its pod spec and placement changed."""
    return placed(api_pod(name, 1000, GIB, **source_changes), node.name, node.pool, **changes)


# Pools at $0.10 and $0.20 an hour.
CHEAP = pool("p")
DEAR = pool("q")


class OneBigPoolTest(unittest.TestCase):
    """Every open machine packed together: the figures worked out by hand."""

    def test_two_pools_go_from_394_to_263(self) -> None:
        """At $0.18 an hour: p1 and p2 hold 3 and 2 pods of 1 core, q1 3. Two machines hold the eight: $394 to $263."""
        p, q = pool("p"), pool("q")
        layout = {"p1": (p, 3), "p2": (p, 2), "q1": (q, 3)}
        pods = [
            placed(api_pod(f"{name}-{index}", 1000, 2 * GIB), name, each.id)
            for name, (each, number) in layout.items()
            for index in range(number)
        ]
        machines = [machine(name, pool=each.id, hourly=0.18) for name, (each, _) in layout.items()]
        before = state([p, q], machines, pods)
        after, results = Pipeline([OneBigPool(before.machines)]).run(before)
        figures = [(each.name, each.row, each.assumption, each.before, each.after) for each in results]
        self.assertEqual(figures, [("One big pool", SHARED_ROW, SHARED_ASSUMPTION, 394, 263)])
        self.assertEqual((names(after), {pod.pool for pod in after.pods}), (["p1", "p2"], {"node pool p"}))
        self.assertEqual(
            SHARED_ASSUMPTION, "an app may run in any pool: a selector or a taint that names a pool ties no app to it"
        )

    @staticmethod
    def worked_pools() -> ClusterState:
        """Make pools a and b, of 7 pods of 0.5 cores on a2 and 4 of 1.1 on b1.

        a1 is $73, a2 (8 cores) $219, and b1 (8 cores) $365.
        """
        a, b = pool("a"), pool("b")
        eight = {"cpu": 8000, "memory": 32 * GIB, "pods": 110}
        machines = [
            machine("a1", pool=a.id, hourly=0.1),
            machine("a2", pool=a.id, hourly=0.3, allocatable=eight),
            machine("b1", pool=b.id, hourly=0.5, allocatable=eight),
        ]
        pods = [placed(api_pod(f"a-{n}", 500), "a2", a.id) for n in range(7)]
        pods += [placed(api_pod(f"b-{n}", 1100), "b1", b.id) for n in range(4)]
        return state([a, b], machines, pods)

    def test_a_machine_an_earlier_step_removed_may_come_back(self) -> None:
        """Spare machines packs a's 3.5 cores on a1 ($64 a share) rather than a2 ($96), so a2 goes: $657 to $438.

        All 7.9 cores: a1 ($144 a share) takes three of 1.1 and one of 0.5, a2 ($216) the other 4.1 cores, and b1 ($360)
        goes: $292. Without today's machines, a1 and b1 hold all of it and a1 alone doesn't: $438.
        """
        today = self.worked_pools()
        for machines, expected in ((today.machines, 292), ((), 438)):
            with self.subTest(machines):
                after, results = Pipeline([SpareMachines(), OneBigPool(machines)]).run(today)
                self.assertEqual([(each.before, each.after) for each in results], [(657, 438), (438, expected)])
                self.assertEqual(names(after), ["a1", "a2"] if machines else ["a1", "b1"])

    def test_a_pod_that_an_earlier_step_moved_must_still_be_spread_as_it_must(self) -> None:
        """M keeps q (1.8 cores), which needs web-1 and web-2 (1 each) there; k ($365) has web-3 (1) and big (3): $511.

        S (2 cores, $73) and t ($146), which an earlier step removed, hold web-3 and big: $365. Web, spread over
        machines, would be two on m, one on s and none on t. Web-2 may be there only when m is its node of today.
        """
        near = AffinityTerm(LabelSelector({"app": "web"}, ()), (), LabelSelector({"team": "one"}, ()), HOSTNAME, (), ())
        machines = [machine("m"), machine("k", hourly=0.5, allocatable={"cpu": 8000, "memory": 32 * GIB, "pods": 110})]
        removed = [machine("s", hourly=0.1, allocatable={"cpu": 2000, "memory": 8 * GIB, "pods": 110}), machine("t")]
        for today, expected in (("old", 511), ("m", 365)):
            with self.subTest(today):
                q = placed(api_pod("q", 1800, affinity=(near,)), "m", stays=NAMESPACES_BY_LABEL)
                webs = [web(name, node, cpu=1000) for name, node in (("web-1", "m"), ("web-2", today), ("web-3", "k"))]
                webs[1] = replace(webs[1], node="m")
                big = placed(api_pod("big", 3000), "k")
                before = state([pool()], machines, [q, *webs, big])
                after = OneBigPool([*machines, *removed]).apply(before)
                self.assertEqual((month(before), month(after)), (511, expected))

    def test_a_packing_that_would_cost_more_is_not_applied(self) -> None:
        """Three pods of 2.5 cores on one machine of 8 at $161: three of 4 cores at $73, $137 a share, would cost $219.

        The large one costs $151 a share.
        """
        small, large = pool("small"), pool("large")
        removed = [machine(f"s{n}", pool=small.id, hourly=0.1) for n in (1, 2, 3)]
        room = {"cpu": 8000, "memory": 32 * GIB, "pods": 110}
        pods = [placed(api_pod(f"l-{n}", 2500, GIB), "l1", large.id) for n in range(3)]
        before = state([small, large], [machine("l1", pool=large.id, hourly=0.22, allocatable=room)], pods)
        self.assertEqual((month(before), OneBigPool(removed).apply(before)), (161, before))

    def test_a_cost_that_has_no_price_may_not_grow(self) -> None:
        """Three pods of 2.5 cores on one machine of 8 at $365: three of 4 cores at $73 cost $219, and are taken.

        Not with a disk each that the run can't price, three against one, nor with a fee on 12 vCPUs against 8. Three
        disks and 6 vCPUs against three and 8 may be, and against two and 8 not.
        """
        small, large = pool("small"), pool("large")
        room = {"cpu": 8000, "memory": 32 * GIB, "pods": 110}
        pods = [placed(api_pod(f"l-{n}", 2500, GIB), "l1", large.id) for n in range(3)]
        cases = [
            ((0, 0), (0, 0), 219),
            ((1, 0), (1, 0), 365),
            ((0, 4), (0, 8), 365),
            ((1, 2), (3, 8), 219),
            ((1, 2), (2, 8), 365),
        ]
        for each, today, expected in cases:
            with self.subTest(each=each, today=today):
                removed = [machine(f"s{n}", pool=small.id, rate=Rate(0.1, uncounted=each)) for n in (1, 2, 3)]
                one = machine("l1", pool=large.id, rate=Rate(0.5, uncounted=today), allocatable=room)
                before = state([small, large], [one], pods)
                self.assertEqual((month(before), month(OneBigPool(removed).apply(before))), (365, expected))

    def test_a_machine_on_spot_takes_pods_into_its_room(self) -> None:
        """The spot machine (1 of 4 cores in use) takes two of the four pods of 1.5 cores: $29 + 2 x $146 to $175."""
        spot, regular = pool("spot"), pool("regular")
        s1 = machine("s1", pool=spot.id, hourly=0.04, capacity=Capacity.SPOT)
        pods = [placed(api_pod("s-1", 1000, GIB), "s1", spot.id)]
        pods += [placed(api_pod(f"r-{n}", 1500, GIB), f"r{1 + n // 2}", regular.id) for n in range(4)]
        machines = [s1, machine("r1", pool=regular.id), machine("r2", pool=regular.id)]
        before = state([spot, regular], machines, pods)
        after = big_pool(before)
        self.assertEqual((month(before), month(after), names(after)), (321, 175, ["r1", "s1"]))

    def test_a_closed_machine_takes_no_part(self) -> None:
        """The unpriced pool's machine has room, but takes neither of the priced pool's pods, and keeps its own."""
        unpriced, priced = pool("unpriced"), pool("priced")
        u1 = machine("u1", pool=unpriced.id, hourly=None, open=False)
        p1, p2 = machine("p1", pool=priced.id), machine("p2", pool=priced.id)
        before = state([unpriced, priced], [u1, p1, p2], [on("u-1", u1, {}), on("p-1", p1, {}), on("p-2", p2, {})])
        after = big_pool(before)
        self.assertEqual((month(before), month(after)), (292, 146))
        self.assertEqual((where(after), names(after)), ({"u-1": "u1", "p-1": "p1", "p-2": "p1"}, ["p1", "u1"]))


class SystemMachineTest(unittest.TestCase):
    """An AKS cluster with machines in System pools keeps one of them, which opens first."""

    @staticmethod
    def two_and_one(*more: int) -> ClusterState:
        """Make a System pool of two at $146 and a user machine of 8 cores at $73, a 1-core pod on each, and more."""
        system, user = pool("system"), pool("user")
        u1 = machine("u1", pool=user.id, hourly=0.1, allocatable={"cpu": 8000, "memory": 32 * GIB, "pods": 110})
        machines = [machine(name, pool=system.id, system=True) for name in ("s1", "s2")] + [u1]
        pods = [placed(api_pod(f"{each.name}-pod", 1000, GIB), each.name, each.pool) for each in machines]
        pods += [placed(api_pod(f"more-{cpu}", cpu), "u1", user.id) for cpu in more]
        return state([system, user], machines, pods)

    def test_the_kept_system_machine_takes_the_pods(self) -> None:
        """Spare machines packs the System pool on s1: $365 to $219. Then s1 holds all three, 3 of 4 cores: $146."""
        today = self.two_and_one()
        after, results = Pipeline([SpareMachines(), OneBigPool(today.machines)]).run(today)
        self.assertEqual([(each.before, each.after) for each in results], [(365, 219), (219, 146)])
        self.assertEqual(set(where(after).values()), {"s1"})

    def test_a_pod_the_system_machine_cannot_hold_keeps_the_user_machine(self) -> None:
        """With a pod of 5 cores on u1 as well: s1 opens first for the System rule, and u1 holds the 5 cores: $219."""
        today = self.two_and_one(5000)
        after, results = Pipeline([SpareMachines(), OneBigPool(today.machines)]).run(today)
        self.assertEqual([(each.before, each.after) for each in results], [(365, 219), (219, 219)])
        self.assertEqual(names(after), ["s1", "u1"])

    def test_two_system_pools_keep_one_machine_of_the_two(self) -> None:
        """One System machine in each of two pools, at $146 and $73, and a pod of 1 core on each: $219 to $73.

        The cheaper one opens first, and holds both.
        """
        pools = [pool("a"), pool("b")]
        machines = [
            machine(f"s{n}", pool=each.id, hourly=hourly, system=True)
            for n, (each, hourly) in enumerate(zip(pools, (0.2, 0.1)))
        ]
        pods = [placed(api_pod(f"{each.name}-pod", 1000), each.name, each.pool) for each in machines]
        after = big_pool(state(pools, machines, pods))
        self.assertEqual((names(after), month(after)), (["s1"], 73))

    def test_a_system_machine_that_stays_is_the_one_kept(self) -> None:
        """With s1 closed, or kept by a bare pod of 4 cores, no other System machine is kept: u1 takes s2's pod.

        At $146 and $73 for s1 and s2, $219 together, and $36.50 for u1: $256 to $146 + $37.
        """
        system, user = pool("system"), pool("user")
        for closed in (True, False):
            with self.subTest(closed):
                s1 = machine("s1", pool=system.id, system=True, open=not closed)
                s2 = machine("s2", pool=system.id, system=True, hourly=0.1)
                u1 = machine("u1", pool=user.id, hourly=0.05)
                pods = [
                    placed(api_pod("bare", 4000, controller=None), "s1", system.id, stays=NO_CONTROLLER),
                    placed(api_pod("s2-pod", 1000), "s2", system.id),
                    placed(api_pod("u1-pod", 1000), "u1", user.id),
                ]
                before = state([system, user], [s1, s2, u1], pods)
                after = big_pool(before)
                self.assertEqual((month(before), month(after), names(after)), (256, 183, ["s1", "u1"]))

    def test_a_pool_whose_system_machine_goes_shows_0(self) -> None:
        """The System machine opens first and takes the four pods of three pools, so the others go: $511 to $146."""
        system, user, cheap = pool("system"), pool("user"), pool("cheap")
        machines = [
            machine("s1", pool=system.id, system=True),
            machine("s2", pool=system.id, system=True),
            machine("u1", pool=user.id),
            machine("c1", pool=cheap.id, hourly=0.1),
        ]
        pods = [placed(api_pod(f"{each.name}-pod", 1000, GIB), each.name, each.pool) for each in machines]
        before = state([system, user, cheap], machines, pods)
        after = big_pool(before)
        self.assertEqual((month(before), month(after), set(where(after).values())), (511, 146, {"s1"}))
        lines = [(each.pool, each.today, each.after) for each in line_results(before, after)]
        self.assertEqual(lines, [("system", 2, 1), ("user", 1, 0), ("cheap", 1, 0)])

    def test_spread_counts_the_kept_system_machine(self) -> None:
        """Two of web, spread over machines, join on the System machine, which stays alone: $438 to $146.

        When a taint keeps web off it, it is still a machine with none, so u1 can't hold both (1 + 1 - 0): $438 stays.
        """
        system, user = pool("system"), pool("user")
        for taints, expected in (((), 146), ((taint("node.kubernetes.io/unschedulable"),), 438)):
            with self.subTest(taints):
                machines = [machine("s1", pool=system.id, system=True, taints=taints)]
                machines += [machine(name, pool=user.id) for name in ("u1", "u2")]
                pods = [replace(web(f"web-{n}", f"u{n}"), pool=user.id) for n in (1, 2)]
                before = state([system, user], machines, pods)
                self.assertEqual((month(before), month(big_pool(before))), (438, expected))


class BlockedMoveTest(unittest.TestCase):
    """What one big pool can't do: the pod stays on its machine, and so does the machine."""

    def test_with_nothing_in_the_way_the_pod_joins_the_cheaper_machine(self) -> None:
        """q-1 fits beside p-1, so q's machine goes: $219 a month to $73."""
        p1, q1 = machine("p1", pool=CHEAP.id, hourly=0.1), machine("q1", pool=DEAR.id)
        before = state([CHEAP, DEAR], [p1, q1], [on("p-1", p1, {}), on("q-1", q1, {})])
        after = big_pool(before)
        self.assertEqual((month(before), month(after)), (219, 73))
        self.assertEqual(where(after), {"p-1": "p1", "q-1": "p1"})

    def test_a_selector_a_taint_a_zone_bound_volume_and_another_platform_each_keep_the_pod(self) -> None:
        """Each of five rules keeps q-1 and q's machine where they are.

        q-1 selects a label only q's machine has; p's machine has a taint q-1 doesn't tolerate; q-1's volume is bound to
        zone 2, where p has no machine; p runs arm64 and q-1 amd64; or p runs another build of Windows than q-1 does.
        """
        zone_2 = NodeSelectorTerm((Requirement(ZONE_LABEL, "In", ("zone-2",)),), ())
        volume = PersistentVolume("pv-q", AZURE_DISK, None, (zone_2,), False, "")
        dedicated = taint("dedicated", value="p")
        tolerates = (Toleration("dedicated", "Equal", "p", "NoSchedule"),)
        p1, q1 = machine("p1", pool=CHEAP.id, hourly=0.1), machine("q1", pool=DEAR.id)
        team, tainted = replace(q1, labels={**q1.labels, "team": "q"}), replace(p1, taints=(dedicated,))
        zoned = machine("q1", "zone-2", DEAR.id, attach={AZURE_DISK: 8})
        with_driver, arm = replace(p1, attach=zoned.attach), replace(p1, labels={**p1.labels, ARCH_LABEL: "arm64"})
        built = replace(p1, labels={**p1.labels, BUILD_LABEL: "10.0.20348"})
        cases = {
            "selector": (p1, team, on("p-1", p1, {}), on("q-1", team, {"node_selector": {"team": "q"}})),
            "taint": (tainted, q1, on("p-1", tainted, {"tolerations": tolerates}), on("q-1", q1, {})),
            "zone-bound volume": (with_driver, zoned, on("p-1", p1, {}), on("q-1", zoned, {}, volumes=(volume,))),
            "architecture": (arm, q1, on("p-1", arm, {}, archs=frozenset({"arm64"})), on("q-1", q1, {})),
            "build": (built, q1, on("p-1", built, {}, build="10.0.20348"), on("q-1", q1, {})),
        }
        for name, (p_machine, q_machine, p_pod, q_pod) in cases.items():
            with self.subTest(name):
                before = state([CHEAP, DEAR], [p_machine, q_machine], [p_pod, q_pod])
                self.assertEqual(where(big_pool(before))["q-1"], "q1")

    def test_a_pod_that_stays_takes_its_room(self) -> None:
        """P-1 has no controller, so it stays on p1. With 3 cores it leaves q-1 (2) no room: $219 stays. With 2: $73."""
        p1, q1 = machine("p1", pool=CHEAP.id, hourly=0.1), machine("q1", pool=DEAR.id)
        for cpu, expected in ((3000, 219), (2000, 73)):
            with self.subTest(cpu):
                bare = placed(api_pod("p-1", cpu, controller=None), "p1", CHEAP.id, stays=NO_CONTROLLER)
                before = state([CHEAP, DEAR], [p1, q1], [bare, placed(api_pod("q-1", 2000), "q1", DEAR.id)])
                self.assertEqual((month(before), month(big_pool(before))), (219, expected))

    def test_a_driver_only_one_pools_machine_has_keeps_it(self) -> None:
        """Q-1's volume needs a driver that only q1 has: $219 goes to q1's $146, or p1's $73 when p1 has it too."""
        for attach, expected in (({}, 146), ({AZURE_DISK: 8}, 73)):
            with self.subTest(attach):
                p1 = machine("p1", pool=CHEAP.id, hourly=0.1, attach=attach)
                q1 = machine("q1", pool=DEAR.id, attach={AZURE_DISK: 8})
                q_pod = placed(api_pod("q-1", 2000), "q1", DEAR.id, volumes=(disk("pv-q"),))
                before = state([CHEAP, DEAR], [p1, q1], [on("p-1", p1, {}), q_pod])
                self.assertEqual((month(before), month(big_pool(before))), (219, expected))

    def test_a_premium_disk_moves_only_to_a_machine_that_takes_premium_disks(self) -> None:
        """q-1's Premium SSD keeps it off p's size, which takes none, so p-1 joins it, $146; else both on p1, $73."""
        volume = disk("pv-q", "Premium_LRS")
        for gives, expected in ((frozenset(), 146), (frozenset({PREMIUM}), 73)):
            with self.subTest(gives):
                p1 = machine("p1", pool=CHEAP.id, hourly=0.1, attach={AZURE_DISK: 8}, gives=gives)
                q1 = machine("q1", pool=DEAR.id, attach={AZURE_DISK: 8}, gives=frozenset({PREMIUM}))
                q_pod = placed(api_pod("q-1", 2000), "q1", DEAR.id, volumes=(volume,))
                before = state([CHEAP, DEAR], [p1, q1], [on("p-1", p1, {}), q_pod])
                self.assertEqual((month(before), month(big_pool(before))), (219, expected))

    def test_a_pod_that_selects_a_type_label_moves_only_to_that_type(self) -> None:
        """q-1 selects D, so r's D machine at $0.15 holds all three, $110, and not p's E at $0.10, $73."""
        r = pool("r")
        other = "Standard_E4s_v5"
        p1 = machine("p1", pool=CHEAP.id, labels={TYPE_LABEL: other}, hourly=0.1, machine_type=other)
        q1 = machine("q1", pool=DEAR.id, labels={TYPE_LABEL: TYPE})
        r1 = machine("r1", pool=r.id, labels={TYPE_LABEL: TYPE}, hourly=0.15)
        pods = [on("p-1", p1, {}), on("q-1", q1, {"node_selector": {TYPE_LABEL: TYPE}}), on("r-1", r1, {})]
        before = state([CHEAP, DEAR, r], [p1, q1, r1], pods)
        after = big_pool(before)
        self.assertEqual((month(before), month(after)), (329, 110))
        self.assertEqual(where(after), {"p-1": "r1", "q-1": "r1", "r-1": "r1"})


class StepThatAddsMachines:
    """A step that adds a machine to the first pool, so it would cost more."""

    name = "Adds a machine"
    row = "test"
    assumption = ""
    todo = DIRECT

    def apply(self, before: ClusterState) -> ClusterState:
        """Add one more machine like the first."""
        extra = replace(before.machines[0], name="extra")
        return replace(before, machines=(*before.machines, extra))


class PipelineTest(unittest.TestCase):
    """The steps run in order, each on what the one before left."""

    def test_a_step_that_would_cost_more_is_not_applied(self) -> None:
        """A step whose state costs more than the one before it leaves the state as it was, and saves $0."""
        today = worked_figure()
        after, steps = Pipeline([StepThatAddsMachines()]).run(today)
        self.assertEqual((after, steps), (today, (StepResult("Adds a machine", "test", "", DIRECT, 730, 730),)))

    def test_a_workload_whose_raise_a_machine_has_no_room_for_is_packed_at_todays_requests(self) -> None:
        """Every pod peaks at 3000m, so would ask 3900m: three on m1 ask 11,700m of its 4000m, so all keep 100m.

        At today's requests the four pods fit m1, so m2 goes: $146 a month.
        """
        pods = [placed(api_pod(f"app-{n}"), "m1") for n in range(1, 4)] + [placed(api_pod("app-4"), "m2")]
        today = state([pool()], [machine("m1"), machine("m2")], pods)
        after, steps = Pipeline([SmallerPods(peaks(today.pods, 3000, 100 * MEBIBYTE), ()), SpareMachines()]).run(today)
        self.assertEqual(names(after), ["m1"])
        self.assertEqual([step.saving for step in steps], [0, 146])
        self.assertEqual([pod.request for pod in after.pods], [pod.request for pod in today.pods])
        self.assertTrue(all(pod.held and not pod.raised for pod in after.pods))

    def test_the_steps_add_up_and_none_is_negative(self) -> None:
        """Each step starts where the one before ended, so the savings add up to today's cost less the cost after."""
        today = worked_figure()
        after, steps = Pipeline(
            [SmallerPods(peaks(today.pods, 700, 1000 * MEBIBYTE), ()), StepThatAddsMachines(), SpareMachines()]
        ).run(today)
        self.assertEqual(steps[0].before, month(today))
        self.assertEqual([step.before for step in steps[1:]], [step.after for step in steps[:-1]])
        self.assertEqual(sum(step.saving for step in steps), month(today) - month(after))
        self.assertTrue(all(step.saving >= 0 for step in steps))
