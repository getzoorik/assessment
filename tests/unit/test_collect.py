"""One cluster as the steps see it: pools by node kind, machines from labels, workloads and pods that stay put."""

import unittest
from dataclasses import replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from tests.replay.clusters import READ_AT
from tests.unit.ec2 import NO_FACTS
from tests.unit.fleet import api_pod
from zoorik.cloud.aws import Ec2Instance
from zoorik.cloud.keys import AWS, AZURE
from zoorik.kubectl.api import Namespaces, Scaling, Schedules, Snapshot, Storage
from zoorik.kubectl.objects import (
    AffinityTerm,
    CsiNode,
    LabelSelector,
    Node,
    NodeSelectorTerm,
    Owned,
    OwnerRef,
    PersistentVolume,
    PersistentVolumeClaim,
    Requirement,
)
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.usage import ContainerKey, Peak, Usage
from zoorik.kubernetes.assessment import line_order
from zoorik.kubernetes.catalogue import PREMIUM
from zoorik.kubernetes.collect import (
    DEVICE_CLAIM,
    LOCAL_VOLUME,
    NAMESPACES_BY_LABEL,
    NO_CONTROLLER,
    VOLUME_UNKNOWN,
    Collected,
    collect,
    stays,
    unmarked,
)
from zoorik.kubernetes.model import UNBOUNDED, ClusterId, ClusterRead, ClusterState, Rate, Workload, line_of
from zoorik.kubernetes.placement import ARCH_LABEL, HOSTNAME, OS_LABEL, ZONE_LABEL
from zoorik.kubernetes.steps import Pipeline, Step
from zoorik.kubernetes.steps.packed import SpareMachines
from zoorik.kubernetes.steps.smaller_pods import SmallerPods
from zoorik.pricing.machines import Capacity

AKS_CLUSTER = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
EKS_CLUSTER = ClusterId(AWS, "123456789012", "eu-west-1", "cluster-two")
TYPE_LABEL = "node.kubernetes.io/instance-type"
DISK = "disk.csi.azure.com"
FILES = {"file.csi.azure.com": UNBOUNDED}
NO_VOLUMES = Storage((), (), (), None)
NO_SCALING = Scaling((), None)
NO_SCHEDULES = Schedules((), None, ())
NO_NAMESPACES = Namespaces((), None)
NO_USAGE = Usage({}, None)


def node(name: str, labels: Mapping[str, str], provider_id: Optional[str] = None) -> Node:
    """Make a Linux amd64 node of type m5.xlarge in zone-1, with labels."""
    own = {HOSTNAME: name, OS_LABEL: "linux", ARCH_LABEL: "amd64", ZONE_LABEL: "zone-1", TYPE_LABEL: "m5.xlarge"}
    resources = {"cpu": 4000, "memory": 16 * 2**30, "pods": 110}
    return Node(name, {**own, **labels}, (), provider_id, resources, resources, "v1.30.4")


def figures(state: ClusterState, *steps: Step) -> List[Tuple[int, int]]:
    """Run steps on a state of machines at $0.20 an hour, $146 a month, and give each step's cost before and after."""
    machines = tuple(replace(machine, rate=Rate(0.2)) for machine in state.machines)
    return [(step.before, step.after) for step in Pipeline(steps).run(replace(state, machines=machines))[1]]


def snapshot(nodes: Sequence[Node], pods: Sequence[ApiPod] = (), **kinds: Any) -> Snapshot:
    """Make a snapshot of nodes and pods, with any other kind given by name."""
    made = Snapshot(
        tuple(nodes), tuple(pods), (), NO_VOLUMES, (), NO_SCALING, NO_USAGE, READ_AT, NO_SCHEDULES, NO_NAMESPACES
    )
    return replace(made, **kinds)


def nap_labels(node_pool: str, mode: str, capacity: str = "on-demand", priority: str = "regular") -> Dict[str, str]:
    """Give the labels of a machine AKS node auto-provisioning runs for a Karpenter NodePool, as AKS writes them."""
    return {
        "agentpool": "aksmanagedap",
        "karpenter.azure.com/aksnodeclass": "default",
        "karpenter.sh/capacity-type": capacity,
        "karpenter.sh/nodepool": node_pool,
        "kubernetes.azure.com/agentpool": "aksmanagedap",
        "kubernetes.azure.com/mode": mode,
        "kubernetes.azure.com/nodepool-type": "VirtualMachines",
        "kubernetes.azure.com/role": "agent",
        "kubernetes.azure.com/scalesetpriority": priority,
    }


def aks_read(nodes: Sequence[Node], pods: Sequence[ApiPod] = (), **kinds: Any) -> ClusterRead:
    """Make what the run read of an AKS cluster of nodes and pods, with any other kind given by name."""
    return ClusterRead(snapshot(nodes, pods, **kinds), {})


