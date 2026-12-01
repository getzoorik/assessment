"""What a new machine of a type gives pods: the platforms' reservations, and the bound where a pool follows none.

CPU, memory, pods, ephemeral storage and attach limits of types a pool doesn't run, and the pools without a model.
"""

import unittest
from dataclasses import replace
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, Union

from tests.unit.fleet import TYPE, api_pod, machine, placed, pool, state
from tests.unit.test_catalogue import instance_type
from zoorik.cloud.keys import AWS, AZURE
from zoorik.kubectl.objects import Node
from zoorik.kubectl.quantity import CPU
from zoorik.kubernetes.allocatable import EPHEMERAL_STORAGE, ClusterNodes, PoolModel, TypeRoom, part_room, pool_model
from zoorik.kubernetes.catalogue import AZURE_DISK, DATA_DISKS, EBS, OWN, SHARED, EniPods, MachineType, Slots, ebs_slots
from zoorik.kubernetes.collect import NODE_GROUP
from zoorik.kubernetes.model import MEMORY, PODS, UNBOUNDED

KIB = 1024
MIB = 1024 * KIB
GB = 10**9
D2S, D8S, F4S = "Standard_D2s_v5", "Standard_D8s_v5", "Standard_F4s_v2"
FILES, OTHER = "file.csi.azure.com", "volumes.csi.example.test"
Amounts = Mapping[str, int]
# A node's capacity and allocatable.
Figures = Tuple[Amounts, Amounts]
# A D4s v5 node's capacity as AKS reports it with 110 max pods, and its allocatable by the rule from 1.29: AKS keeps
# min(20 MiB x 110 + 50 MiB, 16 GiB / 4) = 2,250 MiB and evicts at 100 MiB, so 16,393,364 KiB less 2,350 MiB leaves
# 13,986,964 KiB; of the CPU it keeps 60m + 40m + 20m + 20m.
D4S_CAPACITY = {CPU: 4000, MEMORY: 16393364 * KIB, PODS: 110}
D4S_ALLOCATABLE = {CPU: 3860, MEMORY: 13986964 * KIB, PODS: 110}
# The same node before 1.29: 25% of 4 GiB, 20% of the next 4 and 10% of the next 8 is 2,662 MiB, and it evicts at 750
# MiB, which leaves 12,899,476 KiB; such nodes report 12,880,532 KiB, 0.15% below, and keep 3,512,832 KiB.
D4S_OLD_MEMORY = 12880532 * KIB
# m6i nodes as EKS reports them. The node images keep 70m and 80m of CPU, and 11 MiB x the VPC CNI's max pods (29 and
# 58) + 255 MiB, evicting at 100 MiB.
M6I_LARGE: Figures = (
    {CPU: 2000, MEMORY: 7910580 * KIB, PODS: 29},
    {CPU: 1930, MEMORY: 7220404 * KIB, PODS: 29},
)
M6I_XLARGE: Figures = (
    {CPU: 4000, MEMORY: 15821160 * KIB, PODS: 58},
    {CPU: 3920, MEMORY: 14804328 * KIB, PODS: 58},
)
# What an EC2 type's listed memory leaves as capacity, as m6i.large shows it, and the millicores EKS's node images keep.
EC2_CAPACITY = (7910580, 8388608)
EKS_KEPT = {1: 60, 2: 70, 4: 80, 8: 90, 16: 110, 32: 150}
EKS_KUBELET = "v1.30.4-eks-a737599"
GROUP = pool("general", NODE_GROUP)


def azure_size(name: str, vcpus: int, memory_gib: int, disks: int) -> MachineType:
    """Make an Azure VM size of vcpus, memory_gib and data-disk slots, in zone 1."""
    return MachineType(
        name=name,
        vcpus=vcpus,
        memory_mib=memory_gib * 1024,
        architecture="amd64",
        burstable=False,
        gpu=False,
        zones=frozenset({"westeurope-1"}),
        regional=False,
        premium_io=True,
        ultra_zones=frozenset(),
        ultra_regional=False,
        attach={AZURE_DISK: Slots(DATA_DISKS, disks)},
        os_disk_gb=0,
        store=False,
        pods=None,
        lacks=frozenset(),
    )


def ec2_type(name: str, vcpus: int, memory_gib: int, interfaces: int, addresses: int) -> MachineType:
    """Make a Nitro EC2 type of vcpus and memory_gib, 27 shared EBS slots, and interfaces that each take addresses."""
    return replace(
        azure_size(name, vcpus, memory_gib, 0),
        zones=frozenset({"eu-west-1a"}),
        attach={EBS: Slots(SHARED, 27)},
        pods=EniPods(interfaces, addresses - 1),
    )


AZURE_TYPES = {
    each.name.lower(): each
    for each in (
        azure_size(TYPE, 4, 16, 8),
        azure_size(D8S, 8, 32, 16),
        azure_size(D2S, 2, 8, 4),
        azure_size(F4S, 4, 8, 8),
    )
}
# Their VPC CNI max pods: 8 on m7a.medium; 29 on a large; 58 on an xlarge and a 2xlarge; 234 on a 4xlarge and above.
EC2_TYPES = {
    each.name: each
    for each in (
        ec2_type("m7a.medium", 1, 4, 2, 4),
        ec2_type("m7a.large", 2, 8, 3, 10),
        ec2_type("m6i.large", 2, 8, 3, 10),
        ec2_type("m6i.xlarge", 4, 16, 4, 15),
        ec2_type("m6i.2xlarge", 8, 32, 4, 15),
        ec2_type("m6i.4xlarge", 16, 64, 8, 30),
        ec2_type("m6i.8xlarge", 32, 128, 8, 30),
        ec2_type("c6i.xlarge", 4, 8, 4, 15),
        ec2_type("c6i.4xlarge", 16, 32, 8, 30),
    )
}


