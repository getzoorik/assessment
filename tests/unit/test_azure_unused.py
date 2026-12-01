"""Azure's resources that nothing uses: each kind's own test, and what each is charged."""

import json
from typing import Dict, List, Optional, Sequence, Tuple

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, answer, az, failing
from zoorik.account.azure_unused import AzureUnused
from zoorik.account.unused import Found
from zoorik.cloud.azure import GRAPH_URL, MANAGED_GROUPS_QUERY, RESOURCES_QUERY, SUBSCRIPTIONS_QUERY, AzureCli
from zoorik.cloud.keys import AZURE
from zoorik.cloud.started import StartedCommands
from zoorik.errors import PriceNotFound
from zoorik.pricing.unused_prices import (
    ADDRESSES,
    APP_GATEWAYS,
    APP_SERVICE,
    BALANCERS,
    FIREWALLS,
    FUNCTIONS,
    LOGIC_APPS,
    MACHINES,
    NAT_GATEWAYS,
    VPN_GATEWAYS,
    AzureMeter,
)
from zoorik.savings import Item, Kind, Place

Row = Dict[str, object]
HOME = "/subscriptions/sub-1/resourceGroups/group-1/providers/"
NETWORK = HOME + "Microsoft.Network/virtualNetworks/net-1"
POLICY = HOME + "Microsoft.Network/firewallPolicies/"
ENVIRONMENT = HOME + "Microsoft.Web/hostingEnvironments/ase-1"
GROUP = HOME + "Microsoft.Compute/capacityReservationGroups/group-1"
RESERVATION = f"{GROUP}/capacityReservations/thing"
# What is asked of a reservation.
VMS = az("rest", "--method", "get", "--url", f"{RESERVATION}?api-version=2024-07-01&%24expand=instanceView")
CONNECTED = HOME + "Microsoft.Network/virtualNetworkGateways/thing"
# The id of a cluster, as the resource group of its nodes writes it.
ONE = "/subscriptions/sub-1/resourcegroups/apps/providers/Microsoft.ContainerService/managedClusters/one"
# Something else a resource refers to.
OTHER = {"id": HOME + "Microsoft.Network/networkInterfaces/nic-1"}
# The hourly list prices, all of westeurope.
PRICES = {
    AzureMeter(ADDRESSES, "IP Addresses", "Standard IPv4 Static Public IP"): 0.005,
    AzureMeter(ADDRESSES, "IP Addresses", "Basic IPv4 Static Public IP"): 0.0036,
    AzureMeter(ADDRESSES, "IP Addresses", "Global IPv4 Static Public IP"): 0.01,
    AzureMeter(BALANCERS, "Load Balancer", "Standard Included LB Rules and Outbound Rules"): 0.025,
    AzureMeter(BALANCERS, "Load Balancer", "Standard Overage LB Rules and Outbound Rules"): 0.01,
    AzureMeter(BALANCERS, "Load Balancer", "Global Included LB Rules and Outbound Rules"): 0.02,
    AzureMeter(BALANCERS, "Load Balancer", "Global Overage LB Rules and Outbound Rules"): 0.03,
    AzureMeter(BALANCERS, "Load Balancer", "Gateway"): 0.0125,
    AzureMeter(NAT_GATEWAYS, "NAT Gateway", "Standard Gateway"): 0.045,
    AzureMeter(VPN_GATEWAYS, "VPN Gateway", "VpnGw1"): 0.19,
    AzureMeter(VPN_GATEWAYS, "VPN Gateway", "Basic Gateway"): 0.036,
    AzureMeter(APP_GATEWAYS, "Application Gateway Standard v2", "Standard Fixed Cost"): 0.26,
    AzureMeter(APP_GATEWAYS, "Application Gateway Standard v2", "Standard Capacity Units"): 0.008,
    AzureMeter(APP_GATEWAYS, "Application Gateway WAF v2", "Standard Fixed Cost"): 0.468,
    AzureMeter(APP_GATEWAYS, "Application Gateway WAF v2", "Standard Capacity Units"): 0.0144,
    AzureMeter(APP_GATEWAYS, "Application Gateway WAF v2 - Discounted", "Standard Fixed Cost"): 0.26,
    AzureMeter(APP_GATEWAYS, "Application Gateway WAF v2 - Discounted", "Standard Capacity Units"): 0.008,
    AzureMeter(APP_GATEWAYS, "Application Gateway Basic v2", "Basic Fixed Cost"): 0.027,
    AzureMeter(APP_GATEWAYS, "Basic Application Gateway", "Small Gateway"): 0.03,
    AzureMeter(APP_GATEWAYS, "Basic Application Gateway", "Medium Gateway"): 0.0784,
    AzureMeter(APP_GATEWAYS, "Basic Application Gateway", "Large Gateway"): 0.35,
    AzureMeter(APP_GATEWAYS, "WAF Application Gateway", "Medium Gateway"): 0.14,
    AzureMeter(APP_GATEWAYS, "WAF Application Gateway", "Large Gateway"): 0.5,
    AzureMeter(FIREWALLS, "Azure Firewall", "Standard Deployment"): 1.25,
    AzureMeter(FIREWALLS, "Azure Firewall", "Basic Secured Virtual Hub Deployment"): 0.4,
    AzureMeter(FIREWALLS, "Azure Firewall", "Standard Secure Virtual Hub Deployment"): 1.3,
    AzureMeter(FIREWALLS, "Azure Firewall", "Premium Secured Virtual Hub Deployment"): 1.75,
    AzureMeter(APP_SERVICE, "Windows", "p1v3"): 0.315,
    AzureMeter(APP_SERVICE, "Windows", "p1v3", dev_test=True): 0.113,
    AzureMeter(APP_SERVICE, "Linux", "b1"): 0.017,
    AzureMeter(APP_SERVICE, "Linux", "s1"): 0.1,
    AzureMeter(APP_SERVICE, "Windows", "i1v2"): 0.4,
    AzureMeter(FUNCTIONS, "Premium Functions", "Premium vCPU Duration"): 0.173,
    AzureMeter(FUNCTIONS, "Premium Functions", "Premium Memory Duration"): 0.0123,
    AzureMeter(LOGIC_APPS, "Logic Apps", "Standard vCPU Duration"): 0.2,
    AzureMeter(LOGIC_APPS, "Logic Apps", "Standard Memory Duration"): 0.0143,
    AzureMeter(MACHINES, "", "Standard_D4s_v5"): 0.192,
}


