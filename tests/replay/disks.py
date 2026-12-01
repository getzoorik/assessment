"""Made-up estates for the disk part: VMs and instances with data disks, and the answers each read gets for them.

A scenario holds the scopes the disk part reads, and the answers to its az and aws calls, its price-list fetches and
its y/N questions. Names, ids and prices are neutral and round, so each figure a golden holds can be worked out by hand
from these answers.
"""

import json
import urllib.parse
from dataclasses import dataclass
from typing import AbstractSet, Dict, List, Mapping, Optional, Sequence, Tuple

from tests.replay.recording import Body, Call, Fetch
from tests.replay.scenarios import (
    ACCOUNT,
    AWS_SCOPE,
    AZURE_SCOPE,
    EU,
    GROUP,
    REGION,
    SUB,
    US,
    Json,
    aws_call,
    aws_failure,
    az_call,
    az_failure,
    cluster_list,
    instance,
    instances_args,
)
from zoorik.cloud import azure as azure_cloud
from zoorik.cloud.aws import AwsScope
from zoorik.cloud.azure import AzureScope
from zoorik.cloud.keys import AWS, AZURE
from zoorik.disks.guest import GUEST_SCRIPT
from zoorik.metrics.aws import EBS_METRICS
from zoorik.metrics.azure import DATA_METRICS
from zoorik.pricing.retail import RETAIL_PRICES_URL

GIB = 2**30
# The metric window of a run started at FACTS.started: the 14 days to the start of its hour.
START = "2025-12-22T09:00:00Z"
END = "2026-01-05T09:00:00Z"
# Two hours of the window, as Azure Monitor and CloudWatch write them.
HOUR_ONE = "2026-01-04T10:00:00Z"
HOUR_TWO = "2026-01-04T11:00:00Z"
CLOUDWATCH_HOUR = "2026-01-04T10:00:00+00:00"
AZURE_KERNEL = "5.15.0-1057-azure"
AWS_KERNEL = "6.1.115-126.197.amzn2023.x86_64"

# Each Premium SSD and Standard SSD tier the scenarios use: its IOPS and MB/s, as Azure sets them on the disk record.
TIER_PERFORMANCE = {
    "P10": (500, 100),
    "P15": (1100, 125),
    "P20": (2300, 150),
    "P30": (5000, 200),
    "E30": (500, 60),
}


@dataclass(frozen=True)
class DiskScenario:
    """A made-up estate: the scopes the disk part reads, and the answers to its calls, fetches and questions."""

    name: str
    azure: Optional[AzureScope]
    aws: Optional[AwsScope]
    calls: Sequence[Call]
    fetches: Sequence[Fetch]
    answers: Sequence[Optional[bool]]


# ---------------------------------------------------------------- Azure answers

SET_ID = f"/subscriptions/{SUB}/resourceGroups/{GROUP}/providers/Microsoft.Compute/availabilitySets/set-one"


def graph_args(query: str) -> List[str]:
    """Give the az rest arguments of one Resource Graph query over the subscription."""
    body = {"subscriptions": [SUB], "query": query, "options": {"$top": 1000, "resultFormat": "objectArray"}}
    return ["rest", "--method", "post", "--url", azure_cloud.GRAPH_URL, "--body", json.dumps(body)]


def vms_read(vms: Sequence[Json]) -> Call:
    """Make Resource Graph's answer on the subscription's VMs."""
    return az_call(graph_args(azure_cloud.VM_QUERY), {"data": list(vms)})


def azure_inventory(vms: Sequence[Json], disks: Sequence[Json], groups: Sequence[Json] = ()) -> List[Call]:
    """Make Resource Graph's answers: the subscription is readable and holds the VMs, the disks and managed groups."""
    return [
        az_call(graph_args(azure_cloud.SUBSCRIPTIONS_QUERY), {"data": [{"subscriptionId": SUB}]}),
        az_call(graph_args(azure_cloud.DISK_QUERY), {"data": list(disks)}),
        vms_read(vms),
        az_call(graph_args(azure_cloud.MANAGED_GROUPS_QUERY), {"data": list(groups)}),
    ]


def vm_id(name: str, group: str = GROUP) -> str:
    """Give a VM's resource id."""
    return f"/subscriptions/{SUB}/resourceGroups/{group}/providers/Microsoft.Compute/virtualMachines/{name}"


def set_id(name: str) -> str:
    """Give a scale set's resource id."""
    return f"/subscriptions/{SUB}/resourceGroups/{GROUP}/providers/Microsoft.Compute/virtualMachineScaleSets/{name}"


def disk_id(name: str, group: str = GROUP) -> str:
    """Give a managed disk's resource id."""
    return f"/subscriptions/{SUB}/resourceGroups/{group}/providers/Microsoft.Compute/disks/{name}"


def bare_terms() -> Json:
    """Give what a VM's and a scale set's rows say of its tags and its terms: nothing special."""
    return {"tags": None, "priority": "", "licence": "", "host": "", "reservation": "", "proximity": ""}


def vm_row(name: str, data: Sequence[Json], **changes: object) -> Json:
    """Make a Linux VM's Resource Graph row: running, size Standard_D8s_v5, in zone 1, with changes."""
    row: Json = {
        "id": vm_id(name, str(changes.get("resourceGroup", GROUP))),
        "name": name,
        "resourceGroup": GROUP,
        "subscriptionId": SUB,
        "location": REGION,
        "zones": ["1"],
        "size": "Standard_D8s_v5",
        "osType": "Linux",
        "power": "PowerState/running",
        "availabilitySet": "",
        "dataDisks": list(data),
        "osDisk": attached(0, f"{name}-os", 30),
        "created": "2024-01-15T08:00:00.1234567+00:00",
        **bare_terms(),
        "scaleSet": "",
        "security": "",
        "hostEncryption": "",
        "generation": "V2",
        "controller": "SCSI",
        "ultra": "",
        "hibernation": "",
        "interfaces": 1,
    }
    row.update(changes)
    return row


def attached(lun: int, disk: str, size_gb: int, sku: str = "Premium_LRS") -> Json:
    """Make a managed data disk as a VM's record lists it, its id's resource group in capitals as Azure often writes."""
    return {
        "lun": lun,
        "name": disk,
        "createOption": "Attach",
        "caching": "None",
        "diskSizeGB": size_gb,
        "managedDisk": {"id": disk_id(disk, GROUP.upper()), "storageAccountType": sku},
    }


