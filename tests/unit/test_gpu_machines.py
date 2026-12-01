"""The customer's own step on GPU machines: the types one may become, which of them it becomes, and what that saves."""

import unittest
from dataclasses import replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from tests.unit.fleet import GIB, Costs, api_pod, disk, local_volume, machine, placed, pool, state, taint
from tests.unit.test_cheaper_types import CLUSTER, REGION, ZONE, kind, prices_of
from tests.unit.test_quiet_times import WEB
from tests.unit.test_windows import win
from zoorik.cloud.gpus import Gpus
from zoorik.cloud.keys import AWS, AZURE
from zoorik.format import MEBIBYTE
from zoorik.kubectl.objects import (
    DO_NOT_SCHEDULE,
    AffinityTerm,
    Container,
    HostPort,
    InitContainer,
    LabelSelector,
    Node,
    NodeSelectorTerm,
    Requirement,
    SpreadConstraint,
)
from zoorik.kubernetes.allocatable import ClusterNodes
from zoorik.kubernetes.assessment import Price, PriceKey, gpu_offers, offered
from zoorik.kubernetes.catalogue import (
    AUTO_MODE_NODE,
    AZURE_DISK,
    DATA_DISKS,
    EBS,
    NODE,
    OWN,
    PREMIUM,
    PROVISIONED_NODE,
    SPOT_NODE,
    ULTRA,
    EniPods,
    MachineType,
    Slots,
)
from zoorik.kubernetes.collect import AUTO_MODE, COMPUTE_TYPE_LABEL
from zoorik.kubernetes.extras import Extra
from zoorik.kubernetes.manual import fleet_rows
from zoorik.kubernetes.model import JOBS_POOL, ClusterId, ClusterState, Hold, Machine, Pod, Rate, Workload
from zoorik.kubernetes.one_pool import read_labels
from zoorik.kubernetes.placement import ARCH_LABEL, HOSTNAME
from zoorik.kubernetes.shares import Freed
from zoorik.kubernetes.steps import Pipeline, month
from zoorik.kubernetes.steps.cheaper_types import Planned
from zoorik.kubernetes.steps.gpu_machines import GPU_MACHINE, GpuMachines, gpu_plans, unread_gpus
from zoorik.kubernetes.steps.spot import Spot
from zoorik.pricing.machines import Capacity, System
from zoorik.savings import Item, Kind, Place, Saving

HERE = Place(AZURE, "sub-one", "westeurope", "cluster-one")
GPU = pool("gpu")
APP = Workload("Deployment", "shop", "trainer")
NVIDIA = "nvidia.com/gpu"
NONE = Costs()
T4 = Gpus("NVIDIA", "T4", 16384, 1)
NC4, NC8, NC16, NC64 = (f"Standard_NC{vcpus}as_T4_v3" for vcpus in (4, 8, 16, 64))
PRICES = {NC4: 0.658, NC8: 0.94, NC16: 1.505, NC64: 5.447}
# An NC16as T4 v3 node at AKS 1.30 and 110 pods: 109 GiB of its 110, and it keeps 260m of its CPU and 2,350 MiB.
CAPACITY = {"cpu": 16000, "memory": 109 * GIB, "pods": 110}
ALLOCATABLE = {"cpu": 15740, "memory": 109 * GIB - 2350 * MEBIBYTE, "pods": 110, NVIDIA: 1}


def t4(name: str, vcpus: int, memory_gib: int, **changes: Any) -> MachineType:
    """Make a size with one T4 and two data disks for each vCPU, up to 32, offered in zone 1."""
    attach = {AZURE_DISK: Slots(DATA_DISKS, min(32, 2 * vcpus))}
    return replace(kind(name, vcpus, memory_gib, gpu=True, gpus=T4, attach=attach), **changes)


SIZES = (t4(NC4, 4, 28), t4(NC8, 8, 56), t4(NC16, 16, 110), t4(NC64, 64, 440, gpus=replace(T4, count=4)))


def listed(*types: MachineType) -> Dict[str, MachineType]:
    """Give the T4 sizes by name in lowercase, with types in place of those of the same name."""
    return {each.name.lower(): each for each in (*SIZES, *types)}


def gpu(name: str, in_pool: str = GPU.id, **changes: Any) -> Machine:
    """Make an NC16as T4 v3 machine at $1.505 an hour, $1,098.65 a month."""
    made = machine(name, ZONE, in_pool, hourly=1.505, machine_type=NC16, allocatable=ALLOCATABLE, open=False)
    return replace(made, **changes)


