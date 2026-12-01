"""Made-up resources that nothing uses, and the answers the reads of such resources get."""

from typing import Dict, List, Sequence, Tuple

from tests.replay.balancers import listed_price
from tests.replay.disks import END, START, graph_args
from tests.replay.kubernetes import NODE_GROUP, fee_item, price_list, retail_prices
from tests.replay.recording import Call, Fetch
from tests.replay.scenarios import ACCOUNT, EU, GROUP, REGION, SUB, Json, aws_call, az_call
from tests.unit.clis import answer, get_metric_data
from zoorik.cloud.aws import METRIC_TOTALS, VPN_FIELDS, CloudWatchSeries
from zoorik.cloud.azure import RESOURCES_QUERY
from zoorik.pricing.price_list import ELB_PRICES
from zoorik.pricing.unused_prices import ADDRESSES, ALL_REGIONS, NAT_GATEWAYS, VPC_PRICES

# Each kind's command, and the key its records are under. Load balancers have an answer of their own.
LISTS: Dict[str, Tuple[List[str], str]] = {
    "addresses": (["ec2", "describe-addresses"], "Addresses"),
    "classic": (["elb", "describe-load-balancers"], "LoadBalancerDescriptions"),
    "gateways": (["ec2", "describe-nat-gateways"], "NatGateways"),
    "vpns": (["ec2", "describe-vpn-connections", "--query", VPN_FIELDS], "VpnConnections"),
    "reservations": (["ec2", "describe-capacity-reservations"], "CapacityReservations"),
}


def azure_row(name: str, kind: str, group: str = GROUP, **fields: object) -> Json:
    """Make a resource of the subscription, in a resource group, as Resource Graph gives it."""
    identity = f"/subscriptions/{SUB}/resourceGroups/{group}/providers/{kind}/{name}"
    kept = {"id": identity, "name": name, "type": kind.lower(), "subscriptionId": SUB}
    return {**kept, "resourceGroup": group, "location": REGION, "offer": "PayAsYouGo_2014-09-01", **fields}


def azure_resources(*rows: Json) -> Call:
    """Make the subscription's resources that may be unused."""
    return az_call(graph_args(RESOURCES_QUERY), {"data": list(rows)})


# The cluster that manages the resource group of its machines, in which there is a NAT gateway with no subnet, and an
# address of the customer's own that is attached to nothing.
CLUSTER_ROW = azure_row("one", "Microsoft.ContainerService/managedClusters", restriction=None)
STANDARD = {"name": "Standard", "tier": "Regional"}
FREE_ADDRESS = azure_row(
    "ip-free", "Microsoft.Network/publicIPAddresses", sku=STANDARD, allocation="Static", version="IPv4"
)
FREE_GATEWAY = azure_row("nat-free", "Microsoft.Network/natGateways", NODE_GROUP, sku={"name": "Standard"}, subnets=0)
AZURE_UNUSED = (CLUSTER_ROW, FREE_ADDRESS, FREE_GATEWAY)


def azure_unused_prices() -> List[Fetch]:
    """Make the prices of AZURE_UNUSED: $0.005 an hour for the address, and $0.045 for the NAT gateway."""
    kinds = "(priceType eq 'Consumption' or priceType eq 'DevTestConsumption')"
    address = fee_item(ADDRESSES, "IP Addresses", "Standard IPv4 Static Public IP", 0.005)
    gateway = fee_item(NAT_GATEWAYS, "NAT Gateway", "Standard Gateway", 0.045)
    return [
        retail_prices(f"serviceName eq '{ADDRESSES}' and {kinds}", address),
        retail_prices(f"serviceName eq '{NAT_GATEWAYS}' and {kinds}", gateway, region=ALL_REGIONS),
    ]


def aws_resources(**records: Sequence[Json]) -> List[Call]:
    """Make the lists of the region's resources that may be unused, beside its load balancers: each kind's, or none."""
    return [
        aws_call([*argv, "--region", EU], {key: list(records.get(kind, ()))}) for kind, (argv, key) in LISTS.items()
    ]


def network_balancer(name: str) -> Json:
    """Make a Network Load Balancer."""
    arn = f"arn:aws:elasticloadbalancing:{EU}:{ACCOUNT}:loadbalancer/net/{name}/1"
    zones = [{"ZoneName": f"{EU}a"}, {"ZoneName": f"{EU}b"}]
    return {"LoadBalancerArn": arn, "LoadBalancerName": name, "Type": "network", "AvailabilityZones": zones}


def no_traffic(name: str) -> Call:
    """Make CloudWatch's answer about a Network Load Balancer that nothing came to in the 336 hours of the window."""
    metrics = ("ConsumedLCUs", "NewFlowCount")
    dimension = (("LoadBalancer", f"net/{name}/1"),)
    asked = [CloudWatchSeries("AWS/NetworkELB", metric, dimension, 3600, "Sum") for metric in metrics]
    totals = {"StatusCode": "Complete", "Periods": 336, "Sum": 0.0, "Least": 0.0}
    argv = get_metric_data(asked, START, END, "--query", METRIC_TOTALS, "--region", EU)
    return answer(argv, {"MetricDataResults": [{"Id": f"m{n}", **totals} for n in range(len(metrics))]})


def aws_unused_prices() -> List[Call]:
    """Make the prices of an address attached to nothing, $0.005 an hour, and of a Network Load Balancer, $0.0252."""
    region, network = ("regionCode", EU), ("operation", "LoadBalancing:Network")
    return [
        price_list(VPC_PRICES, [region], [listed_price("PublicIPv4:IdleAddress", "Hrs", "0.005")]),
        price_list(ELB_PRICES, [region, network], [listed_price("LoadBalancerUsage", "Hrs", "0.0252")]),
    ]


def aws_unused(balancer: str) -> List[Call]:
    """Make an address attached to nothing, and what is read of a Network Load Balancer with no traffic but its list."""
    address: Json = {"PublicIp": "203.0.113.7", "AllocationId": "eipalloc-1", "PublicIpv4Pool": "amazon"}
    return [*aws_resources(addresses=[address]), no_traffic(balancer), *aws_unused_prices()]