def disk_row(name: str, size_gb: int, tier: str, sku: str = "Premium_LRS", shares: Optional[int] = None) -> Json:
    """Make a managed disk's Resource Graph row, with its tier's IOPS and MB/s."""
    iops, mbps = TIER_PERFORMANCE[tier]
    return {
        "id": disk_id(name),
        "subscriptionId": SUB,
        "location": REGION,
        "sku": sku,
        "tier": tier,
        "sizeGb": size_gb,
        "iops": iops,
        "mbps": mbps,
        "ade": "",
        "maxShares": shares,
        "resourceGroup": GROUP,
        "tags": None,
        "state": "Attached",
        "holder": "",
        "osType": "",
        "created": "2024-01-15T08:00:00.1234567+00:00",
        "bursting": "",
        "sector": None,
        "image": "",
        "encryption": "EncryptionAtRestWithPlatformKey",
    }


def vm_size(name: str, slots: int, iops: int, bytes_per_second: int) -> Json:
    """Make a VM size's Compute SKU item, offered in the region's three zones."""
    return {
        "resourceType": "virtualMachines",
        "name": name,
        "tier": "Standard",
        "family": "standardDSv5Family",
        "locations": [REGION],
        "locationInfo": [{"location": REGION, "zones": ["1", "2", "3"], "zoneDetails": []}],
        "capabilities": [
            {"name": "MaxDataDiskCount", "value": str(slots)},
            {"name": "UncachedDiskIOPS", "value": str(iops)},
            {"name": "UncachedDiskBytesPerSecond", "value": str(bytes_per_second)},
            {"name": "PremiumIO", "value": "True"},
        ],
        "restrictions": [],
    }


# Premium SSD v2 in the region's three zones.
PREMIUM_V2 = {
    "resourceType": "disks",
    "name": "PremiumV2_LRS",
    "tier": "Premium",
    "locations": [REGION],
    "locationInfo": [{"location": REGION, "zones": ["1", "2", "3"], "zoneDetails": []}],
    "capabilities": [],
    "restrictions": [],
}
D8S = vm_size("Standard_D8s_v5", 16, 12800, 290000000)
D2S = vm_size("Standard_D2s_v5", 4, 3750, 85000000)


SKUS_ARGS = [
    "rest",
    "--method",
    "get",
    "--url",
    f"/subscriptions/{SUB}/providers/Microsoft.Compute/skus?api-version=2021-07-01&%24filter="
    + urllib.parse.quote(f"location eq '{REGION}'"),
]


def skus(*sizes: Json) -> Call:
    """Make the region's Compute SKUs answer: the sizes given, Standard_D8s_v5 when none is, and Premium SSD v2."""
    return az_call(SKUS_ARGS, {"value": [*(sizes or (D8S,)), PREMIUM_V2]})


def run_command_args(vm: str) -> List[str]:
    """Give the az arguments that run the disk part's command in a VM through Run Command."""
    return [
        "vm",
        "run-command",
        "invoke",
        "--ids",
        vm_id(vm),
        "--command-id",
        "RunShellScript",
        "--scripts",
        GUEST_SCRIPT[AZURE],
    ]


def run_command(vm: str, printed: str) -> Call:
    """Make Run Command's answer, which carries what the command printed between its [stdout] and [stderr] marks."""
    status = {
        "code": "ProvisioningState/succeeded",
        "displayStatus": "Provisioning succeeded",
        "level": "Info",
        "message": f"Enable succeeded: \n[stdout]\n{printed}\n[stderr]\n",
        "time": None,
    }
    return az_call(run_command_args(vm), {"value": [status]})


def guest_output(tag: str, disks: Sequence[Tuple[str, Sequence[str]]], used_gib: Mapping[str, int], kernel: str) -> str:
    """Make what the command prints: each data disk's mount points, then the used bytes of each mount and of /."""
    lines = ["S", f"K {kernel}", "B module"]
    # lsblk prints an empty line for the disk itself, then its partitions' mount points.
    lines += [f"{tag} {disk}  " + "".join(f"{point} " for point in points) for disk, points in disks]
    lines += [f"D {gib * GIB} {mount}" for mount, gib in {"/": 8, **used_gib}.items()]
    lines.append("E")
    return "\n".join(lines) + "\n"


# Which Azure cloud az is signed in to.
AZURE_CLOUD = az_call(["cloud", "show"], {"name": "AzureCloud", "isActive": True})


def hour(
    stamp: str, ops: Tuple[float, float], bytes_per_second: Tuple[float, float], field: str = "maximum"
) -> Dict[str, Json]:
    """Make one hour of a disk's four metrics: reads and writes, operations then bytes, each its figure under field."""
    figures = (*ops, *bytes_per_second)
    return {metric: {"timeStamp": stamp, field: figure} for metric, figure in zip(DATA_METRICS, figures)}


def changes(*rows: Json) -> Call:
    """Make Resource Graph's answer of what changed in the last 14 days."""
    return az_call(graph_args(azure_cloud.CHANGES_QUERY), {"data": list(rows)})


def monitor_args(vms: Sequence[str], metrics: Sequence[str], **query: str) -> List[str]:
    """Give the az arguments of one batch read of Azure Monitor: metrics of VMs, each hour of the window unless told."""
    host = "metrics.monitor.azure.com"
    asked = {
        "api-version": "2023-10-01",
        "metricnamespace": "Microsoft.Compute/virtualMachines",
        "metricnames": ",".join(metrics),
        "starttime": START,
        "endtime": END,
        "interval": "PT1H",
        **query,
    }
    url = f"https://{REGION}.{host}/subscriptions/{SUB}/metrics:getBatch?"
    url += urllib.parse.urlencode(asked, quote_via=urllib.parse.quote)
    body = json.dumps({"resourceids": sorted(vm_id(vm).lower() for vm in vms)})
    return ["rest", "--method", "post", "--resource", f"https://{host}", "--url", url, "--body", body]