def asking(cpu: int = 2000, memory: int = 16 * GIB, **more: int) -> Tuple[Container, ...]:
    """Make a container that asks for cpu, memory, a GPU, and more."""
    return (Container("app", {"cpu": cpu, "memory": memory, NVIDIA: 1, **more}, {}, ()),)


def app(name: str, on: str, cpu: int = 2000, memory: int = 16 * GIB, **changes: Any) -> Pod:
    """Place a pod that asks for a GPU on a machine of the GPU pool, as its rules read the machine's labels."""
    source = replace(api_pod(name, containers=asking(cpu, memory)), **changes)
    return replace(placed(source, on, GPU.id, APP), reads=read_labels(source))


def one(pod: Optional[Pod] = None, **changes: Any) -> ClusterState:
    """Give a cluster of one NC16as T4 v3 machine, with changes, that holds the pod."""
    return state([GPU], [gpu("g1", **changes)], [app("a", "g1") if pod is None else pod])


def nodes_of(today: ClusterState) -> ClusterNodes:
    """Give the AKS cluster with its nodes' capacity, each with room for 32 data disks."""
    nodes = {
        each.name: Node(each.name, each.labels, each.taints, None, CAPACITY, each.allocatable, "v1.30.4")
        for each in today.machines
    }
    return ClusterNodes(AZURE, today, nodes, {name: {AZURE_DISK: 32} for name in nodes})


def step(
    today: ClusterState,
    types: Optional[Mapping[str, MachineType]] = None,
    prices: Optional[Mapping[PriceKey, Price]] = None,
    costs: Costs = NONE,
) -> GpuMachines:
    """Make the step for a cluster's GPU machines, at the list prices unless said."""
    found = listed() if types is None else types
    planned = Planned({}, (), gpu_plans(nodes_of(today), found))
    hourly = offered(prices or prices_of(PRICES), {(AZURE, CLUSTER.account, REGION): found})
    return GpuMachines(gpu_offers(CLUSTER, today, planned, hourly, costs), unread_gpus(today, found))


def left(today: ClusterState, **changes: Any) -> ClusterState:
    """Give what the step leaves."""
    return step(today, **changes).apply(today)


def types_of(found: ClusterState) -> List[Optional[str]]:
    """Give the machines' types, in order."""
    return [each.machine_type for each in found.machines]


class PlansTest(unittest.TestCase):
    """The types a GPU machine may become, whatever they cost."""

    def names(self, today: ClusterState, *types: MachineType) -> List[str]:
        """Name the candidates of the machine g1 among the T4 sizes and types."""
        return [each.kind.name for each in gpu_plans(nodes_of(today), listed(*types)).get("g1", ())]

    def test_the_other_types_with_the_same_gpus(self) -> None:
        """Not one with four of them, another GPU, less memory on it, another maker, or a GPU not known to be whole."""
        others = [
            t4("A10", 4, 28, gpus=Gpus("NVIDIA", "A10", 16384, 1)),
            t4("Small", 4, 28, gpus=Gpus("NVIDIA", "T4", 8192, 1)),
            t4("Other", 4, 28, gpus=Gpus("AMD", "T4", 16384, 1)),
            t4("Part", 4, 28, gpus=None),
            kind("None", 4, 28),
        ]
        self.assertEqual(self.names(one(), *others), [NC4, NC8])

    def test_a_candidate_is_offered_where_the_machine_is_and_takes_its_pools_nodes(self) -> None:
        """Nor one of another architecture, in another zone, or one AKS takes for no node."""
        others = {
            "arm": t4(NC4, 4, 28, architecture="arm64"),
            "zone": t4(NC4, 4, 28, zones=frozenset({"westeurope-2"})),
            "node": t4(NC4, 4, 28, lacks=frozenset({NODE})),
        }
        for name, other in others.items():
            with self.subTest(name):
                self.assertEqual(self.names(one(), other), [NC8])

    def test_what_made_the_machine_makes_the_new_one_too(self) -> None:
        """A type that node auto-provisioning or EKS Auto Mode doesn't make is no candidate for a machine of theirs."""
        nap = pool("gpu", "NodePool")
        cases: Sequence[Tuple[str, ClusterState]] = (
            (PROVISIONED_NODE, state([nap], [gpu("g1", nap.id)], [])),
            (AUTO_MODE_NODE, one(labels={COMPUTE_TYPE_LABEL: AUTO_MODE})),
        )
        for lacks, today in cases:
            with self.subTest(lacks):
                other = t4(NC4, 4, 28, lacks=frozenset({lacks}))
                self.assertEqual((self.names(today, other), self.names(one(), other)), ([NC8], [NC4, NC8]))

    def test_a_machine_whose_gpus_are_shared_has_none(self) -> None:
        """It gives pods four of its one, none of them, or a kind beside it; one whose type isn't known has none too."""
        rooms: Mapping[str, Dict[str, int]] = {
            "time slices": {NVIDIA: 4},
            "none": {NVIDIA: 0},
            "two kinds": {NVIDIA: 1, "amd.com/gpu": 1},
        }
        for name, given in rooms.items():
            with self.subTest(name):
                self.assertEqual(self.names(one(allocatable={**ALLOCATABLE, **given})), [])
        self.assertEqual(self.names(one(machine_type=None)), [])
        self.assertEqual(self.names(one(machine_type="Standard_Other")), [])
        amd = {"cpu": 15740, "memory": 100 * GIB, "pods": 110, "amd.com/gpu": 1, NVIDIA: 0}
        self.assertEqual(self.names(one(allocatable=amd)), [NC4, NC8])

    def test_what_a_new_machine_gives(self) -> None:
        """An NC4as keeps 140m and 2,350 MiB, and lacks 1 GiB of its 28 as the node does: 3.86 cores and 24.7 GiB.

        It has the GPU, and the data disks of its size; the machine's zone has premium disks, and Ultra Disk where the
        size does.
        """
        today = one()
        [small, _] = gpu_plans(nodes_of(today), listed(t4(NC4, 4, 28, ultra_zones=frozenset({ZONE}))))["g1"]
        room = {"cpu": 3860, "memory": 27 * GIB - 2350 * MEBIBYTE, "pods": 110, NVIDIA: 1}
        self.assertEqual((small.room.allocatable, small.room.attach), (room, {AZURE_DISK: 8}))
        self.assertEqual(small.zones, {ZONE: frozenset({PREMIUM, ULTRA})})

    def test_a_type_that_keeps_all_it_has_is_no_candidate(self) -> None:
        """A size of 1 GiB, which the nodes' 1 GiB that is lost leaves nothing of."""
        self.assertEqual(self.names(one(), t4(NC4, 4, 1)), [NC8])