class Prices:
    """Azure's hourly list prices, from the table."""

    def hourly(self, region: str, meter: AzureMeter) -> float:
        """Give the meter's price, the same in every region."""
        if meter not in PRICES:
            raise PriceNotFound(f"no {meter.name} list price in {region}")
        return PRICES[meter]


def row(kind: str, **fields: object) -> Row:
    """Make a Resource Graph row of kind, named thing, in group-1 of sub-1 in westeurope, with fields."""
    kept: Row = {
        "id": f"{HOME}{kind}/thing",
        "name": "thing",
        "type": kind.lower(),
        "subscriptionId": "sub-1",
        "resourceGroup": "group-1",
        "location": "westeurope",
        "offer": "PayAsYouGo_2014-09-01",
    }
    return {**kept, **fields}


def address(**changes: object) -> Row:
    """Make a Standard public IP that is attached to nothing, with changes."""
    fields: Row = {"sku": {"name": "Standard", "tier": "Regional"}, "allocation": "Static", "version": "IPv4"}
    return row("Microsoft.Network/publicIPAddresses", **{**fields, **changes})


def balancer(**changes: object) -> Row:
    """Make a Standard load balancer with two rules and a pool without members, with changes."""
    pools: List[Row] = [{"properties": {"backendIPConfigurations": None, "loadBalancerBackendAddresses": []}}]
    fields: Row = {"sku": {"name": "Standard", "tier": "Regional"}, "rules": 2, "pools": pools, "natRules": []}
    return row("Microsoft.Network/loadBalancers", **{**fields, **changes})


def nat_gateway(**changes: object) -> Row:
    """Make a NAT gateway that no subnet uses, with changes."""
    return row("Microsoft.Network/natGateways", **{"sku": {"name": "Standard"}, "subnets": 0, **changes})


def vpn_gateway(**changes: object) -> Row:
    """Make a VPN gateway of size VpnGw1 without clients, with changes."""
    fields: Row = {"gatewayType": "Vpn", "sku": {"name": "VpnGw1", "tier": "VpnGw1", "capacity": 2}}
    return row("Microsoft.Network/virtualNetworkGateways", **{**fields, **changes})


def connection(**ends: object) -> Row:
    """Make a connection between its ends."""
    return row("Microsoft.Network/connections", **ends)


# A connection that doesn't say what one of its ends is.
ODD_END = connection(gateway1={})


def app_gateway(sku: str, capacity: Optional[int], **changes: object) -> Row:
    """Make a running application gateway in net-1 with a pool without members, with changes."""
    fields: Row = {
        "sku": {"name": sku, "tier": sku, "capacity": capacity},
        "state": "Running",
        "redirects": 0,
        "pools": [{"properties": {"backendAddresses": [], "backendIPConfigurations": None}}],
        "networks": [{"properties": {"subnet": {"id": f"{NETWORK}/subnets/gateways"}}}],
    }
    return row("Microsoft.Network/applicationGateways", **{**fields, **changes})


def network(ddos: Optional[bool]) -> Row:
    """Make the network net-1, with DDoS protection or without, or not saying."""
    return row("Microsoft.Network/virtualNetworks", id=NETWORK, ddosProtection=ddos)


def firewall(**changes: object) -> Row:
    """Make a running Standard firewall with no rules and no policy, with changes."""
    fields: Row = {"sku": {"name": "AZFW_VNet", "tier": "Standard"}, "addresses": 1, "collections": 0, "settings": {}}
    return row("Microsoft.Network/azureFirewalls", **{**fields, **changes})


def policy(name: str, groups: int = 0, base: str = "", dns: Optional[Row] = None) -> Row:
    """Make a firewall policy of name with groups of rules, which inherits from base."""
    parent = {"id": POLICY + base} if base else None
    kind = "Microsoft.Network/firewallPolicies"
    return row(kind, id=POLICY + name, groups=groups, basePolicy=parent, dns=dns)


def plan(name: str, tier: str, *, instances: int = 1, **changes: object) -> Row:
    """Make a Windows App Service plan of size name with no apps, with changes."""
    sku: Row = {"name": name, "tier": tier, "capacity": instances}
    fields: Row = {"sku": sku, "sites": 0, "linux": False, "spot": False}
    return row("Microsoft.Web/serverFarms", **{**fields, **changes})


def slot(of: object) -> Row:
    """Make a deployment slot that runs in the plan of id of."""
    return row("Microsoft.Web/sites/slots", plan=of)


def environment(hosts: int = 0) -> Row:
    """Make the App Service Environment ase-1, on hosts of its own or on none."""
    return row("Microsoft.Web/hostingEnvironments", id=ENVIRONMENT, hosts=hosts)


def reservation(**changes: object) -> Row:
    """Make a reservation of three D4s v5, with changes."""
    fields: Row = {"id": RESERVATION, "sku": {"name": "Standard_D4s_v5", "capacity": 3}}
    return row("Microsoft.Compute/capacityReservationGroups/capacityReservations", **{**fields, **changes})


def group(**changes: object) -> Row:
    """Make the reservations' group, whose VMs name it, with changes."""
    return row("Microsoft.Compute/capacityReservationGroups", **{"id": GROUP, "reservation": "Targeted", **changes})


def reserved(charged: int, vms: int) -> Call:
    """Make the answer that gives how many machines the reservation is charged for, and its VMs."""
    view: Row = {"utilizationInfo": {"currentCapacity": charged}}
    return answer(VMS, {"properties": {"instanceView": view, "virtualMachinesAssociated": [OTHER] * vms}})