def series(metric: str, points: Mapping[Optional[int], Sequence[Json]]) -> Json:
    """Make one metric's series: its points by LUN, or under None for a metric that has no LUN."""
    found = []
    for index, (lun, data) in enumerate(points.items()):
        # Azure Monitor writes the dimension's name in either case, in one answer.
        dimension = {"name": {"value": "LUN" if index % 2 else "Lun"}, "value": str(lun)}
        found.append({"metadatavalues": [] if lun is None else [dimension], "data": list(data)})
    return {"name": {"value": metric, "localizedValue": metric}, "errorCode": "Success", "timeseries": found}


def vm_metrics(vm: str, values: Sequence[Json]) -> Json:
    """Make one VM's part of a batch answer: its metrics' series."""
    return {"resourceid": vm_id(vm).lower(), "namespace": "Microsoft.Compute/virtualMachines", "value": list(values)}


def data_metrics(vms: Mapping[str, Mapping[int, Sequence[Mapping[str, Json]]]]) -> Call:
    """Make Azure Monitor's answer about the data disks of VMs: each LUN's points, hour by hour."""
    args = monitor_args(list(vms), DATA_METRICS, aggregation="Maximum,Average", filter="LUN eq '*'", top="500")
    values = [
        vm_metrics(
            vm,
            [
                series(metric, {lun: [point[metric] for point in hours] for lun, hours in luns.items()})
                for metric in DATA_METRICS
            ],
        )
        for vm, luns in vms.items()
    ]
    return az_call(args, {"values": values})


def monitor(vms: Mapping[str, Mapping[int, Sequence[Mapping[str, Json]]]], *changed: Json) -> List[Call]:
    """Make the answers the data disks of VMs are measured by: the cloud, what changed and each LUN's points."""
    return [AZURE_CLOUD, changes(*changed), data_metrics(vms)]


def retail_item(product: str, meter: str, unit: str, price: float, tier_minimum: float = 0.0) -> Json:
    """Make one item of the Azure Retail Prices API."""
    return {
        "armSkuName": "",
        "productName": product,
        "meterName": meter,
        "unitOfMeasure": unit,
        "unitPrice": price,
        "tierMinimumUnits": tier_minimum,
    }


AZURE_PRICE_QUERY = (
    "armRegionName eq 'westeurope' and priceType eq 'Consumption' and (productName eq 'Premium SSD Managed Disks' "
    "or productName eq 'Standard SSD Managed Disks' or productName eq 'Standard HDD Managed Disks' "
    "or productName eq 'Azure Premium SSD v2' or productName eq 'Ultra Disks')"
)
# The region's disk prices: Premium SSD tiers a month, and Premium SSD v2 an hour, with 3,000 IOPS and 125 MB/s free.
# Standard SSD has no price, so its disks are not priced.
DISK_ITEMS = (
    retail_item("Premium SSD Managed Disks", "P10 LRS Disk", "1/Month", 20.0),
    retail_item("Premium SSD Managed Disks", "P15 LRS Disk", "1/Month", 40.0),
    retail_item("Premium SSD Managed Disks", "P20 LRS Disk", "1/Month", 70.0),
    retail_item("Premium SSD Managed Disks", "P30 LRS Disk", "1/Month", 130.0),
    retail_item("Azure Premium SSD v2", "Premium LRS Provisioned Capacity", "1 GiB/Hour", 0.0001),
    retail_item("Azure Premium SSD v2", "Premium LRS Provisioned IOPS", "1/Hour", 0.0),
    retail_item("Azure Premium SSD v2", "Premium LRS Provisioned IOPS", "1/Hour", 0.00001, 3000.0),
    retail_item("Azure Premium SSD v2", "Premium LRS Provisioned Throughput (MBps)", "1/Hour", 0.0),
    retail_item("Azure Premium SSD v2", "Premium LRS Provisioned Throughput (MBps)", "1/Hour", 0.0001, 125.0),
)


def disk_prices(*items: Json) -> Fetch:
    """Make the fetch of the region's disk prices, whose list holds items."""
    url = RETAIL_PRICES_URL + "?" + urllib.parse.urlencode({"$filter": AZURE_PRICE_QUERY})
    return Fetch(url, Body({"Items": list(items), "NextPageLink": None}))


AZURE_PRICES = disk_prices(*DISK_ITEMS)


def azure_scenario(name: str, calls: Sequence[Call], answers: Sequence[Optional[bool]] = ()) -> DiskScenario:
    """Make an Azure scenario, whose disks are priced from the region's price list."""
    return DiskScenario(name, AZURE_SCOPE, None, calls, (AZURE_PRICES,), answers)


# ---------------------------------------------------------------- AWS answers


def volume(volume_id: str, kind: str, size: int, iops: Optional[int] = None, throughput: Optional[int] = None) -> Json:
    """Make an EBS volume as describe-volumes gives it."""
    record: Json = {
        "VolumeId": volume_id,
        "VolumeType": kind,
        "Size": size,
        "AvailabilityZone": "eu-west-1a",
        "State": "in-use",
        "MultiAttachEnabled": False,
    }
    if iops is not None:
        record["Iops"] = iops
    if throughput is not None:
        record["Throughput"] = throughput
    return record


def root_volume(number: int) -> Json:
    """Make instance i-0<number>'s root volume."""
    return volume(f"vol-root-0{number}", "gp3", 8, 3000, 125)


def region_reads(region: str, instances: Sequence[Json], volumes: Sequence[Json]) -> List[Call]:
    """Make the region's describe-instances and describe-volumes answers."""
    reservations = [{"ReservationId": f"r-0{index}", "Instances": [item]} for index, item in enumerate(instances)]
    return [
        aws_call(instances_args(region), {"Reservations": reservations}),
        aws_call(["ec2", "describe-volumes", "--region", region], {"Volumes": list(volumes)}),
    ]


def instance_type(name: str, nvme: str, baseline_iops: int, baseline_mbps: float) -> Json:
    """Make an instance type as describe-instance-types gives it, with its EBS limits."""
    ebs: Json = {
        "EbsOptimizedSupport": "default",
        "EncryptionSupport": "supported",
        "NvmeSupport": nvme,
        "EbsOptimizedInfo": {"BaselineIops": baseline_iops, "BaselineThroughputInMBps": baseline_mbps},
    }
    # Nitro types list their shared attachment limit; older types list none.
    if nvme == "required":
        ebs.update({"MaximumEbsAttachments": 28, "AttachmentLimitType": "shared"})
    return {
        "InstanceType": name,
        "VCpuInfo": {"DefaultVCpus": 8},
        "MemoryInfo": {"SizeInMiB": 32768},
        "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
        "SupportedVirtualizationTypes": ["hvm"],
        "BurstablePerformanceSupported": False,
        "EbsInfo": ebs,
        "NetworkInfo": {
            "MaximumNetworkInterfaces": 4,
            "Ipv4AddressesPerInterface": 15,
            "DefaultNetworkCardIndex": 0,
            "NetworkCards": [{"NetworkCardIndex": 0, "MaximumNetworkInterfaces": 4}],
        },
    }


