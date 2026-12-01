"""The AKS clusters of the whole estate beside the public one: between them all, a thing in each row of a cluster's.

Each has a node resource group of its own, and no two of them a machine of one name. A machine has a P10, at $20 a
month, so a D4s v5 is 146 + 20 = $166, an F4s v2 124.10 + 20 = $144.10, or 56.50 on spot, and a D4ps v5, an ARM one,
116.80 + 20 = $136.80, or 41.90 on spot. Each gives pods 3860m. After step 1 a pod asks for 1.1 times its peak.

cluster-steps is aks_own_steps' $1,660 to $1,494. Nine F4s v2 are 9 x 144.10 = $1,297, with two of them on spot 1,296.90
- 2 x 87.60 = $1,122. By hand: without old's two pods 113 + 5 x 144.10 = $834, a saving of $288; report's machine for 14
of 168 hours, 12.01, with 113 + 4 x 144.10 = $701, $133; three of api's five for 84 hours, 113 + 144.10 + 12.01 + 3 x
72.05 = $485, $216; and all but the System machine on ARM, 144.10 + 83.80 + 11.40 + 3 x 68.40 = $445, $40. Long-term
support costs 0.60 an hour in place of 0.10, so 730 x 0.50 = $365.

cluster-start is $996, 6 x 166. Start-up containers keep api's pods one to a machine: step 2 puts one of them beside
debug, $830, and step 3 one on the System machine, $664. Step 4 leaves debug's D4s v5 as it is: 166 + 3 x 144.10 = $598.
Step 5: three of api's fit beside debug, 330 + 3 x 990, and one is on an F4s v2: $310. Step 6: debug's machine is an F4s
v2 too, $288. Step 8: two of api's at quiet times fit beside debug: 144.10 + 72.05 = $216. Step 10: that of the two
that doesn't run at quiet times is on spot, 144.10 + 28.25 = $172. By hand: it is an ARM one, 144.10 + 20.95 = $165, $7.

cluster-dev is 166 + 2 x (292 + 20) + (1,098.65 + 20) = $1,909, and $1,887 with an F4s v2. By hand: one of the Windows
machines goes, $312; the T4 is in an NC4as T4 v3, 480.34 + 20 = $500 in place of $1,119, $619; the cluster is stopped
for 108 of 168 hours, so 124.10, 292 and 480.34 are 44.32, 104.29 and 171.55, 144 + 312 + 500 less 64 + 124 + 192, $576.
It is on the Standard tier, 730 x 0.10 = $73.
"""

from typing import Dict, Iterable, List, Mapping

from tests.replay.account import NODES
from tests.replay.clusters import Cluster, autoscaler, container, direct_calls, namespace, owned, owner, pod, top
from tests.replay.kubernetes import (
    D4S,
    GPU_SIZES,
    NODE_GROUP,
    TYPE_LABEL,
    VM_TYPES,
    aks_node,
    aks_record,
    credentials,
    kubeconfig,
    machine_item,
    own_steps,
    pool_vms,
    set_machine,
    sites,
    sized,
    vm_type,
)
from tests.replay.recording import Call
from tests.replay.scenarios import GROUP, SUB, Json
from zoorik.kubectl.objects import KINDS, OPTIONAL_KINDS
from zoorik.kubectl.usage import SampleWindow

STEPS, START, DEV = "cluster-steps", "cluster-start", "cluster-dev"
LARGE_GPU, SMALL_GPU = (name for name, _ in GPU_SIZES)
# The region's VM sizes, with a T4 in two of them.
SIZES = (
    *(each for each in VM_TYPES if each["name"] != SMALL_GPU),
    *(vm_type(name, "Standard NCASv3_T4 Family", {**sized(*size), "GPUs": "1"}) for name, size in GPU_SIZES),
)
# What an hour costs of a D4s v5 with Windows, of the two with a T4, and of a D4ps v5 on spot.
ITEMS = (
    machine_item(D4S, "Virtual Machines Dsv5 Series Windows", "D4s v5", 0.4),
    machine_item(LARGE_GPU, "Virtual Machines NCasT4 v3 Series", "NC16asT4 v3", 1.505),
    machine_item(SMALL_GPU, "Virtual Machines NCasT4 v3 Series", "NC4as T4 v3", 0.658),
    machine_item("Standard_D4ps_v5", "Virtual Machines Dpsv5 Series", "D4ps v5 Spot", 0.03),
)


