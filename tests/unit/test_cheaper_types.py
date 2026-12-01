"""Step 4, cheaper machine types: the parts of a cluster, their candidates, and the figures worked out by hand.

What each filter leaves out, the zones and disks of a candidate, the room its new machines give, the parts that have
none, and the prices the offers are made at.
"""

import unittest
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from tests.unit.fleet import GIB, TYPE, Costs, api_pod, machine, placed, pool, state
from zoorik.cloud.azure import ComputeSku
from zoorik.cloud.keys import AZURE
from zoorik.format import MEBIBYTE
from zoorik.kubectl.objects import Node
from zoorik.kubernetes.allocatable import ClusterNodes, TypeRoom
from zoorik.kubernetes.assessment import Price, PriceKey, candidate_keys, offers_of
from zoorik.kubernetes.catalogue import (
    AUTO_MODE_NODE,
    AZURE_DISK,
    NODE,
    PREMIUM,
    PROVISIONED_NODE,
    ULTRA,
    MachineType,
    azure_type,
)
from zoorik.kubernetes.collect import AUTO_MODE, COMPUTE_TYPE_LABEL, NODE_GROUP, NODE_POOL
from zoorik.kubernetes.extras import Extra
from zoorik.kubernetes.model import ClusterId, ClusterState, Hold, Machine, Rate
from zoorik.kubernetes.placement import ARCH_LABEL, OS_LABEL
from zoorik.kubernetes.steps import Pipeline, month
from zoorik.kubernetes.steps.cheaper_types import Candidate, CheaperTypes, Planned, disks_in, nodes_of, part_of, plans
from zoorik.kubernetes.steps.part_search import Offer, Part
from zoorik.pricing.machines import Capacity, System

REGION = "westeurope"
ZONE = "westeurope-1"
OTHER_ZONE = "westeurope-2"
CLUSTER = ClusterId(AZURE, "sub-one", REGION, "cluster-one")
REGULAR = Part(Capacity.REGULAR, "amd64")
SPOT = Part(Capacity.SPOT, "amd64")
F4S = "Standard_F4s_v2"
# A D4s v5 node as AKS 1.30 reports it with 110 max pods: its capacity, and what the reservation leaves allocatable.
D4S_CAPACITY = {"cpu": 4000, "memory": 16393364 * 1024, "pods": 110}
D4S_ALLOCATABLE = {"cpu": 3860, "memory": 13986964 * 1024, "pods": 110}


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
        os_disk_gb=0,
        store=False,
        pods=None,
        lacks=frozenset(),
    )
    return replace(made, **changes)


def size_capabilities(vcpus: int, available: int, memory_gb: int) -> Dict[str, str]:
    """Give a VM size's capabilities: its vCPUs, how many it runs, its memory, premium disks and host encryption."""
    return {
        "vCPUs": str(vcpus),
        "vCPUsAvailable": str(available),
        "MemoryGB": str(memory_gb),
        "CpuArchitectureType": "x64",
        "PremiumIO": "True",
        "EncryptionAtHostSupported": "True",
    }


def zonal_size(name: str, capabilities: Dict[str, str], offered: bool = True) -> MachineType:
    """Give the VM size name of capabilities as the step compares it, offered in zone 1 alone, or nowhere."""
    zones = frozenset({"1"} if offered else ())
    sku = ComputeSku("virtualMachines", name, "standardEASv5Family", capabilities, zones, offered, frozenset())
    made = azure_type(REGION, sku)
    assert made is not None
    return made


def aks_machine(name: str, pool_name: str = "apps", zone: str = ZONE, **changes: Any) -> Machine:
    """Make a D4s v5 machine of an AKS User pool, in zone 1 unless said."""
    made = machine(name, zone, f"node pool {pool_name}", allocatable=D4S_ALLOCATABLE)
    return replace(made, **changes)


def aks_cluster(before: ClusterState) -> ClusterNodes:
    """Give an AKS cluster of D4s v5 nodes at 1.30 whose allocatable follows the reservation, for 110 pods each."""
    nodes = {
        each.name: Node(each.name, each.labels, each.taints, None, D4S_CAPACITY, each.allocatable, "v1.30.4")
        for each in before.machines
    }
    return ClusterNodes(AZURE, before, nodes, {})