def aks_cluster(
    allocatable: Amounts = D4S_ALLOCATABLE, second: Optional[Amounts] = None, version: Optional[str] = "v1.30.4"
) -> ClusterNodes:
    """Give an AKS agent pool apps of two D4s v5 nodes at version that report allocatable, and attach 8 Azure disks.

    The second node reports second instead, when given.
    """
    machines = [machine(name) for name in ("m1", "m2")]
    pods = [placed(api_pod(f"web-{each.name}"), each.name) for each in machines]
    nodes = {
        "m1": Node("m1", {}, (), None, D4S_CAPACITY, allocatable, version),
        "m2": Node("m2", {}, (), None, D4S_CAPACITY, allocatable if second is None else second, version),
    }
    return ClusterNodes(AZURE, state([pool()], machines, pods), nodes, {name: {AZURE_DISK: 8} for name in nodes})


def eks_cluster(*nodes: Tuple[str, Figures]) -> ClusterNodes:
    """Give an EKS managed node group of nodes, each a type and its figures, that each attach 25 EBS volumes."""
    machines = [
        machine(f"n{index}", "eu-west-1a", GROUP.id, machine_type=kind) for index, (kind, _) in enumerate(nodes)
    ]
    records = {
        each.name: Node(each.name, {}, (), None, capacity, allocatable, EKS_KUBELET)
        for each, (_, (capacity, allocatable)) in zip(machines, nodes)
    }
    return ClusterNodes(AWS, state([GROUP], machines, []), records, {name: {EBS: 25} for name in records})


def ec2_node(name: str, pods: int, kept_mib: Optional[int] = None) -> Tuple[str, Figures]:
    """Give an EKS node of a type that shows pods and keeps its images' CPU and kept_mib, or what its images keep."""
    kind = EC2_TYPES[name]
    assert kind.pods is not None
    kept = 11 * kind.pods.figure(0, 0) + 255 + 100 if kept_mib is None else kept_mib
    memory = kind.memory_mib * KIB * EC2_CAPACITY[0] // EC2_CAPACITY[1] * KIB
    capacity = {CPU: kind.vcpus * 1000, MEMORY: memory, PODS: pods}
    return name, (
        capacity,
        {CPU: capacity[CPU] - EKS_KEPT[kind.vcpus], MEMORY: memory - kept * MIB, PODS: pods},
    )


def model_of(cluster: ClusterNodes, types: Mapping[str, MachineType]) -> Union[PoolModel, Tuple[str, ...]]:
    """Give the model of the cluster's pool, or why it has none."""
    return pool_model(cluster, cluster.state.pools[0], types)


def room(cluster: ClusterNodes, types: Mapping[str, MachineType], kind: str) -> TypeRoom:
    """Give what a new machine of kind gives the cluster's pool, which must have a model."""
    model = model_of(cluster, types)
    assert isinstance(model, PoolModel), model
    found = model.room(types[kind.lower()])
    assert found is not None
    return found


def aks_room(cluster: ClusterNodes, kind: str = D8S) -> Dict[str, int]:
    """Give the allocatable of a new Azure size of the cluster's pool."""
    return dict(room(cluster, AZURE_TYPES, kind).allocatable)


def eks_room(kind: str, *nodes: Tuple[str, Figures]) -> Dict[str, int]:
    """Give the allocatable of a new EC2 type of a pool of nodes."""
    return dict(room(eks_cluster(*nodes), EC2_TYPES, kind).allocatable)