def scale_set(**fields: object) -> Row:
    """Make a scale set of no machines, with fields."""
    return row("Microsoft.Compute/virtualMachineScaleSets", **fields)


def cluster(restriction: object) -> Row:
    """Make the cluster one, which locks the resource group of its nodes or not."""
    return row("Microsoft.ContainerService/managedClusters", id=ONE, restriction=restriction)


def managed(by: str) -> Row:
    """Make group-1 a resource group that the resource of id by manages."""
    return {"subscriptionId": "sub-1", "name": "Group-1", "managedBy": by}


def cards(pools: str, pool: str) -> List[Row]:
    """Make a scale set's two network cards, the second of which lists pool among the pools of its second address."""
    addresses: List[Row] = [{"properties": {}}, {"properties": {pools: [{"id": pool}]}}]
    return [{"properties": {}}, {"properties": {"ipConfigurations": addresses}}]


def graph(query: str, data: Sequence[Row], subscriptions: Sequence[str] = ("sub-1",)) -> Tuple[List[str], object]:
    """Give a Resource Graph call over subscriptions, and the answer that holds data."""
    options = {"$top": 1000, "resultFormat": "objectArray"}
    body = json.dumps({"subscriptions": list(subscriptions), "query": query, "options": options})
    return az("rest", "--method", "post", "--url", GRAPH_URL, "--body", body), {"data": list(data)}


# Resource Graph can read sub-1, of sub-1 alone.
READABLE = answer(*graph(SUBSCRIPTIONS_QUERY, [{"subscriptionId": "sub-1"}]))


def still(done: int, total: int) -> None:
    """Show no progress."""


class AzureUnusedTest(CloudTestCase):
    """Reads made-up resources through made-up az answers."""

    # The answer that gives what a reservation is charged for, and its VMs.
    vms = reserved(3, 0)

    def found(self, *rows: Row, groups: Sequence[Row] = ()) -> Found:
        """Find the unused resources among rows, with the resource groups something manages."""
        graphs = [answer(*graph(RESOURCES_QUERY, rows)), answer(*graph(MANAGED_GROUPS_QUERY, groups))]
        host, _ = self.host([READABLE, *graphs, self.vms])
        return AzureUnused(AzureCli(host, StartedCommands()), Prices(), ("sub-1",)).read(still)

    def assert_unused(self, dollars: float, change: str, *rows: Row) -> None:
        """Check that of rows only the one named thing is unused, and what it costs a month."""
        item = Item(Kind.RESOURCE, "thing", Place(AZURE, "sub-1", "westeurope"), change, dollars)
        self.assertEqual(self.found(*rows), Found((item,), ()))

    def assert_used(self, *rows: Row) -> None:
        """Check that none of rows counts, and that nothing is said of them."""
        self.assertEqual(self.found(*rows), Found((), ()))

    def assert_not_counted(self, reason: str, *rows: Row) -> None:
        """Check that none of rows counts, and why one doesn't."""
        self.assertEqual(self.found(*rows), Found((), (reason,)))


class AddressTest(AzureUnusedTest):
    """Public IPs."""

    WHY = "public IP attached to nothing"

    def test_an_address_attached_to_nothing_is_unused(self) -> None:
        """Standard and StandardV2: 0.005 x 730 = $3.65. Basic: 0.0036 x 730 = $2.63. Global: 0.01 x 730 = $7.30."""
        for name, tier, dollars in (
            ("Standard", "Regional", 3.65),
            ("StandardV2", "Regional", 3.65),
            ("Basic", "Regional", 2.63),
            ("Standard", "Global", 7.3),
        ):
            with self.subTest(name=name, tier=tier):
                self.assert_unused(dollars, self.WHY, address(sku={"name": name, "tier": tier}))

    def test_an_address_in_use_stays(self) -> None:
        """One of a network card or balancer, a NAT gateway, another address or a prefix isn't unused."""
        uses = "ipConfiguration", "natGateway", "linkedPublicIPAddress", "servicePublicIPAddress", "publicIPPrefix"
        for use in uses:
            with self.subTest(use):
                self.assert_used(address(**{use: OTHER}))

    def test_an_address_that_is_not_charged_stays(self) -> None:
        """A dynamic address attached to nothing holds no address, and an IPv6 one is free."""
        self.assert_used(address(allocation="Dynamic"))
        self.assert_used(address(version="IPv6"))


