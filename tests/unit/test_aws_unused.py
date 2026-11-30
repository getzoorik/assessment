"""AWS's resources that nothing uses: each kind's own test, and what each is charged."""

import json
from datetime import datetime, timezone
from typing import Dict, List, Mapping, Sequence, Tuple

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, answer, aws, failing
from zoorik.account.aws_unused import AwsUnused
from zoorik.account.unused import Found
from zoorik.cloud.aws import METRIC_TOTALS, VPN_FIELDS, AwsCli, AwsScope
from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS
from zoorik.cloud.started import StartedCommands
from zoorik.errors import PriceNotFound
from zoorik.pricing.unused_prices import AwsMeter
from zoorik.savings import Item, Kind, Place

Row = Dict[str, object]
ACCOUNT = "111122223333"
REGION = "eu-west-1"
# Fourteen days, which have 336 hours.
WINDOW = Window(datetime(2026, 1, 5, 9, tzinfo=timezone.utc), datetime(2026, 1, 19, 9, tzinfo=timezone.utc))
# Each kind's command, and the key its records are under.
COMMANDS = {
    "addresses": (("ec2", "describe-addresses"), "Addresses"),
    "balancers": (("elbv2", "describe-load-balancers"), "LoadBalancers"),
    "classic": (("elb", "describe-load-balancers"), "LoadBalancerDescriptions"),
    "gateways": (("ec2", "describe-nat-gateways"), "NatGateways"),
    "tables": (("ec2", "describe-route-tables"), "RouteTables"),
    "vpns": (("ec2", "describe-vpn-connections", "--query", VPN_FIELDS), "VpnConnections"),
    "reservations": (("ec2", "describe-capacity-reservations"), "CapacityReservations"),
}


def balancer_meter(operation: str, usage: str = "LoadBalancerUsage") -> AwsMeter:
    """Give the price of a load balancer's hours."""
    return AwsMeter("AWSELB", (("operation", operation),), usage)


def vpn_meter(usage: str) -> AwsMeter:
    """Give the price of a VPN connection's hours."""
    return AwsMeter("AmazonVPC", (("operation", "CreateVpnConnection"),), usage)


def machine_meter(machine: str, operation: str, usage: str) -> AwsMeter:
    """Give the price of a reserved machine that no instance is in."""
    terms = (("instanceType", machine), ("operation", operation), ("capacitystatus", "UnusedCapacityReservation"))
    return AwsMeter("AmazonEC2", terms, f"{usage}:{machine}")


# The operation AWS lists each platform's price under, as its billing details of an AMI give them.
OPERATIONS = {
    "Linux/UNIX": "RunInstances",
    "Red Hat Enterprise Linux": "RunInstances:0010",
    "RHEL with HA": "RunInstances:1010",
    "RHEL with HA and SQL Server Standard": "RunInstances:1014",
    "RHEL with HA and SQL Server Enterprise": "RunInstances:1110",
    "RHEL with SQL Server Standard": "RunInstances:0014",
    "RHEL with SQL Server Web": "RunInstances:0210",
    "RHEL with SQL Server Enterprise": "RunInstances:0110",
    "Linux with SQL Server Enterprise": "RunInstances:0100",
    "Linux with SQL Server Standard": "RunInstances:0004",
    "Linux with SQL Server Web": "RunInstances:0200",
    "SUSE Linux": "RunInstances:000g",
    "Ubuntu Pro": "RunInstances:0g00",
    "Windows": "RunInstances:0002",
    "Windows with SQL Server Enterprise": "RunInstances:0102",
    "Windows with SQL Server Standard": "RunInstances:0006",
    "Windows with SQL Server Web": "RunInstances:0202",
}
# The hourly list prices, the same in every region.
PRICES = {
    **{machine_meter("r5.large", operation, "UnusedBox"): 1.0 + n for n, operation in enumerate(OPERATIONS.values())},
    AwsMeter("AmazonVPC", (), "PublicIPv4:IdleAddress"): 0.005,
    balancer_meter("LoadBalancing:Application"): 0.0225,
    balancer_meter("LoadBalancing:Network"): 0.02,
    balancer_meter("LoadBalancing:Gateway"): 0.0125,
    balancer_meter("LoadBalancing"): 0.025,
    balancer_meter("LoadBalancing:Application", "Outposts-LoadBalancerUsage"): 0.03,
    AwsMeter("AmazonEC2", (("operation", "NatGateway"),), "NatGateway-Hours"): 0.045,
    AwsMeter("AmazonEC2", (("operation", "RegionalNatGateway"),), "RegionalNatGateway-Hours"): 0.05,
    vpn_meter("VPN-Usage-Hours:ipsec.1"): 0.05,
    vpn_meter("VPN-large-Usage-Hours:ipsec.1"): 0.6,
    vpn_meter("VPN-concentrator-site-Usage-Hours:ipsec.1"): 0.01,
    machine_meter("m5.large", "RunInstances", "UnusedBox"): 0.096,
    machine_meter("m5.large", "RunInstances", "UnusedDed"): 0.102,
    machine_meter("m5.large", "RunInstances:0002", "UnusedBox"): 0.188,
}


