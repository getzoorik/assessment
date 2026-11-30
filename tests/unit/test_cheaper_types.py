"""Step 3, cheaper machine types: the figure worked out by hand, the filters, the search and its speed.

The candidate filters, the pools that keep their type, the mixes of two types, spot pools, and the search on a large
pool.
"""

import time
import unittest
from dataclasses import replace
from typing import Any, Dict, FrozenSet, List, Sequence, Tuple
from unittest import mock

from tests.unit.fleet import APPS, GIB, TYPE, api_pod, disk, machine, placed, pool, state, taint
from zoorik.cloud.azure import ComputeSku
from zoorik.cloud.keys import AZURE
from zoorik.kubectl.objects import (
    AffinityTerm,
    Container,
    LabelSelector,
    Node,
    NodeSelectorTerm,
    PersistentVolume,
    Requirement,
    SpreadConstraint,
    Toleration,
)
from zoorik.kubectl.usage import MEBIBYTE
from zoorik.kubernetes.allocatable import ClusterNodes, TypeRoom
from zoorik.kubernetes.assessment import Price, PriceKey, candidate_keys, searches
from zoorik.kubernetes.catalogue import AZURE_DISK, PREMIUM, ULTRA, MachineType, azure_type
from zoorik.kubernetes.collect import AGENT_POOL_LABEL, MODE_LABEL, NO_CONTROLLER, TYPE_LABEL
from zoorik.kubernetes.model import ClusterId, ClusterState, Machine, Pod, Rate, Workload
from zoorik.kubernetes.packing import Job, pack
from zoorik.kubernetes.placement import HOSTNAME, ZONE_LABEL
from zoorik.kubernetes.steps import Pipeline, month
from zoorik.kubernetes.steps import cheaper_types as step3
from zoorik.kubernetes.steps.cheaper_types import (
    ONE_TYPE_KINDS,
    Candidate,
    CheaperTypes,
    Offer,
    Plan,
    Planned,
    Search,
    covers,
    plans,
    searchable,
    zones_of,
)
from zoorik.pricing.machines import Capacity

REGION = "westeurope"
ZONE = "westeurope-1"
D8S = "Standard_D8s_v5"
NODE_POOL = "NodePool burst"
# A D4s v5 node as AKS 1.30 reports it with 110 max pods: its capacity, and what the reservation leaves allocatable.
D4S_CAPACITY = {"cpu": 4000, "memory": 16393364 * 1024, "pods": 110}
D4S_ALLOCATABLE = {"cpu": 3860, "memory": 13986964 * 1024, "pods": 110}


def offer(name: str, hourly: float, cores: int, memory_gib: int) -> Offer:
    """Make an amd64 offer at its hourly price, giving pods its cores, its GiB and 110 pod slots."""
    return Offer(
        name, "amd64", Rate(hourly), {"cpu": cores * 1000, "memory": memory_gib * GIB, "pods": 110}, {}, frozenset()
    )


def search_of(
    before: ClusterState, offers: Sequence[Offer], capacity: Capacity = Capacity.REGULAR
) -> Dict[str, Search]:
    """Give each pool a search among offers, in the zones its machines use, by pool id."""
    return {
        each.id: Search(tuple(offers), zones_of(before, each), capacity, each.kind in ONE_TYPE_KINDS)
        for each in before.pools
    }


def kind(name: str, vcpus: int = 4, memory_gib: int = 16, **changes: Any) -> MachineType:
    """Make an Azure VM size of vcpus and memory_gib: amd64, premium disks, offered in zone 1 alone, with changes."""
    made = MachineType(
        name=name,
        vcpus=vcpus,
        memory_mib=memory_gib * 1024,
        architecture="amd64",
        burstable=False,
        gpu=False,
        zones=frozenset({ZONE}),
        regional=False,
        premium_io=True,
        ultra_zones=frozenset(),
        ultra_regional=False,
        attach={},
        store=False,
        pods=None,
    )
    return replace(made, **changes)


def size_capabilities(vcpus: int, available: int, memory_gb: int) -> Dict[str, str]:
    """Give a VM size's capabilities: its vCPUs, how many of them it runs, and its memory, with premium disks."""
    return {
        "vCPUs": str(vcpus),
        "vCPUsAvailable": str(available),
        "MemoryGB": str(memory_gb),
        "CpuArchitectureType": "x64",
        "PremiumIO": "True",
    }


def zonal_size(name: str, capabilities: Dict[str, str]) -> MachineType:
    """Give the VM size name of capabilities, offered in zone 1 alone, as step 3 compares it."""
    sku = ComputeSku("virtualMachines", name, "standardEASv5Family", capabilities, frozenset({"1"}), True, frozenset())
    made = azure_type(REGION, sku)
    assert made is not None
    return made