class BalancerTest(AzureUnusedTest):
    """Load balancers."""

    WHY = "load balancer with nothing behind it"

    def test_the_first_five_rules_have_one_price_and_each_one_after_has_its_own(self) -> None:
        """Two or five rules cost 0.025 x 730 = $18.25; eight, (0.025 + 3 x 0.01) x 730 = 0.055 x 730 = $40.15."""
        self.assert_unused(18.25, self.WHY, balancer())
        self.assert_unused(18.25, self.WHY, balancer(rules=5))
        self.assert_unused(40.15, self.WHY, balancer(rules=8))

    def test_a_global_and_a_gateway_balancer_have_prices_of_their_own(self) -> None:
        """Global: (0.02 + 0.03) x 730 = $36.50 for six rules. Gateway: 0.0125 x 730 = $9.125, $9.13, for any number."""
        self.assert_unused(36.5, self.WHY, balancer(sku={"name": "Standard", "tier": "Global"}, rules=6))
        self.assert_unused(9.13, self.WHY, balancer(sku={"name": "Gateway", "tier": "Regional"}, rules=8))

    def test_a_balancer_with_no_pool_is_unused(self) -> None:
        """Azure leaves out an empty list: no pools and no NAT rules are as good as empty ones."""
        self.assert_unused(18.25, self.WHY, balancer(pools=None, natRules=None))

    def test_a_member_of_any_pool_uses_it(self) -> None:
        """A network card's configuration or an address, in the second pool too."""
        empty: Row = {"properties": {}}
        for member in "backendIPConfigurations", "loadBalancerBackendAddresses":
            with self.subTest(member):
                self.assert_used(balancer(pools=[empty, {"properties": {member: [OTHER]}}]))

    def test_a_nat_rule_to_a_machine_uses_it(self) -> None:
        """A NAT rule with a machine carries traffic without any pool; one with none carries nothing."""
        self.assert_used(balancer(natRules=[{"properties": {"backendIPConfiguration": OTHER}}]))
        self.assert_unused(18.25, self.WHY, balancer(natRules=[{"properties": {"backendIPConfiguration": None}}]))

    def test_a_scale_set_behind_it_uses_it(self) -> None:
        """Azure deletes none that a scale set names, even one of no machines. Another's scale set says nothing."""
        mine = HOME + "microsoft.network/LoadBalancers/THING"
        for pools in "loadBalancerBackendAddressPools", "loadBalancerInboundNatPools":
            with self.subTest(pools):
                self.assert_used(balancer(), scale_set(cards=cards(pools, f"{mine}/backendAddressPools/pool-1")))
        others = cards("loadBalancerBackendAddressPools", f"{mine}-2/backendAddressPools/pool-1")
        self.assert_unused(18.25, self.WHY, balancer(), scale_set(cards=others))
        self.assert_unused(18.25, self.WHY, balancer(), scale_set(cards=None))

    def test_a_balancer_that_is_not_charged_stays(self) -> None:
        """Azure charges for rules, and nothing for a Basic balancer."""
        self.assert_used(balancer(rules=0))
        self.assert_used(balancer(sku={"name": "Basic", "tier": "Regional"}))


class NatGatewayTest(AzureUnusedTest):
    """NAT gateways."""

    def test_one_that_no_subnet_uses_is_unused(self) -> None:
        """0.045 x 730 = $32.85."""
        self.assert_unused(32.85, "NAT gateway with no subnet", nat_gateway())

    def test_one_that_a_subnet_a_network_or_a_service_gateway_uses_stays(self) -> None:
        """Each of the three sends its traffic through the gateway."""
        self.assert_used(nat_gateway(subnets=1))
        self.assert_used(nat_gateway(sourceVirtualNetwork=OTHER))
        self.assert_used(nat_gateway(serviceGateway=OTHER))


class VpnGatewayTest(AzureUnusedTest):
    """VPN gateways."""

    WHY = "VPN gateway with no connection"

    def test_one_with_no_connection_and_no_clients_is_unused(self) -> None:
        """VpnGw1: 0.19 x 730 = $138.70; Basic: 0.036 x 730 = $26.28. A gateway's price holds its instances."""
        self.assert_unused(138.7, self.WHY, vpn_gateway())
        self.assert_unused(26.28, self.WHY, vpn_gateway(sku={"name": "Basic", "tier": "Basic"}))

    def test_a_connection_uses_the_gateway_at_either_end(self) -> None:
        """A connection names its gateways in any letter case; another gateway's connection doesn't count."""
        self.assert_used(vpn_gateway(), connection(gateway1={"id": CONNECTED.upper()}))
        self.assert_used(vpn_gateway(), connection(gateway1=OTHER, gateway2={"id": CONNECTED}))
        self.assert_unused(138.7, self.WHY, vpn_gateway(), connection(gateway1=OTHER, gateway2=None))

    def test_a_gateway_for_clients_stays(self) -> None:
        """Point-to-site clients have an address pool of their own, or one for each client configuration."""
        pool: Row = {"vpnClientAddressPool": {"addressPrefixes": ["10.9.0.0/24"]}}
        configured: Row = {"vngClientConnectionConfigurations": [OTHER]}
        self.assert_used(vpn_gateway(clients=pool))
        self.assert_used(vpn_gateway(clients=configured))

    def test_client_settings_without_addresses_serve_nobody(self) -> None:
        """Azure keeps the settings, without an address to give, once their pool is gone."""
        self.assert_unused(138.7, self.WHY, vpn_gateway(clients={"vpnClientAddressPool": {"addressPrefixes": []}}))
        self.assert_unused(138.7, self.WHY, vpn_gateway(clients={"vpnClientProtocols": ["OpenVPN"]}))

    def test_an_express_route_gateway_is_no_vpn_gateway(self) -> None:
        """It has another price, and its circuits' connections."""
        self.assert_used(vpn_gateway(gatewayType="ExpressRoute"))