def instance(number: int, tags: Optional[Dict[str, str]], lifecycle: Optional[str]) -> Ec2Instance:
    """Make an EC2 instance i-0<number>."""
    return Ec2Instance(f"i-0{number}", "m5.xlarge", "running", None, tags, lifecycle, "/dev/xvda", (), 1, NO_FACTS)


def provider(number: int) -> str:
    """Give the provider id of the node on instance i-0<number>."""
    return f"aws:///zone-1/i-0{number}"


# The instances of an EKS cluster's region: on spot and on demand in an Auto Scaling group each, on demand in none, and
# one of each lifecycle that has no price.
INSTANCES = (
    instance(1, {"aws:autoscaling:groupName": "asg-one"}, "spot"),
    instance(2, {"aws:autoscaling:groupName": "asg-two"}, None),
    instance(3, {"Name": "node-3"}, None),
    instance(4, None, "scheduled"),
    instance(5, None, "capacity-block"),
    instance(6, None, "interruptible-capacity-reservation"),
)


def eks_read(nodes: Sequence[Node], instances: Union[Sequence[Ec2Instance], str] = INSTANCES) -> ClusterRead:
    """Make what the run read of an EKS cluster of nodes: its region's instances, or why they couldn't be read."""
    found = instances if isinstance(instances, str) else {each.id: each for each in instances}
    return ClusterRead(snapshot(nodes), found)


def managed(group: str, capacity: Optional[str]) -> Dict[str, str]:
    """Give the labels of a machine of an EKS managed node group; with no capacity, of one labelled by hand."""
    labels = {"eks.amazonaws.com/nodegroup": group}
    return labels if capacity is None else {**labels, "eks.amazonaws.com/capacityType": capacity}


def karpenter(pool: str, capacity: Optional[str], **reservation: str) -> Dict[str, str]:
    """Give the labels of a machine of a Karpenter NodePool, with those of the reservation it runs on."""
    labels = {f"karpenter.k8s.aws/capacity-reservation-{key}": value for key, value in reservation.items()}
    labels["karpenter.sh/nodepool"] = pool
    return labels if capacity is None else {**labels, "karpenter.sh/capacity-type": capacity}


def lines(collected: Collected) -> List[Tuple[str, Optional[str], Optional[Capacity], str]]:
    """Give each line, in order: its pool, machine type, capacity and note."""
    machines = sorted(collected.state.machines, key=lambda each: line_order(line_of(each)))
    return list(dict.fromkeys(map(line_of, machines)))


def system(collected: Collected) -> Dict[str, List[bool]]:
    """Tell which of each pool's machines are a system pool's, by pool id."""
    found: Dict[str, List[bool]] = {}
    for machine in collected.state.machines:
        found.setdefault(machine.pool, []).append(machine.system)
    return found