class AksReservationTest(unittest.TestCase):
    """AKS's documented reservations carry to a size the pool doesn't run."""

    def test_nodes_from_1_29_follow_the_new_rule_and_a_new_size_gets_it(self) -> None:
        """A D8s v5 keeps 180m of its CPU, and 2,350 MiB of 32 GiB x the nodes' ratio of capacity to listed memory.

        That ratio is 16,393,364 KiB to 16 GiB, so its capacity is 33,573,609,472 bytes.
        """
        self.assertEqual(aks_room(aks_cluster()), {CPU: 7820, MEMORY: 31109455872, PODS: 110})

    def test_nodes_before_1_29_follow_the_old_rule_and_a_new_size_gets_it(self) -> None:
        """At 1.28 a D8s v5 keeps 2,662 MiB, 6% of the next 16 GiB (983 MiB) and 750 MiB: 4,395 MiB.

        The D4s v5 nodes keep 18,944 KiB more than the rule's 3,412 MiB, so twice the machine keeps 37,888 KiB more:
        33,573,609,472 - 4,608,491,520 - 38,797,312 bytes.
        """
        old = aks_cluster({**D4S_ALLOCATABLE, MEMORY: D4S_OLD_MEMORY}, version="v1.28.9")
        self.assertEqual(aks_room(old), {CPU: 7820, MEMORY: 28926320640, PODS: 110})

    def test_a_node_before_1_29_that_is_more_than_1_percent_off_gets_the_bound(self) -> None:
        """At 1.28 a D4s v5 that keeps 3,912 MiB, 500 more than the rule, scales to 2 x 3,912 = 7,824 MiB on a D8s v5.

        The rule's part for the system with the rest is 3,645 + 2 x (3,912 - 2,662) = 6,145 MiB, which is less.
        """
        off = aks_cluster({**D4S_ALLOCATABLE, MEMORY: (16393364 - 3912 * 1024) * KIB}, version="v1.28.9")
        self.assertEqual(aks_room(off)[MEMORY], 33573609472 - 7824 * MIB)

    def test_a_node_from_1_29_or_of_no_known_version_takes_the_pool_off_the_old_rule(self) -> None:
        """Nodes at no version, at one of another form, and one at 1.28 beside one at 1.30, follow the new rule."""
        mixed = aks_cluster(version="v1.28.9")
        nodes = {**mixed.nodes, "m2": replace(mixed.nodes["m2"], kubelet_version="v1.30.4")}
        clusters = [aks_cluster(version=None), aks_cluster(version="unknown"), replace(mixed, nodes=nodes)]
        self.assertEqual([aks_room(each)[MEMORY] for each in clusters], [31109455872] * 3)

    def test_a_pools_max_pods_are_what_its_nodes_show(self) -> None:
        """Nodes at 30 pods keep 20 MiB x 30 + 50 MiB + 100 MiB: 750 MiB, and so does a D8s v5 of their pool.

        A D4s v5 gives 16,393,364 KiB - 768,000 KiB, and the D8s v5 33,573,609,472 - 786,432,000 bytes.
        """
        cluster = aks_cluster({**D4S_ALLOCATABLE, MEMORY: 15_625_364 * 1024, PODS: 30})
        self.assertEqual(aks_room(cluster), {CPU: 7820, MEMORY: 32_787_177_472, PODS: 30})

    def test_a_new_machine_takes_the_fewest_pods_and_keeps_memory_for_the_most(self) -> None:
        """Nodes at 110 and 30 pods, the second with the memory of 30: 30 pods, and 2,350 MiB kept for 110."""
        second = {**D4S_ALLOCATABLE, MEMORY: 15_625_364 * 1024, PODS: 30}
        self.assertEqual(aks_room(aks_cluster(second=second)), {CPU: 7820, MEMORY: 31109455872, PODS: 30})

    def test_hardened_nodes_follow_their_own_rule(self) -> None:
        """At 30 pods a hardened D4s v5 keeps 240m, and 35 x 30 + 2% (327) + 200 = 1,577 MiB, and evicts at 375.

        A D8s v5 keeps 280m, and 1,050 + 655 + 200 + 100 + 512 = 2,517 MiB; with Azure CNI 100 more on both. A D2s v5
        has 8,388,608 - 383,852 KiB, keeps 200m, and 1,050 + 250 + 200 + 250 = 1,750 MiB: 6,212,756 KiB are left.

        At 250 pods the first two parts come to more than a quarter of the memory: a D4s v5 keeps 4,096 + 200 + 375 =
        4,671 MiB, and a D8s v5 8,192 + 200 + 100 + 512 = 9,004.
        """
        for pods, kept, after in ((30, 1952, 2517), (30, 2052, 2617), (250, 4671, 9004)):
            with self.subTest(kept):
                hardened = aks_cluster({CPU: 3760, MEMORY: (16393364 - kept * 1024) * KIB, PODS: pods})
                self.assertEqual(aks_room(hardened), {CPU: 7720, MEMORY: 33573609472 - after * MIB, PODS: pods})
        hardened = aks_cluster({CPU: 3760, MEMORY: (16393364 - 1952 * 1024) * KIB, PODS: 30})
        self.assertEqual(aks_room(hardened, D2S), {CPU: 1800, MEMORY: 6212756 * KIB, PODS: 30})


class EksReservationTest(unittest.TestCase):
    """The EKS node images' reservations carry to a type the pool doesn't run."""

    def test_nodes_follow_the_rule_and_a_new_type_gets_its_vpc_cni_max_pods(self) -> None:
        """An m6i.2xlarge keeps 90m, and 11 MiB x 58 + 255 MiB + 100 MiB of 32 GiB x the nodes' memory ratio."""
        found = eks_room("m6i.2xlarge", ("m6i.large", M6I_LARGE), ("m6i.xlarge", M6I_XLARGE))
        self.assertEqual(found, {CPU: 7910, MEMORY: 31360499712, PODS: 58})

    def test_nodes_at_the_vpc_cnis_figure_keep_memory_for_that_of_a_new_type(self) -> None:
        """An m6i.8xlarge keeps 11 x 234 + 355 = 2,929 MiB of 126,569,280 KiB, and an m7a.medium 11 x 8 + 355 = 443.

        The m7a.medium lacks what an m6i.large lacks, 478,028 KiB: 4,194,304 - 478,028 - 453,632 KiB. An m6i.4xlarge
        that a managed node group caps at 110 pods keeps the 2,929 MiB of its 234, and so does the m6i.8xlarge.
        """
        nodes = (("m6i.large", M6I_LARGE), ("m6i.xlarge", M6I_XLARGE))
        self.assertEqual(eks_room("m6i.8xlarge", *nodes)[MEMORY], (126569280 - 2929 * 1024) * KIB)
        self.assertEqual(eks_room("m7a.medium", *nodes)[MEMORY], 3262644 * KIB)
        capped = eks_room("m6i.8xlarge", ec2_node("m6i.4xlarge", 110))
        self.assertEqual(capped[MEMORY], (126569280 - 2929 * 1024) * KIB)

    def test_nodes_that_keep_memory_for_their_own_max_pods_follow_that_rule(self) -> None:
        """An m6i.4xlarge at 110 pods keeps 11 x 110 + 355 = 1,565 MiB, and so does a new one.

        From 30 vCPUs a managed node group may set 250, so an m6i.8xlarge keeps 11 x 250 + 355 = 3,105 MiB of
        126,569,280 KiB, and takes 110 pods: no node shows more. Beside an m6i.2xlarge at its VPC CNI figure, 58, it is
        set to its own, 234, and keeps 11 x 234 + 355 = 2,929 MiB.
        """
        node = ec2_node("m6i.4xlarge", 110, 1565)
        self.assertEqual(eks_room("m6i.4xlarge", node), node[1][1])
        found = eks_room("m6i.8xlarge", node)
        self.assertEqual(found, {CPU: 31850, MEMORY: 126351114240, PODS: 110})
        found = eks_room("m6i.8xlarge", node, ec2_node("m6i.2xlarge", 58))
        self.assertEqual(found[MEMORY], (126569280 - 2929 * 1024) * KIB)