class StepTest(unittest.TestCase):
    """The step on machines of 16 cores and 110 GiB with a T4, $1,098.65 each."""

    def row(self, today: ClusterState) -> Saving:
        """Give the step's row."""
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [step(today)], [Spot()])
        return row

    def test_five_machines_become_the_cheapest_type_that_holds_their_pods(self) -> None:
        """A pod of 2 cores and 16 GiB on each: 5 x 1,098.65 = 5,493.25 to 5 x 480.34 = 2,401.70, so 3,091 a month."""
        machines = [gpu(f"g{number}") for number in range(1, 6)]
        today = state([GPU], machines, [app(each.name, each.name) for each in machines])
        after = left(today)
        self.assertEqual((month(today), month(after)), (5493, 2402))
        self.assertEqual(types_of(after), [NC4] * 5)
        self.assertEqual(
            self.row(today),
            Saving(
                "Cheaper GPU machines",
                "",
                "Add a pool of the cheaper type and move the GPU apps to it.",
                (Item(Kind.POOL, "gpu", HERE, f"5 machines to {NC4}", 3091),),
            ),
        )

    def test_a_pod_that_is_too_large_for_the_cheapest_takes_the_next(self) -> None:
        """6 cores are on an NC8as, 0.94 x 730 = 686.20; so are 25 GiB, where an NC4as has 24.7; 100 GiB stay."""
        sizes = {(6000, 16 * GIB): (NC8, 686), (2000, 25 * GIB): (NC8, 686), (2000, 100 * GIB): (NC16, 1099)}
        for (cpu, memory), expected in sizes.items():
            with self.subTest(cpu=cpu, memory=memory):
                after = left(one(app("a", "g1", cpu, memory)))
                self.assertEqual((types_of(after), month(after)), ([expected[0]], expected[1]))

    def test_every_pod_of_the_machine_counts_and_so_do_its_daemonsets(self) -> None:
        """2 cores and 1 fit an NC4as's 3.86; with a DaemonSet's 1 core they don't, and an NC8as's 7.82 take them."""
        agent = placed(api_pod("agent", 1000, GIB, ("DaemonSet", "agent")), "g1", GPU.id)
        beside = placed(api_pod("b", 1000, GIB), "g1", GPU.id, WEB)
        pods = [app("a", "g1"), beside]
        self.assertEqual(types_of(left(state([GPU], [gpu("g1")], pods))), [NC4])
        self.assertEqual(types_of(left(state([GPU], [gpu("g1")], [*pods, agent]))), [NC8])

    def test_a_pool_whose_daemonsets_dont_fit_a_type_has_no_machine_of_it(self) -> None:
        """Four cores of them are more than the 3.86 of an NC4as, whatever else is on the machine."""
        agent = placed(api_pod("agent", 4000, GIB, ("DaemonSet", "agent")), "g1", GPU.id)
        self.assertEqual(types_of(left(state([GPU], [gpu("g1")], [agent]))), [NC8])

    def test_a_machine_with_four_gpus_stays_for_a_pod_that_asks_for_one(self) -> None:
        """No type with four T4s is cheaper, and one with one T4 isn't the same."""
        today = one(machine_type=NC64, rate=Rate(5.447), allocatable={**ALLOCATABLE, NVIDIA: 4})
        self.assertIs(left(today), today)

    def test_nothing_changes_where_nothing_is_cheaper(self) -> None:
        """The machine is of the cheapest type, another costs the same, or others cost more with their disks.

        An NC4as and an NC8as with a disk of $700 cost 1,180.34 and 1,386.20, more than the machine's 1,098.65.
        """
        cheapest = one(machine_type=NC4, rate=Rate(0.658))
        self.assertIs(left(cheapest), cheapest)
        equal = one(rate=Rate(0.658))
        self.assertIs(left(equal), equal)
        today = one()
        self.assertIs(left(today, costs=Costs(dict.fromkeys((NC4, NC8), Extra(disk=700.0)))), today)

    def test_the_cheapest_is_taken_and_of_two_that_cost_the_same_the_first_by_name(self) -> None:
        """An NC8as at 0.5 is cheaper than an NC4as at 0.658, whichever is listed first; at 0.658 it isn't taken."""
        for hourly, expected in ((0.5, NC8), (0.658, NC4)):
            for types in (listed(), dict(reversed(list(listed().items())))):
                with self.subTest(hourly, first=next(iter(types))):
                    after = left(one(), types=types, prices=prices_of({**PRICES, NC8: hourly}))
                    self.assertEqual(types_of(after), [expected])

    def test_a_machine_costs_its_disk_and_fees_before_and_after(self) -> None:
        """An NC4as with a disk of $100 and a fee of $0.03 costs 480.34 + 100 + 21.90 = 602.24, less than 686.20."""
        after = left(one(), costs=Costs({NC4: Extra(disk=100.0, fee=0.03)}))
        self.assertEqual((types_of(after), month(after)), ([NC4], 602))

    def test_no_machine_gets_a_cost_that_the_run_cant_price(self) -> None:
        """An NC4as with an unknown disk isn't taken in place of a machine with a known one, but an NC8as is."""
        unknown = Costs({NC4: Extra(uncounted=(1, 0))})
        self.assertEqual(types_of(left(one(), costs=unknown)), [NC8])
        self.assertEqual(types_of(left(one(rate=Rate(1.505, uncounted=(1, 0))), costs=unknown)), [NC4])

    def test_a_type_without_a_price_isnt_taken(self) -> None:
        """An NC8as is then the cheapest; a machine that has no price itself stays."""
        prices = {**prices_of(PRICES), (AZURE, REGION, NC4, Capacity.REGULAR, System.LINUX): "no list price"}
        self.assertEqual(types_of(left(one(), prices=prices)), [NC8])
        unpriced = one(rate=None, note="no list price")
        self.assertIs(left(unpriced), unpriced)

    def test_a_type_that_the_pools_settings_dont_run_isnt_taken(self) -> None:
        """As where EKS Auto Mode has no fee for it."""

        class None4(Costs):
            """Costs that know no NC4as."""

            def new(self, pool: str, kind: MachineType) -> Optional[Extra]:
                """Give what a new machine costs; None for an NC4as."""
                return None if kind.name == NC4 else Extra()

        self.assertEqual(types_of(left(one(), costs=None4())), [NC8])

    def test_a_machine_on_spot_is_compared_at_spot_prices(self) -> None:
        """At 0.4 its 292 is less than an NC8as's 0.45, 328.50, and more than an NC4as's 0.32, 233.60.

        An NC4as that has no spot machines isn't taken, and then nothing is cheaper.
        """
        today = one(capacity=Capacity.SPOT, rate=Rate(0.4))
        spot = prices_of(PRICES, {NC4: 0.32, NC8: 0.45, NC16: 0.4, NC64: 2.0})
        after = left(today, prices=spot)
        self.assertEqual((month(today), month(after), types_of(after)), (292, 234, [NC4]))
        self.assertIs(after.machines[0].capacity, Capacity.SPOT)
        regular = listed(t4(NC4, 4, 28, lacks=frozenset({SPOT_NODE})))
        self.assertIs(left(today, types=regular, prices=spot), today)

    def test_an_aws_machine(self) -> None:
        """A g5.2xlarge at $1.212 with a pod of 2 cores and 8 GiB becomes a g5.xlarge at $1.006.

        884.76 to 734.38: 885 - 734 = $151. The VPC CNI gives both 4 interfaces of 15 addresses, 58 pods.
        """
        a10 = Gpus("NVIDIA", "A10G", 24576, 1)
        kinds = [
            kind(name, vcpus, memory, gpu=True, gpus=a10, attach={EBS: Slots(OWN, 25)}, pods=EniPods(4, 14))
            for name, vcpus, memory in (("g5.2xlarge", 8, 32), ("g5.xlarge", 4, 16))
        ]
        types = {each.name: each for each in kinds}
        room = {"cpu": 7910, "memory": 30 * GIB, "pods": 58, NVIDIA: 1}
        today = state(
            [GPU],
            [gpu("g1", machine_type="g5.2xlarge", rate=Rate(1.212), allocatable=room)],
            [app("a", "g1", 2000, 8 * GIB)],
        )
        capacity = {"cpu": 8000, "memory": 31 * GIB, "pods": 58}
        node = Node("g1", today.machines[0].labels, (), None, capacity, room, "v1.30.4-eks-a737599")
        plans = gpu_plans(ClusterNodes(AWS, today, {"g1": node}, {"g1": {EBS: 25}}), types)
        prices: Dict[PriceKey, Price] = {
            (AWS, "us-east-1", name, capacity, System.LINUX): price
            for name, price in (("g5.2xlarge", 1.212), ("g5.xlarge", 1.006))
            for capacity in Capacity
        }
        cluster = ClusterId(AWS, "111122223333", "us-east-1", "cluster-one")
        offers = gpu_offers(cluster, today, Planned({}, (), plans), prices, Costs())
        after = GpuMachines(offers, ()).apply(today)
        self.assertEqual((month(today), month(after), types_of(after)), (885, 734, ["g5.xlarge"]))

    def test_a_machine_that_a_job_has_to_itself_stays(self) -> None:
        """It has the machine only for the hours it runs, and goes by no offer of today's."""
        today = one()
        jobs = replace(gpu("new/job/1", JOBS_POOL), rate=Rate(0.1))
        both = replace(today, machines=(*today.machines, jobs))
        self.assertEqual(step(today).apply(both).machines[1:], (jobs,))

    def test_a_machine_that_is_charged_for_all_the_same_stays(self) -> None:
        """One on reserved capacity or a dedicated host is paid for whatever else runs; of one not known, none is."""
        for hold, stays in ((Hold.RESERVATION, True), (Hold.HOST, True), (Hold.UNKNOWN, False)):
            with self.subTest(hold):
                today = one()
                held = replace(today, machines=tuple(replace(each, hold=hold) for each in today.machines))
                self.assertEqual(step(today).apply(held) is held, stays)

    def test_other_machines_stay(self) -> None:
        """A Linux machine, a Windows one, and a GPU machine beside the one that changes."""
        others = [machine("m1", machine_type="Standard_D4s_v5"), win("w1")]
        a10 = gpu("g2", machine_type="Other")
        today = state([pool(), pool("win"), GPU], [*others, gpu("g1"), a10], [app("a", "g1")])
        after = step(today).apply(today)
        self.assertEqual((after.machines[:2], after.machines[3]), (tuple(others), a10))
        self.assertEqual(after.machines[2].machine_type, NC4)
        self.assertEqual(after.pods, today.pods)

    def test_the_machine_as_it_becomes(self) -> None:
        """It keeps its name and pool, and has the type's name, room, data disks, price and, in its labels, GPUs."""
        own = {"agentpool": "gpu", "nvidia.com/gpu.product": "Tesla-T4"}
        gone = {"kubernetes.azure.com/sku-cpu": "16", "nvidia.com/gpu.machine": "Virtual-Machine"}
        old = gpu("g1", labels={**gpu("g1").labels, **own, **gone})
        other = gpu("g2", labels={**old.labels, HOSTNAME: "g2"})
        new, _ = left(state([GPU], [old, other], [app("a", "g1")])).machines
        self.assertEqual((new.name, new.pool, new.open, new.rate), ("g1", GPU.id, False, Rate(0.658, spot=0.658)))
        self.assertEqual((new.allocatable["cpu"], new.allocatable[NVIDIA], new.attach), (3860, 1, {AZURE_DISK: 8}))
        self.assertEqual(new.gives, {PREMIUM})
        names = {"node.kubernetes.io/instance-type": NC4, "beta.kubernetes.io/instance-type": NC4}
        kept = {key: value for key, value in old.labels.items() if key not in gone}
        self.assertEqual(new.labels, {**kept, **names})

    def test_the_saving_is_split_between_the_pools_by_what_each_costs_less(self) -> None:
        """Two machines of gpu become NC4as, 2 x 618.31 = 1,236.62 less, and one of batch an NC8as, 412.45 less.

        3,295.95 to 1,646.88, so the row has 2,197 + 1,099 - 961 - 686 = 1,649, split as 1,236.62 to 412.45.
        """
        batch = pool("batch")
        machines = [gpu("g1"), gpu("g2"), gpu("g3", batch.id)]
        pods = [app("a", "g1"), app("b", "g2"), replace(app("c", "g3", 6000), pool=batch.id)]
        self.assertEqual(
            self.row(state([GPU, batch], machines, pods)).items,
            (
                Item(Kind.POOL, "gpu", HERE, f"2 machines to {NC4}", 1237),
                Item(Kind.POOL, "batch", HERE, f"1 machine to {NC8}", 412),
            ),
        )

    def test_a_pools_machines_may_become_several_types(self) -> None:
        """One holds 2 cores, the other 6: both are named, the types in order, and 1,236.62 + ... is their sum."""
        today = state([GPU], [gpu("g1"), gpu("g2")], [app("a", "g1", 6000), app("b", "g2")])
        after = left(today)
        [changed] = step(today).changed(today, after).values()
        self.assertEqual(changed.change, f"1 machine to {NC4}, 1 machine to {NC8}")
        # 1,098.65 - 480.34 = 618.31, and 1,098.65 - 686.20 = 412.45.
        self.assertEqual(changed.freed, Freed(61831 + 41245, 0))

    def test_a_machine_that_is_gone_is_no_change(self) -> None:
        """A row only has machines that change their type."""
        today = state([GPU], [gpu("g1"), gpu("g2")], [])
        self.assertEqual(step(today).changed(today, replace(today, machines=today.machines[:1])), {})


