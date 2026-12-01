"""One big pool: what ties a pod to its pool goes, and what a machine is itself holds."""

import unittest
from typing import Dict, Mapping, Optional, Sequence, Tuple

from tests.unit.fleet import GIB, TYPE, api_pod, machine, placed, pool, state, taint
from tests.unit.test_cheaper_types import kind
from zoorik.kubectl.objects import AffinityTerm, LabelSelector, NodeSelectorTerm, Requirement, SpreadConstraint, Taint
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubernetes.catalogue import MachineType
from zoorik.kubernetes.collect import AGENT_POOL_LABEL, LONE_NODE, NODE_GROUP, NODE_POOL, TYPE_LABEL
from zoorik.kubernetes.model import ClusterState, Machine
from zoorik.kubernetes.one_pool import closed, one_pool, platforms
from zoorik.kubernetes.placement import OS_LABEL, ZONE_LABEL
from zoorik.kubernetes.steps import month
from zoorik.kubernetes.steps.packed import OneBigPool

NVIDIA = "nvidia.com/gpu"


def packed(today: ClusterState, types: Optional[Mapping[str, MachineType]] = None) -> Tuple[int, int, Dict[str, str]]:
    """Pack today as one big pool: its cost before and after, and each pod's machine by pod name."""
    joined = one_pool(today, {} if types is None else types)
    after = OneBigPool(joined.machines).apply(joined)
    return month(today), month(after), {pod.source.name: pod.node for pod in after.pods}


def two(first: Machine, second: Machine, pods: Sequence[ApiPod], kinds: str = "node pool") -> ClusterState:
    """Make a cluster of two pools, a and b, with one machine and one pod each."""
    machines = [first, second]
    pools = [pool(name, kinds) for name in "ab"]
    return state(pools, machines, [placed(pod, each.name, each.pool) for pod, each in zip(pods, machines)])


def in_pools(
    labels: Sequence[Mapping[str, str]] = ({}, {}),
    taints: Sequence[Tuple[Taint, ...]] = ((), ()),
    hourly: Sequence[float] = (0.2, 0.2),
    kinds: str = "node pool",
) -> Tuple[Machine, Machine]:
    """Make machines m1, of pool a, and m2, of pool b, with their labels, taints and prices."""
    made = [
        machine(f"m{n + 1}", pool=f"{kinds} {name}", labels=labels[n], hourly=hourly[n], taints=taints[n])
        for n, name in enumerate("ab")
    ]
    return made[0], made[1]


def terms(*requirements: Requirement) -> Tuple[NodeSelectorTerm, ...]:
    """Make one node affinity term of each requirement."""
    return tuple(NodeSelectorTerm((each,), ()) for each in requirements)