class BoundTest(unittest.TestCase):
    """Where a pool's nodes follow no rule, a new machine keeps the most they show, scaled up with its size."""

    def test_aks_nodes_with_the_memory_of_another_reservation(self) -> None:
        """Each keeps 3,512,832 KiB, the second alone or both: a D8s v5 keeps 2 x that, 7,025,664 KiB.

        The rule's 2,250 MiB with twice the rest is 4,721,664 KiB, which is less. An F4s v2 of 8 GiB has 8,388,608 -
        383,852 KiB, and keeps as much as the D4s v5: 4,491,924 KiB are left.
        """
        old = {**D4S_ALLOCATABLE, MEMORY: D4S_OLD_MEMORY}
        for cluster in (aks_cluster(old), aks_cluster(second=old)):
            self.assertEqual(aks_room(cluster), {CPU: 7820, MEMORY: 26379329536, PODS: 110})
            self.assertEqual(aks_room(cluster, F4S), {CPU: 3860, MEMORY: 4599730176, PODS: 110})

    def test_a_node_may_be_off_a_memory_rule_by_1_mib(self) -> None:
        """A D4s v5 that keeps 2,351 MiB follows the rule, and a D8s v5 keeps 2 x 1 MiB more than it; at 2,349 it does.

        One that keeps 2,352 MiB doesn't: a D8s v5 keeps 4,704.
        """
        for kept, after in ((2349, 2350), (2351, 2352), (2352, 4704)):
            with self.subTest(kept):
                cluster = aks_cluster({**D4S_ALLOCATABLE, MEMORY: (16393364 - kept * 1024) * KIB})
                self.assertEqual(aks_room(cluster)[MEMORY], 33573609472 - after * MIB)

    def test_a_node_that_keeps_more_cpu(self) -> None:
        """One of two D4s v5 nodes keeps 500m: a D8s v5 keeps 1,000m, and a D2s v5 the same 500m."""
        cluster = aks_cluster(second={**D4S_ALLOCATABLE, CPU: 3500})
        self.assertEqual(aks_room(cluster), {CPU: 7000, MEMORY: 31109455872, PODS: 110})
        self.assertEqual(aks_room(cluster, D2S)[CPU], 1500)

    def test_a_node_that_keeps_less_than_a_rule_says_for_the_system_is_not_held_to_it(self) -> None:
        """A D4s v5 set to 1,024 MiB keeps 1,124; hardening's 4,296 and the rule's 2,250 don't go on a new one.

        It gives 16,393,364 - 1,150,976 KiB, as the nodes do.
        """
        set_low = {**D4S_ALLOCATABLE, MEMORY: 15242388 * KIB}
        self.assertEqual(aks_room(aks_cluster(set_low), TYPE), set_low)

    def test_eks_nodes_that_keep_200_mib_more(self) -> None:
        """An m6i.large keeps 874 MiB, and a new one the same; an m6i.xlarge 1,748, twice that.

        A c6i.xlarge has as much memory and 58 pods, so it keeps 11 x 58 + 255 and the rest of the 874, 300: 1,193. A
        c6i.4xlarge has 4 times the memory and 234 pods: 11 x 234 + 255 and 4 x 300 is 4,029, above 4 x 874.
        """
        node = ec2_node("m6i.large", 29, 874)
        self.assertEqual(eks_room("m6i.large", node)[MEMORY], 7183978496)
        self.assertEqual(eks_room("m6i.xlarge", node)[MEMORY], (15821160 - 1748 * 1024) * KIB)
        self.assertEqual(eks_room("c6i.xlarge", node)[MEMORY], (7910580 - 1193 * 1024) * KIB)
        self.assertEqual(eks_room("c6i.4xlarge", node)[MEMORY], (31642320 - 4029 * 1024) * KIB)

    def test_eks_nodes_set_to_one_amount(self) -> None:
        """An m7a.large set to 600 MiB keeps 700, and so does an m7a.medium: 4,194,304 - 478,028 - 716,800 KiB.

        An m6i.large set to 300 keeps 400, less than the 574 the rule says for the system. So a c6i.xlarge, of as much
        memory and twice the pods, keeps 400, and not 11 x 58 + 255 - 174.
        """
        found = eks_room("m7a.medium", ec2_node("m7a.large", 29, 700))
        self.assertEqual(found, {CPU: 940, MEMORY: 2999476 * KIB, PODS: 8})
        found = eks_room("c6i.xlarge", ec2_node("m6i.large", 29, 400))
        self.assertEqual(found[MEMORY], (7910580 - 400 * 1024) * KIB)


