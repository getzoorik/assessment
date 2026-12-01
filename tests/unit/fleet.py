"""Made-up clusters for the steps' tests: pods, machines, pools and states built from a few round values.

Requests are in scheduler units: CPU in millicores, memory in bytes. A machine is 4 cores, 16 GiB and 110 pod slots at
$0.20 an hour, $146 a month, unless a test says otherwise, and every machine and pod runs Linux on amd64.
"""

from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Optional, Sequence, Tuple, Union

from zoorik.format import MEBIBYTE
from zoorik.kubectl.objects import Container, NodeSelectorTerm, OwnerRef, PersistentVolume, Requirement, Taint
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubectl.usage import ContainerKey, Peak
from zoorik.kubernetes.catalogue import AZURE_DISK, MachineType, disk_needs
from zoorik.kubernetes.extras import Extra
from zoorik.kubernetes.model import (
    ClusterId,
    ClusterResult,
    ClusterState,
    Hold,
    Machine,
    Pod,
    Pool,
    Rate,
    StepResult,
    Workload,
)
from zoorik.kubernetes.placement import ARCH_LABEL, HOSTNAME, OS_LABEL, ZONE_LABEL, pod_request, requests_of
from zoorik.pricing.machines import Capacity, System

GIB = 1024 * MEBIBYTE
TYPE = "Standard_D4s_v5"
APPS = "node pool apps"
NAMESPACE = "shop"


def api_pod(
    name: str,
    cpu: int = 100,
    memory: int = 128 * MEBIBYTE,
    controller: Optional[Tuple[str, str]] = ("ReplicaSet", "web-5d8f"),
    **changes: Any,
) -> ApiPod:
    """Make a running pod in the shop namespace with one container, app, that requests cpu and memory."""
    pod = ApiPod(
        namespace=NAMESPACE,
        name=name,
        controller=None if controller is None else OwnerRef(*controller),
        node=None,
        labels={},
        overhead={},
        requests=None,
        limits=None,
        containers=(Container("app", {"cpu": cpu, "memory": memory}, {}, ()),),
        init_containers=(),
        node_selector={},
        node_affinity=None,
        affinity=(),
        anti_affinity=(),
        tolerations=(),
        spread=(),
        claims=(),
        device_claims=False,
        started=None,
        waiting=(),
        provisioned="",
    )
    return replace(pod, **changes)


def placed(
    source: ApiPod,
    node: str,
    pool: str = APPS,
    workload: Optional[Workload] = None,
    **changes: Any,
) -> Pod:
    """Place a pod on a node of pool, its workload its controller's unless given, its request as the scheduler's.

    It needs the kinds of disk its volumes are.
    """
    requests = requests_of(source)
    pod = Pod(
        source=replace(source, node=node),
        workload=controller_of(source) if workload is None else workload,
        node=node,
        pool=pool,
        request=pod_request(source, requests, source.requests),
        requests=requests,
        level=source.requests,
        volumes=(),
        needs=disk_needs(changes.get("volumes", ())),
        os="linux",
        archs=frozenset({"amd64"}),
        build=None,
        stays=None,
        sized=False,
        raised=False,
        held=False,
    )
    return replace(pod, **changes)


def controller_of(source: ApiPod) -> Workload:
    """Give a pod's controller as its workload, or the pod itself when it has none."""
    owner = source.controller
    if owner is None:
        return Workload("Pod", source.namespace, source.name)
    return Workload(owner.kind, source.namespace, owner.name)


def machine(
    name: str,
    zone: str = "zone-1",
    pool: str = APPS,
    labels: Optional[Mapping[str, str]] = None,
    hourly: Optional[float] = 0.2,
    **changes: Any,
) -> Machine:
    """Make a machine of pool in zone: 4 cores, 16 GiB and 110 pod slots, with hostname, zone, OS and arch labels.

    It costs hourly, with no spot price, or has no price.
    """
    own = {HOSTNAME: name, ZONE_LABEL: zone, OS_LABEL: "linux", ARCH_LABEL: "amd64"}
    made = Machine(
        name=name,
        pool=pool,
        machine_type=TYPE,
        capacity=Capacity.REGULAR,
        zone=zone,
        labels={**own, **({} if labels is None else labels)},
        taints=(),
        allocatable={"cpu": 4000, "memory": 16 * GIB, "pods": 110},
        attach={},
        gives=frozenset(),
        system=False,
        rate=None if hourly is None else Rate(hourly),
    )
    return replace(made, **changes)


@dataclass(frozen=True)
class Costs:
    """What made-up machines cost besides their price: each of a type the same, today's and new, or nothing.

    The price of those on Windows holds what windows says, and that of the others Linux.
    """

    by_type: Mapping[str, Extra] = field(default_factory=dict)
    notes: Tuple[str, ...] = ()
    windows: Union[System, str] = System.WINDOWS
    holds: Mapping[str, Hold] = field(default_factory=dict)

    def machine(self, machine: Machine) -> Extra:
        """Give what a machine costs by its type."""
        return self.by_type.get(machine.machine_type or "", Extra())

    def new(self, pool: str, kind: MachineType) -> Optional[Extra]:
        """Give what a new machine of a type costs, whatever its pool."""
        return self.by_type.get(kind.name, Extra())

    def system(self, machine: Machine) -> Union[System, str]:
        """Give what a machine's price holds, by its system."""
        return self.windows if machine.labels.get(OS_LABEL) == "windows" else System.LINUX

    def hold(self, machine: Machine) -> Optional[Hold]:
        """Give what keeps a machine charged for, by its pool."""
        return self.holds.get(machine.pool)


def pool(name: str = "apps", kind: str = "node pool") -> Pool:
    """Make a pool, an AKS node pool unless kind says otherwise."""
    return Pool(f"{kind} {name}", name, kind)


def state(pools: Sequence[Pool], machines: Sequence[Machine], pods: Sequence[Pod]) -> ClusterState:
    """Make a cluster state."""
    return ClusterState(tuple(pools), tuple(machines), tuple(pods))


def cluster_result(where: ClusterId, *steps: StepResult) -> ClusterResult:
    """Give what the part found on a cluster that went through steps, and nothing else of it."""
    return ClusterResult(where, (), steps, (), (), 0, 0, 0, None, None, (), None, (), (), (), 0.0)


def peaks(pods: Sequence[Pod], cpu: int, memory: int, container: str = "app") -> Mapping[ContainerKey, Peak]:
    """Give each pod's container one peak: cpu in millicores and memory in bytes."""
    return {ContainerKey(pod.source.namespace, pod.source.name, container): Peak(cpu, memory) for pod in pods}


def disk(name: str, tier: Optional[str] = None, in_tree: bool = False) -> PersistentVolume:
    """Make an Azure disk of a tier, in any zone."""
    return PersistentVolume(name, AZURE_DISK, tier, None, in_tree, "")


def local_volume(name: str, node: str, key: str = HOSTNAME) -> PersistentVolume:
    """Make a local volume, bound to one node by its required node affinity on a label that holds the node's name."""
    term = NodeSelectorTerm((Requirement(key, "In", (node,)),), ())
    return PersistentVolume(name, "local.csi.example.test", None, (term,), False, "")


def taint(key: str, effect: str = "NoSchedule", value: Optional[str] = None) -> Taint:
    """Make a node taint."""
    return Taint(key, value, effect)