NITRO_TYPE = instance_type("m6i.2xlarge", "required", 12000, 312.5)
XEN_TYPE = instance_type("m4.xlarge", "unsupported", 6000, 93.75)


def types_call(region: str = EU) -> Call:
    """Make the region's describe-instance-types answer: one Nitro type and one Xen type."""
    return aws_call(["ec2", "describe-instance-types", "--region", region], {"InstanceTypes": [NITRO_TYPE, XEN_TYPE]})


# The aws arguments that read which instances of the region have their Systems Manager agent online.
SSM_ONLINE_ARGS = [
    "ssm",
    "describe-instance-information",
    "--filters",
    "Key=PingStatus,Values=Online",
    "Key=ResourceType,Values=EC2Instance",
    "--region",
    EU,
]


def ssm_online(online: Sequence[str]) -> Call:
    """Make the region's answer of the instances whose Systems Manager agent is online."""
    listed = [{"InstanceId": item, "PingStatus": "Online", "ResourceType": "EC2Instance"} for item in online]
    return aws_call(SSM_ONLINE_ARGS, {"InstanceInformationList": listed})


def ssm_send(instance_id: str) -> Call:
    """Make Systems Manager's answer to the command sent to one instance: its command id."""
    parameters = {"commands": GUEST_SCRIPT[AWS].splitlines(), "executionTimeout": ["120"]}
    send = ["ssm", "send-command", "--instance-ids", instance_id, "--document-name", "AWS-RunShellScript"]
    send += ["--comment", "Zoorik disk assessment: reads disk usage", "--timeout-seconds", "300"]
    send += ["--parameters", json.dumps(parameters), "--region", EU]
    return aws_call(send, {"Command": {"CommandId": f"command-{instance_id}", "Status": "Pending"}})


def ssm_poll(instance_id: str) -> List[str]:
    """Give the aws arguments that read where the command sent to one instance stands."""
    command = f"command-{instance_id}"
    return ["ssm", "get-command-invocation", "--command-id", command, "--instance-id", instance_id, "--region", EU]


def invocation(status: str, printed: str = "") -> Json:
    """Make get-command-invocation's answer: the command's status, and what it printed."""
    return {"Status": status, "StatusDetails": status, "StandardOutputContent": printed}


def ssm_read(instance_id: str, printed: str) -> List[Call]:
    """Make Systems Manager's answers to the command sent to one instance: in progress at first, then its output."""
    return [
        ssm_send(instance_id),
        aws_call(ssm_poll(instance_id), invocation("InProgress")),
        aws_call(ssm_poll(instance_id), invocation("Success", printed)),
    ]


def metric_data_args(
    asked: Sequence[Tuple[str, str, Mapping[str, str]]], short: AbstractSet[str] = frozenset()
) -> List[str]:
    """Give the aws arguments of one get-metric-data call: each series' namespace, metric and dimensions.

    The metrics named in short are read every 5 minutes, and the others every hour.
    """
    queries = []
    for index, (namespace, metric, dimensions) in enumerate(asked):
        named = [{"Name": name, "Value": value} for name, value in dimensions.items()]
        found = {"Namespace": namespace, "MetricName": metric, "Dimensions": named}
        stat = {"Metric": found, "Period": 300 if metric in short else 3600, "Stat": "Maximum"}
        queries.append({"Id": f"m{index}", "MetricStat": stat})
    args = ["cloudwatch", "get-metric-data", "--start-time", START, "--end-time", END]
    return [*args, "--metric-data-queries", json.dumps(queries, separators=(",", ":")), "--region", EU]


def metric_data(hours: Sequence[Mapping[str, float]]) -> Json:
    """Make get-metric-data's answer: each series' figures by hour, in the order they were asked."""
    results = [
        {"Id": f"m{index}", "Timestamps": list(found), "Values": list(found.values()), "StatusCode": "Complete"}
        for index, found in enumerate(hours)
    ]
    return {"MetricDataResults": results, "Messages": []}


def cloudwatch(volumes: Mapping[str, Sequence[float]]) -> Call:
    """Make CloudWatch's answer about volumes: one hour of each metric, its busiest minute's count, or none."""
    asked = [
        ("AWS/EBS", metric, {"VolumeId": volume_id}) for volume_id in sorted(volumes) for metric, _, _ in EBS_METRICS
    ]
    hours: List[Mapping[str, float]] = []
    for _, figures in sorted(volumes.items()):
        hours += [{CLOUDWATCH_HOUR: figure} for figure in figures] or [{} for _ in EBS_METRICS]
    return aws_call(metric_data_args(asked), metric_data(hours))


def product(kind: str, usage: str, unit: str, price: str) -> str:
    """Make one Price List product with its one on-demand price, as the text the Price List gives."""
    dimension = {"unit": unit, "pricePerUnit": {"USD": price}, "beginRange": "0", "endRange": "Inf"}
    attributes = {"volumeApiName": kind, "usagetype": usage, "regionCode": EU}
    terms = {"OnDemand": {"term-one": {"priceDimensions": {"dimension-one": dimension}}}}
    return json.dumps({"product": {"attributes": attributes}, "terms": terms})


# The region's EBS prices a month: each type's GB; gp3's IOPS above 3,000 and MB/s above 125 (40.96 a GiB/s is 0.04
# a MiB/s); io1's every IOPS.
EBS_PRODUCTS = {
    "Storage": [
        product("gp3", "EBS:VolumeUsage.gp3", "GB-Mo", "0.0800000000"),
        product("gp2", "EBS:VolumeUsage.gp2", "GB-Mo", "0.1000000000"),
        product("io1", "EBS:VolumeUsage.piops", "GB-Mo", "0.1250000000"),
    ],
    "System Operation": [
        product("gp3", "EBS:VolumeP-IOPS.gp3", "IOPS-Mo", "0.0050000000"),
        product("io1", "EBS:VolumeP-IOPS.piops", "IOPS-Mo", "0.0600000000"),
    ],
    "Provisioned Throughput": [product("gp3", "EBS:VolumeP-Throughput.gp3", "GiBps-mo", "40.9600000000")],
}