class CapacityTest(unittest.TestCase):
    """A new machine's capacity, before what it keeps."""

    def test_cpu_turned_off_on_the_nodes_is_off_on_a_new_type(self) -> None:
        """An m6i.xlarge that shows 2 of its 4 vCPUs gives an m6i.2xlarge 4, which keep 80m."""
        half = (
            "m6i.xlarge",
            ({**M6I_XLARGE[0], CPU: 2000}, {**M6I_XLARGE[1], CPU: 1930}),
        )
        self.assertEqual(eks_room("m6i.2xlarge", half)[CPU], 3920)
        self.assertEqual(eks_room("m6i.2xlarge", half, ("m6i.large", M6I_LARGE))[CPU], 3920)

    def test_a_new_type_lacks_no_less_memory_than_a_smaller_one_of_the_pool(self) -> None:
        """A node of 8 GiB has 8,127,892 KiB, and one of 4 GiB 4,005,256 KiB, at 250 pods each.

        16 GiB lack the smaller of 2 x 260,716 and 4 x 189,048 KiB: 16,255,784 KiB, of which 4,096 + 100 MiB are kept.
        4 GiB, beside nodes of 8 GiB alone, lack the 260,716 KiB those do, and keep 1,024 + 100 MiB.
        """
        small = replace(AZURE_TYPES[F4S.lower()], name="Standard_D2als_v6", vcpus=2, memory_mib=4096)
        types = {**AZURE_TYPES, small.name.lower(): small}
        nodes = {}
        for name, kib, kept in (("m1", 8127892, 2148), ("m2", 4005256, 1124)):
            memory = {CPU: 2000, MEMORY: kib * KIB, PODS: 250}
            given = {CPU: 1900, MEMORY: (kib - kept * 1024) * KIB, PODS: 250}
            nodes[name] = Node(name, {}, (), None, memory, given, "v1.30.4")
        machines = [machine("m1", machine_type=D2S), machine("m2", machine_type=small.name)]
        both = ClusterNodes(AZURE, state([pool()], machines, []), nodes, {})
        self.assertEqual(room(both, types, TYPE).allocatable[MEMORY], 11959080 * KIB)
        alone = replace(both, state=state([pool()], machines[:1], []))
        found = room(alone, types, small.name).allocatable
        self.assertEqual(found[MEMORY], (4194304 - 260716 - 1124 * 1024) * KIB)

    def test_of_nodes_of_one_size_the_one_that_lacks_the_most_counts(self) -> None:
        """Two D4s v5 nodes lack 383,852 and 400,236 KiB of their 16 GiB: a D8s v5 lacks 2 x 400,236 KiB."""
        cluster = aks_cluster()
        less = Node(
            "m2",
            {},
            (),
            None,
            {**D4S_CAPACITY, MEMORY: (16393364 - 16384) * KIB},
            {**D4S_ALLOCATABLE, MEMORY: (13986964 - 16384) * KIB},
            "v1.30.4",
        )
        changed = replace(cluster, nodes={**cluster.nodes, "m2": less})
        self.assertEqual(aks_room(changed)[MEMORY], 31109455872 - 2 * 16384 * KIB)

    def test_a_type_that_lists_less_than_its_nodes_have_gives_a_new_one_no_more_than_listed(self) -> None:
        """D4s v5 listed with 15 GiB, where nodes have 16,393,364 KiB: a D8s v5 has its 32 GiB less 2,350 MiB."""
        types = {**AZURE_TYPES, TYPE.lower(): replace(AZURE_TYPES[TYPE.lower()], memory_mib=15 * 1024)}
        found = room(aks_cluster(), types, D8S).allocatable
        self.assertEqual(found[MEMORY], (32 * 1024 - 2350) * MIB)

    def test_a_type_that_lists_fewer_vcpus_than_its_nodes_have_gives_a_new_one_no_more_than_listed(self) -> None:
        """D4s v5 listed with 2 vCPUs, where nodes have 4: a D8s v5 has its 8, less 180m."""
        types = {**AZURE_TYPES, TYPE.lower(): replace(AZURE_TYPES[TYPE.lower()], vcpus=2)}
        self.assertEqual(room(aks_cluster(), types, D8S).allocatable[CPU], 7820)

    def test_a_type_that_keeps_all_it_has_gives_no_room(self) -> None:
        """A D4s v5 that keeps 3,912 MiB leaves a size of 4 GiB, which has 3,721 MiB, nothing."""
        tiny = replace(AZURE_TYPES[D2S.lower()], name="tiny", memory_mib=4096)
        model = model_of(
            aks_cluster({**D4S_ALLOCATABLE, MEMORY: (16393364 - 3912 * 1024) * KIB}), {**AZURE_TYPES, "tiny": tiny}
        )
        assert isinstance(model, PoolModel)
        self.assertIsNone(model.room(tiny))