class Prices:
    """AWS's hourly list prices, from the table."""

    def hourly(self, region: str, meter: AwsMeter) -> float:
        """Give the meter's price."""
        if meter not in PRICES:
            raise PriceNotFound(f"no {meter.usage} list price in {region}")
        return PRICES[meter]


def address(**changes: object) -> Row:
    """Make an Elastic IP address that is attached to nothing, with changes."""
    return {"PublicIp": "203.0.113.7", "AllocationId": "eipalloc-1", "PublicIpv4Pool": "amazon", **changes}


def balancer(kind: str = "application", path: str = "app/front/1a2b", **changes: object) -> Row:
    """Make a load balancer of a kind in two zones, with changes; its metrics name it by path."""
    arn = f"arn:aws:elasticloadbalancing:eu-west-1:{ACCOUNT}:loadbalancer/{path}"
    zones: List[Row] = [{"ZoneName": "eu-west-1a"}, {"ZoneName": "eu-west-1b"}]
    fields: Row = {"LoadBalancerArn": arn, "LoadBalancerName": "front", "Type": kind, "AvailabilityZones": zones}
    return {**fields, **changes}


def classic(**changes: object) -> Row:
    """Make a Classic Load Balancer with no instances, made as the window started, with changes."""
    return {"LoadBalancerName": "old", "Instances": [], "CreatedTime": "2026-01-05T09:00:00.840000+00:00", **changes}


def gateway(**changes: object) -> Row:
    """Make an available NAT gateway in one zone, with changes."""
    return {"NatGatewayId": "nat-1", "State": "available", "AvailabilityMode": "zonal", **changes}