class PoolsTest(unittest.TestCase):
    """A selector, an affinity or a taint that only names a pool ties no pod to it."""

    def test_a_pools_name_a_pools_label_and_a_pools_taint_tie_no_pod(self) -> None:
        """Two machines at $0.20 in two pools, a pod of 1 core on each that its pool ties there: $292 to $146.

        The pool's name, a label that all its machines carry and only they do, and a taint all of them carry are tried.
        """
        named = ({"agentpool": "a"}, {"agentpool": "b"})
        teams = ({"team": "a"}, {"team": "b"})
        tainted = ((taint("only", value="a"),), (taint("only", value="b"),))
        cases = {
            "name": two(*in_pools(named), [api_pod(each, 1000, node_selector={"agentpool": each}) for each in "ab"]),
            "label": two(*in_pools(teams), [api_pod(each, 1000, node_selector={"team": each}) for each in "ab"]),
            "affinity": two(
                *in_pools(teams),
                [api_pod(each, 1000, node_affinity=terms(Requirement("team", "In", (each,)))) for each in "ab"],
            ),
            "taint": two(*in_pools(taints=tainted), [api_pod(each, 1000) for each in "ab"]),
        }
        for name, today in cases.items():
            with self.subTest(name):
                self.assertEqual(packed(today), (292, 146, {"a": "m1", "b": "m1"}))

    def test_karpenters_own_pods_stay_off_its_machines(self) -> None:
        """Karpenter (2 cores) needs a machine of no NodePool: app (1) joins it on m1, and m2, at $73, goes: $146.

        Were it free, both would go on m2.
        """
        machines = in_pools(({"eks.amazonaws.com/nodegroup": "a"}, {"karpenter.sh/nodepool": "b"}), hourly=(0.2, 0.1))
        outside = terms(Requirement("karpenter.sh/nodepool", "DoesNotExist", ()))
        today = two(*machines, [api_pod("karpenter", 2000, node_affinity=outside), api_pod("app", 1000)])
        self.assertEqual(packed(today), (219, 146, {"karpenter": "m1", "app": "m1"}))

    def test_a_machine_type_label_holds(self) -> None:
        """Each pod selects the type of its machine, which is another type: $292 stays."""
        types = ({TYPE_LABEL: "L"}, {TYPE_LABEL: "M"})
        pods = [api_pod(name, 1000, node_selector={TYPE_LABEL: kinds}) for name, kinds in (("a", "L"), ("b", "M"))]
        self.assertEqual(packed(two(*in_pools(types), pods)), (292, 292, {"a": "m1", "b": "m2"}))

    def test_a_label_that_only_some_of_a_pools_machines_carry_holds(self) -> None:
        """Only m1, at $146, has disktype, which d (1 core) selects: x (1 core) joins it and m2, at $73, goes: $146.

        With x at 3.5 cores, 4.5 don't fit m1, so both stay: $219. Were d free, both pods would go on m2, or x alone.
        Two nodes of no pool are the same: they count as one pool, whose machines don't all carry the label.
        """
        for cpu, expected in ((1000, (219, 146, {"d": "m1", "x": "m1"})), (3500, (219, 219, {"d": "m1", "x": "m2"}))):
            with self.subTest(cpu):
                source = [api_pod("d", 1000, node_selector={"disktype": "nvme"}), api_pod("x", cpu)]
                m1, m2 = machine("m1", labels={"disktype": "nvme"}), machine("m2", hourly=0.1)
                today = state([pool()], [m1, m2], [placed(pod, each.name) for pod, each in zip(source, (m1, m2))])
                self.assertEqual(packed(today), expected)
                lone = in_pools(({"disktype": "nvme"}, {}), hourly=(0.2, 0.1), kinds=LONE_NODE)
                self.assertEqual(packed(two(*lone, source, LONE_NODE)), expected)

    def test_a_label_that_one_pool_shares_and_another_only_in_part_holds(self) -> None:
        """Pool a's m1 and one of b's two machines have fast, which d (2 cores) selects: it can't join x on m2, at $73.

        So x (1 core) joins d on m1, and the other two go: $146 + $73 + $146 to $146.
        """
        fast = {"fast": "true"}
        m1, m2 = in_pools((fast, {}), hourly=(0.2, 0.1))
        m3 = machine("m3", pool=m2.pool, labels=fast)
        pods = [
            placed(api_pod("d", 2000, node_selector=fast), "m1", m1.pool),
            placed(api_pod("x", 1000), "m2", m2.pool),
        ]
        today = state([pool("a"), pool("b")], [m1, m2, m3], pods)
        self.assertEqual(packed(today), (365, 146, {"d": "m1", "x": "m1"}))

    def test_an_affinity_term_loses_its_pools_and_a_term_with_nothing_else_is_met_everywhere(self) -> None:
        """B on m2 (zone 2) joins a on m1 (zone 1, at $73) unless a term left keeps it: a joins b then, at $146."""
        labels = [{"team": name, ZONE_LABEL: f"zone-{n}"} for n, name in ((1, "a"), (2, "b"))]
        team, zone = Requirement("team", "In", ("b",)), Requirement(ZONE_LABEL, "In", ("zone-2",))
        nothing = NodeSelectorTerm((), ())
        cases = {
            "the team or the zone": (terms(team, zone), 73),
            "the team and the zone": ((NodeSelectorTerm((team, zone), ()),), 146),
            "the zone": (terms(zone), 146),
            "the team or no machine": ((*terms(team), nothing), 73),
            "no machine": ((nothing,), 146),
            "the team on that node": (
                (NodeSelectorTerm((team,), (Requirement("metadata.name", "In", ("m2",)),)),),
                146,
            ),
        }
        for name, (affinity, expected) in cases.items():
            with self.subTest(name):
                pods = [api_pod("a", 1000), api_pod("b", 2000, node_affinity=affinity)]
                before, after, _ = packed(two(*in_pools(labels, hourly=(0.1, 0.2)), pods))
                self.assertEqual((before, after), (219, expected))

    def test_a_label_no_machine_carries_holds(self) -> None:
        """B selects a label its machine has lost since, so no machine takes it, and it stays: a joins it, $146."""
        pods = [api_pod("a", 1000), api_pod("b", 1000, node_selector={"team": "gone"})]
        self.assertEqual(packed(two(*in_pools(hourly=(0.1, 0.2)), pods)), (219, 146, {"a": "m2", "b": "m2"}))

    def test_a_pools_label_by_notin_or_exists_is_a_pools_too(self) -> None:
        """Team NotIn (a) holds for b's machine and not a's, and owner Exists for b's alone: b joins a on m1, at $73.

        So it does where a's machine alone has a label that b must run without.
        """
        labels = ({"team": "a", "only": "a"}, {"team": "b", "owner": "b"})
        without = Requirement("only", "DoesNotExist", ())
        for requirement in (Requirement("team", "NotIn", ("a",)), Requirement("owner", "Exists", ()), without):
            with self.subTest(requirement.operator):
                pods = [api_pod("a", 1000), api_pod("b", 1000, node_affinity=terms(requirement))]
                today = two(*in_pools(labels, hourly=(0.1, 0.2)), pods)
                self.assertEqual(packed(today), (219, 73, {"a": "m1", "b": "m1"}))

    def test_a_pod_reads_the_labels_its_own_rules_name(self) -> None:
        """Its selector's, its node affinity's, and the topology keys it must spread, join or keep apart by.

        Its pool's name is not its own, nor is a spread that isn't required.
        """
        selector = LabelSelector({"app": "web"}, ())

        def spread(key: str, when: str) -> SpreadConstraint:
            return SpreadConstraint(1, key, when, selector, None, None, None, ())

        def near(key: str) -> AffinityTerm:
            return AffinityTerm(selector, (), None, key, (), ())

        in_zone = Requirement(ZONE_LABEL, "In", ("zone-1",))
        source = api_pod(
            "p",
            node_selector={AGENT_POOL_LABEL: "a", "disktype": "fast"},
            node_affinity=(NodeSelectorTerm((in_zone, Requirement(AGENT_POOL_LABEL, "Exists", ())), ()),),
            spread=(spread("rack", "DoNotSchedule"), spread("row", "ScheduleAnyway")),
            affinity=(near("room"),),
            anti_affinity=(near("shelf"),),
        )
        m1 = machine("m1", labels={AGENT_POOL_LABEL: "a"})
        [pod] = one_pool(state([pool()], [m1], [placed(source, "m1")]), {}).pods
        self.assertEqual(pod.reads, {"disktype", ZONE_LABEL, "rack", "room", "shelf"})
        [pod] = one_pool(state([pool()], [machine("m1")], [placed(source, "m1")]), {}).pods
        self.assertEqual(pod.reads, {AGENT_POOL_LABEL, "disktype", ZONE_LABEL, "rack", "room", "shelf"})