class PodsTest(unittest.TestCase):
    """How many pods a new EC2 type of a pool takes."""

    def test_nodes_at_the_vpc_cnis_figure_give_a_new_type_its_own(self) -> None:
        """Within 110 below 30 vCPUs, or what the pool's nodes show there, and 110 from there without such a node.

        An m6i.2xlarge at 58 is at its figure, a 4xlarge at 110 at the cap, and one at 234 above the cap.
        """
        self.assert_pods(
            (110, "m6i.4xlarge", [("m6i.2xlarge", 58)]),
            (110, "m6i.8xlarge", [("m6i.2xlarge", 58), ("m6i.4xlarge", 110)]),
            (58, "m6i.2xlarge", [("m6i.4xlarge", 110)]),
            (234, "m6i.4xlarge", [("m6i.4xlarge", 234), ("m6i.2xlarge", 58)]),
            (110, "m6i.8xlarge", [("m6i.4xlarge", 234), ("m6i.2xlarge", 58)]),
            (234, "m6i.8xlarge", [("m6i.8xlarge", 234), ("m6i.2xlarge", 58)]),
        )

    def test_auto_mode_and_custom_networking_show_by_two_figures(self) -> None:
        """Auto Mode gives 2 pods fewer: 27 and 56, so 56 on a 2xlarge and 110 on a 4xlarge.

        Custom networking leaves an interface out: 20 and 44, so 3 x 14 + 2 = 44 on a 2xlarge. 20 alone may be a set
        figure, so a 4xlarge takes 20.
        """
        auto, custom = [("m6i.large", 27), ("m6i.xlarge", 56)], [("m6i.large", 20), ("m6i.xlarge", 44)]
        self.assert_pods(
            (56, "m6i.2xlarge", auto),
            (110, "m6i.4xlarge", auto),
            (44, "m6i.2xlarge", custom),
            (110, "m6i.4xlarge", custom),
            (20, "m6i.4xlarge", custom[:1]),
        )

    def test_prefixes_and_set_figures_carry_to_a_new_type(self) -> None:
        """Nodes all at 110, above their figures, take prefixes: 110 on a 2xlarge, 2 x 3 x 16 + 2 = 98 on a medium.

        Nodes all at 20 take 20, and no more than its 8 on a medium; those at 29 and 30 take 29. Nodes of 32 vCPUs at
        250 take 250, but a managed node group gives 110 below 30 vCPUs.
        """
        prefixes = [("m6i.large", 110), ("m6i.xlarge", 110)]
        self.assert_pods(
            (110, "m6i.2xlarge", prefixes),
            (98, "m7a.medium", prefixes),
            (20, "m6i.2xlarge", [("m6i.large", 20), ("m6i.xlarge", 20)]),
            (8, "m7a.medium", [("m6i.xlarge", 20), ("m6i.2xlarge", 20)]),
            (29, "m6i.2xlarge", [("m6i.large", 29), ("m6i.xlarge", 30)]),
            (250, "m6i.8xlarge", [("m6i.8xlarge", 250)]),
            (110, "m6i.2xlarge", [("m6i.8xlarge", 250)]),
        )

    def test_one_number_of_pods_for_each_vcpu_carries_to_a_new_type(self) -> None:
        """An m6i.xlarge at 40 may be set to 10 a vCPU, so an m6i.large takes 20; a 2xlarge no more than the 40 seen.

        At 40 beside an m6i.large at 24, the 12 a vCPU and the 10 aren't one number: an m7a.large takes 24.
        """
        self.assert_pods(
            (20, "m6i.large", [("m6i.xlarge", 40)]),
            (40, "m6i.2xlarge", [("m6i.xlarge", 40)]),
            (24, "m7a.large", [("m6i.xlarge", 40), ("m6i.large", 24)]),
            (8, "m7a.medium", [("m6i.xlarge", 33)]),
        )

    def assert_pods(self, *cases: Tuple[int, str, Sequence[Tuple[str, int]]]) -> None:
        """Check the pods a new machine of a type takes in a pool of nodes, each a type and the pods it shows."""
        for expected, kind, shown in cases:
            with self.subTest(kind=kind, shown=shown):
                self.assertEqual(eks_room(kind, *(ec2_node(*each) for each in shown))[PODS], expected)


class StorageTest(unittest.TestCase):
    """A new machine's ephemeral storage."""

    def test_an_aks_pool_gives_its_smallest_nodes_within_100_gib(self) -> None:
        """The OS disk of a pool that sets none is sized by its machines: 238 GB on these nodes, at least 128 on others.

        A disk set to less shows itself, and a node that gives no figure is left out; with none, the type has none.
        """
        for expected, shown in (
            (107_374_182_400, (238 * GB, 238 * GB)),
            (60 * GB, (238 * GB, 60 * GB)),
            (60 * GB, (60 * GB, None)),
            (None, (None, None)),
        ):
            with self.subTest(shown):
                first, second = (
                    D4S_ALLOCATABLE if each is None else {**D4S_ALLOCATABLE, EPHEMERAL_STORAGE: each} for each in shown
                )
                self.assertEqual(aks_room(aks_cluster(first, second)).get(EPHEMERAL_STORAGE), expected)

    def test_an_eks_pool_gives_its_smallest_nodes_but_16_gib_where_instance_store_may_be_it(self) -> None:
        """Nodes of 95 and 90 GB give 90; where one of their types or the new one has instance store, 16 GiB."""
        stored = replace(EC2_TYPES["m6i.large"], name="m6id.large", store=True)
        types = {**EC2_TYPES, stored.name: stored}
        for expected, kind, second in (
            (90 * GB, "m6i.2xlarge", "m6i.large"),
            (17_179_869_184, "m6i.2xlarge", "m6id.large"),
            (17_179_869_184, "m6id.large", "m6i.large"),
        ):
            with self.subTest(kind=kind, second=second):
                nodes: List[Tuple[str, Figures]] = [
                    (name, (M6I_LARGE[0], {**M6I_LARGE[1], EPHEMERAL_STORAGE: given}))
                    for name, given in (("m6i.large", 95 * GB), (second, 90 * GB))
                ]
                found = room(eks_cluster(*nodes), types, kind).allocatable
                self.assertEqual(found[EPHEMERAL_STORAGE], expected)