def ebs_prices() -> List[Call]:
    """Make the Price List's answers for the region's EBS prices, one call for each product family."""
    calls = []
    for family, products in EBS_PRODUCTS.items():
        terms = [("regionCode", EU), ("productFamily", family)]
        filters = json.dumps([{"Type": "TERM_MATCH", "Field": field, "Value": value} for field, value in terms])
        args = ["pricing", "get-products", "--service-code", "AmazonEC2", "--format-version", "aws_v1"]
        calls.append(aws_call([*args, "--filters", filters, "--region", "us-east-1"], {"PriceList": products}))
    return calls


def aws_scenario(name: str, calls: Sequence[Call], answers: Sequence[Optional[bool]] = ()) -> DiskScenario:
    """Make an AWS scenario in one region."""
    return DiskScenario(name, None, AWS_SCOPE, calls, (), answers)


# ---------------------------------------------------------------- Azure scenarios


LINUX_VM = vm_row("vm-one", [attached(0, "data-one", 1024), attached(1, "data-two", 512)])


# The data disks of the Linux VM.
LINUX_DISKS = (disk_row("data-one", 1024, "P30"), disk_row("data-two", 512, "P20"))


def linux_vm(*others: str) -> DiskScenario:
    """Assess a Linux VM in zone 1 with a P30 and a P20 data disk, read after a yes: its pool goes on Premium SSD v2.

    Used: 200 + 50 = 250 GiB, so the pool holds 300 GiB: five 64 GiB members and the 8 GiB small one, 328 GB. The
    peak (600 IOPS, 34 MB/s) is below each member's free 3,000 IOPS and 125 MB/s, so each costs its GiB x 0.0001 x
    730 hours: 4.67 for 64 GiB and 0.58 for 8 GiB, 23.93 in all. The disks cost 130 + 70 = 200, so the saving is
    176.07 a month. The region's other VMs, called others, have no data disks.
    """
    printed = guest_output("L", [("0", ["/data"]), ("1", ["/logs"])], {"/data": 200, "/logs": 50}, AZURE_KERNEL)
    one = [hour(HOUR_ONE, (300, 200), (20e6, 10e6)), hour(HOUR_TWO, (100, 100), (5e6, 5e6))]
    two = [hour(HOUR_ONE, (50, 50), (2e6, 2e6)), hour(HOUR_TWO, (20, 20), (1e6, 1e6))]
    calls = [
        *azure_inventory([LINUX_VM], LINUX_DISKS),
        skus(),
        run_command("vm-one", printed),
        *monitor({"vm-one": {0: one, 1: two}, **{other: {} for other in others}}),
    ]
    return azure_scenario("linux-vm", calls, (True,))


def shared_disk() -> DiskScenario:
    """Assess a P20 shared by two VMs of one availability set, one of which also has a P30 of its own.

    The shared disk stays as it is: the VM with only it has no pool, and the other VM's pool takes only its own disk.
    That pool goes on Premium SSD (a VM in an availability set takes no Premium SSD v2): 100 GiB used needs 150, so
    three 128 GiB members at P10's 20, 60 in all, against the P30's 130, a saving of 70. The disks cost 70 + 130 =
    200 today: the shared disk counts once.
    """
    shared = attached(0, "shared-one", 512)
    vms = [
        vm_row("vm-one", [shared, attached(1, "data-one", 1024)], zones=None, availabilitySet=SET_ID),
        vm_row("vm-two", [shared], zones=None, availabilitySet=SET_ID),
    ]
    disks = [disk_row("data-one", 1024, "P30"), disk_row("shared-one", 512, "P20", shares=2)]
    one = guest_output("L", [("0", ["/shared"]), ("1", ["/data"])], {"/shared": 300, "/data": 100}, AZURE_KERNEL)
    two = guest_output("L", [("0", ["/shared"])], {"/shared": 300}, AZURE_KERNEL)
    calls = [
        *azure_inventory(vms, disks),
        skus(),
        run_command("vm-one", one),
        run_command("vm-two", two),
        *monitor({"vm-one": {1: [hour(HOUR_ONE, (300, 200), (20e6, 10e6))]}, "vm-two": {}}),
    ]
    return azure_scenario("shared-disk", calls, (True,))


def priced_and_unpriced() -> DiskScenario:
    """Assess a VM with /data on a priced P30 and /archive on a Standard SSD the price list doesn't price.

    The pool takes /data: 100 + max(20, 50) = 150 GiB, three 64 GiB Premium SSD v2 disks and one of 8, 3 x 4.67 + 0.58 =
    14.59 a month against the P30's 130. The Standard SSD's metrics aren't read. The cost today is the P30's.
    """
    vm = vm_row("vm-one", [attached(0, "data-one", 1024), attached(1, "data-two", 1024, "StandardSSD_LRS")])
    disks = [disk_row("data-one", 1024, "P30"), disk_row("data-two", 1024, "E30", sku="StandardSSD_LRS")]
    printed = guest_output("L", [("0", ["/data"]), ("1", ["/archive"])], {"/data": 100, "/archive": 300}, AZURE_KERNEL)
    calls = [
        *azure_inventory([vm], disks),
        skus(),
        run_command("vm-one", printed),
        *monitor({"vm-one": {0: [hour(HOUR_ONE, (300, 200), (20e6, 10e6))]}}),
    ]
    return azure_scenario("priced-and-unpriced", calls, (True,))


def windows() -> DiskScenario:
    """Assess a Windows VM with a data disk: not estimated, and not read inside, so nothing is asked."""
    vm = vm_row("vm-windows", [attached(0, "data-one", 512)], osType="Windows")
    return azure_scenario("windows", [*azure_inventory([vm], [disk_row("data-one", 512, "P20")]), skus()])