class TaintsTest(unittest.TestCase):
    """The taints that hold: the platform's, the cluster autoscaler's, and those of only some of a pool's machines."""

    def test_a_taint_of_the_platform_or_of_the_cluster_autoscaler_holds(self) -> None:
        """m1 is cordoned, on spot in AKS, or about to be removed, so b can't join a on it: a joins b, and m1 goes."""
        keys = (
            "node.kubernetes.io/unschedulable",
            "kubernetes.azure.com/scalesetpriority",
            "ToBeDeletedByClusterAutoscaler",
            "DeletionCandidateOfClusterAutoscaler",
        )
        for key in keys:
            with self.subTest(key):
                today = two(*in_pools(taints=((taint(key),), ())), [api_pod("a", 1000), api_pod("b", 1000)])
                self.assertEqual(packed(today), (292, 146, {"a": "m2", "b": "m2"}))

    def test_a_taint_that_only_some_of_a_pools_machines_carry_holds(self) -> None:
        """m1 and m2 are of one pool and only m1 is tainted: both pods go on m2. With both tainted they go on m1."""
        only = (taint("only"),)
        for second, expected in (((), "m2"), (only, "m1")):
            with self.subTest(second):
                machines = [machine("m1", taints=only), machine("m2", taints=second)]
                pods = [placed(api_pod(f"app-{n}", 1000), f"m{n}") for n in (1, 2)]
                self.assertEqual(
                    packed(state([pool()], machines, pods)), (292, 146, {"app-1": expected, "app-2": expected})
                )

    def test_critical_addons_only_is_a_pools_taint(self) -> None:
        """Every app may run on a System machine, so its pod and the user pool's share it, and the other goes: $146."""
        machines = in_pools(taints=((taint("CriticalAddonsOnly", value="true"),), ()))
        self.assertEqual(
            packed(two(*machines, [api_pod("a", 1000), api_pod("b", 1000)])), (292, 146, {"a": "m1", "b": "m1"})
        )