class AppGatewayTest(AzureUnusedTest):
    """Application gateways."""

    WHY = "application gateway with nothing behind it"

    def test_a_v2_gateway_costs_its_fixed_price_and_ten_units_for_each_instance(self) -> None:
        """0.26 x 730 = 189.80, + 2 x 10 x 0.008 x 730 = 116.80, is $306.60; scaling from 0, $189.80."""
        self.assert_unused(306.6, self.WHY, app_gateway("Standard_v2", 2))
        scaling: Row = {"minCapacity": 2, "maxCapacity": 10}
        self.assert_unused(306.6, self.WHY, app_gateway("Standard_v2", None, scaling=scaling))
        self.assert_unused(189.8, self.WHY, app_gateway("Standard_v2", None, scaling={"minCapacity": 0}))

    def test_a_firewalled_gateway_costs_less_unless_its_network_has_no_ddos_protection(self) -> None:
        """Protected or unknown: (0.26 + 10 x 0.008) x 730 = $248.20. Not: (0.468 + 0.144) x 730 = $446.76."""
        self.assert_unused(248.2, self.WHY, app_gateway("WAF_v2", 1), network(ddos=True))
        self.assert_unused(248.2, self.WHY, app_gateway("WAF_v2", 1), network(ddos=None))
        self.assert_unused(248.2, self.WHY, app_gateway("WAF_v2", 1))
        self.assert_unused(446.76, self.WHY, app_gateway("WAF_v2", 1), network(ddos=False))

    def test_the_other_sizes_have_prices_of_their_own(self) -> None:
        """Basic: 0.027 x 730 = $19.71. Two Medium: 2 x 0.0784 x 730 = $114.464. WAF_Large: 0.5 x 730 = $365.

        Small: 0.03 x 730 = $21.90. Large: 0.35 x 730 = $255.50. WAF_Medium: 0.14 x 730 = $102.20.
        """
        self.assert_unused(19.71, self.WHY, app_gateway("Basic", 1))
        self.assert_unused(21.9, self.WHY, app_gateway("Standard_Small", 1))
        self.assert_unused(114.46, self.WHY, app_gateway("Standard_Medium", 2))
        self.assert_unused(255.5, self.WHY, app_gateway("Standard_Large", 1))
        self.assert_unused(102.2, self.WHY, app_gateway("WAF_Medium", 1))
        self.assert_unused(365.0, self.WHY, app_gateway("WAF_Large", 1))

    def test_a_member_of_any_pool_uses_it(self) -> None:
        """An address, such as a web app's host name, or a network card's configuration."""
        empty: Row = {"properties": {}}
        for member in "backendAddresses", "backendIPConfigurations":
            with self.subTest(member):
                pools = [empty, {"properties": {member: [OTHER]}}]
                self.assert_used(app_gateway("Standard_v2", 1, pools=pools))

    def test_a_scale_set_behind_it_uses_it(self) -> None:
        """Its machines are behind the gateway again when it scales out."""
        pool = HOME + "Microsoft.Network/applicationGateways/thing/backendAddressPools/pool-1"
        behind = scale_set(cards=cards("applicationGatewayBackendAddressPools", pool))
        self.assert_used(app_gateway("Standard_v2", 1), behind)

    def test_a_redirect_uses_it(self) -> None:
        """A gateway that redirects answers without any member."""
        self.assert_used(app_gateway("Standard_v2", 1, redirects=1))

    def test_a_stopped_gateway_is_not_charged(self) -> None:
        """Azure charges for a running gateway only."""
        self.assert_used(app_gateway("Standard_v2", 1, state="Stopped"))

    def test_a_size_that_is_not_known_is_named(self) -> None:
        """Its price can't be known from its name."""
        reason = "1 application gateway not counted: Standard_v3 gateways are not priced"
        self.assert_not_counted(reason, app_gateway("Standard_v3", 1))


class FirewallTest(AzureUnusedTest):
    """Firewalls."""

    WHY = "firewall with no rules"

    def test_one_with_no_rules_is_unused(self) -> None:
        """In a network, Standard: 1.25 x 730 = $912.50.

        In a hub, Basic: 0.4 x 730 = $292. Standard: 1.3 x 730 = $949. Premium: 1.75 x 730 = $1,277.50.
        """
        self.assert_unused(912.5, self.WHY, firewall())
        for tier, dollars in (("Basic", 292.0), ("Standard", 949.0), ("Premium", 1277.5)):
            with self.subTest(tier):
                hub = firewall(sku={"name": "AZFW_Hub", "tier": tier}, addresses=0, virtualHub=OTHER)
                self.assert_unused(dollars, self.WHY, hub)

    def test_a_stopped_firewall_is_not_charged(self) -> None:
        """A firewall with no address and no hub is stopped."""
        self.assert_used(firewall(addresses=0))

    def test_rules_of_its_own_use_it(self) -> None:
        """A firewall without a policy keeps its own rules."""
        self.assert_used(firewall(collections=1))

    def test_rules_of_its_policy_or_of_one_it_inherits_from_use_it(self) -> None:
        """The rules may be two policies up."""
        mine = firewall(firewallPolicy={"id": POLICY + "Child"})
        self.assert_used(mine, policy("child", groups=1))
        self.assert_used(mine, policy("child", base="parent"), policy("parent", base="root"), policy("root", groups=2))
        self.assert_unused(912.5, self.WHY, mine, policy("child", base="parent"), policy("parent"))

    def test_policies_that_inherit_from_each_other_are_read_once(self) -> None:
        """The walk up ends where it comes back, with no rules found: 1.25 x 730 = $912.50."""
        mine = firewall(firewallPolicy={"id": POLICY + "one"})
        self.assert_unused(912.5, self.WHY, mine, policy("one", base="one"))
        self.assert_unused(912.5, self.WHY, mine, policy("one", base="two"), policy("two", base="one"))
        self.assert_used(mine, policy("one", base="two"), policy("two", base="one", groups=1))

    def test_a_firewall_that_answers_dns_is_used(self) -> None:
        """Its network asks it for names, whatever its rules: its own setting or its policy's says so."""
        self.assert_used(firewall(settings={"Network.DNS.EnableProxy": "true"}))
        self.assert_used(firewall(settings={"Network.DNS.EnableProxy": "True"}))
        self.assert_unused(912.5, self.WHY, firewall(settings={"Network.DNS.EnableProxy": "false"}))
        mine = firewall(firewallPolicy={"id": POLICY + "child"})
        self.assert_used(mine, policy("child", dns={"enableProxy": True}))
        self.assert_unused(912.5, self.WHY, mine, policy("child", dns={"enableProxy": False}))

    def test_a_policy_that_is_not_readable_leaves_the_firewall_out(self) -> None:
        """The policy may have rules: it may be in a subscription the run doesn't read."""
        reason = "1 firewall not counted: its policy is not readable"
        self.assert_not_counted(reason, firewall(firewallPolicy={"id": POLICY + "elsewhere"}))

    def test_a_tier_with_no_price_is_named(self) -> None:
        """A new tier leaves out its firewalls alone, in a network and in a hub."""
        tier = {"name": "AZFW_VNet", "tier": "Extra"}
        reason = "1 firewall not counted: no Extra Deployment list price in westeurope"
        self.assert_not_counted(reason, firewall(sku=tier))
        hub = firewall(sku=tier, addresses=0, virtualHub=OTHER)
        self.assert_not_counted("1 firewall not counted: no Extra list price in westeurope", hub)