def managed_group() -> DiskScenario:
    """Assess a VM in a resource group another Azure service (a Databricks workspace) runs: left to that service."""
    group = "databricks-group-one"
    vm = vm_row("vm-workers", [attached(0, "data-one", 512)], resourceGroup=group)
    managed: Json = {
        "subscriptionId": SUB,
        "name": group,
        "managedBy": f"/subscriptions/{SUB}/resourceGroups/{GROUP}/providers/Microsoft.Databricks/workspaces/space-one",
    }
    calls = [*azure_inventory([vm], [disk_row("data-one", 512, "P20")], [managed]), skus()]
    return azure_scenario("managed-group", calls)


def aks_node() -> DiskScenario:
    """Leave out a node VM of an AKS cluster, in the group the cluster runs. A stopped VM beside it stays, unread."""
    group = "mc_group-one_cluster-one_westeurope"
    node = vm_row("vm-node", [attached(0, "data-node", 512)], resourceGroup=group)
    stopped = vm_row("vm-one", [attached(0, "data-one", 512)], power="PowerState/deallocated")
    cluster = f"/subscriptions/{SUB}/resourcegroups/{GROUP}/providers/Microsoft.ContainerService/managedClusters/one"
    managed: Json = {"subscriptionId": SUB, "name": group.upper(), "managedBy": cluster}
    disks = [disk_row("data-node", 512, "P20"), disk_row("data-one", 512, "P20")]
    return azure_scenario("aks-node", [*azure_inventory([node, stopped], disks, [managed]), skus()])


def managed_groups_failed() -> DiskScenario:
    """Refuse the read of managed resource groups: no VM can be told apart from a cluster node, so none is assessed."""
    vms = [vm_row("vm-one", [attached(0, "data-one", 512)]), vm_row("vm-two", [attached(0, "data-two", 512)])]
    disks = [disk_row("data-one", 512, "P20"), disk_row("data-two", 512, "P20")]
    refused = (
        "ERROR: (AuthorizationFailed) The client does not have authorization to perform action "
        "'Microsoft.ResourceGraph/resources/read' over scope '/subscriptions/sub-one'.\n"
    )
    calls = [
        *azure_inventory(vms, disks)[:3],
        az_failure(graph_args(azure_cloud.MANAGED_GROUPS_QUERY), refused),
    ]
    return DiskScenario("managed-groups-failed", AZURE_SCOPE, None, calls, (), ())


def missing_disk_record() -> DiskScenario:
    """Assess a VM whose second managed disk has no record: named, and left out of the figures. Its pool takes the P30.

    Used: 100 GiB, so the pool holds 150 GiB: three 64 GiB members and the 8 GiB small one on Premium SSD v2, 200 GB,
    at 3 x 4.67 + 0.58 = 14.59, against the P30's 130: a saving of 115.41.
    """
    vm = vm_row("vm-one", [attached(0, "data-one", 1024), attached(1, "data-gone", 512)])
    printed = guest_output("L", [("0", ["/data"]), ("1", [])], {"/data": 100}, AZURE_KERNEL)
    calls = [
        *azure_inventory([vm], [disk_row("data-one", 1024, "P30")]),
        skus(),
        run_command("vm-one", printed),
        *monitor({"vm-one": {0: [hour(HOUR_ONE, (300, 200), (20e6, 10e6))]}}),
    ]
    return azure_scenario("missing-disk-record", calls, (True,))


def too_few_slots() -> DiskScenario:
    """Assess a VM whose size takes 4 data disks: a pool needs 8 slots or more, so it is not read inside."""
    vm = vm_row("vm-small", [attached(0, "data-one", 512)], size="Standard_D2s_v5")
    return azure_scenario("too-few-slots", [*azure_inventory([vm], [disk_row("data-one", 512, "P20")]), skus(D2S)])


def declined() -> DiskScenario:
    """Assess a Linux VM with a data disk, and "no" at the prompt: nothing is read inside it."""
    vm = vm_row("vm-one", [attached(0, "data-one", 1024)])
    return azure_scenario("declined", [*azure_inventory([vm], [disk_row("data-one", 1024, "P30")]), skus()], (False,))


def hour_without_maximum() -> DiskScenario:
    """Assess a disk with an hour that has no Maximum, only an Average far above the other hour: that hour is left out.

    The pool is sized on the other hour. The VM is in no zone, of a region that takes Premium SSD v2 there: 100 GiB used
    needs 150, so three 64 GiB disks and one of 8, 200 GB. The peak (500 IOPS, 30 MB/s) is below each disk's free 3,000
    IOPS and 125 MB/s, so they cost 3 x 4.67 + 0.58 = 14.59, against the P30's 130: a saving of 115.41.
    """
    vm = vm_row("vm-one", [attached(0, "data-one", 1024)], zones=None)
    printed = guest_output("L", [("0", ["/data"])], {"/data": 100}, AZURE_KERNEL)
    busy = hour(HOUR_TWO, (20000, 20000), (400e6, 400e6), field="average")
    calls = [
        *azure_inventory([vm], [disk_row("data-one", 1024, "P30")]),
        skus(),
        run_command("vm-one", printed),
        *monitor({"vm-one": {0: [hour(HOUR_ONE, (300, 200), (20e6, 10e6)), busy]}}),
    ]
    return azure_scenario("hour-without-maximum", calls, (True,))


def busiest_minute() -> DiskScenario:
    """Assess a disk whose one busy hour holds a minute of 2,561 IOPS between minutes of 100 and 90: 917 on average.

    The VM is in an availability set, so its pool would go on Premium SSD: 100 GiB used needs 150, three 128 GiB members
    of 500 IOPS. Their 1,500 IOPS hold the average (917 x 1.3 = 1,192.1), and not the busiest minute (2,561 x 1.3 =
    3,329.3): no pool, and no saving.
    """
    vm = vm_row("vm-one", [attached(0, "data-one", 1024)], zones=None, availabilitySet=SET_ID)
    printed = guest_output("L", [("0", ["/data"])], {"/data": 100}, AZURE_KERNEL)
    peak, mean = hour(HOUR_ONE, (2561, 0), (1e6, 0)), hour(HOUR_ONE, (917, 0), (1e6, 0), field="average")
    calls = [
        *azure_inventory([vm], [disk_row("data-one", 1024, "P30")]),
        skus(),
        run_command("vm-one", printed),
        *monitor({"vm-one": {0: [{metric: {**mean[metric], **peak[metric]} for metric in DATA_METRICS}]}}),
    ]
    return azure_scenario("busiest-minute", calls, (True,))