def aks_machine(name: str, pool_name: str = "apps", **changes: Any) -> Machine:
    """Make a D4s v5 machine of an AKS User pool in zone 1, with the labels that name its pool."""
    labels = {AGENT_POOL_LABEL: pool_name, "agentpool": pool_name, MODE_LABEL: "user"}
    made = machine(name, ZONE, f"node pool {pool_name}", labels, allocatable=D4S_ALLOCATABLE)
    return replace(made, **changes)


def aks_cluster(before: ClusterState) -> ClusterNodes:
    """Give an AKS cluster of D4s v5 nodes at 1.30 whose allocatable follows the reservation, for 110 pods each."""
    nodes = {
        each.name: Node(each.name, each.labels, each.taints, None, D4S_CAPACITY, each.allocatable, "v1.30.4")
        for each in before.machines
    }
    return ClusterNodes(AZURE, before, nodes, {})


def apps_cluster(volumes: Sequence[PersistentVolume] = ()) -> ClusterState:
    """Make the pool apps of two D4s v5 machines in zone 1, one pod of 500m and 1 GiB on the first with volumes."""
    pods = [placed(api_pod("web-1", 500, GIB), "m1", volumes=tuple(volumes))]
    return state([pool()], [aks_machine("m1"), aks_machine("m2")], pods)


def candidates(before: ClusterState, types: Sequence[MachineType]) -> List[str]:
    """Name the candidates plans gives the pool apps among types and its own D4s v5, which has no Ultra Disk."""
    listed = {each.name.lower(): each for each in (kind(TYPE), *types)}
    planned = plans(aks_cluster(before), searchable(before), listed)
    return [each.kind.name for each in planned.plans[APPS].candidates]


class WorkedFigureTest(unittest.TestCase):
    """The figure the plan works out by hand."""

    def test_two_machines_at_020_become_one_at_030(self) -> None:
        """Two D4s v5 at $0.20 hold four pods of 1500m and 4 GiB, and so does one D8s v5 at $0.30: $292 to $219."""
        pods = [placed(api_pod(f"p-{index}", 1500, 4 * GIB), f"m{1 + index // 2}") for index in range(4)]
        before = state([pool()], [machine("m1"), machine("m2")], pods)
        step = CheaperTypes(search_of(before, [offer(TYPE, 0.2, 4, 16), offer(D8S, 0.3, 8, 32)]))
        after, results = Pipeline([step]).run(before)
        figures = [(each.name, each.row, each.before, each.after, each.saving) for each in results]
        self.assertEqual(figures, [("Cheaper machine types", "cheaper machine types", 292, 219, 73)])
        self.assertEqual([(each.pool, each.machine_type) for each in after.machines], [(APPS, D8S)])
        self.assertEqual({pod.node for pod in after.pods}, {after.machines[0].name})


class BoundedRoomTest(unittest.TestCase):
    """A pool whose nodes follow no reservation the platform documents."""

    def test_a_pool_moves_to_what_its_nodes_show_a_new_machine_gives(self) -> None:
        """Nodes that keep 3,512,832 KiB leave an F4s v2 of 8 GiB 8,388,608 - 383,852 - 3,512,832 KiB: 4,386 MiB.

        Four pods of 1,500m go two to a machine. At 2,100 MiB each two F4s v2 at $0.17 hold them, 2 x 0.17 x 730 =
        $248.20; at 2,250 one F4s v2 holds one, and the two D4s v5 stay at 2 x 0.20 x 730 = $292.
        """
        given = {**D4S_ALLOCATABLE, "memory": 12880532 * 1024}
        listed = {each.name.lower(): each for each in (kind(TYPE), kind("Standard_F4s_v2", memory_gib=8))}
        for mebibytes, expected in ((2100, 248), (2250, 292)):
            with self.subTest(mebibytes):
                machines = [aks_machine(name, allocatable=given) for name in ("m1", "m2")]
                pods = [placed(api_pod(f"p-{n}", 1500, mebibytes * MEBIBYTE), f"m{1 + n // 2}") for n in range(4)]
                before = state([pool()], machines, pods)
                planned = plans(aks_cluster(before), searchable(before), listed)
                prices: Dict[PriceKey, Price] = {
                    (AZURE, REGION, name, capacity): price
                    for name, price in ((TYPE, 0.2), ("Standard_F4s_v2", 0.17))
                    for capacity in (Capacity.REGULAR, Capacity.SPOT)
                }
                found = searches(ClusterId(AZURE, "sub-one", REGION, "cluster-one"), planned.plans, prices)
                after, _ = Pipeline([CheaperTypes(found)]).run(before)
                self.assertEqual((month(before), month(after)), (292, expected))