class PoolsTest(unittest.TestCase):
    """Each node's pool and how its machine is bought come from its labels or, on EKS, from its instance."""

    def test_aks_nodes_are_in_the_pools_their_labels_name(self) -> None:
        """A machine is on spot when its label says so, and regular without the label, as a scale set's regular one is.

        The pool system is a system pool though the first of its machines doesn't say so: one that does is enough.
        """
        nodes = [
            node("aks-bare-0", {"kubernetes.azure.com/agentpool": "bare"}),
            node("aks-spot-0", self.labels("spot", mode="user", scalesetpriority="spot")),
            node("aks-system-0", self.labels("system")),
            node("aks-system-1", self.labels("system", mode="system")),
            node("aks-web-0", self.labels("web", mode="user", scalesetpriority="regular")),
        ]
        collected = collect(AKS_CLUSTER, aks_read(nodes))
        self.assertEqual(
            [(pool.id, pool.name, pool.kind) for pool in collected.state.pools],
            [
                ("node pool bare", "bare", "node pool"),
                ("node pool spot", "spot", "node pool"),
                ("node pool system", "system", "node pool"),
                ("node pool web", "web", "node pool"),
            ],
        )
        self.assertEqual(
            system(collected),
            {
                "node pool bare": [False],
                "node pool spot": [False],
                "node pool system": [True, True],
                "node pool web": [False],
            },
        )
        self.assertEqual(
            lines(collected),
            [
                ("node pool bare", "m5.xlarge", Capacity.REGULAR, ""),
                ("node pool spot", "m5.xlarge", Capacity.SPOT, ""),
                ("node pool system", "m5.xlarge", Capacity.REGULAR, ""),
                ("node pool web", "m5.xlarge", Capacity.REGULAR, ""),
            ],
        )

    def test_a_system_pool_is_one_when_a_machine_of_any_of_its_lines_says_so(self) -> None:
        """The pool's first line, its m5.large machine, carries no mode; its second line's m5.xlarge does."""
        nodes = [
            node("aks-system-0", {**self.labels("system"), TYPE_LABEL: "m5.large"}),
            node("aks-system-1", self.labels("system", mode="system")),
        ]
        collected = collect(AKS_CLUSTER, aks_read(nodes))
        self.assertEqual([line[1] for line in lines(collected)], ["m5.large", "m5.xlarge"])
        self.assertEqual(system(collected), {"node pool system": [True, True]})

    def test_machines_of_node_auto_provisioning_are_in_their_node_pools(self) -> None:
        """They carry the agent pool aksmanagedap too, which gets none of them.

        A NodePool whose machines are in system mode is not a system pool. A machine in no zone is labelled with zone 0.
        A machine that carries only the agent pool is in that pool.
        """
        nodes = [
            node("aks-aksmanagedap-default-1", {**nap_labels("default", "user"), ZONE_LABEL: "westeurope-1"}),
            node("aks-aksmanagedap-default-2", {**nap_labels("default", "user"), ZONE_LABEL: "0"}),
            node("aks-aksmanagedap-surge-1", nap_labels("surge", "system")),
            node("aks-aksmanagedap-burst-1", nap_labels("burst", "user", "spot", "spot")),
            node("aks-system-1", self.labels("system", mode="system")),
        ]
        collected = collect(AKS_CLUSTER, aks_read(nodes))
        self.assertEqual(
            lines(collected),
            [
                ("NodePool burst", "m5.xlarge", Capacity.SPOT, ""),
                ("NodePool default", "m5.xlarge", Capacity.REGULAR, ""),
                ("NodePool surge", "m5.xlarge", Capacity.REGULAR, ""),
                ("node pool system", "m5.xlarge", Capacity.REGULAR, ""),
            ],
        )
        self.assertEqual([each.pool for each in collected.state.machines if each.system], ["node pool system"])
        zones = {machine.name: machine.zone for machine in collected.state.machines}
        self.assertEqual(
            (zones["aks-aksmanagedap-default-1"], zones["aks-aksmanagedap-default-2"]), ("westeurope-1", "0")
        )
        alone = collect(AKS_CLUSTER, aks_read([node("aks-aksmanagedap-1", self.labels("aksmanagedap", mode="user"))]))
        self.assertEqual(lines(alone), [("node pool aksmanagedap", "m5.xlarge", Capacity.REGULAR, "")])

    def labels(self, pool: str, **own: str) -> Dict[str, str]:
        """Give the labels of a machine of an AKS agent pool: the pool's, and those of kubernetes.azure.com in own."""
        return {f"kubernetes.azure.com/{key}": value for key, value in {"agentpool": pool, **own}.items()}

    def test_an_eks_nodes_labels_say_its_pool_and_how_it_is_bought(self) -> None:
        """The labels of a managed node group and of Karpenter do, so no instance is needed; a Fargate node has none."""
        nodes = [
            node("od-0", managed("ng-od", "ON_DEMAND")),
            node("spot-0", managed("ng-spot", "SPOT")),
            node("block-0", managed("ng-block", "CAPACITY_BLOCK")),
            node("karp-0", karpenter("default", "spot")),
            node("karp-1", karpenter("default", "on-demand")),
            node("fargate-ip-10-0-0-1", {"eks.amazonaws.com/compute-type": "fargate"}),
        ]
        collected = collect(EKS_CLUSTER, eks_read(nodes, ()))
        self.assertEqual(
            lines(collected),
            [
                ("NodePool default", "m5.xlarge", Capacity.REGULAR, ""),
                ("NodePool default", "m5.xlarge", Capacity.SPOT, ""),
                ("node group ng-block", "m5.xlarge", None, "CAPACITY_BLOCK capacity is not priced"),
                ("node group ng-od", "m5.xlarge", Capacity.REGULAR, ""),
                ("node group ng-spot", "m5.xlarge", Capacity.SPOT, ""),
            ],
        )
        self.assertEqual((len(collected.state.machines), collected.not_machines), (5, 1))
        self.assertEqual([each.name for each in nodes if unmarked(each)], [])

    def test_what_an_eks_nodes_labels_leave_out_its_instance_says(self) -> None:
        """An unlabelled node is in its instance's Auto Scaling group, or alone; a labelled one keeps its own pool.

        A node group labelled by hand and a NodePool that don't say how their nodes are bought take that from the
        instance, and so does a node whose labels say only how it is bought. A lifecycle that isn't billed by the hour
        has no price, nor has a node whose instance isn't listed.
        """
        nodes = [
            node("by-hand-0", managed("ng-hand", None), provider(2)),
            node("karp-0", karpenter("default", None), provider(1)),
            node("self-1", {}, provider(1)),
            node("self-2", {}, provider(2)),
            node("self-3", {"eks.amazonaws.com/capacityType": "SPOT"}, provider(3)),
            node("self-4", {}, provider(4)),
            node("self-5", {}, provider(5)),
            node("self-6", {}, provider(6)),
            node("self-7", {}, provider(7)),
            node("self-8", {}),
        ]
        self.assertEqual(
            lines(collect(EKS_CLUSTER, eks_read(nodes))),
            [
                ("Auto Scaling group asg-one", "m5.xlarge", Capacity.SPOT, ""),
                ("Auto Scaling group asg-two", "m5.xlarge", Capacity.REGULAR, ""),
                ("NodePool default", "m5.xlarge", Capacity.SPOT, ""),
                ("node group ng-hand", "m5.xlarge", Capacity.REGULAR, ""),
                ("node self-3", "m5.xlarge", Capacity.REGULAR, ""),
                ("node self-4", "m5.xlarge", None, "scheduled capacity is not priced"),
                ("node self-5", "m5.xlarge", None, "capacity-block capacity is not priced"),
                ("node self-6", "m5.xlarge", None, "interruptible-capacity-reservation capacity is not priced"),
                ("node self-7", "m5.xlarge", None, "its EC2 instance was not found"),
                ("node self-8", "m5.xlarge", None, "its EC2 instance was not found"),
            ],
        )
        self.assertTrue(all(unmarked(each) for each in nodes))

    def test_a_machine_on_reserved_capacity_is_bought_on_demand(self) -> None:
        """One of a Capacity Block or of an interruptible reservation isn't: Karpenter calls each of them reserved."""
        nodes = [
            node("odcr-0", karpenter("odcr", "reserved", type="default", interruptible="false")),
            node("older-0", karpenter("older", "reserved")),
            node("block-0", karpenter("block", "reserved", type="capacity-block", interruptible="false")),
            node("shared-0", karpenter("shared", "reserved", type="default", interruptible="true")),
        ]
        self.assertEqual(
            lines(collect(EKS_CLUSTER, eks_read(nodes, ()))),
            [
                ("NodePool block", "m5.xlarge", None, "capacity-block capacity is not priced"),
                ("NodePool odcr", "m5.xlarge", Capacity.REGULAR, ""),
                ("NodePool older", "m5.xlarge", Capacity.REGULAR, ""),
                ("NodePool shared", "m5.xlarge", None, "interruptible capacity is not priced"),
            ],
        )

    def test_where_the_instances_cant_be_read_only_the_nodes_that_need_them_have_no_price(self) -> None:
        """The reason is theirs. A labelled node is priced; an unlabelled one is alone, since its group isn't known."""
        nodes = [
            node("od-0", managed("ng-od", "ON_DEMAND")),
            node("by-hand-0", managed("ng-hand", None), provider(2)),
            node("self-1", {}, provider(1)),
        ]
        refused = "could not read its EC2 instance: access denied"
        self.assertEqual(
            lines(collect(EKS_CLUSTER, eks_read(nodes, refused))),
            [
                ("node group ng-hand", "m5.xlarge", None, refused),
                ("node group ng-od", "m5.xlarge", Capacity.REGULAR, ""),
                ("node self-1", "m5.xlarge", None, refused),
            ],
        )

    def test_a_node_pool_of_node_auto_provisioning_that_doesnt_say_how_it_is_bought_has_no_price(self) -> None:
        """AKS has no other record of the machine."""
        labels = {"kubernetes.azure.com/agentpool": "aksmanagedap", "karpenter.sh/nodepool": "default"}
        self.assertEqual(
            lines(collect(AKS_CLUSTER, aks_read([node("aks-aksmanagedap-default-1", labels)]))),
            [("NodePool default", "m5.xlarge", None, "its node doesn't say how it is bought")],
        )

    def test_a_line_names_why_it_has_no_price(self) -> None:
        """A node that is neither on Linux nor on Windows is not priced, nor one that doesn't name its machine type."""
        windows = node("aks-win-0", {"kubernetes.azure.com/agentpool": "win", OS_LABEL: "windows"})
        other = node("aks-bsd-0", {"kubernetes.azure.com/agentpool": "bsd", OS_LABEL: "freebsd"})
        untyped = replace(
            node("aks-odd-0", {"kubernetes.azure.com/agentpool": "odd"}),
            labels={HOSTNAME: "aks-odd-0", "kubernetes.azure.com/agentpool": "odd", OS_LABEL: "linux"},
        )
        collected = collect(AKS_CLUSTER, aks_read([windows, other, untyped]))
        self.assertEqual(
            [(machine.name, machine.note) for machine in collected.state.machines],
            [
                ("aks-bsd-0", "only Linux and Windows machines are priced"),
                ("aks-odd-0", "its nodes don't name their machine type"),
                ("aks-win-0", ""),
            ],
        )
        self.assertEqual([machine.rate for machine in collected.state.machines], [None, None, None])

    def test_a_machine_has_its_zone_labels_and_attach_limits(self) -> None:
        """The zone and labels come from the node; the drivers from its CSINode, with their limits or no limit."""
        labelled = node(
            "aks-db-0",
            {
                "kubernetes.azure.com/agentpool": "db",
                ZONE_LABEL: "zone-2",
                "kubernetes.azure.com/accelerator": "nvidia",
            },
        )
        drivers = CsiNode("aks-db-0", {"disk.csi.azure.com": 8, "file.csi.azure.com": None})
        collected = collect(AKS_CLUSTER, aks_read([labelled], storage=Storage((), (), (drivers,), None)))
        made = collected.state.machines[0]
        self.assertEqual(
            (made.zone, made.attach, made.labels["kubernetes.azure.com/accelerator"]),
            ("zone-2", {"disk.csi.azure.com": 8, "file.csi.azure.com": UNBOUNDED}, "nvidia"),
        )

    def test_a_node_with_no_csinode_has_no_driver(self) -> None:
        """No volume a CSI driver serves could be mounted there."""
        collected = collect(AKS_CLUSTER, aks_read([node("aks-db-0", {"kubernetes.azure.com/agentpool": "db"})]))
        self.assertEqual([machine.attach for machine in collected.state.machines], [{}])

    def test_a_machine_has_its_own_labels_whatever_the_rest_of_its_line_has(self) -> None:
        """Of two machines of one line, one shows a feature of the processor and the other none: each keeps its own."""
        feature = "feature.node.kubernetes.io/cpu-avx"
        pool = {"kubernetes.azure.com/agentpool": "db"}
        nodes = [node("aks-db-0", {**pool, feature: "true"}), node("aks-db-1", pool)]
        made = collect(AKS_CLUSTER, aks_read(nodes)).state.machines
        self.assertEqual([machine.labels for machine in made], [each.labels for each in nodes])