class PlanTest(AzureUnusedTest):
    """App Service plans."""

    WHY = "App Service plan with no apps"

    def test_a_plan_with_no_apps_costs_each_of_its_instances(self) -> None:
        """Two P1v3: 2 x 0.315 x 730 = $459.90. On Linux, B1: 0.017 x 730 = $12.41, and S1: 0.1 x 730 = $73."""
        self.assert_unused(459.9, self.WHY, plan("P1v3", "PremiumV3", instances=2))
        self.assert_unused(12.41, self.WHY, plan("B1", "Basic", linux=True))
        self.assert_unused(73.0, self.WHY, plan("S1", "Standard", linux=True))

    def test_a_plan_of_a_dev_test_subscription_costs_the_dev_test_price(self) -> None:
        """0.113 x 730 = $82.49 under each offer that has such prices; 0.315 x 730 = $229.95 under any other."""
        for offer in "MSDNDevTest_2014-09-01", "CSPDEVTEST_2018-05-01", "MSDN_2014-09-01":
            with self.subTest(offer):
                self.assert_unused(82.49, self.WHY, plan("P1v3", "PremiumV3", offer=offer))
        for other in "EnterpriseAgreement_2014-09-01", None:
            with self.subTest(other):
                self.assert_unused(229.95, self.WHY, plan("P1v3", "PremiumV3", offer=other))

    def test_a_plan_charged_by_its_vcpus_and_memory_keeps_one_instance_of_its_size(self) -> None:
        """EP2 has 2 vCPUs and 7 GB: (2 x 0.173 + 7 x 0.0123) x 730 = 0.4321 x 730 = $315.433.

        WS1 has 1 and 3.5: (0.2 + 3.5 x 0.0143) x 730 = 0.25005 x 730 = $182.5365, $182.54.
        EP3 has 4 and 14: two are 2 x (4 x 0.173 + 14 x 0.0123) x 730 = 1.7284 x 730 = $1,261.732.
        """
        self.assert_unused(1261.73, self.WHY, plan("EP3", "ElasticPremium", instances=2))
        self.assert_unused(315.43, self.WHY, plan("EP2", "ElasticPremium"))
        self.assert_unused(182.54, self.WHY, plan("WS1", "WorkflowStandard"))

    def test_a_plan_with_an_app_or_a_slot_stays(self) -> None:
        """A slot may run in another plan than its app."""
        mine = plan("P1v3", "PremiumV3")
        self.assert_used(plan("P1v3", "PremiumV3", sites=1))
        self.assert_used(mine, slot(str(mine["id"]).upper()))
        self.assert_unused(229.95, self.WHY, mine, slot(HOME + "Microsoft.Web/serverFarms/other"))

    def test_a_plan_that_is_not_charged_by_its_instances_stays(self) -> None:
        """Free, shared and consumption plans cost nothing while empty, and a spot plan's price isn't listed."""
        for name, tier in (("F1", "Free"), ("D1", "Shared"), ("Y1", "Dynamic"), ("FC1", "FlexConsumption")):
            with self.subTest(tier):
                self.assert_used(plan(name, tier))
        self.assert_used(plan("P1v3", "PremiumV3", spot=True))

    def test_a_plan_whose_apps_are_not_given_is_named(self) -> None:
        """Without a number of apps, the plan may have some."""
        reason = "1 App Service plan not counted: its record can't be read: sites is missing"
        self.assert_not_counted(reason, plan("P1v3", "PremiumV3", sites=None))

    def test_a_size_with_no_vcpus_known_is_named(self) -> None:
        """EP9 isn't a size Azure has."""
        reason = "1 App Service plan not counted: EP9 plans are not priced"
        self.assert_not_counted(reason, plan("EP9", "ElasticPremium"))

    def test_the_last_plan_of_an_environment_goes_with_the_environment(self) -> None:
        """An empty environment is charged too: 0.4 x 730 = $292, once both are deleted."""
        mine = plan("I1v2", "IsolatedV2", environment={"id": ENVIRONMENT})
        why = f"{self.WHY}; delete its App Service Environment with it"
        self.assert_unused(292.0, why, mine, environment())

    def test_an_environment_whose_other_plan_has_apps_stays(self) -> None:
        """The other plan has an app, a slot, or a number of apps that isn't given: only the empty plan goes."""
        mine = plan("I1v2", "IsolatedV2", environment={"id": ENVIRONMENT})
        other, here = HOME + "Microsoft.Web/serverFarms/other", {"id": ENVIRONMENT.upper()}
        busy = plan("I1v2", "IsolatedV2", id=other, environment=here, sites=3)
        self.assert_unused(292.0, self.WHY, mine, environment(), busy)
        unknown = plan("I1v2", "IsolatedV2", id=other, environment=here, sites=None)
        (item,) = self.found(mine, environment(), unknown).items
        self.assertEqual(item.change, self.WHY)
        slotted = plan("I1v2", "IsolatedV2", id=other, environment=here)
        self.assert_unused(292.0, self.WHY, mine, environment(), slotted, slot(other))

    def test_a_plan_on_an_environments_own_hosts_is_named(self) -> None:
        """It is charged by its vCPUs besides the hosts, at a rate the list doesn't name; one with apps stays."""
        mine = plan("I1v2", "IsolatedV2", environment={"id": ENVIRONMENT})
        reason = "1 App Service plan not counted: plans on hosts of their own are not priced"
        self.assert_not_counted(reason, mine, environment(hosts=2))
        self.assert_used({**mine, "sites": 1}, environment(hosts=2))

    def test_an_environment_that_is_not_readable_leaves_its_plan_out(self) -> None:
        """It may have hosts of its own."""
        reason = "1 App Service plan not counted: its App Service Environment is not readable"
        self.assert_not_counted(reason, plan("I1v2", "IsolatedV2", environment={"id": ENVIRONMENT}))