def apps_cluster(*machines: Machine) -> ClusterState:
    """Make the pool apps of machines, by default two D4s v5 in zone 1, and the other pools that machines name."""
    found = machines or (aks_machine("m1"), aks_machine("m2"))
    names = sorted({each.pool.replace("node pool ", "") for each in found})
    return state([pool(name) for name in names], found, [placed(api_pod("web-1", 500, GIB), found[0].name)])


def listed(*types: MachineType) -> Dict[str, MachineType]:
    """Give a region's machine types by name in lowercase: types, and the D4s v5 unless they have it."""
    return {each.name.lower(): each for each in (kind(TYPE), *types)}


def candidates(before: ClusterState, *types: MachineType, part: Part = REGULAR) -> List[str]:
    """Name the candidates a part of an AKS cluster has among types and its own D4s v5, which has no Ultra Disk."""
    planned = plans(aks_cluster(before), listed(*types))
    return sorted(each.kind.name for each in planned.candidates[part])


def prices_of(hourly: Mapping[str, float], spot: Optional[Mapping[str, float]] = None) -> Dict[PriceKey, Price]:
    """Give types' hourly prices in the region: a regular machine's is hourly's, a spot one's spot's, or hourly's."""
    found: Dict[PriceKey, Price] = {}
    for name, price in hourly.items():
        found[(AZURE, REGION, name, Capacity.REGULAR, System.LINUX)] = price
        found[(AZURE, REGION, name, Capacity.SPOT, System.LINUX)] = (spot or hourly)[name]
    return found


def months(before: ClusterState, types: Mapping[str, MachineType], hourly: Mapping[str, float]) -> List[int]:
    """Give what an AKS cluster costs a month before and after the step, with types at their hourly prices."""
    offers = offers_of(CLUSTER, before, plans(aks_cluster(before), types).candidates, prices_of(hourly), Costs())
    after, _ = Pipeline([CheaperTypes(before, offers)]).run(before)
    return [month(before), month(after)]


class PartTest(unittest.TestCase):
    """The part of a machine, as far as the cluster alone tells."""

    def test_a_part_is_an_architecture_bought_one_way(self) -> None:
        """Machines of two pools are in one part; a spot one and an arm64 one are each in another."""
        arm = aks_machine("m4", labels={OS_LABEL: "linux", ARCH_LABEL: "arm64"})
        machines = [aks_machine("m1"), aks_machine("m2", "other"), aks_machine("m3", capacity=Capacity.SPOT), arm]
        found = [part_of(each, {}) for each in machines]
        self.assertEqual(found, [REGULAR, REGULAR, SPOT, Part(Capacity.REGULAR, "arm64")])

    def test_a_machine_that_can_have_no_price_is_in_none(self) -> None:
        """So is one with a GPU, by its type or by what its node gives, and one of another OS or no architecture."""
        gpu = {"standard_nc4as_t4_v3": kind("Standard_NC4as_T4_v3", gpu=True)}
        none: Dict[str, Dict[str, Any]] = {
            "not priced": {"note": "only Linux machines are priced"},
            "no type": {"machine_type": None},
            "no capacity type": {"capacity": None},
            "a GPU by its type": {"machine_type": "Standard_NC4as_T4_v3"},
            "a GPU by its node": {"allocatable": {**D4S_ALLOCATABLE, "nvidia.com/gpu": 1}},
            "an AMD GPU": {"allocatable": {**D4S_ALLOCATABLE, "amd.com/gpu": 1}},
            "Windows": {"labels": {OS_LABEL: "windows", ARCH_LABEL: "amd64"}},
            "no architecture": {"labels": {OS_LABEL: "linux"}},
        }
        for name, changes in none.items():
            with self.subTest(name):
                self.assertIsNone(part_of(aks_machine("m1", **changes), gpu))
        gives_none = aks_machine("m1", allocatable={**D4S_ALLOCATABLE, "nvidia.com/gpu": 0})
        self.assertEqual(part_of(gives_none, gpu), REGULAR)

    def test_each_part_has_its_own_candidates(self) -> None:
        """A cluster of amd64 and arm64 machines on demand and an amd64 one on spot has three parts."""
        arm = aks_machine("m3", "arm", labels={OS_LABEL: "linux", ARCH_LABEL: "arm64"}, machine_type="Standard_D4ps_v5")
        before = apps_cluster(aks_machine("m1"), aks_machine("m2", "spot", capacity=Capacity.SPOT), arm)
        planned = plans(aks_cluster(before), listed(kind("Standard_D4ps_v5", architecture="arm64"), kind(F4S)))
        found = {part: [each.kind.name for each in candidates] for part, candidates in planned.candidates.items()}
        arm64 = Part(Capacity.REGULAR, "arm64")
        self.assertEqual(found, {REGULAR: [TYPE, F4S], SPOT: [TYPE, F4S], arm64: ["Standard_D4ps_v5"]})
        self.assertEqual(planned.reasons, ())