class PodsTest(unittest.TestCase):
    """Each pod's workload, and why some stay on their node."""

    def collected(self, pods: Sequence[ApiPod], **kinds: Any) -> Collected:
        """Collect pods on one AKS node, with any other kind given."""
        nodes = [node("aks-apps-0", {"kubernetes.azure.com/agentpool": "apps"})]
        return collect(AKS_CLUSTER, aks_read(nodes, pods, **kinds))

    def db(self, name: str, machine: str) -> ApiPod:
        """Make a pod of a StatefulSet with two claims, data-0 and data-1."""
        claims = tuple(f"data-{index}-{name}" for index in range(2))
        return api_pod(name, controller=("StatefulSet", "db"), claims=claims, node=machine)

    def with_disks(self, pods: Sequence[ApiPod], unbound: Optional[str]) -> ClusterState:
        """Collect pods on two AKS nodes that take three disks each, each claim bound to its disk but unbound."""
        names = [claim for pod in pods for claim in pod.claims if claim != unbound]
        storage = Storage(
            tuple(PersistentVolumeClaim("shop", name, f"pv-{name}") for name in names),
            tuple(PersistentVolume(f"pv-{name}", DISK, None, None, False, "") for name in names),
            tuple(CsiNode(f"node-{index}", {DISK: 3, "file.csi.azure.com": None}) for index in range(2)),
            None,
        )
        nodes = [node(f"node-{index}", {"kubernetes.azure.com/agentpool": "apps"}) for index in range(2)]
        return collect(AKS_CLUSTER, aks_read(nodes, pods, storage=storage)).state

    def test_a_pods_workload_is_its_top_controller(self) -> None:
        """A ReplicaSet leads to its Deployment and a Job to its CronJob; a pod with no controller is its own."""
        pods = [
            api_pod("web-5d8f-a1", controller=("ReplicaSet", "web-5d8f"), node="aks-apps-0"),
            api_pod("old-1", controller=("ReplicaSet", "old"), node="aks-apps-0"),
            api_pod("report-1", controller=("Job", "report-281"), node="aks-apps-0"),
            api_pod("db-0", controller=("StatefulSet", "db"), node="aks-apps-0"),
            api_pod("debug", controller=None, node="aks-apps-0"),
            api_pod("proxy-aks-apps-0", controller=("Node", "aks-apps-0"), node="aks-apps-0"),
        ]
        owners = (
            Owned("ReplicaSet", "shop", "web-5d8f", OwnerRef("Deployment", "web")),
            Owned("Job", "shop", "report-281", OwnerRef("CronJob", "report")),
        )
        collected = self.collected(pods, owners=owners)
        workloads = {pod.source.name: (pod.workload, pod.stays, pod.overhead) for pod in collected.state.pods}
        self.assertEqual(
            workloads,
            {
                "web-5d8f-a1": (Workload("Deployment", "shop", "web"), None, False),
                "old-1": (Workload("ReplicaSet", "shop", "old"), None, False),
                "report-1": (Workload("CronJob", "shop", "report"), None, False),
                "db-0": (Workload("StatefulSet", "shop", "db"), None, False),
                "debug": (Workload("Pod", "shop", "debug"), NO_CONTROLLER, False),
                "proxy-aks-apps-0": (Workload("Pod", "shop", "proxy-aks-apps-0"), None, True),
            },
        )

    def test_pods_whose_volumes_or_namespace_selectors_keep_them_on_their_node_stay(self) -> None:
        """A volume bound to the node, a claim bound to no volume read, or a namespace selector keeps the pod there."""
        local = PersistentVolume(
            "pv-local", None, None, (NodeSelectorTerm((Requirement(HOSTNAME, "In", ("aks-apps-0",)),), ()),), False, ""
        )
        zonal = PersistentVolume("pv-zonal", "disk.csi.azure.com", "Premium_LRS", None, False, "")
        by_label = AffinityTerm(
            LabelSelector({"app": "web"}, ()), (), LabelSelector({"team": "one"}, ()), HOSTNAME, (), ()
        )
        pods = [
            api_pod("db-0", claims=("data-db-0",), node="aks-apps-0"),
            api_pod("db-1", claims=("data-db-1",), node="aks-apps-0"),
            api_pod("cache-0", claims=("data-cache-0",), node="aks-apps-0"),
            api_pod("app-1", affinity=(by_label,), node="aks-apps-0"),
        ]
        claims = (
            PersistentVolumeClaim("shop", "data-db-0", "pv-local"),
            PersistentVolumeClaim("shop", "data-db-1", None),
            PersistentVolumeClaim("shop", "data-cache-0", "pv-zonal"),
        )
        collected = self.collected(pods, storage=Storage(claims, (local, zonal), (), None))
        self.assertEqual(
            {pod.source.name: pod.stays for pod in collected.state.pods},
            {"db-0": LOCAL_VOLUME, "db-1": VOLUME_UNKNOWN, "cache-0": None, "app-1": NAMESPACES_BY_LABEL},
        )
        cache = next(pod for pod in collected.state.pods if pod.source.name == "cache-0")
        self.assertEqual((cache.volumes, cache.needs), ((zonal,), {PREMIUM}))

    def test_a_pod_with_no_controller_gives_what_else_keeps_it_first(self) -> None:
        """A bare pod with a device claim, and one with a local volume, stay for those; one with neither for itself."""
        self.assertEqual(
            (VOLUME_UNKNOWN, LOCAL_VOLUME, NAMESPACES_BY_LABEL, DEVICE_CLAIM, NO_CONTROLLER),
            (
                "its volume claim is not bound to a volume the run read",
                "its volume is bound to its node",
                "its required affinity selects namespaces by label",
                "its device claim is bound to its node",
                "nothing would recreate it",
            ),
        )
        by_label = AffinityTerm(None, (), LabelSelector({"team": "one"}, ()), HOSTNAME, (), ())
        on_node = NodeSelectorTerm((Requirement(HOSTNAME, "In", ("aks-apps-0",)),), ())
        local = PersistentVolume("pv-local", None, None, (on_node,), False, "")
        everything = api_pod("debug", controller=None, claims=("data",), affinity=(by_label,), device_claims=True)
        on_local = replace(everything, claims=("local",))
        without_volumes = replace(everything, claims=())
        without_terms = replace(without_volumes, affinity=())
        cases = (
            (everything, (None, local), VOLUME_UNKNOWN),
            (on_local, (local,), LOCAL_VOLUME),
            (without_volumes, (), NAMESPACES_BY_LABEL),
            (without_terms, (), DEVICE_CLAIM),
            (replace(without_terms, device_claims=False), (), NO_CONTROLLER),
            (api_pod("train-1", device_claims=True), (), DEVICE_CLAIM),
            (api_pod("web-1"), (), None),
        )
        self.assertEqual([stays(pod, bound) for pod, bound, _ in cases], [expected for _, _, expected in cases])

    def test_a_machine_takes_the_kinds_of_disk_a_pod_on_a_machine_of_its_pool_and_type_uses(self) -> None:
        """db-0's Premium SSD on one of two machines shows that both take premium disks; not that apps's does."""
        nodes = [
            node(name, {"kubernetes.azure.com/agentpool": pool})
            for name, pool in (("aks-db-0", "db"), ("aks-db-1", "db"), ("aks-apps-0", "apps"))
        ]
        nodes.append(node("aks-db-2", {"kubernetes.azure.com/agentpool": "db", TYPE_LABEL: "m5.large"}))
        storage = Storage(
            (PersistentVolumeClaim("shop", "data-db-0", "pv"),),
            (PersistentVolume("pv", DISK, "Premium_LRS", None, False, ""),),
            (),
            None,
        )
        pods = [api_pod("db-0", claims=("data-db-0",), node="aks-db-0"), api_pod("web-0", node="aks-apps-0")]
        made = collect(AKS_CLUSTER, aks_read(nodes, pods, storage=storage)).state.machines
        self.assertEqual(
            {machine.name: machine.gives for machine in made},
            {"aks-apps-0": set(), "aks-db-0": {PREMIUM}, "aks-db-1": {PREMIUM}, "aks-db-2": set()},
        )

    def test_a_claim_bound_to_no_volume_read_holds_its_machine_to_the_volumes_known_on_it(self) -> None:
        """Two machines take three disks each, and each runs a db pod with two. Neither takes all four: $292 to $292.

        That holds when one of db-0's claims is bound to no volume the run read. If neither of db-0's disks counted, or
        only the known one, node-0 would have room for db-1's two: $292 to $146.
        """
        for unbound in (None, "data-1-db-0"):
            with self.subTest(unbound=unbound):
                pods = [self.db(f"db-{index}", f"node-{index}") for index in range(2)]
                state = self.with_disks(pods, unbound)
                self.assertEqual(figures(state, SpareMachines()), [(292, 292)])

    def test_the_volumes_known_on_a_machine_stay_there_and_pods_without_one_join_them(self) -> None:
        """cache-0's one claim is unknown, and db-0's disk is known on the same machine, which web-0 can join: $146."""
        pods = [
            api_pod("cache-0", claims=("data-0-cache-0",), node="node-0"),
            api_pod("db-0", claims=("data-0-db-0",), node="node-0"),
            api_pod("web-0", node="node-1"),
        ]
        state = self.with_disks(pods, "data-0-cache-0")
        self.assertEqual([machine.attach for machine in state.machines], [{DISK: 1, **FILES}, {DISK: 3, **FILES}])
        self.assertEqual(figures(state, SpareMachines()), [(292, 146)])

    def test_the_disks_of_bare_and_daemonset_pods_count_as_known(self) -> None:
        """A bare pod's unknown claim holds its machine too, to its known disk and the one of the DaemonSet's pod."""
        pods = [
            api_pod("debug", claims=("data-0-debug", "data-1-debug"), controller=None, node="node-0"),
            api_pod("agent-0", claims=("data-0-agent-0",), controller=("DaemonSet", "agent"), node="node-0"),
        ]
        state = self.with_disks(pods, "data-0-debug")
        self.assertEqual([machine.attach for machine in state.machines], [{DISK: 2, **FILES}, {DISK: 3, **FILES}])
        debug = next(pod for pod in state.pods if pod.source.name == "debug")
        self.assertEqual(
            (debug.stays, [volume.name for volume in debug.volumes]), (VOLUME_UNKNOWN, ["pv-data-1-debug"])
        )

    def test_a_machine_held_to_its_known_volumes_keeps_its_drivers_limit(self) -> None:
        """node-0 has four known disks, though its driver now takes three, and one unknown: it takes three."""
        pods = [self.db("db-0", "node-0"), self.db("db-1", "node-0"), self.db("db-2", "node-0")]
        state = self.with_disks([*pods[:2], replace(pods[2], claims=("data-0-db-2",))], "data-0-db-2")
        self.assertEqual([machine.attach for machine in state.machines], [{DISK: 3, **FILES}] * 2)

    def test_pending_pods_and_pods_on_nodes_that_are_not_machines_are_left_out(self) -> None:
        """A pod not placed yet holds no machine, nor does one on a Fargate node."""
        nodes = [
            node("aks-apps-0", {"kubernetes.azure.com/agentpool": "apps"}),
            node("virtual-node", {"type": "virtual-kubelet"}),
        ]
        pods = [
            api_pod("web-1", node="aks-apps-0"),
            api_pod("web-2", node=None),
            api_pod("burst-1", node="virtual-node"),
        ]
        collected = collect(AKS_CLUSTER, aks_read(nodes, pods))
        self.assertEqual([pod.source.name for pod in collected.state.pods], ["web-1"])
        self.assertEqual(
            (collected.state.pods[0].os, collected.state.pods[0].archs, collected.not_machines), ("linux", {"amd64"}, 1)
        )

    def test_a_node_that_came_for_the_read_alone_is_no_machine(self) -> None:
        """It is in no figure, nor among the nodes that are no machines; its DaemonSet's pod holds no machine's room."""
        pool_label = {"kubernetes.azure.com/agentpool": "apps"}
        nodes = [node("aks-apps-0", pool_label), node("aks-apps-1", pool_label)]
        pods = [api_pod(f"on-{each.name}", controller=("DaemonSet", "logs"), node=each.name) for each in nodes]
        collected = collect(AKS_CLUSTER, aks_read(nodes, pods, passing=frozenset({"aks-apps-1"})))
        self.assertEqual([machine.name for machine in collected.state.machines], ["aks-apps-0"])
        self.assertEqual([pod.source.name for pod in collected.state.pods], ["on-aks-apps-0"])
        self.assertEqual(collected.not_machines, 0)

    def test_a_pods_platform_is_its_machines(self) -> None:
        """Its OS, its architecture and, on Windows, its build of it."""
        pool_label = {"kubernetes.azure.com/agentpool": "apps"}
        windows = {OS_LABEL: "windows", "node.kubernetes.io/windows-build": "10.0.20348"}
        nodes = [node("aks-apps-0", pool_label), node("aks-win-0", {**pool_label, **windows})]
        pods = [api_pod(f"on-{each.name}", node=each.name) for each in nodes]
        found = collect(AKS_CLUSTER, aks_read(nodes, pods)).state.pods
        self.assertEqual(
            [(pod.os, pod.archs, pod.build) for pod in found],
            [("linux", {"amd64"}, None), ("windows", {"amd64"}, "10.0.20348")],
        )

    def test_a_node_that_gives_pods_no_room_is_not_a_machine(self) -> None:
        """One that gives no CPU, no memory or no pods holds no pod, so it is counted, and its pods are left out.

        On EKS it needs no instance, as it needs no pool and no price.
        """
        room = {"cpu": 4000, "memory": 16 * 2**30, "pods": 110}
        cases: List[Dict[str, int]] = [
            {},
            {**room, "cpu": 0},
            {**room, "memory": 0},
            {**room, "pods": 0},
            {"cpu": 4000, "memory": 16 * 2**30},
        ]
        labels = {"kubernetes.azure.com/agentpool": "apps"}
        for given in cases:
            with self.subTest(given=given):
                blank = replace(node("aks-apps-1", labels), allocatable=given)
                pods = [api_pod("web-1", node="aks-apps-0"), api_pod("web-2", node="aks-apps-1")]
                collected = collect(AKS_CLUSTER, aks_read([node("aks-apps-0", labels), blank], pods))
                self.assertEqual([machine.name for machine in collected.state.machines], ["aks-apps-0"])
                self.assertEqual([pod.source.name for pod in collected.state.pods], ["web-1"])
                self.assertEqual(collected.not_machines, 1)
                self.assertFalse(unmarked(replace(node("self-1", {}, provider(1)), allocatable=given)))

    def test_a_node_that_gives_pods_no_room_frees_no_machine(self) -> None:
        """Each of 4 machines at $0.20 an hour runs a DaemonSet's pod and two web pods of 1300m: $584, before and after.

        The DaemonSet's pods peak at 800m, so each asks 1040m, which leaves 2960m: room for two web pods, no third. A
        fifth node that gives no room runs a pod of the DaemonSet too. As a machine it would hold the DaemonSet at 100m,
        and three web pods would fit each machine: $730 to $438.
        """
        names = [f"aks-apps-{index}" for index in range(5)]
        labels = {"kubernetes.azure.com/agentpool": "apps"}
        nodes = [*(node(name, labels) for name in names[:4]), replace(node(names[4], labels), allocatable={})]
        logs = [api_pod(f"logs-{name}", 100, controller=("DaemonSet", "logs"), node=name) for name in names]
        web = [api_pod(f"web-{index}", 1300, node=names[index // 2]) for index in range(8)]
        state = collect(AKS_CLUSTER, aks_read(nodes, [*logs, *web])).state
        found = {ContainerKey("shop", pod.name, "app"): Peak(800, 2**20) for pod in logs}
        found.update({ContainerKey("shop", pod.name, "app"): Peak(1000, 2**20) for pod in web})
        self.assertEqual(figures(state, SmallerPods(found, ()), SpareMachines()), [(584, 584), (584, 584)])

    def test_a_node_aks_hosts_is_not_a_machine(self) -> None:
        """Its VM is in a subscription other than the cluster's, written in any case; its pod is left out.

        A node that gives no provider id, or one that names no subscription, is a machine.
        """
        vm = "/resourceGroups/group-one/providers/Microsoft.Compute/virtualMachines/vm-one"
        providers = {
            "own": f"azure:///subscriptions/SUB-ONE{vm}",
            "hosted": f"azure:///SUBSCRIPTIONS/sub-hosted{vm}",
            "silent": None,
            "odd": "azure:///node-two",
        }
        labels = {"kubernetes.azure.com/agentpool": "system", "kubernetes.azure.com/mode": "system"}
        nodes = [node(name, labels, provider) for name, provider in providers.items()]
        pods = [api_pod(f"web-{each.name}", node=each.name) for each in nodes]
        collected = collect(AKS_CLUSTER, aks_read(nodes, pods))
        self.assertEqual([machine.name for machine in collected.state.machines], ["odd", "own", "silent"])
        self.assertEqual([pod.node for pod in collected.state.pods], ["odd", "own", "silent"])
        self.assertEqual(collected.not_machines, 1)