class PodsTest(unittest.TestCase):
    """Which pods keep a machine as it is."""

    def moves(self, pod: Pod, **changes: Any) -> bool:
        """Tell whether a machine, with changes, that holds the pod becomes an NC4as."""
        return types_of(left(one(pod, **changes))) == [NC4]

    def test_a_pod_that_may_not_move(self) -> None:
        """Its machine stays; a pod that may doesn't keep it."""
        pod = app("a", "g1")
        self.assertTrue(self.moves(pod))
        self.assertFalse(self.moves(replace(pod, stays="nothing recreates it")))

    def test_a_pod_that_asks_for_what_the_type_doesnt_give(self) -> None:
        """Another device, hugepages, or ephemeral storage beyond what the nodes of the pool show."""
        for key in ("vpc.amazonaws.com/efa", "hugepages-2Mi", "ephemeral-storage"):
            with self.subTest(key):
                source = api_pod("a", containers=asking(**{key: 1}))
                self.assertFalse(self.moves(placed(source, "g1", GPU.id, APP)))
        source = api_pod("a", containers=asking(**{"ephemeral-storage": 10 * GIB}))
        pod = placed(source, "g1", GPU.id, APP)
        self.assertTrue(self.moves(pod, allocatable={**ALLOCATABLE, "ephemeral-storage": 100 * GIB}))

    def test_a_pod_whose_use_isnt_known_to_be_within_what_it_asks_for(self) -> None:
        """It asks for no CPU or no memory, and has no usage reading, or it uses more than its machine has room for."""
        pod = app("a", "g1")
        self.assertFalse(self.moves(app("a", "g1", 0)))
        self.assertFalse(self.moves(app("a", "g1", 2000, 0)))
        self.assertFalse(self.moves(replace(pod, held=True)))
        self.assertTrue(self.moves(replace(app("a", "g1", 0), sized=True)))

    def test_each_container_that_runs_has_to_ask_or_the_pod_itself(self) -> None:
        """A start-up container needn't, and neither need any of a pod that asks for both as a whole."""
        quiet = Container("quiet", {}, {}, ())
        both = api_pod("a", containers=(*asking(), quiet))
        self.assertFalse(self.moves(placed(both, "g1", GPU.id, APP)))
        whole = replace(both, requests={"cpu": 2000, "memory": 16 * GIB})
        self.assertTrue(self.moves(placed(whole, "g1", GPU.id, APP)))
        half = replace(both, requests={"cpu": 2000})
        self.assertFalse(self.moves(placed(half, "g1", GPU.id, APP)))
        start = api_pod("a", containers=asking(), init_containers=(InitContainer("setup", {}, {}, (), False),))
        self.assertTrue(self.moves(placed(start, "g1", GPU.id, APP)))
        sidecar = replace(start, init_containers=(InitContainer("proxy", {}, {}, (), True),))
        self.assertFalse(self.moves(placed(sidecar, "g1", GPU.id, APP)))

    def test_a_pod_bound_to_its_machine(self) -> None:
        """By its name, as a label or a field, or by a volume."""
        name = (NodeSelectorTerm((), (Requirement("metadata.name", "In", ("g1",)),)),)
        self.assertFalse(self.moves(app("a", "g1", node_selector={HOSTNAME: "g1"})))
        self.assertFalse(self.moves(app("a", "g1", node_affinity=name)))
        self.assertFalse(self.moves(replace(app("a", "g1"), volumes=(local_volume("v", "g1"),))))

    def test_the_volumes_of_its_pods(self) -> None:
        """An NC4as attaches 8 data disks, over all the machine's pods, an NC8as 16, and one takes Ultra Disk or not."""
        disks = tuple(disk(f"d{number}") for number in range(9))
        pods = [replace(app("a", "g1"), volumes=disks[:8]), placed(api_pod("b"), "g1", GPU.id, WEB)]
        self.assertEqual(types_of(left(state([GPU], [gpu("g1")], pods))), [NC4])
        pods[1] = replace(pods[1], volumes=disks[8:])
        self.assertEqual(types_of(left(state([GPU], [gpu("g1")], pods))), [NC8])
        ultra = replace(app("a", "g1"), needs=frozenset({ULTRA}))
        self.assertFalse(self.moves(ultra))
        types = listed(t4(NC4, 4, 28, ultra_zones=frozenset({ZONE})))
        self.assertEqual(types_of(left(one(ultra), types=types)), [NC4])

    def test_a_pod_that_reads_the_machines_type(self) -> None:
        """One that the type's name leaves out, or whose label may change with it; not one that has the new name too."""
        name = "node.kubernetes.io/instance-type"
        names = (NodeSelectorTerm((Requirement(name, "In", (NC16, NC4)),), ()),)
        self.assertTrue(self.moves(app("a", "g1", node_affinity=names)))
        labels = {
            **gpu("g1").labels,
            name: NC16,
            "kubernetes.azure.com/sku-memory": "118111600640",
            "karpenter.azure.com/sku-family": "N",
            "nvidia.com/gpu.machine": "Standard-PC",
        }
        for key in labels.keys() - gpu("g1").labels.keys():
            with self.subTest(key):
                pod = app("a", "g1", node_selector={key: labels[key]})
                self.assertFalse(self.moves(pod, labels=labels))
        absent = (NodeSelectorTerm((Requirement("kubernetes.azure.com/sku-cpu", "DoesNotExist", ()),), ()),)
        self.assertFalse(self.moves(app("a", "g1", node_affinity=absent)))

    def test_a_pod_that_reads_the_machines_gpus(self) -> None:
        """Their labels are the same on the new type, even where the pool has machines with other GPUs."""
        labels = {
            "kubernetes.azure.com/accelerator": "nvidia",
            "karpenter.azure.com/sku-gpu-count": "1",
            "karpenter.azure.com/sku-gpu-name": "T4",
            "karpenter.k8s.aws/instance-gpu-memory": "16384",
            "eks.amazonaws.com/instance-gpu-name": "t4",
            "feature.node.kubernetes.io/pci-10de.present": "true",
            "nvidia.com/gpu.product": "Tesla-T4",
        }
        for key, value in labels.items():
            with self.subTest(key):
                mine = gpu("g1", labels={**gpu("g1").labels, key: value})
                other = gpu("g2", labels={**gpu("g2").labels, key: "other"}, machine_type="Other")
                today = state([GPU], [mine, other], [app("a", "g1", node_selector={key: value})])
                self.assertEqual(types_of(left(today)), [NC4, "Other"])

    def test_a_pod_that_reads_a_label_only_some_of_the_pools_machines_have(self) -> None:
        """The new machine may have it or not; a label they all have, and one none has, are known."""
        mine = gpu("g1", labels={**gpu("g1").labels, "team": "a", "tier": "x"})
        other = gpu("g2", labels={**gpu("g2").labels, "tier": "x"})
        none = (NodeSelectorTerm((Requirement("other", "DoesNotExist", ()),), ()),)
        for changes, expected in (
            ({"node_selector": {"team": "a"}}, NC16),
            ({"node_selector": {"tier": "x"}}, NC4),
            ({"node_affinity": none}, NC4),
        ):
            with self.subTest(changes=changes):
                after = left(state([GPU], [mine, other], [app("a", "g1", **changes)]))
                self.assertEqual(types_of(after), [expected, NC4])
        off = (NodeSelectorTerm((Requirement("team", "DoesNotExist", ()),), ()),)
        after = left(state([GPU], [mine, other], [app("a", "g2", node_affinity=off)]))
        self.assertEqual(types_of(after), [NC4, NC16])

    def test_machines_bought_another_way_or_elsewhere_arent_like_it(self) -> None:
        """A pod on a regular machine that selects that isn't kept on it by a machine of the pool on spot.

        Nor is one in zone 1 by a machine in another zone, one on amd64 by an arm64 machine, or one by another pool's.
        """
        key = "karpenter.sh/capacity-type"
        mine = gpu("g1", labels={**gpu("g1").labels, key: "on-demand"})
        others = (
            gpu("g2", capacity=Capacity.SPOT, labels={**gpu("g2").labels, key: "spot"}, rate=Rate(0.1)),
            gpu("g2", zone="westeurope-2", labels={**gpu("g2").labels, key: "other"}),
            gpu("g2", labels={**gpu("g2").labels, key: "other", ARCH_LABEL: "arm64"}),
            gpu("g2", pool("batch").id, labels={**gpu("g2").labels, key: "other"}),
        )
        for other in others:
            with self.subTest(labels=other.labels):
                today = state([GPU, pool("batch")], [mine, other], [app("a", "g1", node_selector={key: "on-demand"})])
                self.assertEqual(types_of(left(today))[0], NC4)

    def test_a_taint_that_only_some_of_the_pools_machines_have(self) -> None:
        """A new machine has the pool's taints alone, which its pods have to tolerate."""
        cordon = taint("node.kubernetes.io/unschedulable")
        both = [gpu("g1", taints=(cordon,)), gpu("g2")]
        self.assertEqual(types_of(left(state([GPU], both, [app("a", "g1")]))), [NC4, NC4])
        self.assertFalse(self.moves(app("a", "g1"), taints=(cordon,)))

    def test_nothing_changes_where_a_pod_spreads_or_keeps_apart_by_what_a_type_changes(self) -> None:
        """Any pod of the cluster: it may be the other's. By hostname it may, since the pods stay together."""
        name = "node.kubernetes.io/instance-type"
        web = LabelSelector({"app": "web"}, ())
        for key, expected in ((name, NC16), (HOSTNAME, NC4), ("nvidia.com/gpu.product", NC4), (GPU_MACHINE, NC16)):
            spread = SpreadConstraint(1, key, DO_NOT_SCHEDULE, web, None, None, None, ())
            apart = AffinityTerm(web, (), None, key, (), ())
            for rule in ({"spread": (spread,)}, {"affinity": (apart,)}, {"anti_affinity": (apart,)}):
                with self.subTest(key, rule=list(rule)):
                    other = placed(api_pod("b", **rule), "m1", workload=WEB)
                    today = state([pool(), GPU], [gpu("g1"), machine("m1")], [app("a", "g1"), other])
                    self.assertEqual(types_of(left(today))[0], expected)

    def test_a_port_that_a_daemonset_has(self) -> None:
        """The machines of the pool have it taken."""
        agent = api_pod("agent", controller=("DaemonSet", "agent"))
        ports = (HostPort(9400, "TCP"),)
        agent = replace(agent, containers=(replace(agent.containers[0], host_ports=ports),))
        source = api_pod("a", containers=(replace(asking()[0], host_ports=ports),))
        pods = [placed(agent, "g1", GPU.id), placed(source, "g1", GPU.id, APP)]
        self.assertEqual(types_of(left(state([GPU], [gpu("g1")], pods))), [NC16])


