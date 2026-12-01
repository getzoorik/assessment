"""Made-up VMs and disks for the account part of the whole command, the bills, and the answers each read gets for them.

What a VM and its disks did is over the 14 days before the run, and a bill is of the 30 whole days that end 3 days
before it.
"""

import json
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Mapping, Optional, Sequence

from tests.replay.bills import COMPUTE, COSTS_URL, AccountBill, Group, Row, cost_and_usage, cost_month, cost_page
from tests.replay.bills import cost_query as bill_query
from tests.replay.disks import (
    CLOUDWATCH_HOUR,
    DISK_ITEMS,
    END,
    GIB,
    HOUR_ONE,
    START,
    azure_inventory,
    changes,
    disk_prices,
    disk_row,
    graph_args,
    metric_data,
    monitor_args,
    retail_item,
    series,
    vm_id,
    vm_metrics,
    vm_row,
    volume,
)
from tests.replay.kubernetes import (
    D4S,
    NODE_GROUP,
    containers,
    machine_item,
    price_list,
    product,
    set_machine,
    sized,
    vm_type,
)
from tests.replay.recording import Call
from tests.replay.scenarios import ACCOUNT, EU, GROUP, SUB, Json, aws_call, az_call, call, instance
from tests.replay.unused import azure_resources
from tests.unit.clis import get_metric_data
from zoorik.cloud.aws import CloudWatchSeries
from zoorik.cloud.azure import AUTOSCALE_QUERY, SCALE_SET_QUERY, SET_VM_QUERY
from zoorik.cloud.cli import Window
from zoorik.metrics.azure import MACHINE_METRICS
from zoorik.pricing.machines import ON_DEMAND_TERMS, System

# The 30 days of the bills of a run on 5 January 2026.
BILL_DAYS = Window(datetime(2025, 12, 4, tzinfo=timezone.utc), datetime(2026, 1, 3, tzinfo=timezone.utc))
D8S_V5, D8AS_V5, D4PS_V5 = "Standard_D8s_v5", "Standard_D8as_v5", "Standard_D4ps_v5"
# The first hour of the metric window, and how many it has.
FIRST_HOUR = datetime(2025, 12, 22, 9, tzinfo=timezone.utc)
WINDOW_HOURS = 336
MADE = "2024-01-15T08:00:00+00:00"

# ---------------------------------------------------------------- Azure answers

# The resource group of a cluster's machines, which AKS manages.
CLUSTER_ID = f"/subscriptions/{SUB}/resourcegroups/{GROUP}/providers/microsoft.containerservice/managedclusters/one"
NODES: Json = {"subscriptionId": SUB, "name": NODE_GROUP, "managedBy": CLUSTER_ID}


def azure_account(vms: Sequence[Json] = (), disks: Sequence[Json] = (), nodes: Sequence[str] = ()) -> List[Call]:
    """Make what Resource Graph says of the subscription's VMs and disks, of what they are in, and of the rest.

    It has no scale set but a cluster's, whose machines are called nodes, and no other resource.
    """
    return [
        *azure_inventory(vms, disks, [NODES])[1:],
        *containers(),
        changes(),
        az_call(graph_args(SET_VM_QUERY), {"data": [set_machine(name) for name in nodes]}),
        az_call(graph_args(SCALE_SET_QUERY), {"data": []}),
        az_call(graph_args(AUTOSCALE_QUERY), {"data": []}),
        azure_resources(),
    ]


def azure_bill(*rows: Row) -> Call:
    """Make the subscription's bill: what is paid, the quantity, the pricing model and the meter of each row."""
    return call(bill_query(COSTS_URL, BILL_DAYS), json.dumps(cost_page(rows)))