class ReservationTest(AzureUnusedTest):
    """Reservations of machines."""

    WHY = "machine reservation, 3 of 3 Standard_D4s_v5 unused"

    def test_the_machines_that_no_vm_is_in_are_unused(self) -> None:
        """Three D4s v5 with one VM: 2 x 0.192 x 730 = 2 x 140.16 = $280.32. With none: 3 x 140.16 = $420.48."""
        self.assert_unused(420.48, self.WHY, reservation(), group())
        self.vms = reserved(3, 1)
        self.assert_unused(280.32, "machine reservation, 2 of 3 Standard_D4s_v5 unused", reservation(), group())

    def test_only_the_machines_it_is_charged_for_count(self) -> None:
        """Ten were asked for and four are charged for: with two VMs, 2 x 0.192 x 730 = $280.32, not 8 x 140.16."""
        self.vms = reserved(4, 2)
        ten = reservation(sku={"name": "Standard_D4s_v5", "capacity": 10})
        self.assert_unused(280.32, "machine reservation, 2 of 4 Standard_D4s_v5 unused", ten, group())

    def test_a_full_reservation_stays(self) -> None:
        """As many VMs as machines, or more: Azure takes more VMs than it reserves for."""
        for vms in 3, 4:
            self.vms = reserved(3, vms)
            with self.subTest(vms):
                self.assert_used(reservation(), group())

    def test_a_shared_group_stays(self) -> None:
        """It is kept for other subscriptions too, whose VMs the run may not read."""
        self.assert_used(reservation(), group(sharing={"subscriptionIds": [{"id": "/subscriptions/sub-2"}]}))
        self.assert_unused(420.48, self.WHY, reservation(), group(sharing={"subscriptionIds": []}))

    def test_only_reservations_whose_vms_name_them_count(self) -> None:
        """One that is paid ahead, promised for a time or used by VMs that don't name it can't be known unused."""
        for kind in "Block", "Open", "Future":
            with self.subTest(kind):
                self.assert_used(reservation(), group(reservation=kind))
        self.assert_used(reservation(schedule={"start": "2026-12-01T00:00:00Z"}), group())
        self.assert_unused(420.48, self.WHY, reservation(), group(reservation=None))

    def test_a_group_that_a_scale_set_uses_leaves_its_reservations_out(self) -> None:
        """The machines no VM is in now may be in use at other hours; a full reservation isn't named."""
        uses = scale_set(reservationGroup={"id": GROUP.upper()})
        reason = "1 machine reservation not counted: a scale set uses its group"
        self.assert_not_counted(reason, reservation(), group(), uses)
        self.assert_unused(420.48, self.WHY, reservation(), group(), scale_set(reservationGroup={"id": GROUP + "-2"}))
        self.vms = reserved(3, 3)
        self.assert_used(reservation(), group(), uses)

    def test_a_group_that_is_not_readable_leaves_its_reservations_out(self) -> None:
        """It may be shared."""
        self.assert_not_counted("1 machine reservation not counted: its group is not readable", reservation())

    def test_a_reservation_whose_vms_cannot_be_read_is_named(self) -> None:
        """Only it is left out: the address costs 0.005 x 730 = $3.65."""
        self.vms = failing(VMS, "ERROR: (InternalServerError) try again")
        found = self.found(reservation(), group(), address())
        self.assertEqual([item.dollars for item in found.items], [3.65])
        (reason,) = found.unread
        self.assertTrue(reason.startswith("1 machine reservation not counted: its VMs can't be read: "), reason)