class ConstrainedSizeTest(unittest.TestCase):
    """A size that runs fewer vCPUs than the size it is made from, at the same price."""

    def test_a_pool_moves_to_the_size_that_runs_its_vcpus(self) -> None:
        """Four pods of 3,500m need 14,000m: one E16as v5 holds them, where an E16-4as v5, with 4 vCPUs, holds one.

        Four D4s v5 at $0.40 cost 4 x 0.40 x 730 = $1,168; one E16as v5 at $0.572 costs 0.572 x 730 = $417.56.
        """
        machines = [aks_machine(f"m{index}", rate=Rate(0.4)) for index in (1, 2, 3, 4)]
        pods = [placed(api_pod(f"p-{index}", 3500, GIB), f"m{index}") for index in (1, 2, 3, 4)]
        before = state([pool()], machines, pods)
        types = [
            kind(TYPE),
            zonal_size("Standard_E16-4as_v5", size_capabilities(16, 4, 128)),
            zonal_size("Standard_E16as_v5", size_capabilities(16, 16, 128)),
        ]
        planned = plans(aks_cluster(before), searchable(before), {each.name.lower(): each for each in types})
        hourly = {TYPE: 0.4, "Standard_E16-4as_v5": 0.572, "Standard_E16as_v5": 0.572}
        prices: Dict[PriceKey, Price] = {
            (AZURE, REGION, name, capacity): price
            for name, price in hourly.items()
            for capacity in (Capacity.REGULAR, Capacity.SPOT)
        }
        found = searches(ClusterId(AZURE, "sub-one", REGION, "cluster-one"), planned.plans, prices)
        after, [result] = Pipeline([CheaperTypes(found)]).run(before)
        self.assertEqual([each.machine_type for each in after.machines], ["Standard_E16as_v5"])
        self.assertEqual((result.before, result.after, result.saving), (1168, 418, 750))