def vm_series(cpu: float, memory_left: float) -> List[Json]:
    """Make the series of a VM that ran all of the window: its busiest minute's % of CPU, and the GiB it had left.

    Its OS disk did 100 operations and 5 MB a second in its busiest minute, and 1 operation and 256 KiB on average.
    """
    hours = [f"{FIRST_HOUR + timedelta(hours=number):%Y-%m-%dT%H:%M:%SZ}" for number in range(WINDOW_HOURS)]
    disk = [(100.0, 1.0), (0.0, 0.0), (5e6, 256 * 1024.0), (0.0, 0.0)]
    points: List[List[Json]] = [
        [{"timeStamp": hour, "maximum": cpu, "count": 120} for hour in hours],
        [{"timeStamp": HOUR_ONE, "minimum": memory_left * GIB}],
        [{"timeStamp": HOUR_ONE, "maximum": 6e6, "count": 60}],
        *([{"timeStamp": HOUR_ONE, "maximum": most, "average": mean}] for most, mean in disk),
    ]
    return [series(metric, {None: found}) for metric, found in zip(MACHINE_METRICS, points)]


def vm_use(vms: Mapping[str, Optional[List[Json]]]) -> Call:
    """Make Azure Monitor's answer about VMs, each with its series; None for one that did nothing."""
    args = monitor_args(list(vms), MACHINE_METRICS, aggregation="Maximum,Minimum,Average,Count")
    return az_call(args, {"values": [vm_metrics(vm, found or []) for vm, found in vms.items()]})


def for_a_year(sku: str, hourly: float) -> Json:
    """Make a reservation of a machine type for a year, at a price an hour."""
    return {**machine_item(sku, "Virtual Machines", sku, hourly * 8760), "reservationTerm": "1 Year"}


# A D8s v5 costs $0.40 an hour, or $0.26 for a year; a D4ps v5, an ARM one, $0.16.
D8S_ITEMS = (
    {**machine_item(D8S_V5, "Virtual Machines Dsv5 Series", "D8s v5", 0.4), "meterId": "meter-d8s"},
    for_a_year(D8S_V5, 0.26),
)
D4PS_ITEM = machine_item(D4PS_V5, "Virtual Machines Dpsv5 Series", "D4ps v5", 0.16)
D8S_SIZE = vm_type(D8S_V5, "standardDSv5Family", {**sized(8, 32), "MaxDataDiskCount": "16"})
# A D8as v5 costs $0.36 an hour, and has half a D8s v5's disk speed.
D8AS_ITEM = machine_item(D8AS_V5, "Virtual Machines Dasv5 Series", "D8as v5", 0.36)
HALF_SPEED = {"UncachedDiskIOPS": "6400", "UncachedDiskBytesPerSecond": "145000000", "MaxDataDiskCount": "16"}
D8AS_SIZE = vm_type(D8AS_V5, "standardDASv5Family", {**sized(8, 32), **HALF_SPEED})
# A Standard SSD's E10 costs $10 a month, and $0.002 for 10,000 operations.
ACCOUNT_DISK_PRICES = disk_prices(
    *DISK_ITEMS,
    {**retail_item("Premium SSD Managed Disks", "P10 LRS Disk", "1/Month", 20.0), "meterId": "meter-p10"},
    retail_item("Standard SSD Managed Disks", "E10 LRS Disk", "1/Month", 10.0),
    retail_item("Standard SSD Managed Disks", "E10 LRS Disk Operations", "10K", 0.002),
)
# A VM for tests, whose OS disk of 128 GB is on a tier above its size's; a VM that was shut down from inside; a disk
# that nothing holds.
BUILD = vm_row("vm-build", [], tags={"env": "dev"})
STOPPED = vm_row("vm-stopped", [], size=D4S, power="PowerState/stopped")
BUILD_DISK: Json = {**disk_row("vm-build-os", 128, "P15"), "holder": vm_id("vm-build"), "osType": "Linux"}
FREE_DISK: Json = {**disk_row("disk-free", 128, "P10"), "state": "Unattached"}

# ---------------------------------------------------------------- AWS answers


def started(record: Json) -> Json:
    """Give an instance with the time it was started at, long before the metric window."""
    return {**record, "LaunchTime": MADE}


def on_instance(record: Json, number: int, own: bool = False) -> Json:
    """Give a volume, made long ago, as instance i-0<number> holds it; own is whether it goes when that goes."""
    holder = {"InstanceId": f"i-0{number}", "DeleteOnTermination": own}
    return {**record, "CreateTime": MADE, "Attachments": [holder]}