def starting(window: SampleWindow) -> Cluster:
    """Make a System pool of one machine that only critical add-ons tolerate, and a pool apps of five, a pod on each.

    Four are api's, which ask 1500m and 2 GiB, peak at 900m and 1000 MiB, and have a start-up container that asks for 3
    CPU. A person made its autoscaler, with a minimum of 4. The fifth, debug, asks 500m and 512 MiB, peaks at 300m and
    200 MiB, and has no controller.
    """
    replica_set = "api-6c8d7e5f4"
    scaled = autoscaler("shop", "api")
    scaled["spec"]["minReplicas"] = 4
    pods = [
        pod(
            "shop",
            f"api-{number}",
            f"start-apps-{number}",
            [container("app", {"cpu": "1500m", "memory": "2Gi"})],
            labels={"app": "api"},
            owners=[owner("ReplicaSet", replica_set)],
            spec={"initContainers": [container("warm-up", {"cpu": "3", "memory": "1Gi"})]},
        )
        for number in range(1, 5)
    ]
    critical = [{"key": "CriticalAddonsOnly", "value": "true", "effect": "NoSchedule"}]
    objects: Dict[str, List[Json]] = {
        **{kind.name: [] for kind in (*KINDS, *OPTIONAL_KINDS)},
        "nodes": [
            aks_node("start-system-1", taints=critical),
            *(aks_node(f"start-apps-{number}", "apps") for number in range(1, 6)),
        ],
        "pods": [*pods, pod("shop", "debug", "start-apps-5", [container("app", {"cpu": "500m", "memory": "512Mi"})])],
        "replicasets": [owned("shop", replica_set, [owner("Deployment", "api")])],
        "horizontalpodautoscalers": [scaled],
    }
    lines = [*(f"shop  api-{number}  app  900m  1000Mi" for number in range(1, 5)), "shop  debug  app  300m  200Mi"]
    return Cluster(objects, (top(*lines),) * window.samples)


def developing(window: SampleWindow) -> Cluster:
    """Make a System pool of one machine, a pool of two on Windows and a pool of one with a T4, an app on each machine.

    Beside 1 CPU and 1 GiB the app on the machine with a T4 asks for it.
    """
    layout = {"dev-system-1": "ui-1", "dev-win-1": "site-1", "dev-win-2": "site-2", "dev-gpu-1": "train-1"}
    system, *windows, gpu = [aks_node(name, name.split("-")[1]) for name in layout]
    for each in windows:
        build = {"kubernetes.io/os": "windows", "node.kubernetes.io/windows-build": "10.0.20348"}
        each["metadata"]["labels"].update(build)
    gpu["metadata"]["labels"][TYPE_LABEL] = LARGE_GPU
    gpu["status"]["capacity"].update({"cpu": "16", "memory": f"{109 * 1024}Mi", "nvidia.com/gpu": "1"})
    gpu["status"]["allocatable"].update({"cpu": "15740m", "memory": f"{109 * 1024 - 2350}Mi", "nvidia.com/gpu": "1"})
    cluster = sites([system, *windows, gpu], layout)
    cluster.objects["pods"][-1]["spec"]["containers"][0]["resources"]["requests"]["nvidia.com/gpu"] = "1"
    objects = {**cluster.objects, "namespaces": [namespace("shop")]}
    return Cluster(objects, tuple(cluster.samples) * window.samples)


def made(window: SampleWindow) -> Dict[str, Cluster]:
    """Make the clusters by name, with what they used over window."""
    clusters = {STEPS: own_steps(window), START: starting(window), DEV: developing(window)}
    for name, cluster in clusters.items():
        for each in cluster.objects["nodes"]:
            each["spec"]["providerID"] = each["spec"]["providerID"].replace(NODE_GROUP, f"{name}-nodes")
    return clusters


def records() -> List[Json]:
    """Make the clusters' records: STEPS has long-term support, and DEV, on the Standard tier, can be stopped."""
    pools = [
        {"name": name, "type": "VirtualMachineScaleSets", "provisioningState": "Succeeded"}
        for name in ("system", "win", "gpu")
    ]
    changes: Dict[str, Json] = {
        STEPS: {"sku": {"name": "Base", "tier": "Premium"}, "supportPlan": "AKSLongTermSupport"},
        START: {},
        DEV: {"sku": {"name": "Base", "tier": "Standard"}, "tags": {"env": "dev"}, "agentPoolProfiles": pools},
    }
    public = {"enablePrivateCluster": False}
    return [
        aks_record(name, apiServerAccessProfile=public, nodeResourceGroup=f"{name}-nodes", **change)
        for name, change in changes.items()
    ]


def reads(clusters: Mapping[str, Cluster]) -> List[Call]:
    """Make the answers about each cluster alone: from its API server, and on its pools' machines, which all joined."""
    found: List[Call] = []
    for name, cluster in clusters.items():
        calls = direct_calls(cluster, kubeconfig=kubeconfig("aks", SUB, GROUP, name))
        found += [credentials(name), *calls, pool_vms(*machines(cluster), group=f"{name}-nodes")]
    return found


def node_groups(clusters: Iterable[str]) -> List[Json]:
    """Make the rows of the resource groups that AKS manages for the clusters, by their names."""
    return [{**NODES, "name": f"{name}-nodes"} for name in clusters]


def set_machines(clusters: Mapping[str, Cluster]) -> List[Json]:
    """Make the rows of the clusters' machines."""
    return [set_machine(each, f"{name}-nodes") for name, cluster in clusters.items() for each in machines(cluster)]


def machines(cluster: Cluster) -> List[str]:
    """Name a cluster's machines."""
    return [each["metadata"]["name"] for each in cluster.objects["nodes"]]
