"""Made-up AKS and EKS clusters for the Kubernetes part, and the answers each read gets for them.

A scenario holds the scopes the part reads, whether the run has --no-invoke, and the answers to its az, aws, kubectl
and kubelogin calls and its price-list fetches. Names, ids and prices are neutral and round, so each figure a golden
holds can be worked out by hand from these answers.
"""

import hashlib
import json
import urllib.parse
from dataclasses import dataclass, replace
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from tests.replay.clusters import (
    AKS,
    SAMPLES,
    Cluster,
    autoscaler,
    claim,
    container,
    cron_job,
    csi_node,
    direct_calls,
    invoke_logs,
    invoke_text,
    job,
    kubectl,
    long_invoke_calls,
    node,
    owned,
    owner,
    pod,
    small_objects,
    status,
    top,
    volume,
)
from tests.replay.disks import AZURE_PRICES, ebs_prices, graph_args, skus, vm_row, vms_read
from tests.replay.disks import volume as ebs_volume
from tests.replay.recording import TEMP, Body, Call, Failure, Fetch
from tests.replay.scenarios import (
    ACCOUNT,
    AZURE_SCOPE,
    EU,
    GROUP,
    REGION,
    SUB,
    US,
    aws_call,
    aws_failure,
    az_call,
    az_failure,
    call,
    cluster_list,
    instance,
    instances_args,
)
from zoorik.cloud.aws import AWS, POOL_TAGS, RUNNING_ONLY, AwsScope
from zoorik.cloud.azure import (
    AZURE,
    CONTAINERS_QUERY,
    POOL_VMS_QUERY,
    RUNNING,
    SET_VM_QUERY,
    SUBSCRIPTIONS_QUERY,
    AzureScope,
)
from zoorik.kubectl.api import PAGE_SIZE
from zoorik.kubectl.objects import AUTOSCALERS, KINDS, OPTIONAL_KINDS, VOLUMES, Json, Kind
from zoorik.kubectl.usage import SampleWindow
from zoorik.pricing.fees import AUTO_MODE_USAGE, DEFENDER, DEFENDER_VCPU
from zoorik.pricing.machines import ON_DEMAND_TERMS, System
from zoorik.pricing.retail import RETAIL_PRICES_URL

# One sample, at the start, so a cluster read directly answers one kubectl top.
WINDOW = SampleWindow(0)
VERSION = "1.30.4"
D4S = "Standard_D4s_v5"
F4S = "Standard_F4s_v2"
TYPE_LABEL = "node.kubernetes.io/instance-type"
# What a node of each EKS machine type reports: its capacity, and what EKS's reservation for the VPC CNI's max pods
# (29 and 58) and the eviction threshold leave allocatable.
EKS_NODES = {
    "m6i.large": (
        {"cpu": "2", "memory": "7910580Ki", "pods": "29"},
        {"cpu": "1930m", "memory": "7220404Ki", "pods": "29"},
    ),
    "m6i.xlarge": (
        {"cpu": "4", "memory": "15821160Ki", "pods": "58"},
        {"cpu": "3920m", "memory": "14804328Ki", "pods": "58"},
    ),
    "g5.2xlarge": (
        {"cpu": "8", "memory": f"{31 * 1024}Mi", "pods": "58", "nvidia.com/gpu": "1"},
        {"cpu": "7910m", "memory": f"{31 * 1024 - 993}Mi", "pods": "58", "nvidia.com/gpu": "1"},
    ),
}
EKS_KUBELET = "v1.30.4-eks-a737599"
EKS_ZONES = ("eu-west-1a", "eu-west-1b", "eu-west-1c")
PRIVATE = {"enablePrivateCluster": True}
RANGES = {"enablePrivateCluster": False, "authorizedIpRanges": ["203.0.113.0/24"]}
REFUSED_AZURE = (
    "ERROR: (AuthorizationFailed) The client does not have authorization to perform action "
    "'Microsoft.ContainerService/managedClusters/read'.\n"
)
NOT_REGISTERED = 'ERROR: Not Found({"error":{"code":"Subscription Not Registered"}})\n'
REFUSED_AWS = "An error occurred (AccessDeniedException) when calling the operation: User is not authorized.\n"
REFUSED_AUTOSCALERS = (
    'Error from server (Forbidden): horizontalpodautoscalers.autoscaling is forbidden: User "someone" cannot list '
    'resource "horizontalpodautoscalers" in API group "autoscaling" at the cluster scope\n'
)
REFUSED_CRON_JOBS = (
    'Error from server (Forbidden): cronjobs.batch is forbidden: User "someone" cannot list resource "cronjobs" in API '
    'group "batch" at the cluster scope\n'
)
REFUSED_VOLUMES = (
    'Error from server (Forbidden): persistentvolumes is forbidden: User "someone" cannot list resource '
    '"persistentvolumes" in API group "" at the cluster scope\n'
)
TIMED_OUT = "Unable to connect to the server: dial tcp 192.0.2.10:443: i/o timeout\n"


@dataclass(frozen=True)
class KubernetesScenario:
    """A made-up estate: the scopes the Kubernetes part reads, --no-invoke, and the answers to its calls and fetches."""

    name: str
    azure: Optional[AzureScope]
    aws: Optional[AwsScope]
    no_invoke: bool
    calls: Sequence[Call]
    fetches: Sequence[Fetch]


def kubeconfig(*identity: str) -> str:
    """Give the kubeconfig the run writes for a cluster in its temporary folder, named from the cluster's identity."""
    digest = hashlib.sha256("\n".join(identity).encode("utf-8")).hexdigest()[:16]
    return f"{TEMP}/kube/{digest}.yaml"


def not_installed(argv: Sequence[str]) -> Call:
    """Make a call whose program is not installed."""
    return Call(json.dumps(list(argv)), list(argv), Failure("ToolNotInstalled", f"{argv[0]} is not installed"), {}, 0.0)


# ---------------------------------------------------------------- AKS answers

# The resource group a cluster's machines are in.
NODE_GROUP = f"{GROUP}-nodes"


def aks_record(name: str, **changes: object) -> Json:
    """Make a running cluster's record as az aks list gives it, with changes; its pools come from its machines.

    It is on the Free tier, and no change is running on it.
    """
    record: Json = {
        "name": name,
        "resourceGroup": GROUP,
        "location": REGION,
        "powerState": {"code": "Running"},
        "kubernetesVersion": VERSION,
        "provisioningState": "Succeeded",
        "nodeResourceGroup": NODE_GROUP,
        "sku": {"name": "Base", "tier": "Free"},
        "supportPlan": "KubernetesOfficial",
    }
    record.update(changes)
    return record


def aks_list(*records: Json) -> Call:
    """Make the subscription's cluster list."""
    return az_call(["aks", "list", "--subscription", SUB], list(records))


def credentials(name: str, group: str = GROUP) -> Call:
    """Make az aks get-credentials writing a cluster's kubeconfig in the run's temporary folder."""
    path = kubeconfig("aks", SUB, group, name)
    args = ["aks", "get-credentials", "--subscription", SUB, f"--resource-group={group}", "--name", name]
    return call(["az", *args, "--file", path, "--overwrite-existing", *AZURE.output])


def machine_item(sku: str, product: str, meter: str, price: float) -> Json:
    """Make one retail price of a machine type in the region, per hour."""
    return {
        "armSkuName": sku,
        "productName": product,
        "meterName": meter,
        "unitOfMeasure": "1 Hour",
        "unitPrice": price,
        "tierMinimumUnits": 0.0,
    }


def for_a_year(sku: str, hourly: float) -> Json:
    """Make a reservation of a machine type for a year, at a price an hour."""
    return {**machine_item(sku, "Virtual Machines", sku, hourly * 8760), "reservationTerm": "1 Year"}


def retail_prices(terms: str, *items: Json, region: str = REGION) -> Fetch:
    """Make the fetch of a region's retail prices that terms name, whose list holds items."""
    query = f"armRegionName eq '{region}' and {terms}"
    url = RETAIL_PRICES_URL + "?" + urllib.parse.urlencode({"$filter": query})
    return Fetch(url, Body({"Items": list(items), "NextPageLink": None}))


def machine_prices(*items: Json) -> Fetch:
    """Make the fetch of the region's machine prices, whose list holds items."""
    terms = (
        "serviceName eq 'Virtual Machines' and "
        "(priceType eq 'Consumption' or (priceType eq 'Reservation' and reservationTerm eq '1 Year'))"
    )
    return retail_prices(terms, *items)


# A D4s v5 machine costs $0.20 an hour, $0.04 on spot, or $0.13 for a year; an F4s v2 $0.17, $0.05 or $0.11.
D4S_ITEMS = (
    machine_item(D4S, "Virtual Machines Dsv5 Series", "D4s v5", 0.2),
    machine_item(D4S, "Virtual Machines Dsv5 Series", "D4s v5 Spot", 0.04),
    for_a_year(D4S, 0.13),
)
F4S_ITEMS = (
    machine_item(F4S, "Virtual Machines FSv2 Series", "F4s v2", 0.17),
    machine_item(F4S, "Virtual Machines FSv2 Series", "F4s v2 Spot", 0.05),
    for_a_year(F4S, 0.11),
)
MACHINE_PRICES = machine_prices(*D4S_ITEMS)
CANDIDATE_PRICES = machine_prices(*D4S_ITEMS, *F4S_ITEMS)


def fee_item(service: str, product: str, meter: str, price: float) -> Json:
    """Make one retail price of what a service charges for an hour."""
    sold = {"serviceName": service, "skuName": "Standard", "type": "Consumption"}
    return {**machine_item("", product, meter, price), **sold}