class CandidateFilterTest(unittest.TestCase):
    """A type is a candidate for a part only when it passes every filter."""

    def test_each_filter_leaves_out_its_type(self) -> None:
        """Another architecture, one that bursts, a GPU, other zones, a restricted size, one too small to be a node."""
        types = [
            kind(F4S, memory_gib=8),
            kind("Standard_D4ps_v5", architecture="arm64"),
            kind("Standard_B4ms", burstable=True),
            kind("Standard_NC4as_T4_v3", memory_gib=28, gpu=True),
            kind("Standard_E4s_v5", memory_gib=32, zones=frozenset({OTHER_ZONE, "westeurope-3"})),
            zonal_size("Standard_D4as_v5", size_capabilities(4, 4, 16), offered=False),
            zonal_size("Standard_A1_v2", size_capabilities(1, 1, 2)),
            zonal_size("Standard_A2_v2", size_capabilities(2, 2, 4)),
        ]
        self.assertEqual(candidates(apps_cluster(), *types), ["Standard_A2_v2", TYPE, F4S])

    def test_a_pool_that_bursts_moves_to_types_that_do_not(self) -> None:
        """Five B4ms at $0.166, $606, each a pod of 3 cores: 5 x D4as v5 at $0.149 x 730 = $543.85.

        A B4ms is no candidate even for its own pool.
        """
        burstable = kind("Standard_B4ms", burstable=True)
        machines = [aks_machine(f"m{n}", machine_type="Standard_B4ms", rate=Rate(0.166)) for n in range(5)]
        pods = [placed(api_pod(f"p{n}", 3000, GIB), f"m{n}") for n in range(5)]
        before = state([pool()], machines, pods)
        types = listed(burstable, kind("Standard_D4as_v5"))
        hourly = {TYPE: 0.2, "Standard_B4ms": 0.001, "Standard_D4as_v5": 0.149}
        self.assertEqual(months(before, types, hourly), [606, 544])

    def test_a_node_auto_provisioning_pool_takes_only_what_it_makes(self) -> None:
        """A part with a NodePool's machine, and one of EKS Auto Mode, take no type that lacks what those nodes need."""
        auto = aks_machine("m1", labels={COMPUTE_TYPE_LABEL: AUTO_MODE})
        plain = aks_machine("m2")
        apps, burst, group = pool(), pool("burst", NODE_POOL), pool("apps", NODE_GROUP)
        self.assertEqual(nodes_of([plain], [apps, group]), {NODE})
        self.assertEqual(nodes_of([plain], [apps, burst]), {NODE, PROVISIONED_NODE})
        self.assertEqual(nodes_of([plain, auto], [group, burst]), {NODE, PROVISIONED_NODE, AUTO_MODE_NODE})

    def test_a_type_that_lacks_what_a_parts_nodes_need_is_left_out(self) -> None:
        """Beside a node pool's machines, a constrained size stays a candidate until a NodePool's machine joins them."""
        constrained = kind("Standard_E8-4s_v5", lacks=frozenset({PROVISIONED_NODE}))
        small = kind("Standard_D1_v2", lacks=frozenset({NODE}))
        m1 = aks_machine("m1")
        self.assertEqual(candidates(apps_cluster(m1), constrained, small), [TYPE, "Standard_E8-4s_v5"])
        burst = pool("burst", NODE_POOL)
        both = state([pool(), burst], [m1, replace(aks_machine("m2"), pool=burst.id)], [])
        self.assertEqual(candidates(both, constrained, small), [TYPE])