class ClosedTest(unittest.TestCase):
    """The machines that keep their pods and take no other."""

    def test_a_gpu_machine_is_left_as_it_is(self) -> None:
        """A machine at $146 and one of 8 cores at $730 with a pod each: $876 stays, though one would hold both.

        Its type's record says that it has a GPU, or its own room does.
        """
        room = {"cpu": 8000, "memory": 32 * GIB, "pods": 110}
        types = {TYPE.lower(): kind(TYPE), "gpu": kind("GPU", gpu=True)}
        cases = {
            "record": (machine("g1", pool="node pool b", hourly=1.0, machine_type="GPU", allocatable=room), types),
            "allocatable": (machine("g1", pool="node pool b", hourly=1.0, allocatable={**room, NVIDIA: 1}), {}),
        }
        for name, (gpu, known) in cases.items():
            with self.subTest(name):
                today = two(machine("m1", pool="node pool a"), gpu, [api_pod("a", 1000), api_pod("b", 1000)])
                self.assertEqual(packed(today, known), (876, 876, {"a": "m1", "b": "g1"}))

    def test_a_machine_with_no_price_is_left_as_it_is(self) -> None:
        """Its pod stays on it, and the priced machine's pod doesn't join it: $146 stays."""
        unpriced = machine("u1", pool="node pool b", hourly=None)
        today = two(machine("m1", pool="node pool a"), unpriced, [api_pod("a", 1000), api_pod("b", 1000)])
        self.assertEqual(packed(today), (146, 146, {"a": "m1", "b": "u1"}))

    def test_only_a_priced_linux_machine_without_gpus_is_open(self) -> None:
        """A type the list doesn't have, and one that isn't known, close no machine by themselves."""
        types = {TYPE.lower(): kind(TYPE), "gpu": kind("GPU", gpu=True)}
        cases: Sequence[Tuple[Machine, bool]] = (
            (machine("m1"), False),
            (machine("m1", machine_type="Other"), False),
            (machine("m1", machine_type=None), False),
            (machine("m1", machine_type="gpu"), True),
            (machine("m1", hourly=None), True),
            (machine("m1", labels={OS_LABEL: "windows"}), True),
            (machine("m1", allocatable={"cpu": 4000, "amd.com/gpu": 1}), True),
            (machine("m1", allocatable={"cpu": 4000, NVIDIA: 0}), False),
        )
        for each, expected in cases:
            with self.subTest(each):
                self.assertEqual(closed(each, types), expected)
                self.assertEqual(one_pool(state([pool()], [each], []), types).machines[0].open, not expected)


class PlatformKeysTest(unittest.TestCase):
    """Which keys the platform puts on a machine to say what it is."""

    def test_the_platforms_keys_say_what_a_machine_is_and_a_pools_name_doesnt(self) -> None:
        """A key is the platform's by its domain, unless it only names a pool."""
        says = (
            TYPE_LABEL,
            ZONE_LABEL,
            "karpenter.sh/capacity-type",
            "karpenter.k8s.aws/instance-family",
            "kubernetes.azure.com/os-sku",
            "eks.amazonaws.com/compute-type",
            "topology.ebs.csi.example.test/zone",
            "k8s.aws/cluster",
            "nvidia.com/gpu",
        )
        pools = (
            "agentpool",
            "kubernetes.azure.com/mode",
            "karpenter.sh/nodepool",
            "eks.amazonaws.com/nodegroup",
            "node-role.kubernetes.io/worker",
            "CriticalAddonsOnly",
            "disktype",
            "team.example.test/name",
            "notkubernetes.io/name",
            "aws-team",
        )
        for key in says + pools:
            with self.subTest(key):
                self.assertEqual(platforms(key), key in says)

    def test_an_eks_cluster_is_one_big_pool_too(self) -> None:
        """A node group and a NodePool, each tied by its own label: $292 to $146."""
        labels = ({"eks.amazonaws.com/nodegroup": "a"}, {"karpenter.sh/nodepool": "b"})
        m1 = machine("m1", pool=f"{NODE_GROUP} a", labels=labels[0])
        m2 = machine("m2", pool=f"{NODE_POOL} b", labels=labels[1])
        pods = [
            placed(api_pod("a", 1000, node_selector=labels[0]), "m1", m1.pool),
            placed(api_pod("b", 1000, node_selector=labels[1]), "m2", m2.pool),
        ]
        today = state([pool("a", NODE_GROUP), pool("b", NODE_POOL)], [m1, m2], pods)
        self.assertEqual(packed(today), (292, 146, {"a": "m1", "b": "m1"}))