class CandidateFilterTest(unittest.TestCase):
    """A type is a candidate for a pool only when it passes every filter."""

    def test_each_filter_leaves_out_its_type(self) -> None:
        """Arm64, a burstable size, a GPU, zones the pool doesn't use, a restricted size and one below AKS's minimum."""
        restricted = azure_type(
            REGION,
            ComputeSku(
                resource_type="virtualMachines",
                name="Standard_D4as_v5",
                family="standardDASv5Family",
                capabilities=size_capabilities(4, 4, 16),
                zones=frozenset(),
                offered=False,
                ultra_ssd_zones=frozenset(),
            ),
        )
        assert restricted is not None
        types = [
            kind("Standard_F4s_v2", memory_gib=8),
            kind("Standard_D4ps_v5", architecture="arm64"),
            kind("Standard_B4ms", burstable=True),
            kind("Standard_NC4as_T4_v3", memory_gib=28, gpu=True),
            kind("Standard_E4s_v5", memory_gib=32, zones=frozenset({"westeurope-2", "westeurope-3"})),
            restricted,
            kind("Standard_A1_v2", vcpus=1, memory_gib=2),
            kind("Standard_A2_v2", vcpus=2, memory_gib=4),
        ]
        self.assertEqual(candidates(apps_cluster(), types), ["Standard_A2_v2", TYPE, "Standard_F4s_v2"])

    def test_a_pool_in_no_zone_needs_a_type_offered_in_the_region(self) -> None:
        """A machine in no zone takes a type the subscription may use in the region; a restricted one is left out."""
        machines = [aks_machine("m1", zone="0"), aks_machine("m2", zone="0")]
        before = state([pool()], machines, [placed(api_pod("web-1", 500, GIB), "m1")])
        types = [kind("Standard_F4s_v2", memory_gib=8, regional=True), kind("Standard_D4as_v5", regional=False)]
        self.assertEqual(candidates(before, types), ["Standard_F4s_v2"])

    def test_premium_disks_need_a_type_that_takes_them(self) -> None:
        """A Premium SSD and an in-tree azureDisk need PremiumIO; a Standard SSD and a CSI disk with no tier don't."""
        without = kind("Standard_D4_v5", premium_io=False)
        cases = {
            "Premium SSD": (disk("pv", "Premium_LRS"), [TYPE]),
            "in-tree azureDisk": (disk("pv", in_tree=True), [TYPE]),
            "Standard SSD": (disk("pv", "StandardSSD_LRS"), [without.name, TYPE]),
            "CSI disk with no tier": (disk("pv"), [without.name, TYPE]),
        }
        for name, (volume, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(candidates(apps_cluster([volume]), [without]), expected)

    def test_ultra_disk_needs_a_type_that_offers_it_in_the_pools_zones(self) -> None:
        """Only a type with Ultra Disk in zone 1 is a candidate for a pool in zone 1 whose pod uses one."""
        ultra = disk("pv", "UltraSSD_LRS")
        types = [
            kind("Standard_E4s_v5", memory_gib=32, ultra_zones=frozenset({ZONE})),
            kind("Standard_F4s_v2", memory_gib=8, ultra_zones=frozenset({"westeurope-2"})),
        ]
        self.assertEqual(candidates(apps_cluster([ultra]), types), ["Standard_E4s_v5"])


class NewMachineDiskTest(unittest.TestCase):
    """The disks a new machine takes: its CSI drivers, and its type's and its pool's kinds of Azure disk."""

    def test_a_candidate_gives_its_types_kinds_of_disk_and_its_pools(self) -> None:
        """Ultra Disk is the pool's setting, so a new machine gives it where the pool's pods use it."""
        types = {
            each.name.lower(): each
            for each in (kind(TYPE, ultra_zones=frozenset({ZONE})), kind("Standard_D4_v5", premium_io=False))
        }
        gives = {}
        for tier in ("UltraSSD_LRS", "StandardSSD_LRS"):
            before = apps_cluster([disk("pv", tier)])
            planned = plans(aks_cluster(before), searchable(before), types)
            gives[tier] = {each.kind.name: each.gives for each in planned.plans[APPS].candidates}
        self.assertEqual(
            gives,
            {"UltraSSD_LRS": {TYPE: {PREMIUM, ULTRA}}, "StandardSSD_LRS": {TYPE: {PREMIUM}, "Standard_D4_v5": set()}},
        )

    def test_a_pool_moves_only_to_machines_that_take_its_disks(self) -> None:
        """Two pods with a Premium SSD each: one D8s v5 at $0.30 holds them, $292 to $219.

        It must have the driver, two slots, and take premium disks: without any of the three, the pods stay.
        """
        premium, two = frozenset({PREMIUM}), {AZURE_DISK: 2}
        today = [(TYPE, {AZURE_DISK: 8}, premium)] * 2
        moved = [(D8S, two, premium)]
        cases: Tuple[Tuple[Dict[str, int], FrozenSet[str], List[Tuple[str, Dict[str, int], FrozenSet[str]]]], ...] = (
            (two, premium, moved),
            ({AZURE_DISK: 1}, premium, today),
            ({}, premium, today),
            (two, frozenset(), today),
        )
        for attach, gives, expected in cases:
            with self.subTest(attach=attach, gives=gives):
                machines = [machine(name, attach={AZURE_DISK: 8}, gives=frozenset({PREMIUM})) for name in ("m1", "m2")]
                pods = [
                    placed(api_pod(f"db-{n}", 3000, 4 * GIB), f"m{n}", volumes=(disk(f"pv-{n}", "Premium_LRS"),))
                    for n in (1, 2)
                ]
                before = state([pool()], machines, pods)
                found = replace(offer(D8S, 0.3, 8, 32), attach=attach, gives=gives)
                after = CheaperTypes(search_of(before, [found])).apply(before)
                self.assertEqual([(each.machine_type, each.attach, each.gives) for each in after.machines], expected)
                self.assertEqual((month(before), month(after)), (292, 219 if expected is moved else 292))


class KeepTypeTest(unittest.TestCase):
    """The pools that keep their machine type."""

    def test_a_gpu_pool_keeps_its_type(self) -> None:
        """A pool of a GPU size gets no plan; the pool beside it gets its own."""
        gpu = "Standard_NC4as_T4_v3"
        gpu_pool = pool("gpu")
        machines = [aks_machine("m1"), aks_machine("m2"), aks_machine("g1", "gpu", machine_type=gpu)]
        pods = [placed(api_pod("web-1", 500, GIB), "m1"), placed(api_pod("train-1", 500, GIB), "g1", "node pool gpu")]
        before = state([pool(), gpu_pool], machines, pods)
        listed = {each.name.lower(): each for each in (kind(TYPE), kind(gpu, memory_gib=28, gpu=True))}
        planned = plans(aks_cluster(before), searchable(before), listed)
        self.assertEqual((sorted(planned.plans), planned.reasons), ([APPS], ()))

    def test_a_pool_whose_node_gives_gpus_keeps_its_type(self) -> None:
        """A pool of a type the list doesn't know has GPUs when a node gives one; it names no reason, as it keeps it."""
        other = pool("gpu")
        for resource in ("nvidia.com/gpu", "amd.com/gpu"):
            for given, expected in ((1, ([APPS], ())), (0, ([APPS, other.id], ()))):
                with self.subTest(resource=resource, given=given):
                    machines = [aks_machine("m1"), aks_machine("g1", "gpu")]
                    before = state([pool(), other], machines, [])
                    cluster = aks_cluster(before)
                    node = replace(cluster.nodes["g1"], capacity={**D4S_CAPACITY, resource: given})
                    changed = replace(cluster, nodes={**cluster.nodes, "g1": node})
                    planned = plans(changed, searchable(before), {TYPE.lower(): kind(TYPE)})
                    self.assertEqual((sorted(planned.plans), planned.reasons), expected)

    def test_a_pool_without_a_model_is_named_and_leaves_the_others_their_plans(self) -> None:
        """Two pools of a type the list lacks and one whose nodes give no capacity, beside the pool apps.

        Each reason is given once, in order.
        """
        kinds = {"apps": TYPE, "old-a": "Standard_D4s_v9", "old-b": "Standard_D4s_v9", "bare": TYPE}
        machines = [aks_machine(name, name, machine_type=each) for name, each in kinds.items()]
        before = state([pool(name) for name in kinds], machines, [])
        cluster = aks_cluster(before)
        nodes = {**cluster.nodes, "bare": replace(cluster.nodes["bare"], capacity={})}
        planned = plans(replace(cluster, nodes=nodes), searchable(before), {TYPE.lower(): kind(TYPE)})
        self.assertEqual(sorted(planned.plans), [APPS])
        self.assertEqual(
            planned.reasons,
            (
                "its Standard_D4s_v5 nodes don't give their capacity",
                "the region's list of machine types has no Standard_D4s_v9",
            ),
        )

    def test_a_pod_that_selects_its_type_or_asks_for_what_comes_with_it_keeps_the_pool(self) -> None:
        """A pod that selects the type by its label or a Karpenter key, or asks for a GPU or hugepages, keeps it.

        So does a pool that has no price; a plain pod leaves the pool free to change.
        """
        family = Requirement("karpenter.k8s.aws/instance-family", "In", ("m6i",))
        gpu, hugepages = {"cpu": 100, "nvidia.com/gpu": 1}, {"cpu": 100, "hugepages-2Mi": 512 * MEBIBYTE}
        m1 = machine("m1")
        cases = {
            TYPE_LABEL: (api_pod("web-1", node_selector={TYPE_LABEL: TYPE}), m1),
            family.key: (api_pod("web-1", node_affinity=(NodeSelectorTerm((family,), ()),)), m1),
            "nvidia.com/gpu": (api_pod("web-1", containers=(Container("app", gpu, {}, ()),)), m1),
            "hugepages-2Mi": (api_pod("web-1", containers=(Container("app", hugepages, {}, ()),)), m1),
            "no price": (api_pod("web-1"), replace(m1, note="only Linux machines are priced")),
        }
        for name, (source, kept) in cases.items():
            with self.subTest(name):
                self.assertEqual(searchable(state([pool()], [kept], [placed(source, "m1")])), ())
        free = searchable(state([pool()], [machine("m1")], [placed(api_pod("web-1"), "m1")]))
        self.assertEqual([each.pool.id for each in free], [APPS])


def three_pods(sizes: Tuple[int, int, int], pool_id: str = APPS, **changes: Any) -> List[Pod]:
    """Make pods p-1, p-2 and p-3 of 2 GiB and sizes millicores on m1, m2 and m3 of pool_id, each with changes."""
    return [
        placed(api_pod(f"p-{index}", cpu, 2 * GIB, **changes), f"m{index}", pool_id)
        for index, cpu in enumerate(sizes, start=1)
    ]


class MixTest(unittest.TestCase):
    """Mixes of two types: where they beat each single type, and the new pool a one-type pool gets."""

    OFFERS = (offer(TYPE, 0.2, 4, 16), offer(D8S, 0.36, 8, 32))

    def test_a_mix_of_two_types_beats_every_single_type(self) -> None:
        """Three pods of 3500m need three D4s v5 ($438) or two D8s v5 ($526); one of each holds them: $409.

        A Karpenter NodePool holds both types itself.
        """
        dear = machine("m1", pool=NODE_POOL, hourly=0.25, machine_type="Standard_D4as_v5")
        machines = [replace(dear, name=f"m{index}") for index in (1, 2, 3)]
        before = state([pool("burst", "NodePool")], machines, three_pods((3500, 3500, 3500), NODE_POOL))
        after, [result] = Pipeline([CheaperTypes(search_of(before, self.OFFERS))]).run(before)
        self.assertEqual((result.before, result.after), (548, 409))
        self.assertEqual(
            sorted((each.pool, each.machine_type) for each in after.machines), [(NODE_POOL, TYPE), (NODE_POOL, D8S)]
        )
        self.assertEqual([each.id for each in after.pools], [NODE_POOL])

    def test_on_an_agent_pool_the_second_type_is_a_new_user_pool_without_the_pools_name(self) -> None:
        """The D8s v5 goes to a new pool beside apps, a System pool: apps' labels and taints, no name, User mode."""
        dedicated = taint("dedicated", value="shop")
        machines = [aks_machine(f"m{index}", taints=(dedicated,), system=True) for index in (1, 2, 3)]
        machines = [replace(each, labels={**each.labels, MODE_LABEL: "system", "team": "shop"}) for each in machines]
        tolerates = (Toleration("dedicated", "Equal", "shop", "NoSchedule"),)
        before = state([pool()], machines, three_pods((3500, 3500, 3500), tolerations=tolerates))
        after, [result] = Pipeline([CheaperTypes(search_of(before, self.OFFERS))]).run(before)
        self.assertEqual((result.before, result.after), (438, 409))
        new = after.pools[1]
        self.assertEqual((new.id, new.name, new.kind, new.split_from), (f"new {APPS}", "apps", "new node pool", APPS))
        [added] = [each for each in after.machines if each.pool == new.id]
        self.assertEqual((added.machine_type, added.rate, added.system), (D8S, Rate(0.36), False))
        self.assertEqual(
            (added.labels.get("team"), added.labels.get(MODE_LABEL), added.taints), ("shop", "user", (dedicated,))
        )
        self.assertNotIn(AGENT_POOL_LABEL, added.labels)
        self.assertNotIn("agentpool", added.labels)
        self.assertEqual([each.machine_type for each in after.machines if each.pool == APPS], [TYPE])

    def test_a_pod_that_selects_the_pools_name_stays_on_the_first_type(self) -> None:
        """p-1 selects the pool by name: it stays on a D4s v5 of apps while the others move to the new pool.

        When p-1 is on a machine the mix would empty, the new pool can't take it, and the pool stays as it is.
        """
        by_name = {AGENT_POOL_LABEL: "apps"}
        fullest = three_pods((3800, 3500, 3500))
        fullest[0] = replace(fullest[0], source=replace(fullest[0].source, node_selector=by_name))
        before = state([pool()], [aks_machine(f"m{index}") for index in (1, 2, 3)], fullest)
        after, [result] = Pipeline([CheaperTypes(search_of(before, self.OFFERS))]).run(before)
        self.assertEqual((result.before, result.after), (438, 409))
        machines = {each.name: each for each in after.machines}
        pools = {pod.source.name: machines[pod.node].pool for pod in after.pods}
        self.assertEqual(pools, {"p-1": APPS, "p-2": f"new {APPS}", "p-3": f"new {APPS}"})
        emptied = three_pods((3500, 3500, 3800))
        emptied[0] = replace(emptied[0], source=replace(emptied[0].source, node_selector=by_name))
        kept = state([pool()], [aks_machine(f"m{index}") for index in (1, 2, 3)], emptied)
        after, [result] = Pipeline([CheaperTypes(search_of(kept, self.OFFERS))]).run(kept)
        self.assertEqual((result.before, result.after, after), (438, 438, kept))


class HomesTest(unittest.TestCase):
    """A pod that finds no new machine, and one that a staying pod needs."""

    def test_a_type_that_leaves_a_pod_on_its_old_machine_is_left_out(self) -> None:
        """V needs to be on h's rack, and the pool's new machines have no rack: v would keep m2, so the pool stays.

        Without v's affinity m1 stays with h, and v and w (2 cores each) go on one D4as v5 at $0.05: 146 + 36.5, $183.
        """
        racks = {"m1": {"rack": "1"}, "m2": {"rack": "1"}, "m3": {}}
        near = AffinityTerm(LabelSelector({"app": "h"}, ()), (), None, "rack", (), ())
        for affinity, expected in (((near,), 438), ((), 183)):
            with self.subTest(affinity):
                pods = [
                    placed(api_pod("h", 3000, labels={"app": "h"}, controller=None), "m1", stays=NO_CONTROLLER),
                    placed(api_pod("v", 2000, affinity=affinity), "m2"),
                    placed(api_pod("w", 2000), "m3"),
                ]
                before = state([pool()], [machine(name, labels=labels) for name, labels in racks.items()], pods)
                after = CheaperTypes(search_of(before, [offer("Standard_D4as_v5", 0.05, 4, 16)])).apply(before)
                self.assertEqual((month(before), month(after)), (438, expected))

    def test_no_machine_is_made_in_a_zone_no_pod_may_run_in(self) -> None:
        """Two of web, spread over zones, have disks of zone 1, so zone 2 isn't one in their spread: one new machine.

        $292 becomes $36.50 at $0.05. With zone 2 counted, the second of web would be refused in zone 1 (1 + 1 - 0).
        """
        zones = {"m1": "zone-1", "m2": "zone-2"}
        in_zone_1 = NodeSelectorTerm((Requirement(ZONE_LABEL, "In", ("zone-1",)),), ())
        over = SpreadConstraint(1, ZONE_LABEL, "DoNotSchedule", LabelSelector({"app": "web"}, ()), None, None, None, ())
        pods = [
            placed(
                api_pod(f"web-{n}", labels={"app": "web"}, spread=(over,)),
                "m1",
                volumes=(replace(disk(f"pv-{n}"), node_affinity=(in_zone_1,)),),
            )
            for n in (1, 2)
        ]
        slots = {AZURE_DISK: 8}
        machines = [machine(name, zone, attach=slots) for name, zone in zones.items()]
        before = state([pool()], machines, pods)
        found = replace(offer("Standard_D4as_v5", 0.05, 4, 16), attach=slots)
        after = CheaperTypes(search_of(before, [found])).apply(before)
        self.assertEqual((month(before), [each.zone for each in after.machines], month(after)), (292, ["zone-1"], 37))

    def test_in_a_mix_a_pods_home_is_its_machine_of_the_first_type(self) -> None:
        """By then the pods are on three new D4s v5, $438: the mix moves those of the last two to a D8s v5, $409.

        No D8s v5 is packed for one of them ($292 + $262.80), or for all three (two, $525.60).
        """
        homes: List[List[str]] = []

        def recorded(job: Job) -> Any:
            homes.append(sorted({home.name for home in job.homes.values()}))
            return pack(job)

        before = state([pool()], [machine(f"m{n}") for n in (1, 2, 3)], three_pods((3500, 3500, 3500)))
        with mock.patch.object(step3, "pack", recorded):
            CheaperTypes(search_of(before, MixTest.OFFERS)).apply(before)
        first = f"{APPS}/{TYPE}/zone-1"
        self.assertEqual(homes, [["m1", "m2", "m3"], [f"{first}/2", f"{first}/3"]])

    def test_a_pod_that_a_staying_pod_needs_keeps_the_machine_they_are_on(self) -> None:
        """H stays on m1 and needs v there: v stays too, and w moves to a D4as v5 at $0.05: 146 + 36.5, $183."""
        near = AffinityTerm(LabelSelector({"app": "v"}, ()), (), None, HOSTNAME, (), ())
        pods = [
            placed(api_pod("h", 2000, controller=None, affinity=(near,)), "m1", stays=NO_CONTROLLER),
            placed(api_pod("v", 1000, labels={"app": "v"}), "m1"),
            placed(api_pod("w", 2000), "m2"),
        ]
        before = state([pool()], [machine("m1"), machine("m2")], pods)
        after = CheaperTypes(search_of(before, [offer("Standard_D4as_v5", 0.05, 4, 16)])).apply(before)
        self.assertEqual((month(before), month(after)), (292, 183))
        self.assertEqual({pod.source.name: pod.node for pod in after.pods if pod.node == "m1"}.keys(), {"h", "v"})


class SystemPoolTest(unittest.TestCase):
    """An AKS pool in System mode, which keeps at least one machine."""

    def test_the_machines_a_system_pool_moves_to_are_a_system_pools(self) -> None:
        """Two D4s v5 at $0.20 become one D8s v5 at $0.30, which every step after keeps as the pool's one machine."""
        machines = [machine(name, system=True) for name in ("m1", "m2")]
        pods = [placed(api_pod(f"p-{index}", 1500, 4 * GIB), f"m{1 + index // 2}") for index in range(4)]
        before = state([pool()], machines, pods)
        after = CheaperTypes(search_of(before, [offer(D8S, 0.3, 8, 32)])).apply(before)
        self.assertEqual([(each.machine_type, each.system) for each in after.machines], [(D8S, True)])

    def test_a_system_pool_with_no_app_keeps_one_machine_of_the_cheaper_type(self) -> None:
        """Two D4s v5 at $0.20 with nothing on them, $292, become one at $0.10, $73."""
        before = state([pool()], [machine(name, system=True) for name in ("m1", "m2")], [])
        after = CheaperTypes(search_of(before, [offer("Standard_D4as_v5", 0.1, 4, 16)])).apply(before)
        self.assertEqual((month(before), month(after)), (292, 73))
        self.assertEqual([each.system for each in after.machines], [True])


class CoverTest(unittest.TestCase):
    """A type that another tried before it covers, at least as much room for no more, is never packed."""

    def test_types_that_give_no_more_for_no_less_count_once(self) -> None:
        """Three pods of 2500m pack onto three D4as v5 ($438), not the two their lower bound says, then one D8s v5.

        The D4s v5 gives the same room at the same price and the D4s v3 less memory, so neither is packed; the search
        stops at the dearer D4s v4, whose lower bound reaches the D8s v5's $292.
        """
        before = state([pool()], [machine(f"m{index}") for index in (1, 2, 3)], three_pods((2500, 2500, 2500)))
        offers = [
            offer(TYPE, 0.2, 4, 16),
            offer("Standard_D4as_v5", 0.2, 4, 16),
            offer("Standard_D4s_v3", 0.2, 4, 14),
            offer("Standard_D4s_v4", 0.22, 4, 16),
            offer(D8S, 0.4, 8, 32),
        ]
        packed: List[str] = []

        def counted(job: Job) -> Any:
            packed.append(job.templates[0].machine_type or "")
            return pack(job)

        with mock.patch.object(step3, "pack", counted):
            after, [result] = Pipeline([CheaperTypes(search_of(before, offers))]).run(before)
        self.assertEqual(packed, ["Standard_D4as_v5", D8S])
        self.assertEqual((result.before, result.after), (438, 292))
        self.assertEqual([each.machine_type for each in after.machines], [D8S])

    def test_an_offer_covers_one_with_no_more_slots_of_any_driver(self) -> None:
        """An offer without one of the other's drivers, or with fewer slots of it, may hold less."""
        other = replace(offer(TYPE, 0.2, 4, 16), attach={AZURE_DISK: 8})
        attaches: Tuple[Dict[str, int], ...] = ({AZURE_DISK: 8}, {AZURE_DISK: 16, "files": 1}, {AZURE_DISK: 7}, {})
        covered = [covers(replace(other, attach=attach), other) for attach in attaches]
        self.assertEqual(covered, [True, True, False, False])


class SpotTest(unittest.TestCase):
    """A pool on spot today compares its candidates at spot prices."""

    def test_a_spot_pool_is_compared_at_spot_prices(self) -> None:
        """Two D4s v5 at $0.08 on spot cost $117; one D8s v5 holds their pods for $44 at $0.06 on spot, not $219."""
        spot = pool("spot")
        machines = [machine(name, pool=spot.id, hourly=0.08, capacity=Capacity.SPOT) for name in ("m1", "m2")]
        pods = [placed(api_pod(f"p-{index}", 1500, 4 * GIB), f"m{1 + index // 2}", spot.id) for index in range(4)]
        before = state([spot], machines, pods)
        cluster = ClusterId(AZURE, "sub-one", REGION, "cluster-one")
        rooms = [(kind(TYPE), offer(TYPE, 0, 4, 16)), (kind(D8S, 8, 32), offer(D8S, 0, 8, 32))]
        gives = frozenset({PREMIUM})
        found = tuple(Candidate(each, TypeRoom(room.allocatable, {}), gives) for each, room in rooms)
        planned = Planned({spot.id: Plan(found, zones_of(before, spot), Capacity.SPOT, True)}, ())
        keys = {(AZURE, REGION, TYPE, Capacity.SPOT), (AZURE, REGION, D8S, Capacity.SPOT)}
        self.assertEqual(candidate_keys(cluster, planned), keys)
        prices = {
            (AZURE, REGION, TYPE, Capacity.SPOT): 0.08,
            (AZURE, REGION, D8S, Capacity.SPOT): 0.06,
            (AZURE, REGION, TYPE, Capacity.REGULAR): 0.2,
            (AZURE, REGION, D8S, Capacity.REGULAR): 0.3,
        }
        after, [result] = Pipeline([CheaperTypes(searches(cluster, planned.plans, prices))]).run(before)
        self.assertEqual((result.before, result.after), (117, 44))
        found_machines = [(each.machine_type, each.capacity, each.rate, each.gives) for each in after.machines]
        self.assertEqual(found_machines, [(D8S, Capacity.SPOT, Rate(0.06), gives)])


# ---------------------------------------------------------------- speed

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
# The requests the large pool's pods ask for, in turn: millicores and MiB.
REQUESTS = ((100, 128), (250, 256), (250, 512), (500, 512), (500, 1024), (100, 256), (750, 1024), (1000, 2048))
LARGE_POOL = "NodePool general"


def type_offer(family: Tuple[str, int, float], size: int, generation: int) -> Offer:
    """Make a made-up type: its vCPUs less a reservation, 90% of its memory, and its price, 3% more each generation."""
    name, ratio, per_vcpu = family
    vcpus = VCPUS[size]
    room = {"cpu": vcpus * 1000 - 70 - 10 * vcpus, "memory": vcpus * ratio * GIB * 9 // 10, "pods": 110}
    hourly = round(vcpus * per_vcpu * (1 + 0.03 * generation), 4)
    return Offer(f"{name}.{SIZES[size]}-g{generation}", "amd64", Rate(hourly), room, {}, frozenset())


def large_pool() -> Tuple[ClusterState, Dict[str, Search]]:
    """Make a Karpenter pool of 3,000 pods of 30 workloads on 100 machines of 16 vCPUs in three zones, and 300 types.

    The types are FAMILIES in each of SIZES, in three generations.
    """
    zones = ("zone-a", "zone-b", "zone-c")
    today = type_offer(FAMILIES[5], 3, 0)
    machines = [
        machine(
            f"node-{index:03d}",
            zones[index % 3],
            LARGE_POOL,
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
        pods.append(placed(source, machines[index % 100].name, LARGE_POOL, workload))
    before = state([pool("general", "NodePool")], machines, pods)
    offers = [
        type_offer(family, size, generation)
        for generation in range(3)
        for family in FAMILIES
        for size in range(len(SIZES))
    ][:300]
    return before, {LARGE_POOL: Search(tuple(offers), zones_of(before, before.pools[0]), Capacity.REGULAR, False)}


class SpeedTest(unittest.TestCase):
    """The search on a large pool: how many packings it runs, and how long step 3 takes."""

    def test_3000_pods_and_300_types_take_at_most_20_packings_within_60_seconds(self) -> None:
        """Step 3 finds a cheaper way to hold the pool in at most 20 packings, mixes among them, within 60 seconds."""
        before, found = large_pool()
        self.assertEqual((len(before.pods), len(found[LARGE_POOL].offers)), (3000, 300))
        packings: List[Job] = []

        def counted(job: Job) -> Any:
            packings.append(job)
            return pack(job)

        with mock.patch.object(step3, "pack", counted):
            started = time.monotonic()
            after = CheaperTypes(found).apply(before)
            seconds = time.monotonic() - started
        self.assertLessEqual(len(packings), 20)
        self.assertTrue(any(len(job.pods) < len(before.pods) for job in packings))
        self.assertLess(seconds, 60)
        self.assertLess(month(after), month(before))