def moved_disks() -> DiskScenario:
    """Assess a VM with a disk that was attached to it in the last 14 days, and one that came from another VM.

    The first was attached to nothing before, so its LUN knows all it did. The second's hours on the other VM are not at
    its LUN, so /logs stays on its disks. The pool takes /data, as the missing disk's scenario: 115.41 a month.
    """
    vm = vm_row("vm-one", [attached(0, "data-one", 1024), attached(1, "data-two", 512)])
    disks = [disk_row("data-one", 1024, "P30"), disk_row("data-two", 512, "P20")]
    printed = guest_output("L", [("0", ["/data"]), ("1", ["/logs"])], {"/data": 100, "/logs": 50}, AZURE_KERNEL)
    one = [hour(HOUR_ONE, (300, 200), (20e6, 10e6))]
    changed: List[Json] = [
        {"id": disk_id("data-one").lower(), "heldBy": ""},
        {"id": disk_id("data-two").lower(), "heldBy": ""},
        {"id": disk_id("data-two").lower(), "heldBy": vm_id("vm-two")},
    ]
    calls = [
        *azure_inventory([vm], disks),
        skus(),
        run_command("vm-one", printed),
        *monitor({"vm-one": {0: one, 1: one}}, *changed),
    ]
    return azure_scenario("moved-disks", calls, (True,))


def malformed_vm() -> DiskScenario:
    """Two VMs read after a yes; one's Run Command answer has no [stdout] part, so only that VM is not read."""
    vms = [vm_row("vm-one", [attached(0, "data-one", 1024)]), vm_row("vm-two", [attached(0, "data-two", 1024)])]
    disks = [disk_row("data-one", 1024, "P30"), disk_row("data-two", 1024, "P30")]
    printed = guest_output("L", [("0", ["/data"])], {"/data": 100}, AZURE_KERNEL)
    status = {"code": "ProvisioningState/succeeded", "level": "Info", "message": "Enable succeeded: no output"}
    calls = [
        *azure_inventory(vms, disks),
        skus(),
        run_command("vm-one", printed),
        az_call(run_command_args("vm-two"), {"value": [status]}),
        *monitor({"vm-one": {0: [hour(HOUR_ONE, (300, 200), (20e6, 10e6))]}, "vm-two": {}}),
    ]
    return azure_scenario("malformed-vm", calls, (True,))


def unreadable_rows() -> DiskScenario:
    """Assess three VMs: one whose row has a data disk without its LUN, one whose disk's row gives its size as a text.

    The first is named and the second's disk has no record; the third's pool takes its P30. Used: 100 GiB, so the pool
    holds 150 GiB: three 64 GiB members and the 8 GiB small one on Premium SSD v2, 200 GB, at 3 x 4.67 + 0.58 = 14.59,
    against the P30's 130: a saving of 115.41. The cost today is the P30's.
    """
    no_lun = {key: value for key, value in attached(0, "data-two", 1024).items() if key != "lun"}
    vms = [
        vm_row("vm-one", [attached(0, "data-one", 1024)]),
        vm_row("vm-two", [no_lun]),
        vm_row("vm-three", [attached(0, "data-three", 1024)]),
    ]
    disks = [
        disk_row("data-one", 1024, "P30"),
        disk_row("data-two", 1024, "P30"),
        {**disk_row("data-three", 1024, "P30"), "sizeGb": "1 TiB"},
    ]
    printed = guest_output("L", [("0", ["/data"])], {"/data": 100}, AZURE_KERNEL)
    calls = [
        *azure_inventory(vms, disks),
        skus(),
        run_command("vm-one", printed),
        *monitor({"vm-one": {0: [hour(HOUR_ONE, (300, 200), (20e6, 10e6))]}, "vm-three": {}}),
    ]
    return azure_scenario("unreadable-rows", calls, (True,))


# ---------------------------------------------------------------- AWS scenarios


def eks_node_tags() -> DiskScenario:
    """Leave out an EKS node for each tag that names its cluster. A stopped instance beside them stays, unread."""
    eks = [
        instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01")], {"eks:cluster-name": "cluster-one"}),
        instance(2, "m6i.2xlarge", [("/dev/sdf", "vol-02")], {"eks:eks-cluster-name": "cluster-one"}),
        instance(3, "m6i.2xlarge", [("/dev/sdf", "vol-03")], {"aws:eks:cluster-name": "cluster-one"}),
        instance(4, "m6i.2xlarge", [("/dev/sdf", "vol-04")], {"kubernetes.io/cluster/cluster-one": "owned"}),
    ]
    stopped = {**instance(5, "m6i.2xlarge", [("/dev/sdf", "vol-05")]), "State": {"Code": 80, "Name": "stopped"}}
    volumes = [volume(f"vol-0{number}", "gp2", 500, 1500) for number in range(1, 6)]
    calls = [
        *region_reads(EU, [*eks, stopped], volumes),
        cluster_list(["cluster-one"]),
        types_call(),
        ssm_online([]),
        *ebs_prices(),
    ]
    return aws_scenario("eks-node-tags", calls)


def self_managed_node() -> DiskScenario:
    """Assess a node of a self-managed cluster that isn't EKS: kept, read after a yes, and its pool goes on gp3.

    Used: 100 GiB, held at 115 GiB (103 GiB with btrfs's 3%, at most 90% full), on two gp3 volumes of 58 GiB at their
    free 3,000 IOPS and 125 MiB/s: 2 x 58 x 0.08 = 9.28, against the gp2's 500 x 0.10 = 50: a saving of 40.72.
    """
    node = instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01")], {"kubernetes.io/cluster/cluster-own": "owned"})
    printed = guest_output("V", [("vol-01", ["/data"])], {"/data": 100}, AWS_KERNEL)
    calls = [
        *region_reads(EU, [node], [root_volume(1), volume("vol-01", "gp2", 500, 1500)]),
        cluster_list(["cluster-one"]),
        types_call(),
        ssm_online(["i-01"]),
        *ssm_read("i-01", printed),
        cloudwatch({"vol-01": (6000, 6000, 600e6, 300e6), "vol-root-01": ()}),
        *ebs_prices(),
    ]
    return aws_scenario("self-managed-node", calls, (True,))