class AttachLimitTest(unittest.TestCase):
    """A CSI driver's attach limit on a new type: its slots less the most that the pool's nodes hold back."""

    def test_azures_disks_go_by_the_size(self) -> None:
        """D4s v5 nodes take 8 of their 8 disks, so a D8s v5 takes 16, whether a pod has one or not; at 8 and 6, 14.

        A size that takes 1 disk keeps it. A size that doesn't list its slots takes the 6 the nodes do, and where
        theirs doesn't, a D8s v5 takes no more than the 8 they do.
        """
        d4s, d8s = AZURE_TYPES[TYPE.lower()], AZURE_TYPES[D8S.lower()]
        one, none = replace(d8s, attach={AZURE_DISK: Slots(DATA_DISKS, 1)}), replace(d8s, attach={})
        self.assert_limits(
            AZURE_DISK,
            (16, [(d4s, 8), (d4s, 8)], d8s),
            (14, [(d4s, 8), (d4s, 6)], d8s),
            (14, [(d4s, 6), (d4s, 8)], d8s),
            (1, [(d4s, 8), (d4s, 6)], one),
            (6, [(d4s, 8), (d4s, 6)], none),
            (8, [(replace(d4s, attach={}), 8)], d8s),
        )

    def test_ebs_volumes_go_by_the_type_within_what_the_nodes_show(self) -> None:
        """Types of 28 slots shared with 3 or 15 interfaces, and of 32 and 40 of its own.

        Nodes at 26 and 25 hold back 3: 25 on the same type, 21 on one of 24 slots, and no more than 25 on one of 32
        of its own, or than 10 where the nodes show 10. A node at 31 of 32 holds back 1, and a type that shares its
        slots 1 and all its interfaces but one: 28 - 3 = 25, and 28 - 15 = 13. Beside a node at 25 of 28 of them,
        which holds back 3, the 32 of its own go by the 1: 31, but 25 is the least shown. Where the node of 32 has no
        limit, 16 of its own go by the 3.
        """
        own, shared = self.ebs_type(Slots(OWN, 32), 3), self.ebs_type(Slots(SHARED, 28), 3)
        big, less = self.ebs_type(Slots(SHARED, 28), 15), self.ebs_type(Slots(SHARED, 24), 3)
        self.assert_limits(
            EBS,
            (25, [(shared, 26), (shared, 25)], shared),
            (21, [(shared, 26), (shared, 25)], less),
            (25, [(shared, 25)], own),
            (10, [(shared, 10)], own),
            (25, [(own, 31)], shared),
            (13, [(own, 31)], big),
            (25, [(own, 31), (shared, 25)], own),
            (15, [(own, 31), (shared, 25)], self.ebs_type(Slots(OWN, 16), 3)),
            (13, [(own, UNBOUNDED), (shared, 25)], self.ebs_type(Slots(OWN, 16), 3)),
            (1, [(shared, 10)], self.ebs_type(Slots(SHARED, 12), 3)),
            (28, [(shared, 30)], shared),
        )

    def test_a_driver_with_no_rule_takes_the_fewest_that_the_nodes_do(self) -> None:
        """Nodes at 12 and 20 give 12; one without a limit is left out, and with none a new type has none either."""
        d4s, d8s = AZURE_TYPES[TYPE.lower()], AZURE_TYPES[D8S.lower()]
        self.assert_limits(
            OTHER,
            (12, [(d4s, 20), (d4s, 12)], d8s),
            (12, [(d4s, 12), (d4s, UNBOUNDED)], d8s),
            (UNBOUNDED, [(d4s, UNBOUNDED), (d4s, UNBOUNDED)], d8s),
        )
        self.assert_limits(AZURE_DISK, (14, [(d4s, 6), (d4s, UNBOUNDED)], d8s), (UNBOUNDED, [(d4s, UNBOUNDED)], d8s))

    def test_a_driver_that_a_node_lacks_is_not_on_a_new_machine(self) -> None:
        """Azure Files is on both nodes; another driver is on the first alone, and Azure Disks on the second."""
        attach = {"m1": {FILES: UNBOUNDED, OTHER: 12}, "m2": {AZURE_DISK: 8, FILES: UNBOUNDED}}
        self.assertEqual(room(replace(aks_cluster(), attach=attach), AZURE_TYPES, D8S).attach, {FILES: UNBOUNDED})
        self.assertEqual(room(replace(aks_cluster(), attach={}), AZURE_TYPES, D8S).attach, {})

    def test_a_pool_of_types_with_and_without_instance_store_follows_one_rule(self) -> None:
        """m6i.large lists 27 and its nodes show 25; m6id.large lists 26 and shows 24: both hold back 2, so 27 - 2.

        The least shown is 24, which an m6i.2xlarge is given.
        """
        kind = instance_type(max_attachments=26, attachment_limit="shared", store_disks=1, store_nvme="required")
        with_store = replace(EC2_TYPES["m6i.large"], name="m6id.large", attach={EBS: ebs_slots(kind)})
        types = {**EC2_TYPES, "m6id.large": with_store}
        cluster = eks_cluster(("m6i.large", M6I_LARGE), ("m6id.large", M6I_LARGE))
        changed = replace(cluster, attach={"n0": {EBS: 25}, "n1": {EBS: 24}})
        self.assertEqual(room(changed, types, "m6i.2xlarge").attach, {EBS: 24})

    def test_a_machine_held_to_the_volumes_known_on_it_counts_by_its_csinode(self) -> None:
        """A pod's unknown volume holds m1 to one disk, but its CSINode says 8, so a D8s v5 still attaches 16."""
        cluster = aks_cluster()
        first, second = cluster.state.machines
        held = replace(cluster.state, machines=(replace(first, attach={AZURE_DISK: 1}), second))
        self.assertEqual(room(replace(cluster, state=held), AZURE_TYPES, D8S).attach, {AZURE_DISK: 16})

    def ebs_type(self, slots: Slots, interfaces: int) -> MachineType:
        """Make an m6i.large with the EBS driver's slots and a number of interfaces."""
        return replace(EC2_TYPES["m6i.large"], attach={EBS: slots}, pods=EniPods(interfaces, 9))

    def assert_limits(self, driver: str, *cases: Tuple[int, Sequence[Tuple[MachineType, int]], MachineType]) -> None:
        """Check a driver's limit on a new type of a pool of nodes, each a type and the driver's count on it."""
        for expected, nodes, kind in cases:
            with self.subTest(expected=expected, nodes=nodes, kind=kind):
                types = {f"type-{index}": each for index, (each, _) in enumerate(nodes)}
                cloud, (capacity, given) = (
                    (AZURE, (D4S_CAPACITY, D4S_ALLOCATABLE)) if kind.pods is None else (AWS, M6I_LARGE)
                )
                machines = [machine(f"m{index}", machine_type=f"type-{index}") for index in range(len(nodes))]
                records = {each.name: Node(each.name, {}, (), None, capacity, given, None) for each in machines}
                attach = {each.name: {driver: count} for each, (_, count) in zip(machines, nodes)}
                cluster = ClusterNodes(cloud, state([pool()], machines, []), records, attach)
                self.assertEqual(room(cluster, {**types, "new": kind}, "new").attach, {driver: expected})


