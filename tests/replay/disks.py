"""Made-up VMs, instances and their disks, and the answers each read of them gets.

Names, ids and prices are neutral and round, so each figure a golden holds can be worked out by hand from these
answers.
"""

import json
import urllib.parse
from typing import AbstractSet, Dict, List, Mapping, Optional, Sequence, Tuple

from tests.replay.recording import Body, Call, Fetch
from tests.replay.scenarios import (
    EU,
    GROUP,
    REGION,
    SUB,
    Json,
    aws_call,
    az_call,
)
from zoorik.cloud import azure as azure_cloud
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

# Each Premium SSD and Standard SSD tier the scenarios use: its IOPS and MB/s, as Azure sets them on the disk record.
TIER_PERFORMANCE = {
    "P10": (500, 100),
    "P15": (1100, 125),
    "P20": (2300, 150),
    "P30": (5000, 200),
    "E30": (500, 60),
}


# ---------------------------------------------------------------- Azure answers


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


# ---------------------------------------------------------------- The Linux VM

LINUX_VM = vm_row("vm-one", [attached(0, "data-one", 1024), attached(1, "data-two", 512)])


# The data disks of the Linux VM.
LINUX_DISKS = (disk_row("data-one", 1024, "P30"), disk_row("data-two", 512, "P20"))