# A cluster on the Standard tier costs $0.10 an hour, and one with long-term support $0.60.
CLUSTER_FEES = retail_prices(
    "serviceName eq 'Azure Kubernetes Service' and priceType eq 'Consumption'",
    fee_item("Azure Kubernetes Service", "Azure Kubernetes Service", "Standard Uptime SLA", 0.1),
    fee_item("Azure Kubernetes Service", "Azure Kubernetes Service", "Standard Long Term Support", 0.6),
)
# The prices of a cluster whose machines have Premium SSDs: a P10 costs $20 a month.
D4S_PRICES = (MACHINE_PRICES, AZURE_PRICES)


def set_machine(name: str, group: str = NODE_GROUP) -> Json:
    """Make a scale set's machine's row: its own disk is a P10, which goes when the machine goes."""
    own = {"diskSizeGB": 128, "managedDisk": {"storageAccountType": "Premium_LRS"}}
    return vm_row(name, [], id=set_machine_id(name, group), resourceGroup=group, osDisk=own)


def set_machine_id(name: str, group: str) -> str:
    """Make the id of a cluster's machine, in its node resource group."""
    sets = f"/subscriptions/{SUB}/resourceGroups/{group}/providers/Microsoft.Compute/virtualMachineScaleSets"
    return f"{sets}/pool-system/virtualMachines/{name}"


def containers(*others: Json) -> List[Call]:
    """Make Resource Graph's answers on what holds clusters: the subscription, its group and others, with no tags."""
    subscription = f"/subscriptions/{SUB}"
    held = {"subscriptionId": SUB, "tags": None, "offer": ""}
    kind = "microsoft.resources/subscriptions"
    rows = [
        {**held, "id": subscription, "type": kind, "name": "subscription-one", "offer": "PayAsYouGo_2014-09-01"},
        {**held, "id": f"{subscription}/resourceGroups/{GROUP}", "type": f"{kind}/resourcegroups", "name": GROUP},
    ]
    return [
        az_call(graph_args(SUBSCRIPTIONS_QUERY), {"data": [{"subscriptionId": SUB}]}),
        az_call(graph_args(CONTAINERS_QUERY), {"data": [*rows, *others]}),
    ]


def machines_read(names: Sequence[str]) -> List[Call]:
    """Make Resource Graph's answers on the subscription's machines, called names: each is a scale set's, with a P10."""
    return [
        vms_read([]),
        az_call(graph_args(SET_VM_QUERY), {"data": [set_machine(name) for name in names]}),
    ]


def pool_vm(name: str, group: str = NODE_GROUP) -> Json:
    """Make a D4s v5 of a cluster's system pool as Resource Graph gives it: created two days before the run, it runs."""
    return {
        "id": set_machine_id(name, group),
        "size": D4S,
        "power": RUNNING,
        "state": "Succeeded",
        "created": "2026-01-03T09:30:00.1234567+00:00",
        "priority": "",
        "pool": "system",
        "nodePool": "",
    }


def pool_vms(*names: str, group: str = NODE_GROUP) -> Call:
    """Make Resource Graph's answer on the machines of a cluster's pools, called names, in its node resource group."""
    query = POOL_VMS_QUERY.format(group=json.dumps(group))
    return az_call(graph_args(query), {"data": [pool_vm(name, group) for name in names]})


MACHINES_REFUSED = az_failure(graph_args(SET_VM_QUERY), REFUSED_AZURE)
PLAN_URL = f"/subscriptions/{SUB}/providers/Microsoft.Security/pricings/Containers?api-version=2024-01-01"
PLAN_ARGS = ["rest", "--method", "get", "--url", PLAN_URL]
# The subscription's plan of Defender for Containers: never turned on, on with its trial over, and refused.
PLAN_OFF = az_failure(PLAN_ARGS, NOT_REGISTERED)
PLAN_ON = az_call(PLAN_ARGS, {"properties": {"pricingTier": "Standard", "freeTrialRemainingTime": "PT0S"}})
PLAN_REFUSED = az_failure(PLAN_ARGS, REFUSED_AZURE)
# Defender for Containers charges $0.0125 an hour for a vCPU.
DEFENDER_PRICES = retail_prices(
    f"productName eq '{DEFENDER}' and meterName eq '{DEFENDER_VCPU}' and priceType eq 'Consumption'",
    {
        "serviceName": "Microsoft Defender for Cloud",
        "productName": DEFENDER,
        "meterName": DEFENDER_VCPU,
        "skuName": "Standard vCore",
        "type": "Consumption",
        "unitOfMeasure": "1/Hour",
        "unitPrice": 0.0125,
    },
)


def vm_type(
    name: str,
    family: str,
    capabilities: Mapping[str, str],
    zones: Sequence[str] = ("1", "2", "3"),
    restrictions: Sequence[Json] = (),
) -> Json:
    """Make a VM size's Compute SKU item: its family and capabilities, its zones, and its restrictions."""
    return {
        "resourceType": "virtualMachines",
        "name": name,
        "tier": "Standard",
        "family": family,
        "locations": [REGION],
        "locationInfo": [{"location": REGION, "zones": list(zones), "zoneDetails": []}],
        "capabilities": [{"name": key, "value": value} for key, value in capabilities.items()],
        "restrictions": list(restrictions),
    }


def sized(vcpus: int, memory_gb: int, architecture: str = "x64") -> Dict[str, str]:
    """Give a VM size's capabilities: vCPUs, memory, architecture, what its disks and network may do, and its security.

    An ARM vCPU is a whole core.
    """
    return {
        "vCPUs": str(vcpus),
        "vCPUsAvailable": str(vcpus),
        "vCPUsPerCore": "1" if architecture == "Arm64" else "2",
        "MemoryGB": str(memory_gb),
        "CpuArchitectureType": architecture,
        "PremiumIO": "True",
        "EncryptionAtHostSupported": "True",
        "MaxDataDiskCount": "8",
        "UncachedDiskIOPS": str(1600 * vcpus),
        "UncachedDiskBytesPerSecond": str(36_250_000 * vcpus),
        "MaxNetworkInterfaces": "2",
        "HyperVGenerations": "V1,V2",
        "DiskControllerTypes": "SCSI",
    }


NOT_FOR_SUBSCRIPTION = {
    "type": "Location",
    "values": [REGION],
    "restrictionInfo": {"locations": [REGION]},
    "reasonCode": "NotAvailableForSubscription",
}
# The region's VM sizes. Step 4 may move machines to D4s v5 or F4s v2. The others are left out: B4ms bursts, D4ps v5 is
# Arm64, NC4as T4 v3 has a GPU, A1 v2 is below AKS's minimum, E4s v5 is not offered in zone 1, the subscription may not
# use D4as v5, and E8s v5's memory and the SKU without a name can't be read.
VM_TYPES = (
    vm_type(D4S, "standardDSv5Family", sized(4, 16)),
    vm_type(F4S, "standardFSv2Family", sized(4, 8)),
    vm_type("Standard_B4ms", "standardBSFamily", sized(4, 16)),
    vm_type("Standard_D4ps_v5", "standardDPSv5Family", sized(4, 16, "Arm64")),
    vm_type("Standard_NC4as_T4_v3", "standardNCASv3_T4Family", sized(4, 28)),
    vm_type("Standard_A1_v2", "standardAv2Family", {**sized(1, 2), "PremiumIO": "False", "MaxDataDiskCount": "2"}),
    vm_type("Standard_E4s_v5", "standardESv5Family", sized(4, 32), zones=("2", "3")),
    vm_type("Standard_D4as_v5", "standardDASv5Family", sized(4, 16), restrictions=[NOT_FOR_SUBSCRIPTION]),
    vm_type("Standard_E8s_v5", "standardESv5Family", {**sized(8, 64), "MemoryGB": "n/a"}),
    {**vm_type("", "standardDSv5Family", sized(8, 32)), "name": None},
)
# Two VM sizes with a T4 each, with their vCPUs and GB.
GPU_SIZES = (("Standard_NC16as_T4_v3", (16, 110)), ("Standard_NC4as_T4_v3", (4, 28)))


def aks_node(name: str, pool: str = "system", taints: Sequence[Json] = ()) -> Json:
    """Make a D4s v5 node of an agent pool in zone 1, with what AKS's reservation for 110 pods leaves allocatable.

    A node of any pool but system is in User mode.
    """
    record = node(name, "westeurope-1")
    labels = record["metadata"]["labels"]
    labels["kubernetes.azure.com/agentpool"] = pool
    labels["kubernetes.azure.com/mode"] = "system" if pool == "system" else "user"
    record["status"]["allocatable"]["memory"] = "13986964Ki"
    if taints:
        record["spec"]["taints"] = list(taints)
    return record


def worked_figure(window: SampleWindow = WINDOW) -> Cluster:
    """Make five machines; A's eight pods ask 1160m and 1812 MiB each, B's four 1160m and 4372 MiB; all peak at 700m.

    Today three pods fit a machine: A1-A3, A4-A6, A7 A8 B1, B2 B3, and B4. Each pod's peak memory is 1000 MiB, in each
    of the window's samples.
    """
    layout = {
        "node-1": ["a-1", "a-2", "a-3"],
        "node-2": ["a-4", "a-5", "a-6"],
        "node-3": ["a-7", "a-8", "b-1"],
        "node-4": ["b-2", "b-3"],
        "node-5": ["b-4"],
    }
    replica_sets = {"a": "a-5d8f9c7b6", "b": "b-7c6d5e4f3"}
    memory = {"a": "1812Mi", "b": "4372Mi"}
    pods = [
        pod(
            "shop",
            name,
            machine,
            [container("app", {"cpu": "1160m", "memory": memory[name[0]]})],
            labels={"app": name[0]},
            owners=[owner("ReplicaSet", replica_sets[name[0]])],
        )
        for machine, names in layout.items()
        for name in names
    ]
    objects: Dict[str, List[Json]] = {
        "nodes": [aks_node(machine) for machine in layout],
        "pods": pods,
        "replicasets": [owned("shop", name, [owner("Deployment", app)]) for app, name in replica_sets.items()],
        "jobs": [],
        "persistentvolumeclaims": [],
        "persistentvolumes": [],
        "csinodes": [],
        "limitranges": [],
        "horizontalpodautoscalers": [],
        "cronjobs": [],
        "namespaces": [],
    }
    sample = top(*(f"shop  {name}  app  700m  1000Mi" for names in layout.values() for name in names))
    return Cluster(objects, (sample,) * window.samples)