class ZoneTest(unittest.TestCase):
    """The zones of a part a candidate is offered in, and the disks its machines take there."""

    def test_a_candidate_is_offered_in_the_parts_zones_that_have_it(self) -> None:
        """A part in zones 1 and 2: a type of zones 2 and 3 is offered in zone 2, and one of both in both."""
        before = apps_cluster(aks_machine("m1"), aks_machine("m2", zone=OTHER_ZONE))
        types = listed(
            kind(TYPE, zones=frozenset({ZONE, OTHER_ZONE})), kind(F4S, zones=frozenset({OTHER_ZONE, "westeurope-3"}))
        )
        found = plans(aks_cluster(before), types).candidates[REGULAR]
        self.assertEqual(
            {each.kind.name: set(each.zones) for each in found}, {TYPE: {ZONE, OTHER_ZONE}, F4S: {OTHER_ZONE}}
        )

    def test_a_pool_in_no_zone_needs_a_type_offered_in_the_region(self) -> None:
        """A machine in no zone takes a type the subscription may use in the region; a restricted one is left out."""
        before = apps_cluster(aks_machine("m1", zone="0"), aks_machine("m2", zone="0"))
        types = [kind(F4S, memory_gib=8, regional=True), kind("Standard_D4as_v5", regional=False)]
        self.assertEqual(candidates(before, *types), [F4S])

    def test_a_candidate_gives_its_types_kinds_of_disk_zone_by_zone(self) -> None:
        """Premium disks are the type's everywhere, and Ultra Disk is its zones' or, outside them, the region's."""
        zones = frozenset({ZONE, OTHER_ZONE})
        cases = {
            "both": (kind(TYPE, zones=zones, ultra_zones=frozenset({ZONE})), [{PREMIUM, ULTRA}, {PREMIUM}, None]),
            "no premium disks": (kind(TYPE, zones=zones, premium_io=False), [set(), set(), None]),
            "in the region": (
                kind(TYPE, regional=True, ultra_regional=True, zones=frozenset({OTHER_ZONE})),
                [None, {PREMIUM}, {PREMIUM, ULTRA}],
            ),
        }
        for name, (made, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual([disks_in(made, zone, zones) for zone in (ZONE, OTHER_ZONE, "0")], expected)


class RoomTest(unittest.TestCase):
    """What a candidate gives pods: the least that any of the part's pools would leave on it."""

    def test_a_pool_moves_to_what_its_nodes_show_a_new_machine_gives(self) -> None:
        """Nodes that keep 3,512,832 KiB leave an F4s v2 of 8 GiB 8,388,608 - 383,852 - 3,512,832 KiB: 4,386 MiB.

        Four pods of 1,500m go two to a machine. At 2,100 MiB each two F4s v2 at $0.17 hold them, 2 x 0.17 x 730 =
        $248.20; at 2,250 one F4s v2 holds one, and the two D4s v5 stay at 2 x 0.20 x 730 = $292.
        """
        given = {**D4S_ALLOCATABLE, "memory": 12880532 * 1024}
        types = listed(kind(F4S, memory_gib=8))
        for mebibytes, expected in ((2100, 248), (2250, 292)):
            with self.subTest(mebibytes):
                machines = [aks_machine(name, allocatable=given) for name in ("m1", "m2")]
                pods = [placed(api_pod(f"p-{n}", 1500, mebibytes * MEBIBYTE), f"m{1 + n // 2}") for n in range(4)]
                before = state([pool()], machines, pods)
                self.assertEqual(months(before, types, {TYPE: 0.2, F4S: 0.17}), [292, expected])

    def test_a_new_machine_has_room_for_the_least_of_the_parts_pools(self) -> None:
        """Pool apps' nodes give 110 pod slots and 13,986,964 KiB, pool b's 30 slots and 14,600,000 KiB.

        A new D4s v5 gives the slots of b and the memory of apps, whichever pool it joins.
        """
        few = {**D4S_ALLOCATABLE, "pods": 30, "memory": 14_600_000 * 1024}
        before = apps_cluster(aks_machine("m1"), aks_machine("m2", "b", allocatable=few))
        cluster = aks_cluster(before)
        node = replace(cluster.nodes["m2"], capacity={**D4S_CAPACITY, "pods": 30})
        cluster = replace(cluster, nodes={**cluster.nodes, "m2": node})
        [found] = plans(cluster, listed()).candidates[REGULAR]
        self.assertEqual(found.room.allocatable, {**D4S_ALLOCATABLE, "pods": 30})

    def test_a_pool_moves_to_the_size_that_runs_its_vcpus(self) -> None:
        """Four pods of 3,500m need 14,000m: one E16as v5 holds them, where an E16-4as v5, with 4 vCPUs, holds one.

        Four D4s v5 at $0.40 cost 4 x 0.40 x 730 = $1,168; one E16as v5 at $0.572 costs 0.572 x 730 = $417.56.
        """
        machines = [aks_machine(f"m{index}", rate=Rate(0.4)) for index in (1, 2, 3, 4)]
        pods = [placed(api_pod(f"p-{index}", 3500, GIB), f"m{index}") for index in (1, 2, 3, 4)]
        types = listed(
            zonal_size("Standard_E16-4as_v5", size_capabilities(16, 4, 128)),
            zonal_size("Standard_E16as_v5", size_capabilities(16, 16, 128)),
        )
        hourly = {TYPE: 0.4, "Standard_E16-4as_v5": 0.572, "Standard_E16as_v5": 0.572}
        self.assertEqual(months(state([pool()], machines, pods), types, hourly), [1168, 418])


class UnknownRoomTest(unittest.TestCase):
    """The pools whose nodes don't show what a new machine gives pods."""

    def test_a_part_whose_nodes_show_no_room_has_no_candidates_and_its_reasons(self) -> None:
        """Two pools of a type the list lacks, and one whose nodes give no capacity; each reason once, in order."""
        kinds = {"old-a": "Standard_D4s_v9", "old-b": "Standard_D4s_v9", "bare": TYPE}
        before = apps_cluster(*(aks_machine(name, name, machine_type=each) for name, each in kinds.items()))
        cluster = aks_cluster(before)
        nodes = {**cluster.nodes, "bare": replace(cluster.nodes["bare"], capacity={})}
        planned = plans(replace(cluster, nodes=nodes), listed())
        self.assertEqual(planned.candidates, {})
        self.assertEqual(
            planned.reasons,
            (
                "its Standard_D4s_v5 nodes don't give their capacity",
                "the region's list of machine types has no Standard_D4s_v9",
            ),
        )

    def test_a_pool_without_a_model_gets_its_room_from_the_others_of_its_part(self) -> None:
        """Its nodes stay in the part and it names no reason, unlike the spot part, whose only pool has no model."""
        old = {"machine_type": "Standard_D4s_v9"}
        machines = [aks_machine("m1"), aks_machine("m2", "old", **old), aks_machine("m3", "spot", **old)]
        machines[2] = replace(machines[2], capacity=Capacity.SPOT)
        planned = plans(aks_cluster(apps_cluster(*machines)), listed())
        self.assertEqual([*planned.candidates], [REGULAR])
        self.assertEqual(planned.reasons, ("the region's list of machine types has no Standard_D4s_v9",))


class OfferTest(unittest.TestCase):
    """The offers of a part: its candidates that have a price, bought as its machines are."""

    before = apps_cluster(aks_machine("m1"), aks_machine("m2", "other", capacity=Capacity.SPOT))

    def planned(self, *names: str) -> Dict[Part, Sequence[Candidate]]:
        """Plan types as candidates of a regular part and of a spot part, in zone 1 with premium disks."""
        room = TypeRoom({"cpu": 4000, "memory": 16 * GIB, "pods": 110}, {AZURE_DISK: 8})
        found = tuple(Candidate(kind(name), room, {ZONE: frozenset({PREMIUM})}) for name in names)
        return {REGULAR: found, SPOT: found}

    def test_a_spot_part_is_compared_at_spot_prices(self) -> None:
        """Each part's candidates are priced as its machines are bought; a regular one keeps its spot price beside."""
        planned = Planned({part: tuple(each) for part, each in self.planned(TYPE).items()}, ())
        keys = {(AZURE, REGION, TYPE, capacity, System.LINUX) for capacity in Capacity}
        self.assertEqual(candidate_keys(CLUSTER, planned), keys)
        room, attach, zones = (
            {"cpu": 4000, "memory": 16 * GIB, "pods": 110},
            {AZURE_DISK: 8},
            {ZONE: frozenset({PREMIUM})},
        )
        found = offers_of(CLUSTER, self.before, planned.candidates, prices_of({TYPE: 0.2}, {TYPE: 0.05}), Costs())
        self.assertEqual(
            found,
            {
                REGULAR: [Offer(TYPE, Rate(0.2, spot=0.05), room, attach, zones)],
                SPOT: [Offer(TYPE, Rate(0.05), room, attach, zones)],
            },
        )

    def test_a_candidate_without_a_price_is_not_offered(self) -> None:
        """The price list has no price for the F4s v2, so it can't be compared."""
        planned = Planned({part: tuple(each) for part, each in self.planned(TYPE, F4S).items()}, ())
        prices = prices_of({TYPE: 0.2})
        prices.update({(AZURE, REGION, F4S, capacity, System.LINUX): "not in the price list" for capacity in Capacity})
        found = offers_of(CLUSTER, self.before, planned.candidates, prices, Costs())
        self.assertEqual([each.machine_type for each in found[REGULAR]], [TYPE])


@dataclass(frozen=True)
class ByPool:
    """What a new machine costs besides its price by pool, whatever its type; today's cost nothing more."""

    by_pool: Mapping[str, Optional[Extra]]
    notes: Tuple[str, ...] = ()

    def machine(self, machine: Machine) -> Extra:
        """Give nothing."""
        return Extra()

    def new(self, pool: str, kind: MachineType) -> Optional[Extra]:
        """Give what a new machine costs in a pool."""
        return self.by_pool[pool]

    def system(self, machine: Machine) -> System:
        """Give Linux, which every machine's price holds."""
        return System.LINUX

    def hold(self, machine: Machine) -> Optional[Hold]:
        """Give None."""
        return None


class OfferCostTest(unittest.TestCase):
    """What an offer costs besides its price: the most it costs in a pool of its part."""

    def offered(self, **by_pool: Optional[Extra]) -> List[Rate]:
        """Give the rates of the D4s v5 as offered to a regular part of pools apps and batch, and a spot pool's."""
        before = apps_cluster(
            aks_machine("m1"), aks_machine("m2", "batch"), aks_machine("m3", "spot", capacity=Capacity.SPOT)
        )
        extras = ByPool({f"node pool {name}": extra for name, extra in by_pool.items()})
        planned = plans(aks_cluster(before), listed())
        found = offers_of(CLUSTER, before, planned.candidates, prices_of({TYPE: 0.2}), extras)
        return [each.rate for each in found[REGULAR]]

    def test_the_dearest_pool_of_the_part_counts(self) -> None:
        """$21.68 in apps and $41.81 in batch: $41.81. The spot pool's $80.54 is another part's."""
        found = self.offered(apps=Extra(21.68), batch=Extra(41.81, uncounted=(1, 0)), spot=Extra(80.54))
        self.assertEqual(found, [Rate(0.2, disk=41.81, spot=0.2)])
        apps, batch = Extra(21.68, uncounted=(1, 4)), Extra(9.6, 0.03764, (1, 4))
        found = self.offered(apps=apps, batch=batch, spot=None)
        self.assertEqual(found, [Rate(0.2, 0.03764, 21.68, 0.2, (1, 4))])

    def test_a_type_that_one_of_the_pools_can_not_price_is_not_offered(self) -> None:
        """Its disk has no list price there."""
        self.assertEqual(self.offered(apps=Extra(21.68), batch=None, spot=Extra()), [])


class MovedTest(unittest.TestCase):
    """The step as a whole, on parts planned from the nodes."""

    def test_two_machines_at_020_become_one_at_030(self) -> None:
        """Two D4s v5 at $0.20 hold four pods of 1500m and 4 GiB, and so does one D8s v5 at $0.30: $292 to $219.

        A D8s v5 leaves pods 8,000 - 180 = 7,820m at AKS 1.30, and the four ask for 6,000m.
        """
        pods = [placed(api_pod(f"p-{n}", 1500, 4 * GIB), f"m{1 + n // 2}") for n in range(4)]
        before = state([pool()], [aks_machine("m1"), aks_machine("m2")], pods)
        types = listed(kind("Standard_D8s_v5", 8, 32))
        self.assertEqual(months(before, types, {TYPE: 0.2, "Standard_D8s_v5": 0.3}), [292, 219])