def table(*gateways: str) -> Row:
    """Make a route table with a local route, and one to each of gateways."""
    routes: List[Row] = [{"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "local"}]
    return {"Routes": [*routes, *({"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": each} for each in gateways)]}


def vpn(**changes: object) -> Row:
    """Make an available VPN connection, with changes."""
    fields: Row = {"VpnConnectionId": "vpn-1", "State": "available", "VpnConcentratorId": None}
    return {**fields, "TunnelBandwidth": "standard", **changes}


def reservation(**changes: object) -> Row:
    """Make a reservation of three m5.large that two instances could start in now, with changes."""
    record: Row = {
        "CapacityReservationId": "cr-1",
        "OwnerId": ACCOUNT,
        "State": "active",
        "ReservationType": "default",
        "InstanceType": "m5.large",
        "InstancePlatform": "Linux/UNIX",
        "Tenancy": "default",
        "TotalInstanceCount": 3,
        "AvailableInstanceCount": 2,
    }
    return {**record, **changes}


def metric(namespace: str, name: str, dimension: str, value: str, stat: str) -> Row:
    """Make the query of a metric, with no id yet."""
    asked = {"Namespace": namespace, "MetricName": name, "Dimensions": [{"Name": dimension, "Value": value}]}
    return {"Metric": asked, "Period": 3600, "Stat": stat}


def balancer_metrics(namespace: str, came: str, path: str) -> List[Row]:
    """Make the two queries of a load balancer."""
    return [metric(namespace, name, "LoadBalancer", path, "Sum") for name in ("ConsumedLCUs", came)]


HOSTS = [
    metric("AWS/ELB", name, "LoadBalancerName", "old", "Maximum") for name in ("HealthyHostCount", "UnHealthyHostCount")
]
TUNNELS = metric("AWS/VPN", "TunnelState", "VpnId", "vpn-1", "Maximum")
FREE = metric("AWS/EC2CapacityReservations", "AvailableInstanceCount", "CapacityReservationId", "cr-1", "Minimum")
FRONT = balancer_metrics("AWS/ApplicationELB", "NewConnectionCount", "app/front/1a2b")
# A metric whose 336 hours are all 0, and one with no figure in any hour.
ZERO: Row = {"StatusCode": "Complete", "Hours": 336, "Sum": 0.0, "Least": 0.0}
NONE: Row = {"StatusCode": "Complete", "Hours": 0, "Sum": 0, "Least": None}


def metrics_argv(queries: Sequence[Row], region: str) -> List[str]:
    """Give the GetMetricData command of queries in a region."""
    numbered = json.dumps([{"Id": f"m{n}", "MetricStat": query} for n, query in enumerate(queries)])
    asked = ("cloudwatch", "get-metric-data", "--metric-data-queries", numbered)
    window = ("--start-time", "2026-01-05T09:00:00Z", "--end-time", "2026-01-19T09:00:00Z")
    return aws(*asked, *window, "--query", METRIC_TOTALS, "--region", region)


def metrics(queries: Sequence[Row], *results: Row) -> Call:
    """Make the GetMetricData call of queries in REGION, and the answer that gives each its result."""
    numbered = [{"Id": f"m{n}", **result} for n, result in enumerate(results)]
    return answer(metrics_argv(queries, REGION), {"MetricDataResults": numbered})


def list_argv(kind: str, region: str) -> List[str]:
    """Give the command that lists a kind of a region."""
    return aws(*COMMANDS[kind][0], "--region", region)


def lists(region: str, records: Mapping[str, Sequence[Row]], *, without: Tuple[str, ...] = ()) -> List[Call]:
    """Make the calls that list a region's resources, each kind's records or none, without the kinds named."""
    return [
        answer(list_argv(kind, region), {key: list(records.get(kind, ()))})
        for kind, (_, key) in COMMANDS.items()
        if kind not in without
    ]


def still(done: int, total: int) -> None:
    """Show no progress."""


class AwsUnusedTest(CloudTestCase):
    """Reads made-up resources through made-up aws answers."""

    def run_in(self, regions: Tuple[str, ...], calls: Sequence[Call], taken: Tuple[str, ...] = ()) -> Found:
        """Find the unused resources of regions through calls, without the load balancers taken."""
        host, _ = self.host(calls)
        cli = AwsCli(host, StartedCommands())
        return AwsUnused(cli, Prices(), AwsScope(ACCOUNT, regions), WINDOW, frozenset(taken)).read(still)

    def found(self, calls: Sequence[Call] = (), **records: Sequence[Row]) -> Found:
        """Find the unused resources of REGION among records, with the metrics that calls give."""
        return self.run_in((REGION,), [*lists(REGION, records), *calls])

    def assert_unused(
        self, name: str, dollars: float, change: str, calls: Sequence[Call] = (), **records: Sequence[Row]
    ) -> None:
        """Check that of records only the one named is unused, and what it costs a month."""
        item = Item(Kind.RESOURCE, name, Place(AWS, ACCOUNT, REGION), change, dollars)
        self.assertEqual(self.found(calls, **records), Found((item,), ()))

    def assert_used(self, calls: Sequence[Call] = (), **records: Sequence[Row]) -> None:
        """Check that none of records counts, and that nothing is said of them."""
        self.assertEqual(self.found(calls, **records), Found((), ()))

    def assert_not_counted(self, reason: str, calls: Sequence[Call] = (), **records: Sequence[Row]) -> None:
        """Check that none of records counts, and why one doesn't."""
        self.assertEqual(self.found(calls, **records), Found((), (reason,)))


class AddressTest(AwsUnusedTest):
    """Elastic IP addresses."""

    def test_an_address_attached_to_nothing_is_unused(self) -> None:
        """0.005 x 730 = $3.65."""
        self.assert_unused("203.0.113.7", 3.65, "public IP attached to nothing", addresses=[address()])

    def test_an_address_in_use_stays(self) -> None:
        """One that is associated, also with a stopped instance, or that an AWS service manages."""
        self.assert_used(addresses=[address(AssociationId="eipassoc-1")])
        self.assert_used(addresses=[address(ServiceManaged="alb")])

    def test_an_address_of_the_accounts_own_is_free(self) -> None:
        """AWS charges for its own addresses only; one of another pool, or of none, may be the account's."""
        self.assert_used(addresses=[address(PublicIpv4Pool="ipv4pool-ec2-1")])
        self.assert_used(addresses=[{"CarrierIp": "203.0.113.9", "AllocationId": "eipalloc-2"}])


class BalancerTest(AwsUnusedTest):
    """Load balancers."""

    WHY = "load balancer with no traffic in 14 days"

    def test_one_with_no_traffic_in_any_hour_is_unused(self) -> None:
        """Application: 0.0225 x 730 = $16.425, $16.43. Its connections are reported only where there are some."""
        for came in ZERO, NONE:
            with self.subTest(came):
                self.assert_unused("front", 16.43, self.WHY, [metrics(FRONT, ZERO, came)], balancers=[balancer()])

    def test_each_kind_has_metrics_and_a_price_of_its_own(self) -> None:
        """Network: 0.02 x 730 = $14.60. Gateway, charged in each of its zones: 2 x 0.0125 x 730 = $18.25."""
        net = balancer_metrics("AWS/NetworkELB", "NewFlowCount", "net/front/1a2b")
        mine = balancer("network", "net/front/1a2b")
        self.assert_unused("front", 14.6, self.WHY, [metrics(net, ZERO, ZERO)], balancers=[mine])
        gwy = balancer_metrics("AWS/GatewayELB", "NewFlowCount", "gwy/front/1a2b")
        mine = balancer("gateway", "gwy/front/1a2b")
        self.assert_unused("front", 18.25, self.WHY, [metrics(gwy, ZERO, NONE)], balancers=[mine])

    def test_one_on_an_outpost_has_a_price_of_its_own(self) -> None:
        """0.03 x 730 = $21.90."""
        mine = balancer(AvailabilityZones=[{"ZoneName": "eu-west-1a", "OutpostId": "op-1"}])
        self.assert_unused("front", 21.9, self.WHY, [metrics(FRONT, ZERO, NONE)], balancers=[mine])

    def test_traffic_in_any_hour_uses_it(self) -> None:
        """Either metric shows it, however little it is."""
        some = {**ZERO, "Sum": 0.0001}
        one = {"StatusCode": "Complete", "Hours": 1, "Sum": 1.0, "Least": 1.0}
        self.assert_used([metrics(FRONT, some, NONE)], balancers=[balancer()])
        self.assert_used([metrics(FRONT, ZERO, one)], balancers=[balancer()])

    def test_one_that_is_newer_than_the_window_stays(self) -> None:
        """It reports no capacity for the hours before it was made."""
        self.assert_used([metrics(FRONT, {**ZERO, "Hours": 335}, NONE)], balancers=[balancer()])

    def test_one_that_another_saving_takes_is_left_to_it(self) -> None:
        """It would count twice; its metrics aren't asked."""
        mine = balancer()
        calls = lists(REGION, {"balancers": [mine]})
        self.assertEqual(self.run_in((REGION,), calls, taken=(str(mine["LoadBalancerArn"]),)), Found((), ()))

    def test_a_kind_that_is_not_known_stays(self) -> None:
        """What shows its traffic isn't known."""
        self.assert_used(balancers=[balancer("other")])

    def test_one_whose_metrics_cannot_be_read_is_named(self) -> None:
        """CloudWatch says so for one of its metrics; the other balancer, with no traffic, counts."""
        back = balancer(path="app/back/3c4d", LoadBalancerName="back")
        queries = [*FRONT, *balancer_metrics("AWS/ApplicationELB", "NewConnectionCount", "app/back/3c4d")]
        forbidden = {**NONE, "StatusCode": "Forbidden"}
        found = self.found([metrics(queries, ZERO, forbidden, ZERO, NONE)], balancers=[balancer(), back])
        self.assertEqual([item.name for item in found.items], ["back"])
        reason = "1 load balancer not counted: its metrics can't be read: CloudWatch gave no figures (Forbidden)"
        self.assertEqual(found.unread, (reason,))

    def test_no_access_to_the_metrics_names_those_that_need_them(self) -> None:
        """The address needs none: 0.005 x 730 = $3.65."""
        denied = failing(metrics_argv(FRONT, REGION), "An error occurred (AccessDenied) when calling GetMetricData")
        found = self.found([denied], balancers=[balancer()], addresses=[address()])
        self.assertEqual([item.dollars for item in found.items], [3.65])
        reason = "1 load balancer not counted: its metrics can't be read: access denied"
        self.assertEqual(found.unread, (reason,))


class ClassicBalancerTest(AwsUnusedTest):
    """Classic Load Balancers."""

    WHY = "load balancer with no instances in 14 days"

    def test_one_with_no_instances_in_any_hour_is_unused(self) -> None:
        """0.025 x 730 = $18.25. Its instances are counted only while it has some."""
        for hosts in NONE, ZERO:
            with self.subTest(hosts):
                self.assert_unused("old", 18.25, self.WHY, [metrics(HOSTS, hosts, hosts)], classic=[classic()])

    def test_one_with_an_instance_stays(self) -> None:
        """The instance may be stopped: it is registered all the same."""
        self.assert_used(classic=[classic(Instances=[{"InstanceId": "i-1"}])])

    def test_one_that_had_an_instance_in_any_hour_stays(self) -> None:
        """An Auto Scaling group that is scaled to none at night gives it back by day, healthy or not."""
        one: Row = {"StatusCode": "Complete", "Hours": 1, "Sum": 1.0, "Least": 1.0}
        self.assert_used([metrics(HOSTS, one, NONE)], classic=[classic()])
        self.assert_used([metrics(HOSTS, NONE, one)], classic=[classic()])

    def test_one_that_is_newer_than_the_window_stays(self) -> None:
        """It may not be in use yet."""
        self.assert_used(classic=[classic(CreatedTime="2026-01-05T09:00:01.000Z")])


class NatGatewayTest(AwsUnusedTest):
    """NAT gateways."""

    WHY = "NAT gateway with no route to it"

    def test_one_that_no_route_leads_to_is_unused(self) -> None:
        """0.045 x 730 = $32.85; the region's tables lead to another gateway, or there are none."""
        self.assert_unused("nat-1", 32.85, self.WHY, gateways=[gateway()], tables=[table(), table("nat-2")])
        self.assert_unused("nat-1", 32.85, self.WHY, gateways=[gateway()])

    def test_a_regional_one_is_charged_for_each_of_its_zones(self) -> None:
        """Three addresses in two zones: 2 x 0.05 x 730 = $73."""
        zones: List[Row] = [{"AvailabilityZone": f"eu-west-1{zone}"} for zone in "aab"]
        mine = gateway(AvailabilityMode="regional", NatGatewayAddresses=zones)
        self.assert_unused("nat-1", 73.0, self.WHY, gateways=[mine])

    def test_a_zone_that_a_regional_one_is_not_in_is_not_charged(self) -> None:
        """Four addresses, each in a zone of its own, only one of which works and stays: 0.05 x 730 = $36.50."""
        states = "succeeded", "failed", "disassociating", "unassigning"
        addresses: List[Row] = [{"AvailabilityZone": f"zone-{state}", "Status": state} for state in states]
        mine = gateway(AvailabilityMode="regional", NatGatewayAddresses=addresses)
        self.assert_unused("nat-1", 36.5, self.WHY, gateways=[mine])

    def test_a_route_of_any_table_uses_it(self) -> None:
        """The second table's second route leads to it."""
        self.assert_used(gateways=[gateway()], tables=[table(), table("nat-2", "nat-1")])

    def test_an_appliance_uses_it(self) -> None:
        """Traffic comes to it through the appliance, not through a route."""
        self.assert_used(gateways=[gateway(AttachedAppliances=[{"Type": "network-firewall-proxy"}])])

    def test_one_that_is_not_available_is_not_charged(self) -> None:
        """AWS lists deleted gateways for an hour."""
        self.assert_used(gateways=[gateway(State="deleted")])

    def test_one_is_named_where_the_route_tables_cannot_be_read(self) -> None:
        """A route may lead to it; the region's other kinds are read."""
        records: Dict[str, Sequence[Row]] = {"gateways": [gateway()], "addresses": [address()]}
        denied = failing(list_argv("tables", REGION), "An error occurred (UnauthorizedOperation)")
        found = self.run_in((REGION,), [*lists(REGION, records, without=("tables",)), denied])
        # 0.005 x 730 = $3.65.
        self.assertEqual([item.dollars for item in found.items], [3.65])
        self.assertEqual(found.unread, ("NAT gateways not listed in eu-west-1: access denied",))

    def test_a_route_table_that_cannot_be_read_names_only_what_no_other_leads_to(self) -> None:
        """Of two gateways, a table leads to the first; the odd one may lead to the second."""
        two = [gateway(), gateway(NatGatewayId="nat-2")]
        reason = "1 NAT gateway not counted: a route table that may lead to it can't be read"
        self.assert_not_counted(reason, gateways=two, tables=[table("nat-1"), {"Routes": [{"NatGatewayId": 2}]}])
        self.assert_used(gateways=two, tables=[table("nat-1"), table("nat-2"), {"Routes": "none"}])

    def test_route_tables_are_read_only_where_there_are_gateways(self) -> None:
        """A region without gateways needs no answer to the call."""
        calls = lists(REGION, {}, without=("tables",))
        self.assertEqual(self.run_in((REGION,), calls), Found((), ()))


class VpnConnectionTest(AwsUnusedTest):
    """Site-to-Site VPN connections."""

    WHY = "VPN connection down for 14 days"

    def test_one_whose_tunnels_were_down_in_every_hour_is_unused(self) -> None:
        """0.05 x 730 = $36.50."""
        self.assert_unused("vpn-1", 36.5, self.WHY, [metrics([TUNNELS], ZERO)], vpns=[vpn()])

    def test_one_with_a_tunnel_up_at_any_time_stays(self) -> None:
        """One of its two tunnels was up in one hour: its state was 0.5."""
        self.assert_used([metrics([TUNNELS], {**ZERO, "Sum": 0.5})], vpns=[vpn()])

    def test_one_that_is_newer_than_the_window_stays(self) -> None:
        """It isn't known for the hours before it was made."""
        self.assert_used([metrics([TUNNELS], {**ZERO, "Hours": 300})], vpns=[vpn()])

    def test_one_with_large_tunnels_has_a_price_of_its_own(self) -> None:
        """0.6 x 730 = $438; one that doesn't say how large its tunnels are, 0.05 x 730 = $36.50."""
        mine = vpn(TunnelBandwidth="large")
        self.assert_unused("vpn-1", 438.0, self.WHY, [metrics([TUNNELS], ZERO)], vpns=[mine])
        mine = vpn(TunnelBandwidth=None)
        self.assert_unused("vpn-1", 36.5, self.WHY, [metrics([TUNNELS], ZERO)], vpns=[mine])

    def test_one_of_a_concentrator_has_a_price_of_its_own(self) -> None:
        """0.01 x 730 = $7.30."""
        mine = vpn(VpnConcentratorId="vcn-1")
        self.assert_unused("vpn-1", 7.3, self.WHY, [metrics([TUNNELS], ZERO)], vpns=[mine])

    def test_one_that_is_not_available_is_not_charged(self) -> None:
        """AWS goes on listing deleted connections."""
        self.assert_used(vpns=[vpn(State="deleted")])


class ReservationTest(AwsUnusedTest):
    """Reservations of machines."""

    def free(self, least: float, hours: int = 336) -> List[Call]:
        """Make the metric that had at least so many machines free, in so many hours."""
        return [metrics([FREE], {"StatusCode": "Complete", "Hours": hours, "Sum": 672.0, "Least": least})]

    def test_the_machines_that_no_instance_was_ever_in_are_unused(self) -> None:
        """Two of three were free all the time: 2 x 0.096 x 730 = $140.16."""
        why = "machine reservation, 2 of 3 m5.large unused"
        self.assert_unused("cr-1", 140.16, why, self.free(2.0), reservations=[reservation()])

    def test_the_fewest_free_count_then_and_now(self) -> None:
        """One was free in the busiest hour, or one is free now: 0.096 x 730 = $70.08."""
        why = "machine reservation, 1 of 3 m5.large unused"
        self.assert_unused("cr-1", 70.08, why, self.free(1.0), reservations=[reservation()])
        self.assert_unused("cr-1", 70.08, why, self.free(2.0), reservations=[reservation(AvailableInstanceCount=1)])

    def test_a_figure_too_large_to_be_a_number_of_machines_counts_those_free_now(self) -> None:
        """Two are free now: 2 x 0.096 x 730 = $140.16."""
        why = "machine reservation, 2 of 3 m5.large unused"
        self.assert_unused("cr-1", 140.16, why, self.free(float("inf")), reservations=[reservation()])

    def test_the_platform_and_the_tenancy_set_the_price(self) -> None:
        """Windows: 2 x 0.188 x 730 = $274.48. Dedicated: 2 x 0.102 x 730 = $148.92."""
        why = "machine reservation, 2 of 3 m5.large unused"
        windows = reservation(InstancePlatform="Windows")
        self.assert_unused("cr-1", 274.48, why, self.free(2.0), reservations=[windows])
        self.assert_unused("cr-1", 148.92, why, self.free(2.0), reservations=[reservation(Tenancy="dedicated")])

    def test_each_platform_has_a_price_of_its_own(self) -> None:
        """The first of the platforms costs $1 an hour and each next one $1 more: two machines, 2 x 730 x its price."""
        why = "machine reservation, 2 of 3 r5.large unused"
        for n, platform in enumerate(OPERATIONS):
            with self.subTest(platform):
                mine = reservation(InstancePlatform=platform, InstanceType="r5.large")
                self.assert_unused("cr-1", 1460.0 * (1 + n), why, self.free(2.0), reservations=[mine])

    def test_one_that_was_full_at_any_time_stays(self) -> None:
        """All three had an instance in one hour, or have one now."""
        self.assert_used(self.free(0.0), reservations=[reservation()])
        self.assert_used(reservations=[reservation(AvailableInstanceCount=0)])

    def test_one_that_is_newer_than_the_window_stays(self) -> None:
        """Whether an instance was in it before isn't known."""
        self.assert_used(self.free(2.0, hours=335), reservations=[reservation()])

    def test_one_that_the_account_does_not_pay_for_stays(self) -> None:
        """It isn't active, it is shared by another account, or another account pays for what is unused of it."""
        self.assert_used(reservations=[reservation(State="cancelled")])
        self.assert_used(reservations=[reservation(OwnerId="444455556666")])
        self.assert_used(reservations=[reservation(UnusedReservationBillingOwnerId="444455556666")])
        mine = reservation(UnusedReservationBillingOwnerId=ACCOUNT)
        why = "machine reservation, 2 of 3 m5.large unused"
        self.assert_unused("cr-1", 140.16, why, self.free(2.0), reservations=[mine])

    def test_one_that_cannot_be_given_up_stays(self) -> None:
        """It is paid ahead, on the customer's own hardware, borrowed from another one, or promised for longer."""
        for changes in (
            {"ReservationType": "capacity-block"},
            {"OutpostArn": "arn:aws:outposts:eu-west-1:111122223333:outpost/op-1"},
            {"Interruptible": True},
            {"CommitmentInfo": {"CommitmentEndDate": "2026-01-19T09:00:01+00:00"}},
        ):
            with self.subTest(changes):
                self.assert_used(reservations=[reservation(**changes)])

    def test_one_of_a_fleet_is_named(self) -> None:
        """AWS lets nobody lower it alone, and makes another in its place; one with nothing free isn't named."""
        reason = "1 machine reservation not counted: a capacity reservation fleet sets its number of machines"
        self.assert_not_counted(reason, reservations=[reservation(CapacityReservationFleetId="crf-1")])
        full = reservation(CapacityReservationFleetId="crf-1", AvailableInstanceCount=0)
        self.assert_used(reservations=[full])

    def test_a_commitment_that_has_ended_keeps_nothing(self) -> None:
        """It ended as the window did: what is unused may be given up."""
        mine = reservation(CommitmentInfo={"CommitmentEndDate": "2026-01-19T09:00:00.000Z"})
        why = "machine reservation, 2 of 3 m5.large unused"
        self.assert_unused("cr-1", 140.16, why, self.free(2.0), reservations=[mine])

    def test_one_that_ends_by_itself_within_a_month_saves_no_month(self) -> None:
        """730 hours from 19 January at 9:00 is 18 February at 19:00."""
        self.assert_used(reservations=[reservation(EndDate="2026-02-18T19:00:00+00:00")])
        mine = reservation(EndDate="2026-02-18T19:00:01+00:00")
        why = "machine reservation, 2 of 3 m5.large unused"
        self.assert_unused("cr-1", 140.16, why, self.free(2.0), reservations=[mine])

    def test_a_platform_with_no_price_of_its_own_is_named(self) -> None:
        """AWS gives this one no operation, so none of its prices is known to be its."""
        mine = reservation(InstancePlatform="Windows with SQL Server")
        reason = "1 machine reservation not counted: Windows with SQL Server machines are not priced"
        self.assert_not_counted(reason, reservations=[mine])
        reason = "1 machine reservation not counted: Linux/UNIX machines are not priced"
        self.assert_not_counted(reason, reservations=[reservation(Tenancy="other")])

    def test_a_type_with_no_price_is_named(self) -> None:
        """The list has no price of it in the region."""
        reason = "1 machine reservation not counted: no UnusedBox:x9.large list price in eu-west-1"
        self.assert_not_counted(reason, self.free(2.0), reservations=[reservation(InstanceType="x9.large")])


class ReadTest(AwsUnusedTest):
    """The whole read."""

    def test_every_region_is_read(self) -> None:
        """An address of each: 2 x 0.005 x 730 = 2 x $3.65."""
        regions = ("eu-west-1", "us-east-1")
        calls = [call for region in regions for call in lists(region, {"addresses": [address()]})]
        found = self.run_in(regions, calls)
        self.assertEqual([(item.place.region, item.dollars) for item in found.items], [(r, 3.65) for r in regions])

    def test_a_list_that_fails_leaves_out_its_kind_in_its_region(self) -> None:
        """VPN connections in one region and reservations in two, each named once; the addresses count."""
        regions = ("eu-west-1", "us-east-1")
        failed = {("vpns", "us-east-1"), ("reservations", "eu-west-1"), ("reservations", "us-east-1")}
        calls = [
            failing(list_argv(kind, region), "An error occurred (UnauthorizedOperation)") for kind, region in failed
        ]
        for region in regions:
            kinds = tuple(kind for kind, where in failed if where == region)
            calls += lists(region, {"addresses": [address()]}, without=kinds)
        found = self.run_in(regions, calls)
        self.assertEqual([item.dollars for item in found.items], [3.65, 3.65])
        self.assertEqual(
            found.unread,
            (
                "VPN connections not listed in us-east-1: access denied",
                "machine reservations not listed in 2 regions: access denied",
            ),
        )

    def test_a_record_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """A balancer without a type; the gateway counts, 0.045 x 730 = $32.85."""
        broken = balancer()
        del broken["Type"]
        found = self.found(balancers=[broken], gateways=[gateway()])
        self.assertEqual([item.dollars for item in found.items], [32.85])
        self.assertEqual(found.unread, ("1 load balancer not counted: its record can't be read: Type is missing",))


if __name__ == "__main__":
    import unittest

    unittest.main()