def quiet_hours() -> Cluster:
    """Make a System pool of one machine that only critical add-ons tolerate, and a pool apps of six holding three apps.

    web, api and cart each run 4 copies, two to a machine, that ask 1500m and 2 GiB and peak at 900m and 1000 MiB.
    api has an autoscaler that a person made, whose minimum is 4.
    """
    scaled = autoscaler("shop", "api")
    scaled["spec"]["minReplicas"] = 4
    critical = [{"key": "CriticalAddonsOnly", "value": "true", "effect": "NoSchedule"}]
    machines = [f"apps-{number}" for number in range(1, 7)]
    replica_sets = {"web": "web-7b9c8d6f5", "api": "api-6c8d7e5f4", "cart": "cart-5d7e6f4a3"}
    copies = [(app, f"{app}-{number}") for app in replica_sets for number in range(1, 5)]
    pods = [
        pod(
            "shop",
            name,
            machines[index // 2],
            [container("app", {"cpu": "1500m", "memory": "2Gi"})],
            labels={"app": app},
            owners=[owner("ReplicaSet", replica_sets[app])],
        )
        for index, (app, name) in enumerate(copies)
    ]
    objects: Dict[str, List[Json]] = {
        "nodes": [aks_node("system-1", taints=critical), *(aks_node(machine, "apps") for machine in machines)],
        "pods": pods,
        "replicasets": [owned("shop", name, [owner("Deployment", app)]) for app, name in replica_sets.items()],
        "jobs": [],
        "persistentvolumeclaims": [],
        "persistentvolumes": [],
        "csinodes": [],
        "limitranges": [],
        "horizontalpodautoscalers": [scaled],
        "cronjobs": [],
        "namespaces": [],
    }
    return Cluster(objects, (top(*(f"shop  {name}  app  900m  1000Mi" for _, name in copies)),))


def own_steps(window: SampleWindow = WINDOW) -> Cluster:
    """Make a System pool of one machine that only critical add-ons tolerate, and a pool apps of nine, a pod on each.

    Each pod asks 3000m and 2 GiB and peaks at 2700m and 1000 MiB, in each of the window's samples. Both of old's have
    crashed for three hours, 40 times each. report's is a CronJob's that runs at 9:00 each day, for an hour yesterday
    and for 50 minutes the day before. api runs 5, and its autoscaler, which Helm installed, has a minimum of 5. web is
    1.
    """
    scaled = autoscaler("shop", "api", labels={"app.kubernetes.io/managed-by": "Helm"})
    scaled["spec"]["minReplicas"] = 5
    critical = [{"key": "CriticalAddonsOnly", "value": "true", "effect": "NoSchedule"}]
    copies = {"old": 2, "report": 1, "api": 5, "web": 1}
    names = [(app, f"{app}-{number}") for app in copies for number in range(1, copies[app] + 1)]
    doing: Dict[str, Dict[str, Json]] = {
        "old": {"started": "2026-01-05T06:30:00Z", "statuses": [status("app", "CrashLoopBackOff", 40)]},
        "report": {"started": "2026-01-05T09:00:00Z"},
    }
    controllers = {app: owner("ReplicaSet", f"{app}-7b9c8d6f5") for app in copies}
    controllers["report"] = owner("Job", "report-3")
    pods = [
        pod(
            "shop",
            name,
            f"apps-{number}",
            [container("app", {"cpu": "3", "memory": "2Gi"})],
            labels={"app": app},
            owners=[controllers[app]],
            **doing.get(app, {}),
        )
        for number, (app, name) in enumerate(names, 1)
    ]
    objects: Dict[str, List[Json]] = {
        "nodes": [aks_node("system-1", taints=critical), *(aks_node(f"apps-{n}", "apps") for n in range(1, 10))],
        "pods": pods,
        "replicasets": [
            owned("shop", controllers[app]["name"], [owner("Deployment", app)]) for app in ("old", "api", "web")
        ],
        "jobs": [
            job("shop", "report-1", "report", "2026-01-03T09:00:00Z", "2026-01-03T09:50:00Z"),
            job("shop", "report-2", "report", "2026-01-04T09:00:00Z", "2026-01-04T10:00:00Z"),
            job("shop", "report-3", "report", "2026-01-05T09:00:00Z"),
        ],
        "persistentvolumeclaims": [],
        "persistentvolumes": [],
        "csinodes": [],
        "limitranges": [],
        "horizontalpodautoscalers": [scaled],
        "cronjobs": [cron_job("shop", "report", "0 9 * * *")],
        "namespaces": [],
    }
    sample = top(*(f"shop  {name}  app  2700m  1000Mi" for _, name in names))
    return Cluster(objects, (sample,) * window.samples)


def sites(nodes: Sequence[Json], pods: Mapping[str, str]) -> Cluster:
    """Make a cluster of nodes, with a StatefulSet's pod on each, which asks 1 CPU and 1 GiB and peaks at 900m and MiB.

    pods names each node's, whose StatefulSet is called as it is, without its number.
    """
    made = [
        app_pod("shop", name, machine, ("1", "1Gi"), ("StatefulSet", name[: name.index("-")]))
        for machine, name in pods.items()
    ]
    objects: Dict[str, List[Json]] = {
        "nodes": list(nodes),
        "pods": made,
        "replicasets": [],
        "jobs": [],
        "persistentvolumeclaims": [],
        "persistentvolumes": [],
        "csinodes": [],
        "limitranges": [],
        "horizontalpodautoscalers": [],
        "cronjobs": [],
        "namespaces": [],
    }
    return Cluster(objects, (top(*(f"shop  {name}  app  900m  900Mi" for name in pods.values())),))


def with_disks() -> Cluster:
    """Make a System pool of four machines, with a db pod that has a disk on two of them and a web pod on the others.

    Each pod asks 1000m and 1 GiB and peaks at 700m and 700 MiB. A machine's disk driver takes eight disks.
    """
    replica_set = "web-5d8f9c7b6"
    owners = {"db": owner("StatefulSet", "db"), "web": owner("ReplicaSet", replica_set)}
    layout = {"node-1": "db-0", "node-2": "db-1", "node-3": "web-0", "node-4": "web-1"}
    pods = []
    for machine, name in layout.items():
        app = name.split("-")[0]
        disk = {"name": "data", "persistentVolumeClaim": {"claimName": f"data-{name}"}}
        pods.append(
            pod(
                "shop",
                name,
                machine,
                [container("app", {"cpu": "1", "memory": "1Gi"})],
                owners=[owners[app]],
                spec={"volumes": [disk]} if app == "db" else {},
            )
        )
    disks = [name for name in layout.values() if name.startswith("db")]
    source = {"csi": {"driver": "disk.csi.azure.com", "volumeHandle": "disk"}}
    drivers = [{"name": "disk.csi.azure.com", "nodeID": "node", "allocatable": {"count": 8}}]
    objects: Dict[str, List[Json]] = {
        "nodes": [aks_node(machine) for machine in layout],
        "pods": pods,
        "replicasets": [owned("shop", replica_set, [owner("Deployment", "web")])],
        "jobs": [],
        "persistentvolumeclaims": [claim("shop", f"data-{name}", f"pv-{name}") for name in disks],
        "persistentvolumes": [volume(f"pv-{name}", source) for name in disks],
        "csinodes": [csi_node(machine, drivers) for machine in layout],
        "limitranges": [],
        "horizontalpodautoscalers": [],
        "cronjobs": [],
        "namespaces": [],
    }
    return Cluster(objects, (top(*(f"shop  {name}  app  700m  700Mi" for name in layout.values())),))


def azure_scenario(name: str, calls: Sequence[Call], fetches: Sequence[Fetch] = ()) -> KubernetesScenario:
    """Make an Azure scenario run without --no-invoke."""
    return KubernetesScenario(name, AZURE_SCOPE, None, False, calls, fetches)


def invoked(scenario: str, name: str, access: Mapping[str, object], sku: str, **changes: object) -> KubernetesScenario:
    """Make a scenario whose one cluster of a SKU, with access settings that need command invoke, is read through it.

    It is on the Standard tier, and its record has changes. The read takes longer than az waits for it, as it does over
    the default window. The cluster's nodes run 1.30.4 but show the allocatable memory of AKS's reservation before 1.29,
    so step 4 goes by what they show. Resource Graph has node-one's disk and not node-two's.
    """
    logs = invoke_logs(invoke_text(Cluster(small_objects(), SAMPLES[:1])))
    calls = [
        aks_list(aks_record(name, apiServerAccessProfile=access, sku={"name": sku, "tier": "Standard"}, **changes)),
        *containers(),
        *long_invoke_calls(WINDOW, logs, replace(AKS, name=name)),
        pool_vms(),
        skus(*VM_TYPES),
        *machines_read(["node-one"]),
        PLAN_OFF,
    ]
    return azure_scenario(scenario, calls, (CANDIDATE_PRICES, AZURE_PRICES, CLUSTER_FEES))


# ---------------------------------------------------------------- AKS scenarios


def aks_public(window: SampleWindow = WINDOW, others: Sequence[Json] = ()) -> KubernetesScenario:
    """Read a public cluster with kubectl over window: the worked figure, $830 a month to $498, $432, $288, then $244.

    Each machine has a P10, so a D4s v5 is 146 + 20 = $166 and an F4s v2 124.10 + 20 = $144.10. Each pod asks 770m and
    1100 MiB after step 1, so five fit a machine and the twelve need three; the System pool keeps three of its five
    machines. A frees 3120m and 5696 MiB and B 1560m and 13088 MiB, so A's share of the $332 is $161 and B's $171. Step
    3 saves nothing more. Step 4: an F4s v2 gives pods 3860m and 5857 MiB, so five fit one and the twelve need three F4s
    v2: $432, a saving of $66. Step 7: at quiet times A and B run 2 copies each, and the four fit one F4s v2: (0.5 x 3 +
    0.5 x 1) x 144.10 is $288, a saving of $144. Step 8 saves nothing, as no app has an autoscaler. Step 10: one of
    the three moves to spot, 730 x 0.05 + 20 = $56.50, but not the one that runs at quiet times, since the System pool
    keeps a regular machine. So 0.5 x 56.50 is $28, and 144.10 + 0.5 x 144.10 $216: $244, a saving of $44. A sixth
    machine never joined: 730 x 0.20 = $146 a month. The subscription's other clusters are others.
    """
    name = "cluster-public"
    record = aks_record(name, apiServerAccessProfile={"enablePrivateCluster": False})
    reads = direct_calls(worked_figure(window), kubeconfig=kubeconfig("aks", SUB, GROUP, name))
    machines = [f"node-{number}" for number in range(1, 7)]
    calls = [
        aks_list(record, *others),
        *containers(),
        credentials(name),
        *reads,
        pool_vms(*machines),
        skus(*VM_TYPES),
        *machines_read(machines),
        PLAN_OFF,
    ]
    return azure_scenario("aks-public", calls, (CANDIDATE_PRICES, AZURE_PRICES))


def d4s_reads(name: str, cluster: Cluster, refused: Optional[Tuple[Kind, str]]) -> List[Call]:
    """Make the answers for reading a public cluster called name, with one kind's list refused when refused names it.

    The region offers D4s v5 alone, so step 4 has no cheaper type to count. Each machine has a P10, and no plan of
    Defender for Containers was ever on.
    """
    record = aks_record(name, apiServerAccessProfile={"enablePrivateCluster": False})
    path = kubeconfig("aks", SUB, GROUP, name)
    reads = direct_calls(cluster, kubeconfig=path)
    if refused is not None:
        kind, error = refused
        listing = kubectl("get", "--raw", f"{kind.path}?limit={PAGE_SIZE}", kubeconfig=path)
        refusal = call(listing, exit_code=1, stderr=error)
        reads = [refusal if each.argv == listing else each for each in reads]
    machines = [machine["metadata"]["name"] for machine in cluster.objects["nodes"]]
    read = [*containers(), credentials(name), *reads, pool_vms(*machines), skus(VM_TYPES[0]), *machines_read(machines)]
    return [aks_list(record), *read, PLAN_OFF]


def with_answers(calls: Sequence[Call], *answers: Call) -> List[Call]:
    """Give calls with each of answers in place of the same call's own."""
    given = {each.key: each for each in answers}
    return [given.get(each.key, each) for each in calls]


def aks_quiet_hours() -> KubernetesScenario:
    """Read the quiet-hours cluster with kubectl: $1,162 a month to $830, $664, $581, $498, then $381.

    A machine is 146 + 20 = $166 with its P10. After step 1 each pod asks 990m and 1100 MiB, so three fit a machine and
    the twelve need four of apps' six, a saving of $332. In one big pool the System machine, whose taint is its pool's,
    takes three, so apps needs three machines: a saving of $166. At quiet times web and cart run 2 copies each; api
    keeps its autoscaler's 4. The eight fit the System machine and two more: (0.5 x 3 + 0.5 x 2) x 166 is $415 for apps,
    a saving of $83. With api's minimum at 2 then too, the six fit the System machine and one more: (0.5 x 3 + 0.5 x 1)
    x 166 is $332, a saving of $83. One of the four machines moves to spot, that one, which runs all week: 730 x 0.04 +
    20 = 49.20, $49, beside 0.5 x 2 x 166 = $166 for apps' other two, a saving of $117. The System machine stays
    regular, at $166.
    """
    return azure_scenario("aks-quiet-hours", d4s_reads("cluster-quiet", quiet_hours(), None), D4S_PRICES)


def aks_quiet_hours_not_counted() -> KubernetesScenario:
    """Read the quiet-hours cluster with its autoscalers, disks and plan refused and no spot price: $1,022 to $584.

    Without its autoscalers no app is counted at fewer copies, and without a spot price none of its four machines moves
    to spot. A machine counts at its price, $146, without its disk and without what Defender for Containers may charge.
    The cluster names each reason.
    """
    calls = d4s_reads("cluster-quiet", quiet_hours(), (AUTOSCALERS, REFUSED_AUTOSCALERS))
    prices = (machine_prices(D4S_ITEMS[0]), AZURE_PRICES)
    return azure_scenario("aks-quiet-hours-not-counted", with_answers(calls, MACHINES_REFUSED, PLAN_REFUSED), prices)


def aks_own_steps() -> KubernetesScenario:
    """Read the cluster with the customer's own steps with kubectl: $1,660 a month to $1,494, then $1,260.

    A machine is 146 + 20 = $166 with its P10. After step 1 each pod asks 2970m and 1100 MiB, so one fits a machine. In
    one big pool the System machine, whose taint is its pool's, takes one of the nine, so apps needs eight machines: a
    saving of $166. Two of the nine move to spot, at 730 x 0.04 + 20 = 49.20 each: 98 + 7 x 166 is $1,260. Without old's
    two pods the cluster has seven machines, two of them on spot: 98 + 5 x 166 is $928, so the customer saves $332.
    report's machine runs for 7 x 2 of the week's 168 hours, at 166 / 12 = $14. The other six pods need six machines,
    two of them on spot: 14 + 98 + 4 x 166 is $776, so the customer saves $152. With api's minimum at 2, three pods run
    on three machines for 84 hours: 166 for the System machine, 98, 14 and 3 x 83 is $527, so the customer saves $249.
    """
    return azure_scenario("aks-own-steps", d4s_reads("cluster-steps", own_steps(), None), D4S_PRICES)


def aks_volumes_not_read() -> KubernetesScenario:
    """Read the cluster with disks with its volumes refused: $810 a month to $405, and the cluster names the reason.

    Defender for Containers charges for each vCPU: 730 x 4 x 0.0125 = $36.50 a machine, so one is 146 + 20 + 36.50 =
    $202.50 with its P10. After step 1 each pod asks 770m and 770 MiB, so five fit a machine. The two db pods stay on
    theirs, since their disks aren't known, and the web pods join them. With the volumes read, one machine would hold
    all four.
    """
    calls = with_answers(d4s_reads("cluster-disks", with_disks(), (VOLUMES, REFUSED_VOLUMES)), PLAN_ON)
    return azure_scenario("aks-volumes-not-read", calls, (*D4S_PRICES, DEFENDER_PRICES))


def no_apps() -> Cluster:
    """Make a machine of the System pool and one of a pool apps, which run only the platform's pods."""
    replica_set = "coredns-6f7d8c9b5"
    requests = container("app", {"cpu": "100m", "memory": "70Mi"})
    platform = {
        "coredns-1": ("node-1", owner("ReplicaSet", replica_set)),
        "kube-proxy-1": ("node-1", owner("DaemonSet", "kube-proxy")),
        "kube-proxy-2": ("node-2", owner("DaemonSet", "kube-proxy")),
    }
    objects: Dict[str, List[Json]] = {
        **{kind.name: [] for kind in (*KINDS, *OPTIONAL_KINDS)},
        "nodes": [aks_node("node-1"), aks_node("node-2", "apps")],
        "pods": [
            pod("kube-system", name, machine, [requests], owners=[each]) for name, (machine, each) in platform.items()
        ],
        "replicasets": [owned("kube-system", replica_set, [owner("Deployment", "coredns")])],
    }
    return Cluster(objects, (top(*(f"kube-system  {name}  app  10m  20Mi" for name in platform)),))


def aks_no_apps() -> KubernetesScenario:
    """Read a cluster with no apps, of two machines with a P10 each, on the Standard tier: $332 a month to $166.

    The steps drop the machine of apps. The System pool is on reserved capacity, which is charged for without it too: of
    the $166 they leave, the cluster counts with its disk's 20, and with its fee: 20 + 73 = $93. Its tags say it is
    non-production, but a cluster that nobody uses isn't counted on the Free tier too.
    """
    name = "cluster-idle"
    group = "/subscriptions/sub-one/resourceGroups/group-one/providers/Microsoft.Compute/capacityReservationGroups/one"
    pools = [{"name": "system", "provisioningState": "Succeeded", "capacityReservationGroupId": group}]
    tags = {"env": "dev"}
    record = aks_record(name, sku={"name": "Base", "tier": "Standard"}, tags=tags, agentPoolProfiles=pools)
    calls = with_answers(d4s_reads(name, no_apps(), None), aks_list(record))
    return azure_scenario("aks-no-apps", calls, (*D4S_PRICES, CLUSTER_FEES))


def aks_windows(licence: str, hourly: Optional[float]) -> KubernetesScenario:
    """Read a cluster with a Windows licence: a System pool of one Linux machine, and a pool win of three Windows ones.

    A D4s v5 with Windows costs hourly, or has no list price.
    """
    name = "cluster-win"
    machines = {"system-1": "web-1", "win-1": "site-1", "win-2": "site-2", "win-3": "site-3"}
    nodes = [aks_node(machine, machine[: machine.index("-")]) for machine in machines]
    for each in nodes[1:]:
        build = {"kubernetes.io/os": "windows", "node.kubernetes.io/windows-build": "10.0.20348"}
        each["metadata"]["labels"].update(build)
    calls = d4s_reads(name, sites(nodes, machines), None)
    public = {"enablePrivateCluster": False}
    record = aks_record(name, apiServerAccessProfile=public, windowsProfile={"licenseType": licence})
    windows = "Virtual Machines Dsv5 Series Windows"
    items = [] if hourly is None else [machine_item(D4S, windows, "D4s v5", hourly)]
    prices = (machine_prices(*D4S_ITEMS, *items), AZURE_PRICES)
    return azure_scenario("aks-windows", with_answers(calls, aks_list(record)), prices)


def aks_gpu() -> KubernetesScenario:
    """Read a cluster with a System pool of one D4s v5 and a pool gpu of two NC16as T4 v3, with an app on each machine.

    Beside 1 CPU and 1 GiB the apps of the pool gpu ask for a GPU. The region also has the NC4as T4 v3, with the same.
    """
    name, large, small = "cluster-gpu", "Standard_NC16as_T4_v3", "Standard_NC4as_T4_v3"
    machines = {"system-1": "web-1", "gpu-1": "train-1", "gpu-2": "train-2"}
    nodes = [aks_node(machine, machine[: machine.index("-")]) for machine in machines]
    cluster = sites(nodes, machines)
    for record, app in zip(nodes[1:], cluster.objects["pods"][1:]):
        record["metadata"]["labels"][TYPE_LABEL] = large
        record["status"]["capacity"].update({"cpu": "16", "memory": f"{109 * 1024}Mi", "nvidia.com/gpu": "1"})
        record["status"]["allocatable"].update(
            {"cpu": "15740m", "memory": f"{109 * 1024 - 2350}Mi", "nvidia.com/gpu": "1"}
        )
        app["spec"]["containers"][0]["resources"]["requests"]["nvidia.com/gpu"] = "1"
    sizes = [vm_type(each, "Standard NCASv3_T4 Family", {**sized(*size), "GPUs": "1"}) for each, size in GPU_SIZES]
    prices = [
        machine_item(each, "Virtual Machines NCasT4 v3 Series", meter, hourly)
        for each, meter, hourly in ((large, "NC16asT4 v3", 1.505), (small, "NC4as T4 v3", 0.658))
    ]
    calls = with_answers(d4s_reads(name, cluster, None), skus(VM_TYPES[0], *sizes))
    return azure_scenario("aks-gpu", calls, (machine_prices(*D4S_ITEMS, *prices), AZURE_PRICES))


def aks_arm(version: str) -> KubernetesScenario:
    """Read the cluster with the customer's own steps, on a Kubernetes version with Defender for Containers's sensor.

    The region also has the D4ps v5, at $0.15 an hour, or $0.03 on spot.
    """
    name, arm = "cluster-steps", "Standard_D4ps_v5"
    calls = d4s_reads(name, own_steps(), None)
    sensor = {"defender": {"securityMonitoring": {"enabled": True}}}
    public = {"enablePrivateCluster": False}
    record = aks_record(name, apiServerAccessProfile=public, currentKubernetesVersion=version, securityProfile=sensor)
    sizes = skus(VM_TYPES[0], *(each for each in VM_TYPES if each["name"] == arm))
    prices = [
        machine_item(arm, "Virtual Machines Dpsv5 Series", meter, hourly)
        for meter, hourly in (("D4ps v5", 0.15), ("D4ps v5 Spot", 0.03))
    ]
    return azure_scenario(
        "aks-arm",
        with_answers(calls, aks_list(record), sizes),
        (machine_prices(*D4S_ITEMS, *prices), AZURE_PRICES),
    )


def aks_private() -> KubernetesScenario:
    """Read a private cluster through command invoke. Its tags say it is non-production: it could be Free, for $73."""
    return invoked("aks-private", "cluster-private", PRIVATE, "Base", tags={"env": "dev"})


def aks_authorized_ranges() -> KubernetesScenario:
    """Read a cluster of AKS Automatic whose API server takes only authorized IP ranges through command invoke."""
    return invoked("aks-authorized-ranges", "cluster-ranges", RANGES, "Automatic")


def aks_no_invoke() -> KubernetesScenario:
    """Name the private cluster and the cluster limited to authorized IP ranges under --no-invoke: neither is read."""
    private = aks_record("cluster-private", apiServerAccessProfile=PRIVATE)
    ranges = aks_record("cluster-ranges", apiServerAccessProfile=RANGES)
    calls = [aks_list(private, ranges), *containers()]
    return KubernetesScenario("aks-no-invoke", AZURE_SCOPE, None, True, calls, ())


def aks_run_command_off() -> KubernetesScenario:
    """Name a private cluster whose command invoke is turned off: it is not read.

    It is in long-term support, which costs 0.60 - 0.10 = $0.50 an hour above the Standard tier: $365 a month.
    """
    record = aks_record(
        "cluster-private",
        apiServerAccessProfile={**PRIVATE, "disableRunCommand": True},
        sku={"name": "Base", "tier": "Premium"},
        supportPlan="AKSLongTermSupport",
    )
    return azure_scenario("aks-run-command-off", [aks_list(record), *containers()], [CLUSTER_FEES])


def aks_stopped() -> KubernetesScenario:
    """Name a stopped cluster: it is not read."""
    record = aks_record("cluster-stopped", powerState={"code": "Stopped"})
    return azure_scenario("aks-stopped", [aks_list(record), *containers()])


def aks_odd_records() -> KubernetesScenario:
    """Name two clusters whose records can't be read, each by what its record does give.

    cluster-odd gives no location, and the other gives no name and its location in another form. A subscription that
    lists only these isn't one with no clusters.
    """
    odd = {**aks_record("cluster-odd"), "location": None}
    nameless = {**aks_record(""), "name": None, "location": "West Europe"}
    return azure_scenario("aks-odd-records", [aks_list(odd, nameless)])


def aks_entra_without_kubelogin() -> KubernetesScenario:
    """Name a cluster that signs users in through Entra ID when kubelogin is not installed: no other way is tried."""
    name = "cluster-entra"
    record = aks_record(name, aadProfile={"managed": True, "enableAzureRbac": True})
    convert = ["kubelogin", "convert-kubeconfig", "-l", "azurecli", "--kubeconfig", kubeconfig("aks", SUB, GROUP, name)]
    calls = [aks_list(record), *containers(), credentials(name), not_installed(convert)]
    return azure_scenario("aks-entra-without-kubelogin", calls)


def aks_list_refused() -> KubernetesScenario:
    """Name the subscription whose cluster list is refused: its clusters are not listed."""
    return azure_scenario("aks-list-refused", [az_failure(["aks", "list", "--subscription", SUB], REFUSED_AZURE)])


# ---------------------------------------------------------------- EKS answers


def eks_cluster(name: str, status: str = "ACTIVE", public: bool = True, support: str = "STANDARD") -> Call:
    """Make an EKS cluster's record: its status, whether its endpoint answers from the internet too, and its support."""
    vpc = {"endpointPublicAccess": public, "endpointPrivateAccess": True, "publicAccessCidrs": ["0.0.0.0/0"]}
    record = {
        "name": name,
        "status": status,
        "version": "1.30",
        "upgradePolicy": {"supportType": support},
        "resourcesVpcConfig": vpc,
    }
    return aws_call(["eks", "describe-cluster", "--name", name, "--region", EU], {"cluster": record})


def cluster_versions(support: Mapping[str, str]) -> Call:
    """Make the support each Kubernetes version has in the region."""
    versions = [{"clusterVersion": version, "versionStatus": status} for version, status in support.items()]
    return aws_call(["eks", "describe-cluster-versions", "--region", EU], {"clusterVersions": versions})


def update_kubeconfig(cluster: str) -> Call:
    """Make aws eks update-kubeconfig writing a cluster's kubeconfig in the run's temporary folder."""
    args = ["eks", "update-kubeconfig", "--name", cluster, "--kubeconfig", kubeconfig("eks", EU, cluster)]
    return call(["aws", *args, "--region", EU, *AWS.output])


def unreachable(cluster: str) -> Call:
    """Make the /version check of a cluster whose API server doesn't answer from here."""
    argv = kubectl("get", "--raw", "/version", request_timeout="20s", kubeconfig=kubeconfig("eks", EU, cluster))
    return call(argv, exit_code=1, stderr=TIMED_OUT)


def eks_node(name: str, zone: str, provider: str, labels: Mapping[str, str]) -> Json:
    """Make an EKS node in zone with its provider id and labels; a node with a machine type reports that type's room."""
    record = node(name, zone)
    record["metadata"]["labels"] = {
        "kubernetes.io/hostname": name,
        "kubernetes.io/os": "linux",
        "kubernetes.io/arch": "amd64",
        "topology.kubernetes.io/zone": zone,
        **labels,
    }
    record["spec"] = {"providerID": provider}
    if TYPE_LABEL in labels:
        capacity, allocatable = EKS_NODES[labels[TYPE_LABEL]]
        record["status"]["capacity"].update(capacity)
        record["status"]["allocatable"].update(allocatable)
        record["status"]["nodeInfo"]["kubeletVersion"] = EKS_KUBELET
    return record


def app_pod(namespace: str, name: str, machine: str, request: Tuple[str, str], controller: Tuple[str, str]) -> Json:
    """Make a pod of one container on machine, with its CPU and memory request and its controller."""
    requests = {"cpu": request[0], "memory": request[1]}
    return pod(namespace, name, machine, [container("app", requests)], owners=[owner(*controller)])


def node_kinds(window: SampleWindow = WINDOW) -> Cluster:
    """Make a cluster with a node of each kind, and one pod on each machine but the Fargate node, which has its own.

    web's pods ask 500m and 1 GiB and peak at 100m and 200 MiB, and so does edge's on Fargate, which runs it at 0.5 vCPU
    and 2 GB. worker's ask as much and peak at 200m and 400 MiB, in each of the window's samples. report and tools have
    no reading, so they keep their requests.
    """
    group = "eks.amazonaws.com/nodegroup"
    on_demand = {TYPE_LABEL: "m6i.large", group: "apps-on-demand", "eks.amazonaws.com/capacityType": "ON_DEMAND"}
    spot = {TYPE_LABEL: "m6i.large", group: "apps-spot", "eks.amazonaws.com/capacityType": "SPOT"}
    burst = {
        TYPE_LABEL: "m6i.xlarge",
        "karpenter.sh/nodepool": "burst",
        "karpenter.sh/capacity-type": "on-demand",
        "karpenter.k8s.aws/instance-family": "m6i",
    }
    nodes = [
        eks_node("on-demand-1", "eu-west-1a", "aws:///eu-west-1a/i-02", on_demand),
        eks_node("on-demand-2", "eu-west-1b", "aws:///eu-west-1b/i-03", on_demand),
        eks_node("spot-1", "eu-west-1a", "aws:///eu-west-1a/i-04", spot),
        eks_node("spot-2", "eu-west-1b", "aws:///eu-west-1b/i-05", spot),
        eks_node("burst-1", "eu-west-1a", "aws:///eu-west-1a/i-06", burst),
        eks_node("self-1", "eu-west-1a", "aws:///eu-west-1a/i-01", {TYPE_LABEL: "m6i.large"}),
        eks_node(
            "fargate-1", "eu-west-1a", "aws:///eu-west-1a/fargate-1", {"eks.amazonaws.com/compute-type": "fargate"}
        ),
    ]
    small, large = ("500m", "1Gi"), ("1", "2Gi")
    pods = [
        app_pod("shop", "web-1", "on-demand-1", small, ("ReplicaSet", "web-6f7d8c9b5")),
        app_pod("shop", "web-2", "on-demand-2", small, ("ReplicaSet", "web-6f7d8c9b5")),
        app_pod("shop", "worker-1", "spot-1", small, ("ReplicaSet", "worker-5c6b7a8d9")),
        app_pod("shop", "worker-2", "spot-2", small, ("ReplicaSet", "worker-5c6b7a8d9")),
        app_pod("batch", "report-29000000-x7k2p", "burst-1", large, ("Job", "report-29000000")),
        app_pod("shop", "tools-1", "self-1", ("250m", "512Mi"), ("ReplicaSet", "tools-7d8e9f0a1")),
        app_pod("shop", "edge-1", "fargate-1", small, ("ReplicaSet", "edge-5b6c7d8e9")),
    ]
    pods[-1]["metadata"]["annotations"]["CapacityProvisioned"] = "0.5vCPU 2GB"
    sets = {"web-6f7d8c9b5": "web", "worker-5c6b7a8d9": "worker", "tools-7d8e9f0a1": "tools", "edge-5b6c7d8e9": "edge"}
    objects: Dict[str, List[Json]] = {
        "nodes": nodes,
        "pods": pods,
        "replicasets": [owned("shop", name, [owner("Deployment", app)]) for name, app in sets.items()],
        "jobs": [owned("batch", "report-29000000", [owner("CronJob", "report")])],
        "persistentvolumeclaims": [],
        "persistentvolumes": [],
        "csinodes": [],
        "limitranges": [],
        "horizontalpodautoscalers": [],
        "cronjobs": [],
        "namespaces": [],
    }
    sample = top(
        "shop  web-1  app  100m  200Mi",
        "shop  web-2  app  100m  200Mi",
        "shop  worker-1  app  200m  400Mi",
        "shop  worker-2  app  200m  400Mi",
        "shop  edge-1  app  100m  200Mi",
    )
    return Cluster(objects, (sample,) * window.samples)


def product(machine_type: str, price: str) -> str:
    """Make one Price List product of a machine type, with its on-demand price per hour, as the text it gives."""
    dimension = {"unit": "Hrs", "pricePerUnit": {"USD": price}, "beginRange": "0", "endRange": "Inf"}
    terms = {"OnDemand": {"term-one": {"priceDimensions": {"dimension-one": dimension}}}}
    return json.dumps({"product": {"attributes": {"instanceType": machine_type, "regionCode": EU}}, "terms": terms})


def spot_price(machine_type: str, zone: str, price: str) -> Json:
    """Make one entry of the region's spot price history, at the start of the run's hour."""
    return {
        "AvailabilityZone": zone,
        "InstanceType": machine_type,
        "ProductDescription": "Linux/UNIX",
        "SpotPrice": price,
        "Timestamp": "2026-01-05T09:00:00+00:00",
    }


def spot_history(*prices: Json) -> Call:
    """Make the region's spot price history."""
    spot = ["describe-spot-price-history", "--product-descriptions", "Linux/UNIX"]
    at = ["--start-time", "2026-01-05T09:30:00Z", "--region", EU]
    return aws_call(["ec2", *spot, *at], {"SpotPriceHistory": list(prices)})


def ec2_type(name: str, size: Tuple[int, int], network: Tuple[int, int], **fields: object) -> Json:
    """Make an x86_64 Nitro instance type as describe-instance-types gives it, with fields added or replaced.

    size is its vCPUs and MiB; network is its default card's interfaces and the IPv4 addresses each takes.
    """
    vcpus, memory = size
    interfaces, addresses = network
    record: Json = {
        "InstanceType": name,
        "VCpuInfo": {"DefaultVCpus": vcpus},
        "MemoryInfo": {"SizeInMiB": memory},
        "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
        "SupportedVirtualizationTypes": ["hvm"],
        "BurstablePerformanceSupported": False,
        "EbsInfo": {"NvmeSupport": "required", "MaximumEbsAttachments": 28, "AttachmentLimitType": "shared"},
        "NetworkInfo": {
            "MaximumNetworkInterfaces": interfaces,
            "Ipv4AddressesPerInterface": addresses,
            "DefaultNetworkCardIndex": 0,
            "NetworkCards": [{"NetworkCardIndex": 0, "MaximumNetworkInterfaces": interfaces}],
        },
    }
    record.update(fields)
    return record


# The region's instance types. Step 4 may move machines to m6i.large or m6i.xlarge, whose VPC CNI max pods are 29 and
# 58. The others are left out: t3.large bursts, m7g.large is arm64, g4dn.xlarge has a GPU, and r6i.large is offered
# only in eu-west-1c, where no pool runs.
EC2_TYPES = (
    ec2_type("m6i.large", (2, 8192), (3, 10)),
    ec2_type("m6i.xlarge", (4, 16384), (4, 15)),
    ec2_type("t3.large", (2, 8192), (3, 12), BurstablePerformanceSupported=True),
    ec2_type("m7g.large", (2, 8192), (3, 10), ProcessorInfo={"SupportedArchitectures": ["arm64"]}),
    ec2_type("g4dn.xlarge", (4, 16384), (3, 10), GpuInfo={"Gpus": [{"Name": "T4", "Count": 1}]}),
    ec2_type("r6i.large", (2, 16384), (3, 10)),
)


def instance_types(*kinds: Json) -> Call:
    """Make the region's describe-instance-types answer."""
    return aws_call(["ec2", "describe-instance-types", "--region", EU], {"InstanceTypes": list(kinds)})


def type_offerings(*kinds: Json) -> Call:
    """Make the zones that offer each of EC2_TYPES and kinds: all the region's, but of r6i.large eu-west-1c alone."""
    offers = [
        {"InstanceType": kind["InstanceType"], "LocationType": "availability-zone", "Location": zone}
        for kind in (*EC2_TYPES, *kinds)
        for zone in EKS_ZONES
        if kind["InstanceType"] != "r6i.large" or zone == "eu-west-1c"
    ]
    args = ["ec2", "describe-instance-type-offerings", "--location-type", "availability-zone", "--region", EU]
    return aws_call(args, {"InstanceTypeOfferings": offers})


def price_list(service: str, terms: Sequence[Tuple[str, str]], products: Sequence[str]) -> Call:
    """Make the Price List's answer on the products of a service that match terms."""
    filters = json.dumps([{"Type": "TERM_MATCH", "Field": field, "Value": value} for field, value in terms])
    args = ["pricing", "get-products", "--service-code", service, "--format-version", "aws_v1", "--filters", filters]
    return aws_call([*args, "--region", US], {"PriceList": list(products)})


def auto_mode_fees() -> Call:
    """Make EKS Auto Mode's fees of the Price List: $0.01 an hour on an m6i.large, and $0.02 on an m6i.xlarge."""
    products = []
    for machine_type, price in (("m6i.large", "0.0100000000"), ("m6i.xlarge", "0.0200000000")):
        dimension = {"unit": "hours", "pricePerUnit": {"USD": price}}
        terms = {"OnDemand": {"term-one": {"priceDimensions": {"dimension-one": dimension}}}}
        products.append(json.dumps({"product": {"attributes": {"instancetype": machine_type}}, "terms": terms}))
    return price_list("AmazonEKS", [("regionCode", EU), ("operation", AUTO_MODE_USAGE)], products)


def eks_fees() -> List[Call]:
    """Make EKS's fees of the Price List: $0.10 an hour for a cluster, and $0.50 more in extended support."""
    fees = {
        "CreateOperation": [("perCluster", "0.1000000000")],
        "ExtendedSupport": [("extendedSupport", "0.5000000000")],
        "ProvisionedControlPlaneUsage": [("XL-ProvisionedTier", "1.6500000000")],
    }
    calls = []
    for operation, prices in fees.items():
        products = []
        for name, price in prices:
            dimension = {"unit": "Hours", "pricePerUnit": {"USD": price}}
            terms = {"OnDemand": {"term-one": {"priceDimensions": {"dimension-one": dimension}}}}
            usage = f"EU-AmazonEKS-Hours:{name}"
            products.append(json.dumps({"product": {"attributes": {"usagetype": usage}}, "terms": terms}))
        calls.append(price_list("AmazonEKS", [("regionCode", EU), ("operation", operation)], products))
    return calls


def fargate_prices() -> Call:
    """Make Fargate's prices of the Price List: $0.04048 an hour for a vCPU, and $0.004445 for a GB of memory."""
    products = []
    for attribute, value, price in (("cputype", "perCPU", "0.0404800000"), ("memorytype", "perGB", "0.0044450000")):
        dimension = {"unit": "hours", "pricePerUnit": {"USD": price}}
        terms = {"OnDemand": {"term-one": {"priceDimensions": {"dimension-one": dimension}}}}
        products.append(json.dumps({"product": {"attributes": {attribute: value}}, "terms": terms}))
    return price_list("AmazonEKS", [("regionCode", EU), ("tenancy", "Shared")], products)


def ec2_prices() -> List[Call]:
    """Make the region's on-demand Price List and its spot price history.

    m6i.large costs $0.10 an hour and m6i.xlarge $0.20. m6i.large's latest spot price is 0.03 in one zone and 0.05 in
    the other, $0.04 on average; m6i.xlarge's is 0.07 and 0.09, $0.08.
    """
    terms = [
        ("regionCode", EU),
        ("operatingSystem", "Linux"),
        ("tenancy", "Shared"),
        ("preInstalledSw", "NA"),
        ("capacitystatus", "Used"),
        ("operation", "RunInstances"),
    ]
    products = [product("m6i.large", "0.1000000000"), product("m6i.xlarge", "0.2000000000")]
    history = [
        spot_price("m6i.large", "eu-west-1a", "0.030000"),
        spot_price("m6i.large", "eu-west-1b", "0.050000"),
        spot_price("m6i.xlarge", "eu-west-1a", "0.070000"),
        spot_price("m6i.xlarge", "eu-west-1b", "0.090000"),
    ]
    return [price_list("AmazonEC2", terms, products), spot_history(*history)]


def aws_scenario(name: str, calls: Sequence[Call], regions: Sequence[str] = (EU,)) -> KubernetesScenario:
    """Make an AWS scenario in regions of the account."""
    return KubernetesScenario(name, None, AwsScope(ACCOUNT, tuple(regions)), False, calls, ())


# ---------------------------------------------------------------- EKS scenarios


def own_volume(number: int) -> Json:
    """Make the root volume of the EKS machine on instance i-0<number>: gp2, 50 GiB, $5 a month, deleted with it."""
    attached = {"InstanceId": f"i-0{number}", "DeleteOnTermination": True}
    return {**ebs_volume(f"vol-root-0{number}", "gp2", 50, 150), "Attachments": [attached]}


def region_volumes(*others: Json) -> Call:
    """Make the region's volumes: the roots of the EKS machines, and others."""
    volumes = [*(own_volume(number) for number in (*range(1, 7), 8)), *others]
    return aws_call(["ec2", "describe-volumes", "--region", EU], {"Volumes": volumes})


POOLS_ARGS = [
    *["ec2", "describe-instances", "--filters", RUNNING_ONLY, f"Name=tag-key,Values={','.join(POOL_TAGS)}"],
    *["--region", EU],
]


def pool_instances(*instances: Json) -> Call:
    """Make the region's running instances that a pool, a node group or an Auto Scaling group started."""
    return aws_call(POOLS_ARGS, {"Reservations": [{"ReservationId": "r-02", "Instances": list(instances)}]})


def joined(number: int, kind: str) -> Json:
    """Make instance i-0<number> of cluster-eks's managed group apps-on-demand, started two days before the run."""
    tags = {"eks:cluster-name": "cluster-eks", "eks:nodegroup-name": "apps-on-demand"}
    return {**instance(number, kind, [], tags), "LaunchTime": "2026-01-03T09:30:00+00:00"}


def node_kinds_calls(instances: Sequence[Call], window: SampleWindow = WINDOW) -> List[Call]:
    """Make the answers for an EKS cluster with a node of each kind, with instances those on the region's machines."""
    name = "cluster-eks"
    return [
        cluster_list([name]),
        eks_cluster(name),
        *eks_fees(),
        fargate_prices(),
        update_kubeconfig(name),
        *direct_calls(node_kinds(window), kubeconfig=kubeconfig("eks", EU, name)),
        *instances,
        instance_types(*EC2_TYPES),
        type_offerings(),
        *ec2_prices(),
    ]


def eks_node_kinds(window: SampleWindow = WINDOW, others: Sequence[Json] = ()) -> KubernetesScenario:
    """Read an EKS cluster with kubectl: managed on-demand and spot groups, a self-managed group, Karpenter and Fargate.

    Each kind of node is its own pool, priced as it is bought, with its root volume of $5: $78 an m6i.large, $34.20 on
    spot, and $151 an m6i.xlarge, so 156 + 68 + 34 + 151 = $409. web's and worker's pods each fit one machine of their
    group after step 1, so each group drops one: $78 and $34 a month, so $409 goes to $297. Step 3: the pods ask 1910m
    in all, which one spot machine, the cheapest per share, holds of its 1930m, so every other machine goes: $297 to
    $34. Step 4 saves nothing: at spot prices no other type costs less than an m6i.large. Step 9: its root on gp3 costs
    50 x 0.08 + 3 x 0.04 = $4.12, so $34.20 goes to $33.32, $33. The Fargate node is counted, and its pod left out of
    the steps. Only the self-managed node's labels leave out its pool and how it is bought, so its instance says: it is
    spot, in the Auto Scaling group workers-self. An m6i.large of the group apps-on-demand never joined: $73 a month.
    The Fargate pod would fit 0.25 vCPU and 0.5 GB: 730 x (0.25 x 0.04048 + 1.5 x 0.004445) = $12.25 less. The region's
    other instances are others.
    """
    worker = {
        **instance(1, "m6i.large", [], {"aws:autoscaling:groupName": "workers-self"}),
        "InstanceLifecycle": "spot",
    }
    types = {2: "m6i.large", 3: "m6i.large", 4: "m6i.large", 5: "m6i.large", 6: "m6i.xlarge"}
    grouped = [instance(number, kind, [], {"eks:cluster-name": "cluster-eks"}) for number, kind in types.items()]
    pools = [joined(number, "m6i.large") for number in (2, 8)]
    reservations = [{"ReservationId": "r-01", "Instances": [worker, *grouped, pools[-1], *others]}]
    found = [
        aws_call(instances_args(EU), {"Reservations": reservations}),
        pool_instances(*pools),
        region_volumes(),
        *ebs_prices(),
    ]
    return aws_scenario("eks-node-kinds", node_kinds_calls(found, window))


def auto_mode() -> Cluster:
    """Make a NodePool of two m6i.xlarge machines that EKS Auto Mode runs, with a web pod of 500m and 1 GiB on each.

    Its start-up container asks for 1 CPU.
    """
    labels = {
        TYPE_LABEL: "m6i.xlarge",
        "eks.amazonaws.com/compute-type": "auto",
        "karpenter.sh/nodepool": "general-purpose",
        "karpenter.sh/capacity-type": "on-demand",
    }
    replica_set = "web-6f7d8c9b5"
    machines = {number: f"auto-{number}" for number in (1, 2)}
    objects: Dict[str, List[Json]] = {
        "nodes": [
            eks_node(name, "eu-west-1a", f"aws:///eu-west-1a/i-0{number}", labels) for number, name in machines.items()
        ],
        "pods": [
            pod(
                "shop",
                f"web-{number}",
                name,
                [container("app", {"cpu": "500m", "memory": "1Gi"})],
                owners=[owner("ReplicaSet", replica_set)],
                spec={"initContainers": [container("migrate", {"cpu": "1"})]},
            )
            for number, name in machines.items()
        ],
        "replicasets": [owned("shop", replica_set, [owner("Deployment", "web")])],
        "jobs": [],
        "persistentvolumeclaims": [],
        "persistentvolumes": [],
        "csinodes": [],
        "limitranges": [],
        "horizontalpodautoscalers": [],
        "cronjobs": [],
        "namespaces": [],
    }
    return Cluster(objects, (top(*(f"shop  web-{number}  app  450m  900Mi" for number in machines)),))


def eks_auto_mode() -> KubernetesScenario:
    """Read a cluster whose machines EKS Auto Mode runs: $331 a month to $166, $85, $84, then $41 on spot.

    Its fee is $0.02 an hour on an m6i.xlarge and $0.01 on an m6i.large, so one is 730 x 0.22 + 5 = $165.60 with its
    root volume, and the other 730 x 0.11 + 5 = $85.30. Each pod asks 495m and 990 MiB after step 1, but reserves the 1
    CPU it starts with, so one machine holds both, 331.20 to 165.60, and an m6i.large, which gives 1930m, doesn't. Step
    5: at 495m each it does. Step 9: its root on gp3 costs 50 x 0.08 + 3 x 0.04 = $4.12, so it is 84.42. Step 10: on
    spot it is 730 x (0.04 + 0.01) + 4.12 = 40.62, $41, as the fee stays. EC2's lists leave both machines and their
    volumes out, so they are read by their ids.
    """
    name = "cluster-auto"
    machines = [instance(number, "m6i.xlarge", []) for number in (1, 2)]
    volumes = [own_volume(number) for number in (1, 2)]
    by_id = ["--instance-ids", "i-01", "i-02", "--region", EU]
    volumes_by_id = ["--volume-ids", "vol-root-01", "vol-root-02", "--region", EU]
    calls = [
        cluster_list([name]),
        eks_cluster(name),
        *eks_fees(),
        update_kubeconfig(name),
        *direct_calls(auto_mode(), kubeconfig=kubeconfig("eks", EU, name)),
        aws_call(instances_args(EU), {"Reservations": []}),
        pool_instances(),
        aws_call(["ec2", "describe-instances", *by_id], {"Reservations": [{"Instances": machines}]}),
        aws_call(["ec2", "describe-volumes", "--region", EU], {"Volumes": []}),
        aws_call(["ec2", "describe-volumes", *volumes_by_id], {"Volumes": volumes}),
        *ebs_prices(),
        instance_types(*EC2_TYPES),
        type_offerings(),
        *ec2_prices(),
        auto_mode_fees(),
    ]
    return aws_scenario("eks-auto-mode", calls)


def eks_windows() -> KubernetesScenario:
    """Read a cluster of three Windows m6i.xlarge: for two Windows alone is charged, and for one SQL Server too."""
    name, zone = "cluster-win", "eu-west-1a"
    charged = {1: "RunInstances:0002", 2: "RunInstances:0002", 3: "RunInstances:0006"}
    labels = {
        TYPE_LABEL: "m6i.xlarge",
        "eks.amazonaws.com/nodegroup": "win",
        "eks.amazonaws.com/capacityType": "ON_DEMAND",
        "kubernetes.io/os": "windows",
    }
    nodes = [eks_node(f"win-{number}", zone, f"aws:///{zone}/i-0{number}", labels) for number in charged]
    cluster = sites(nodes, {f"win-{number}": f"site-{number}" for number in charged})
    instances = [{**instance(number, "m6i.xlarge", []), "UsageOperation": each} for number, each in charged.items()]
    machines, _ = ec2_prices()
    terms = [("regionCode", EU), *ON_DEMAND_TERMS[System.WINDOWS]]
    calls = [
        cluster_list([name]),
        eks_cluster(name),
        *eks_fees(),
        update_kubeconfig(name),
        *direct_calls(cluster, kubeconfig=kubeconfig("eks", EU, name)),
        aws_call(instances_args(EU), {"Reservations": [{"Instances": instances}]}),
        pool_instances(),
        region_volumes(),
        *ebs_prices(),
        instance_types(*EC2_TYPES),
        type_offerings(),
        machines,
        price_list("AmazonEC2", terms, [product("m6i.xlarge", "0.4000000000")]),
    ]
    return aws_scenario("eks-windows", calls)


def eks_gpu() -> KubernetesScenario:
    """Read a cluster of one g5.2xlarge at $1.212, with an app that asks for a GPU; a g5.xlarge costs $1.006."""
    name, zone, types = "cluster-gpu", "eu-west-1a", ("g5.2xlarge", "g5.xlarge")
    labels = {
        TYPE_LABEL: "g5.2xlarge",
        "eks.amazonaws.com/nodegroup": "gpu",
        "eks.amazonaws.com/capacityType": "ON_DEMAND",
    }
    cluster = sites([eks_node("gpu-1", zone, f"aws:///{zone}/i-01", labels)], {"gpu-1": "train-1"})
    cluster.objects["pods"][0]["spec"]["containers"][0]["resources"]["requests"]["nvidia.com/gpu"] = "1"
    gpus = {"Gpus": [{"Name": "A10G", "Manufacturer": "NVIDIA", "Count": 1, "MemoryInfo": {"SizeInMiB": 24576}}]}
    kinds = [ec2_type(each, size, (4, 15), GpuInfo=gpus) for each, size in zip(types, ((8, 32768), (4, 16384)))]
    _, spot = ec2_prices()
    calls = [
        cluster_list([name]),
        eks_cluster(name),
        *eks_fees(),
        update_kubeconfig(name),
        *direct_calls(cluster, kubeconfig=kubeconfig("eks", EU, name)),
        aws_call(instances_args(EU), {"Reservations": [{"Instances": [instance(1, "g5.2xlarge", [])]}]}),
        pool_instances(),
        region_volumes(),
        *ebs_prices(),
        instance_types(*kinds),
        type_offerings(*kinds),
        price_list(
            "AmazonEC2",
            [("regionCode", EU), *ON_DEMAND_TERMS[System.LINUX]],
            [product("g5.2xlarge", "1.2120000000"), product("g5.xlarge", "1.0060000000")],
        ),
        spot,
    ]
    return aws_scenario("eks-gpu", calls)


def eks_arm() -> KubernetesScenario:
    """Read a cluster of one m6i.xlarge at $0.20, or $0.08 on spot; an m7g.xlarge costs $0.1819, or $0.06."""
    name, zone = "cluster-arm", "eu-west-1a"
    labels = {
        TYPE_LABEL: "m6i.xlarge",
        "eks.amazonaws.com/nodegroup": "apps",
        "eks.amazonaws.com/capacityType": "ON_DEMAND",
    }
    cluster = sites([eks_node("apps-1", zone, f"aws:///{zone}/i-01", labels)], {"apps-1": "web-1"})
    arm64 = {"SupportedArchitectures": ["arm64"]}
    kinds = [EC2_TYPES[1], ec2_type("m7g.xlarge", (4, 16384), (4, 15), ProcessorInfo=arm64)]
    calls = [
        cluster_list([name]),
        eks_cluster(name),
        *eks_fees(),
        update_kubeconfig(name),
        *direct_calls(cluster, kubeconfig=kubeconfig("eks", EU, name)),
        aws_call(instances_args(EU), {"Reservations": [{"Instances": [instance(1, "m6i.xlarge", [])]}]}),
        pool_instances(),
        region_volumes(),
        *ebs_prices(),
        instance_types(*kinds),
        type_offerings(kinds[1]),
        price_list(
            "AmazonEC2",
            [("regionCode", EU), *ON_DEMAND_TERMS[System.LINUX]],
            [product("m6i.xlarge", "0.2000000000"), product("m7g.xlarge", "0.1819000000")],
        ),
        spot_history(spot_price("m6i.xlarge", zone, "0.080000"), spot_price("m7g.xlarge", zone, "0.060000")),
    ]
    return aws_scenario("eks-arm", calls)


def eks_instances_refused() -> KubernetesScenario:
    """Read the same cluster where its region's instances are refused: only the self-managed node has no price.

    It is named with the reason and takes no part, so it and its pod are left out. Nor are the machines' own volumes
    known, so the cluster costs its machines' prices: 146 + 58 + 146 = $350. Each managed group drops a machine, $73 and
    $29: $350 to $248. The four pods left ask 1660m in all, which the spot machine left holds, so burst and
    apps-on-demand go: $248 to $29. Whether a machine never joined isn't known.
    """
    refused = [aws_failure(args, REFUSED_AWS) for args in (instances_args(EU), POOLS_ARGS)]
    return aws_scenario("eks-instances-refused", node_kinds_calls(refused))


def eks_named() -> KubernetesScenario:
    """Name each EKS cluster the run can't read, with the reason, and the region whose cluster list is refused.

    cluster-creating is not ACTIVE yet. The API servers of cluster-private and cluster-public don't answer from here;
    cluster-private's endpoint is private only. cluster-public's version is in extended support, at $0.50 an hour: $365
    a month. So is cluster-creating's, but EKS takes no change of it.
    """
    names = ["cluster-creating", "cluster-private", "cluster-public"]
    calls = [
        cluster_list(names),
        eks_cluster("cluster-creating", status="CREATING", support="EXTENDED"),
        *eks_fees(),
        cluster_versions({"1.30": "EXTENDED_SUPPORT", "1.35": "STANDARD_SUPPORT"}),
        eks_cluster("cluster-private", public=False),
        update_kubeconfig("cluster-private"),
        unreachable("cluster-private"),
        eks_cluster("cluster-public", support="EXTENDED"),
        update_kubeconfig("cluster-public"),
        unreachable("cluster-public"),
        aws_failure(["eks", "list-clusters", "--region", US], REFUSED_AWS),
    ]
    return aws_scenario("eks-named", calls, (EU, US))


SCENARIOS = (
    aks_public(),
    aks_quiet_hours(),
    aks_quiet_hours_not_counted(),
    aks_own_steps(),
    aks_volumes_not_read(),
    aks_no_apps(),
    aks_private(),
    aks_authorized_ranges(),
    aks_no_invoke(),
    aks_run_command_off(),
    aks_stopped(),
    aks_odd_records(),
    aks_entra_without_kubelogin(),
    aks_list_refused(),
    eks_node_kinds(),
    eks_auto_mode(),
    eks_instances_refused(),
    eks_named(),
)