# An instance for tests, whose root volume of 200 GB is on gp2, and a volume that nothing holds.
BATCH = started(instance(9, "m6i.xlarge", [], {"Name": "vm-batch", "Environment": "dev"}))
BATCH_VOLUME = on_instance(volume("vol-root-09", "gp2", 200, 600), 9, own=True)
FREE_VOLUME: Json = {**volume("vol-free", "gp2", 100, 300), "State": "available", "CreateTime": MADE}


def instance_use(instances: Mapping[str, Optional[float]]) -> List[Call]:
    """Make CloudWatch's answers about the region's instances: the busiest minute's % of CPU of those that ran all day.

    Of the others it has nothing, and no instance's agent reports its memory.
    """
    hours = [f"{FIRST_HOUR + timedelta(hours=number):%Y-%m-%dT%H:%M:%S}+00:00" for number in range(WINDOW_HOURS)]
    asked: List[CloudWatchSeries] = []
    found: List[Dict[str, float]] = []
    for name, cpu in sorted(instances.items()):
        for metric in ("CPUUtilization", "NetworkIn", "NetworkOut"):
            short = cpu is None and metric == "CPUUtilization"
            asked.append(CloudWatchSeries("AWS/EC2", metric, (("InstanceId", name),), 300 if short else 3600))
            sent = {CLOUDWATCH_HOUR: 6e6}
            found.append({} if cpu is None else dict.fromkeys(hours, cpu) if metric == "CPUUtilization" else sent)
    agents = ["cloudwatch", "list-metrics", "--namespace", "CWAgent", "--metric-name", "mem_used_percent"]
    return [
        call(get_metric_data(asked, START, END, "--region", EU), json.dumps(metric_data(found))),
        aws_call([*agents, "--region", EU], {"Metrics": []}),
    ]


def spot_group(name: str) -> Call:
    """Make the region's Auto Scaling groups: one, of one to three spot instances."""
    record: Json = {"AutoScalingGroupName": name, "MinSize": 1, "MaxSize": 3, "MixedInstancesPolicy": {}}
    return aws_call(["autoscaling", "describe-auto-scaling-groups", "--region", EU], {"AutoScalingGroups": [record]})


def sold(machine_type: str, hourly: str, one_year: str) -> str:
    """Make one Price List product of a machine type, with its price an hour on demand and for a year."""

    def term(price: str) -> Json:
        return {"priceDimensions": {"dimension-one": {"unit": "Hrs", "pricePerUnit": {"USD": price}}}}

    for_year = {"LeaseContractLength": "1yr", "OfferingClass": "standard", "PurchaseOption": "No Upfront"}
    reserved = {**term(one_year), "termAttributes": for_year}
    terms = {"OnDemand": {"term-one": term(hourly)}, "Reserved": {"term-two": reserved}}
    attributes = {"instanceType": machine_type, "regionCode": EU, "usagetype": f"EU-BoxUsage:{machine_type}"}
    return json.dumps({"product": {"attributes": attributes}, "terms": terms})


def ec2_list() -> Call:
    """Make the region's on-demand Price List: an m6i.2xlarge costs $0.40 an hour, or $0.28 for a year."""
    products = [product("m6i.large", "0.1000000000"), product("m6i.xlarge", "0.2000000000")]
    terms = (("regionCode", EU), *ON_DEMAND_TERMS[System.LINUX])
    return price_list("AmazonEC2", terms, [*products, sold("m6i.2xlarge", "0.4000000000", "0.2800000000")])


def aws_bill(used: Sequence[Group] = (), committed: Sequence[Group] = (), disks: Sequence[Group] = ()) -> List[Call]:
    """Make the account's bill: the lines of its machines, of those a commitment pays for, and of its disks."""
    bill, by_machine = AccountBill(ACCOUNT, BILL_DAYS), ["USAGE_TYPE", "OPERATION"]
    asked = [
        (COMPUTE, ["Usage"], by_machine, used),
        (COMPUTE, ["DiscountedUsage", "SavingsPlanCoveredUsage"], by_machine, committed),
        ("EC2 - Other", ["Usage"], ["USAGE_TYPE"], disks),
    ]
    return [
        call(cost_and_usage(service, kinds, groups, bill=bill), json.dumps({"ResultsByTime": [cost_month(found)]}))
        for service, kinds, groups, found in asked
    ]