class ReadTest(AzureUnusedTest):
    """The whole read."""

    def test_a_resource_of_a_cluster_says_so(self) -> None:
        """The resource group a cluster's machines are in holds its balancers and addresses too."""
        for lock in None, "Unrestricted":
            with self.subTest(lock):
                (item,) = self.found(address(resourceGroup="GROUP-1"), cluster(lock), groups=[managed(ONE)]).items
                self.assertEqual(item.place, Place(AZURE, "sub-1", "westeurope", "one"))

    def test_a_resource_that_azure_lets_nobody_delete_is_named(self) -> None:
        """Azure denies changes in a group that another service runs, and in one that its cluster locks."""
        databricks = managed("/subscriptions/sub-1/providers/Microsoft.Databricks/workspaces/one")
        found = self.found(address(), groups=[databricks])
        reason = "1 public IP not counted: another Azure service runs its resource group"
        self.assertEqual(found, Found((), (reason,)))
        found = self.found(address(), cluster("ReadOnly"), groups=[managed(ONE)])
        self.assertEqual(found, Found((), ("1 public IP not counted: its cluster locks its resource group",)))

    def test_a_resource_of_a_cluster_that_is_not_readable_is_named(self) -> None:
        """The cluster may lock its resource group; what is in use there, and what is elsewhere, isn't named."""
        used = address(ipConfiguration=OTHER)
        for rows in [], [cluster(1)]:
            found = self.found(address(), used, address(resourceGroup="other"), *rows, groups=[managed(ONE)])
            self.assertEqual([item.dollars for item in found.items], [3.65])
            self.assertEqual(found.unread, ("1 public IP not counted: its cluster is not readable",))

    def test_a_record_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """Two addresses don't give their SKU and one its location; the fourth, 0.005 x 730 = $3.65, counts."""
        rows = [address(sku=None), address(sku=None), address(location=None), address()]
        found = self.found(*rows)
        self.assertEqual([item.dollars for item in found.items], [3.65])
        self.assertEqual(
            found.unread,
            (
                "1 public IP not counted: its record can't be read: location is missing",
                "2 public IPs not counted: its record can't be read: sku is missing",
            ),
        )

    def test_a_region_is_written_as_the_price_list_writes_it(self) -> None:
        """Azure gives a region's name in two ways."""
        (item,) = self.found(address(location="West Europe")).items
        self.assertEqual(item.place.region, "westeurope")

    def test_no_resource_is_read_where_resource_graph_fails(self) -> None:
        """Its failure is said once, and nothing is counted."""
        argv, _ = graph(RESOURCES_QUERY, ())
        host, _ = self.host([READABLE, failing(argv, "ERROR: (AuthorizationFailed) no access")])
        found = AzureUnused(AzureCli(host, StartedCommands()), Prices(), ("sub-1",)).read(still)
        self.assertEqual(found.items, ())
        self.assertEqual(len(found.unread), 1)
        self.assertTrue(found.unread[0].startswith("Azure's unused resources not read: Resource Graph: "))

    def test_nothing_is_asked_where_the_subscriptions_cannot_be_listed(self) -> None:
        """What Resource Graph says is what the disks and the VMs weren't read for either."""
        argv, _ = graph(SUBSCRIPTIONS_QUERY, ())
        host, _ = self.host([failing(argv, "ERROR: (AuthorizationFailed) no access")])
        found = AzureUnused(AzureCli(host, StartedCommands()), Prices(), ("sub-1",)).read(still)
        self.assertEqual(found, Found((), ("Azure's subscriptions not read: access denied",)))

    def test_a_subscription_that_resource_graph_cannot_read_is_left_out(self) -> None:
        """The others are read, and it is counted: also where the others' resources can't be read."""
        reason = "1 subscription not counted: Resource Graph cannot read it (no Reader access?)"
        listed = answer(*graph(SUBSCRIPTIONS_QUERY, [{"subscriptionId": "sub-1"}], ("sub-1", "sub-2")))
        refused = failing(graph(RESOURCES_QUERY, ())[0], "ERROR: (AuthorizationFailed) no access")
        read = [answer(*graph(RESOURCES_QUERY, [address()])), answer(*graph(MANAGED_GROUPS_QUERY, ()))]
        failed = "Azure's unused resources not read: Resource Graph: access denied"
        for calls, dollars, unread in ((read, [3.65], (reason,)), ([refused], [], (reason, failed))):
            with self.subTest(unread):
                host, _ = self.host([listed, *calls])
                found = AzureUnused(AzureCli(host, StartedCommands()), Prices(), ("sub-1", "sub-2")).read(still)
                self.assertEqual(([item.dollars for item in found.items], found.unread), (dollars, unread))

    def test_one_that_cannot_be_read_leaves_out_only_what_it_may_use(self) -> None:
        """What another of its kind uses stays and isn't named, and the address, 0.005 x 730 = $3.65, counts."""
        odd_cards = scale_set(cards=[{"properties": {"ipConfigurations": [{}]}}])
        mine = plan("I1v2", "IsolatedV2", environment={"id": ENVIRONMENT})
        other = HOME + "Microsoft.Web/serverFarms/other"
        balancer_doubt = "1 load balancer not counted: a scale set that may use it can't be read"
        gateway_doubt = "1 application gateway not counted: a scale set that may use it can't be read"
        reserved_doubt = "1 machine reservation not counted: a scale set that may use it can't be read"
        plan_doubt = "1 App Service plan not counted: "
        for reason, rows in (
            ("1 VPN gateway not counted: a connection that may be its own can't be read", [vpn_gateway(), ODD_END]),
            (balancer_doubt, [balancer(), odd_cards]),
            (gateway_doubt, [app_gateway("Standard_v2", 1), odd_cards]),
            (reserved_doubt, [reservation(), group(), scale_set(reservationGroup={})]),
            (plan_doubt + "a deployment slot that may run in it can't be read", [plan("B1", "Basic"), slot(7)]),
            (
                plan_doubt + "a plan that may run apps in its environment can't be read",
                [mine, environment(), plan("F1", "Free", id=other, sites=1, environment={})],
            ),
        ):
            with self.subTest(reason):
                found = self.found(address(), *rows)
                self.assertEqual(([item.dollars for item in found.items], found.unread), ([3.65], (reason,)))

    def test_one_that_cannot_be_read_says_nothing_of_what_is_in_use(self) -> None:
        """A resource with a use of its own, or another's, is neither counted nor named."""
        member = [{"properties": {"backendIPConfigurations": [OTHER]}}]
        odd = scale_set(cards="none")
        self.assert_used(vpn_gateway(), connection(gateway1={"id": CONNECTED}), ODD_END)
        self.assert_used(balancer(pools=member), app_gateway("Standard_v2", 1, pools=member), odd)
        self.assert_used(plan("B1", "Basic", sites=1), slot(7))

    def test_a_network_that_cannot_be_read_gives_the_lower_price(self) -> None:
        """WAF v2 at the price in a protected network: (0.26 + 10 x 0.008) x 730 = $248.20."""
        odd = row("Microsoft.Network/virtualNetworks", id=NETWORK, ddosProtection="no")
        self.assert_unused(248.2, AppGatewayTest.WHY, app_gateway("WAF_v2", 1), odd)

    def test_what_a_resource_is_in_that_cannot_be_read_leaves_it_out(self) -> None:
        """A policy with no number of rules, an environment whose hosts are no number, and a group of no known kind."""
        mine = firewall(firewallPolicy={"id": POLICY + "child"})
        odd = row("Microsoft.Network/firewallPolicies", id=POLICY + "child", groups=None)
        self.assert_not_counted("1 firewall not counted: its policy is not readable", mine, odd)
        inside = plan("I1v2", "IsolatedV2", environment={"id": ENVIRONMENT})
        odd = row("Microsoft.Web/hostingEnvironments", id=ENVIRONMENT, hosts="two")
        reason = "1 App Service plan not counted: its App Service Environment is not readable"
        self.assert_not_counted(reason, inside, odd)
        reason = "1 machine reservation not counted: its group is not readable"
        self.assert_not_counted(reason, reservation(), group(reservation=1))

    def test_a_reservation_with_no_id_leaves_out_only_itself(self) -> None:
        """The address, 0.005 x 730 = $3.65, counts."""
        found = self.found(address(), reservation(id=None), group())
        self.assertEqual([item.dollars for item in found.items], [3.65])
        reason = "1 machine reservation not counted: its record can't be read: id is missing"
        self.assertEqual(found.unread, (reason,))


if __name__ == "__main__":
    import unittest

    unittest.main()