class PartRoomTest(unittest.TestCase):
    """What a new machine gives whichever of several pools it joins: the least of what each would leave on it."""

    def models(self, *clusters: ClusterNodes) -> List[PoolModel]:
        """Give the models of clusters' pools, which must have one."""
        found = [model_of(each, AZURE_TYPES) for each in clusters]
        models = [each for each in found if isinstance(each, PoolModel)]
        self.assertEqual(len(models), len(found))
        return models

    def test_the_least_of_each_resource_and_of_each_drivers_slots(self) -> None:
        """One pool keeps more memory, the other shows fewer pods and a driver less: a new D4s v5 has none of either.

        The kubelet of the first keeps 1,000,000 KiB more, and the second's nodes attach no files.
        """
        less = {**D4S_ALLOCATABLE, MEMORY: 12986964 * KIB}
        few = {**D4S_ALLOCATABLE, PODS: 30}
        first, second = aks_cluster(less), aks_cluster(few)
        first = replace(first, attach={name: {AZURE_DISK: 8, FILES: 4} for name in first.nodes})
        found = part_room(self.models(first, second), AZURE_TYPES[TYPE.lower()])
        assert found is not None
        self.assertEqual(found.allocatable, {CPU: 3860, MEMORY: 12986964 * KIB, PODS: 30})
        self.assertEqual(found.attach, {AZURE_DISK: 8})

    def test_a_type_that_one_of_the_pools_gives_no_room_on_has_none(self) -> None:
        """Nodes that keep 3,912 MiB leave a size of 4 GiB nothing, whatever the other pool's leave on it."""
        tiny = replace(AZURE_TYPES[D2S.lower()], name="tiny", memory_mib=4096)
        all_of_it = aks_cluster({**D4S_ALLOCATABLE, MEMORY: (16393364 - 3912 * 1024) * KIB})
        models = self.models(aks_cluster(), all_of_it)
        self.assertEqual([each.room(tiny) is None for each in models], [False, True])
        self.assertIsNone(part_room(models, tiny))


class NoModelTest(unittest.TestCase):
    """The nodes a model leaves out, and the pools that have none."""

    def test_a_pool_of_types_the_region_does_not_list_has_no_model(self) -> None:
        """Both nodes' type is unknown, and its reason is given once."""
        listed = {D8S.lower(): AZURE_TYPES[D8S.lower()]}
        reason = "the region's list of machine types has no Standard_D4s_v5"
        self.assertEqual(model_of(aks_cluster(), listed), (reason,))

    def test_a_pool_whose_nodes_give_no_capacity_has_no_model(self) -> None:
        """A node without its CPU, memory or pods, in its capacity or its allocatable, is no node to go by."""
        reason = "its Standard_D4s_v5 nodes don't give their capacity"
        for figure in (CPU, MEMORY, PODS):
            less = {key: value for key, value in D4S_CAPACITY.items() if key != figure}
            given = {key: value for key, value in D4S_ALLOCATABLE.items() if key != figure}
            cluster = aks_cluster(given)
            nodes = {name: replace(each, capacity=less) for name, each in aks_cluster().nodes.items()}
            for each in (cluster, replace(cluster, nodes=nodes)):
                with self.subTest(figure=figure):
                    self.assertEqual(model_of(each, AZURE_TYPES), (reason,))

    def test_a_pool_with_both_kinds_of_node_gives_both_reasons(self) -> None:
        """A D8s v5 the list lacks, beside a D4s v5 without its capacity."""
        cluster = aks_cluster({})
        machines = [machine("m1"), machine("m2", machine_type=D8S)]
        listed = {TYPE.lower(): AZURE_TYPES[TYPE.lower()]}
        found = model_of(replace(cluster, state=state([pool()], machines, [])), listed)
        self.assertEqual(
            found,
            (
                "its Standard_D4s_v5 nodes don't give their capacity",
                "the region's list of machine types has no Standard_D8s_v5",
            ),
        )

    def test_a_node_that_is_left_out_leaves_the_pool_its_model(self) -> None:
        """A node without its capacity, or of a type the list lacks, beside a good one: a D8s v5 gives the same."""
        kept = {CPU: 7820, MEMORY: 31109455872, PODS: 110}
        self.assertEqual(aks_room(aks_cluster(second={})), kept)
        cluster = aks_cluster(second={**D4S_ALLOCATABLE, CPU: 3500})
        machines = [machine("m1"), machine("m2", machine_type="Standard_D4s_v9")]
        self.assertEqual(aks_room(replace(cluster, state=state([pool()], machines, []))), kept)

    def test_only_the_pools_own_nodes_count(self) -> None:
        """The second node is another pool's, and keeps 500m."""
        cluster = aks_cluster(second={**D4S_ALLOCATABLE, CPU: 3500})
        other = pool("other")
        machines = [machine("m1"), machine("m2", pool=other.id)]
        changed = replace(cluster, state=state([pool(), other], machines, []))
        self.assertEqual(aks_room(changed)[CPU], 7820)