class UnreadTest(unittest.TestCase):
    """What keeps GPU machines from having another type."""

    def test_the_reason_is_there_where_a_priced_machines_gpus_arent_known_to_be_whole(self) -> None:
        """By its type's record, or where the region lists no such type; not for one with no GPU, or with no price."""
        part = listed(t4(NC16, 16, 110, gpus=None))
        reason = ("GPU machines: their GPU isn't known to be whole",)
        cases: Sequence[Tuple[ClusterState, Mapping[str, MachineType], Sequence[str]]] = (
            (one(), listed(), ()),
            (one(), part, reason),
            (one(), {}, reason),
            (one(machine_type=None), listed(), reason),
            (one(rate=None), part, ()),
            (state([pool()], [machine("m1")], []), part, ()),
        )
        for today, types, expected in cases:
            with self.subTest(today=today.machines, types=len(types)):
                self.assertEqual(unread_gpus(today, types), expected)

    def test_the_row_has_it(self) -> None:
        """With nothing saved, and no item."""
        part = listed(t4(NC16, 16, 110, gpus=None))
        today = one()
        (row,), _ = fleet_rows(CLUSTER, today, Pipeline([]), [step(today, part)], [Spot()])
        self.assertEqual((row.items, row.unread), ((), ("GPU machines: their GPU isn't known to be whole",)))