def eks_list_failed() -> DiskScenario:
    """Refuse one region's EKS cluster list: its instance tagged as a cluster's node is named, not assessed."""
    node = instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01")], {"kubernetes.io/cluster/cluster-two": "owned"})
    refused = (
        "An error occurred (AccessDeniedException) when calling the ListClusters operation: User is not authorized "
        "to perform: eks:ListClusters\n"
    )
    calls = [
        *region_reads(EU, [], []),
        *region_reads(US, [node], [root_volume(1), volume("vol-01", "gp2", 500, 1500)]),
        aws_failure(["eks", "list-clusters", "--region", US], refused),
    ]
    return DiskScenario("eks-list-failed", None, AwsScope(ACCOUNT, (EU, US)), calls, (), ())


def no_terminal() -> DiskScenario:
    """Assess an instance Systems Manager reaches, with no terminal to ask on: nothing is read inside it."""
    item = instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01")])
    calls = [
        *region_reads(EU, [item], [root_volume(1), volume("vol-01", "gp2", 500, 1500)]),
        types_call(),
        ssm_online(["i-01"]),
        *ebs_prices(),
    ]
    return aws_scenario("no-terminal", calls, (None,))


def ebs_types() -> DiskScenario:
    """Assess an instance with a gp2, a gp3 and an io1 data volume, read after a yes: its pool goes on gp3.

    Used: 100 + 200 + 140 = 440 GiB, held at 504 GiB, on two gp3 volumes of 252 GiB. The peak of 255 MB/s
    (243.2 MiB/s) x 1.3 shared by two is 159 MiB/s each, held to 156 by the type's 312 MiB/s; at 3,000 IOPS each
    costs 252 x 0.08 + 31 x 0.04 = 21.40, 42.80 in all. The volumes cost 50 + 80 + 50 + 4,000 x 0.06 = 420, so the
    saving is 377.20.
    """
    item = instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01"), ("/dev/sdg", "vol-02"), ("/dev/sdh", "vol-03")])
    volumes = [
        root_volume(1),
        volume("vol-01", "gp2", 500, 1500),
        volume("vol-02", "gp3", 1000, 3000, 125),
        volume("vol-03", "io1", 400, 4000),
    ]
    used = {"/data": 100, "/logs": 200, "/db": 140}
    printed = guest_output("V", [("vol-01", ["/data"]), ("vol-02", ["/logs"]), ("vol-03", ["/db"])], used, AWS_KERNEL)
    calls = [
        *region_reads(EU, [item], volumes),
        types_call(),
        ssm_online(["i-01"]),
        *ssm_read("i-01", printed),
        cloudwatch(
            {
                "vol-01": (12000, 6000, 1.2e9, 0.6e9),
                "vol-02": (30000, 30000, 3e9, 1.5e9),
                "vol-03": (120000, 60000, 6e9, 3e9),
                "vol-root-01": (),
            }
        ),
        *ebs_prices(),
    ]
    return aws_scenario("ebs-types", calls, (True,))


def xen_type() -> DiskScenario:
    """Assess an instance of a Xen type: a pool needs a Nitro type, so it is not read inside."""
    item = instance(1, "m4.xlarge", [("/dev/sdf", "vol-01")])
    calls = [
        *region_reads(EU, [item], [root_volume(1), volume("vol-01", "gp2", 500, 1500)]),
        types_call(),
        ssm_online(["i-01"]),
        *ebs_prices(),
    ]
    return aws_scenario("xen-type", calls)


def no_ssm() -> DiskScenario:
    """Assess an instance Systems Manager doesn't manage: the run can't read inside it, so nothing is asked."""
    item = instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01")])
    calls = [
        *region_reads(EU, [item], [root_volume(1), volume("vol-01", "gp2", 500, 1500)]),
        types_call(),
        ssm_online([]),
        *ebs_prices(),
    ]
    return aws_scenario("no-ssm", calls)


def unreadable_records() -> DiskScenario:
    """Assess four instances where a record of each of their lists can't be read.

    i-02's record has no network interfaces and i-03's names no root volume, so each is named. i-04's volume doesn't say
    whether it is shared, so it has no record. An instance type without its vCPUs and a Systems Manager entry that names
    no instance change nothing. i-01's pool takes its gp2, as the self-managed node's: a saving of 40.72. The cost today
    is that gp2's 50.
    """
    items = [instance(number, "m6i.2xlarge", [("/dev/sdf", f"vol-0{number}")]) for number in (1, 2, 3, 4)]
    del items[1]["NetworkInterfaces"], items[2]["RootDeviceName"]
    volumes = [root_volume(1), *(volume(f"vol-0{number}", "gp2", 500, 1500) for number in (1, 2, 3, 4))]
    del volumes[4]["MultiAttachEnabled"]
    odd_type = {key: value for key, value in NITRO_TYPE.items() if key != "VCpuInfo"}
    unmeasured: Dict[str, Sequence[float]] = dict.fromkeys(
        ("vol-03", "vol-04", "vol-root-01", "vol-root-03", "vol-root-04"), ()
    )
    printed = guest_output("V", [("vol-01", ["/data"])], {"/data": 100}, AWS_KERNEL)
    calls = [
        *region_reads(EU, items, volumes),
        aws_call(["ec2", "describe-instance-types", "--region", EU], {"InstanceTypes": [odd_type, NITRO_TYPE]}),
        aws_call(SSM_ONLINE_ARGS, {"InstanceInformationList": [{"PingStatus": "Online"}, {"InstanceId": "i-01"}]}),
        *ssm_read("i-01", printed),
        cloudwatch({"vol-01": (6000, 6000, 600e6, 300e6), **unmeasured}),
        *ebs_prices(),
    ]
    return aws_scenario("unreadable-records", calls, (True,))


SCENARIOS = (
    linux_vm(),
    shared_disk(),
    priced_and_unpriced(),
    windows(),
    managed_group(),
    aks_node(),
    eks_node_tags(),
    self_managed_node(),
    eks_list_failed(),
    managed_groups_failed(),
    missing_disk_record(),
    too_few_slots(),
    declined(),
    no_terminal(),
    ebs_types(),
    xen_type(),
    no_ssm(),
    hour_without_maximum(),
    busiest_minute(),
    moved_disks(),
    malformed_vm(),
    unreadable_rows(),
    unreadable_records(),
)
