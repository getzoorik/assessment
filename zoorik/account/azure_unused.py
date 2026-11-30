"""Azure's resources that nothing uses, each kind by its own test, and what they are charged by the hour.

A resource whose record lacks what its test needs is counted among those that can't be read, and saves nothing.
"""

import re
from collections import Counter
from dataclasses import dataclass
from functools import partial
from typing import Callable, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

from zoorik.account.unused import Found, Reasons, Unused, not_counted, part_unused, priced
from zoorik.cloud.azure import AzureCli, ManagedGroup, region_of
from zoorik.cloud.fields import Record, listed
from zoorik.cloud.keys import AZURE
from zoorik.console import Progress
from zoorik.errors import AssessmentError, UnexpectedResponse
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
    UnusedPrices,
)
from zoorik.savings import Place
from zoorik.system.workers import parallel

# The resource types, in lowercase.
ADDRESS = "microsoft.network/publicipaddresses"
BALANCER = "microsoft.network/loadbalancers"
NAT_GATEWAY = "microsoft.network/natgateways"
VPN_GATEWAY = "microsoft.network/virtualnetworkgateways"
CONNECTION = "microsoft.network/connections"
APP_GATEWAY = "microsoft.network/applicationgateways"
NETWORK = "microsoft.network/virtualnetworks"
FIREWALL = "microsoft.network/azurefirewalls"
POLICY = "microsoft.network/firewallpolicies"
PLAN = "microsoft.web/serverfarms"
SLOT = "microsoft.web/sites/slots"
ENVIRONMENT = "microsoft.web/hostingenvironments"
RESERVATION_GROUP = "microsoft.compute/capacityreservationgroups"
RESERVATION = "microsoft.compute/capacityreservationgroups/capacityreservations"
SCALE_SET = "microsoft.compute/virtualmachinescalesets"
# The cluster that manages the resource group of its nodes.
CLUSTER = re.compile(r"/providers/microsoft\.containerservice/managedclusters/([^/]+)$", re.IGNORECASE)

# What a public address may be attached to, or be part of.
ADDRESS_USES = ("ipConfiguration", "natGateway", "linkedPublicIPAddress", "servicePublicIPAddress", "publicIPPrefix")
# A public address SKU that the list prices under another's name.
ADDRESS_PRICES = {"StandardV2": "Standard"}
# The lists that name the pools of what a scale set's machines are behind.
SCALE_SET_POOLS = (
    "loadBalancerBackendAddressPools",
    "loadBalancerInboundNatPools",
    "applicationGatewayBackendAddressPools",
)
# How many parts of a pool's id are the id of what it is in.
RESOURCE_PARTS = 9
# A load balancer's first price holds five rules.
INCLUDED_RULES = 5
# Each application gateway SKU charged by its instances: its product and its meter.
APP_GATEWAYS_V1 = {
    "Standard_Small": ("Basic Application Gateway", "Small Gateway"),
    "Standard_Medium": ("Basic Application Gateway", "Medium Gateway"),
    "Standard_Large": ("Basic Application Gateway", "Large Gateway"),
    "WAF_Medium": ("WAF Application Gateway", "Medium Gateway"),
    "WAF_Large": ("WAF Application Gateway", "Large Gateway"),
}
BASIC_V2 = "Application Gateway Basic v2"
STANDARD_V2 = "Application Gateway Standard v2"
WAF_V2 = "Application Gateway WAF v2"
# WAF v2 costs less in a network with DDoS protection.
WAF_V2_PROTECTED = "Application Gateway WAF v2 - Discounted"
# The capacity units a v2 gateway is charged for each instance it keeps.
INSTANCE_UNITS = 10
HUB_FIREWALLS = {
    "Basic": "Basic Secured Virtual Hub Deployment",
    "Standard": "Standard Secure Virtual Hub Deployment",
    "Premium": "Premium Secured Virtual Hub Deployment",
}
# A firewall that answers DNS for its network is used, whatever its rules. Without a policy, this setting says so.
DNS_PROXY = "Network.DNS.EnableProxy"
# The tiers of App Service plans charged by their instances, and those charged by their instances' vCPUs and memory.
INSTANCE_TIERS = re.compile(r"basic|standard|premium|isolated")
SIZED_TIERS = {
    "elasticpremium": (FUNCTIONS, "Premium Functions", "Premium"),
    "workflowstandard": (LOGIC_APPS, "Logic Apps", "Standard"),
}
# The vCPUs and GB of memory of those tiers' sizes, such as EP1 and WS1, by the end of their names.
SIZES = {"1": (1.0, 3.5), "2": (2.0, 7.0), "3": (4.0, 14.0)}
# The offers whose subscriptions pay Dev/Test prices, such as MSDNDevTest_2014-09-01 and CSPDEVTEST_2018-05-01.
DEV_TEST_OFFER = re.compile(r"devtest|msdn", re.IGNORECASE)
# The reservations that only VMs naming their group use; a group from before there were others names no kind.
TARGETED = (None, "Targeted")

# How many VMs are in each reservation of machines, or why that can't be read, by the reservation's id.
Vms = Mapping[str, Union[int, AssessmentError]]


@dataclass(frozen=True)
class Spare:
    """Why a resource counts as unused, and each price it is charged and how often."""

    why: str
    charges: Tuple[Tuple[AzureMeter, float], ...]


@dataclass(frozen=True)
class Others:
    """What other resources say of one, by its id in lowercase."""

    # The virtual network gateways with a connection.
    connected: FrozenSet[str]
    # The virtual networks known to have no DDoS protection.
    unprotected: FrozenSet[str]
    policies: Mapping[str, Record]
    environments: Mapping[str, Record]
    # The App Service Environments a plan of which runs apps.
    busy: FrozenSet[str]
    # The App Service plans that run a deployment slot.
    slotted: FrozenSet[str]
    groups: Mapping[str, Record]
    vms: Vms
    # The load balancers and application gateways a scale set is behind, and the reservation groups one uses: scaled to
    # no machines, it keeps them.
    scaled: FrozenSet[str]
    # The AKS cluster of a resource group, by the group's subscription and lowercase name.
    clusters: Mapping[Tuple[str, str], str]


class AzureUnused:
    """Azure's unused resources, in the subscriptions given."""

    def __init__(self, cli: AzureCli, prices: UnusedPrices[AzureMeter], subscriptions: Sequence[str]) -> None:
        """Read through cli, in subscriptions, and price at prices."""
        self._cli = cli
        self._prices = prices
        self._subscriptions = subscriptions

    def read(self, progress: Progress) -> Found:
        """Find the resources that nothing uses, and price them."""
        try:
            rows = self._cli.resources(self._subscriptions)
            reservations = [row.text("id") for row in of_type(rows, RESERVATION)]
            vms = dict(zip(reservations, parallel(self._cli.reserved_vms, reservations, progress)))
            others = others_of(rows, self._cli.managed_groups(self._subscriptions), vms)
        except AssessmentError as error:
            return Found((), (f"Azure's unused resources not read: Resource Graph: {error}",))
        things: List[Unused[AzureMeter]] = []
        unreadable: Reasons = Counter()
        for rule in rules(others):
            found = listed(of_type(rows, rule.kind), partial(rule.read, others.clusters))
            things += [thing for thing in found.read if thing is not None]
            unreadable.update((rule.what, row.reason) for row in found.unreadable)
        result = priced(things, self._prices, progress)
        return Found(result.items, (*not_counted(unreadable), *result.unread))


def of_type(rows: Iterable[Record], kind: str) -> List[Record]:
    """Give the rows of one resource type."""
    return [row for row in rows if row.known_text("type") == kind]


def by_id(rows: Iterable[Record], kind: str) -> Dict[str, Record]:
    """Give the rows of one resource type by their id in lowercase."""
    return {row.text("id").lower(): row for row in of_type(rows, kind)}


def id_of(record: Optional[Record]) -> str:
    """Give the id a reference holds, in lowercase; "" for no reference."""
    return "" if record is None else record.text("id").lower()


def records(record: Record, key: str) -> List[Record]:
    """Read a list of objects that Azure leaves out when it is empty."""
    return record.optional_records(key) or []


def others_of(rows: Sequence[Record], groups: Sequence[ManagedGroup], vms: Vms) -> Others:
    """Give what the resources that aren't priced say of those that are."""
    slotted = frozenset((row.optional_text("plan") or "").lower() for row in of_type(rows, SLOT))
    running = [row for key, row in by_id(rows, PLAN).items() if row.optional_integer("sites") != 0 or key in slotted]
    clusters = {(group.subscription, group.name.lower()): CLUSTER.search(group.managed_by) for group in groups}
    return Others(
        connected=frozenset(
            id_of(row.optional_record(end)) for row in of_type(rows, CONNECTION) for end in ("gateway1", "gateway2")
        ),
        unprotected=frozenset(
            key for key, row in by_id(rows, NETWORK).items() if row.optional_flag("ddosProtection") is False
        ),
        policies=by_id(rows, POLICY),
        environments=by_id(rows, ENVIRONMENT),
        busy=frozenset(id_of(row.optional_record("environment")) for row in running),
        slotted=slotted,
        groups=by_id(rows, RESERVATION_GROUP),
        vms=vms,
        scaled=frozenset(key for row in of_type(rows, SCALE_SET) for key in kept(row)),
        clusters={key: match.group(1) for key, match in clusters.items() if match is not None},
    )


def kept(row: Record) -> Iterator[str]:
    """Give the ids, in lowercase, of what a scale set keeps in use: what its machines are behind, and their group."""
    yield id_of(row.optional_record("reservationGroup"))
    for card in records(row, "cards"):
        for configuration in records(card.record("properties"), "ipConfigurations"):
            for pools in SCALE_SET_POOLS:
                for pool in records(configuration.record("properties"), pools):
                    yield "/".join(id_of(pool).split("/")[:RESOURCE_PARTS])


def address(row: Record) -> Optional[Spare]:
    """Find a static public IPv4 address that is attached to nothing, and part of no prefix."""
    if any(row.optional_record(use) is not None for use in ADDRESS_USES):
        return None
    if row.text("allocation") != "Static" or row.text("version") != "IPv4":
        return None
    sku = row.record("sku")
    name = "Global" if sku.optional_text("tier") == "Global" else sku.text("name")
    meter = AzureMeter(ADDRESSES, "IP Addresses", f"{ADDRESS_PRICES.get(name, name)} IPv4 Static Public IP")
    return Spare("public IP attached to nothing", ((meter, 1),))


def has_members(row: Record, *lists: str) -> bool:
    """Tell whether any backend pool has a member, in any of its lists."""
    return any(records(pool.record("properties"), name) for pool in records(row, "pools") for name in lists)


def balancer(others: Others, row: Record) -> Optional[Spare]:
    """Find a load balancer charged for its rules, with no member, no scale set and no NAT rule to a machine."""
    sku, rules = row.record("sku"), row.integer("rules")
    if sku.text("name") not in ("Standard", "Gateway") or rules == 0 or row.text("id").lower() in others.scaled:
        return None
    nat = any(
        rule.record("properties").optional_record("backendIPConfiguration") is not None
        for rule in records(row, "natRules")
    )
    if nat or has_members(row, "backendIPConfigurations", "loadBalancerBackendAddresses"):
        return None
    why = "load balancer with nothing behind it"
    if sku.text("name") == "Gateway":
        return Spare(why, ((AzureMeter(BALANCERS, "Load Balancer", "Gateway"), 1),))
    tier = "Global" if sku.optional_text("tier") == "Global" else "Standard"
    included = AzureMeter(BALANCERS, "Load Balancer", f"{tier} Included LB Rules and Outbound Rules")
    overage = AzureMeter(BALANCERS, "Load Balancer", f"{tier} Overage LB Rules and Outbound Rules")
    return Spare(why, ((included, 1), (overage, max(0, rules - INCLUDED_RULES))))


def nat_gateway(row: Record) -> Optional[Spare]:
    """Find a NAT gateway that no subnet, network or service gateway uses."""
    users = (row.optional_record("sourceVirtualNetwork"), row.optional_record("serviceGateway"))
    if row.integer("subnets") or any(user is not None for user in users):
        return None
    return Spare("NAT gateway with no subnet", ((AzureMeter(NAT_GATEWAYS, "NAT Gateway", "Standard Gateway"), 1),))


def vpn_gateway(others: Others, row: Record) -> Optional[Spare]:
    """Find a VPN gateway with no connection, and no addresses for point-to-site clients."""
    if row.text("gatewayType") != "Vpn" or row.text("id").lower() in others.connected:
        return None
    clients = row.optional_record("clients")
    if clients is not None:
        pool = clients.optional_record("vpnClientAddressPool")
        if (pool and pool.optional_texts("addressPrefixes")) or records(clients, "vngClientConnectionConfigurations"):
            return None
    name = row.record("sku").text("name")
    meter = AzureMeter(VPN_GATEWAYS, "VPN Gateway", "Basic Gateway" if name == "Basic" else name)
    return Spare("VPN gateway with no connection", ((meter, 1),))


def app_gateway(others: Others, row: Record) -> Optional[Spare]:
    """Find a running application gateway with no member, no scale set and no redirect."""
    if row.text("state") != "Running" or row.integer("redirects") or row.text("id").lower() in others.scaled:
        return None
    if has_members(row, "backendAddresses", "backendIPConfigurations"):
        return None
    sku, scaling = row.record("sku"), row.optional_record("scaling")
    name = sku.text("name")
    why = "application gateway with nothing behind it"
    if name in APP_GATEWAYS_V1:
        return Spare(why, ((AzureMeter(APP_GATEWAYS, *APP_GATEWAYS_V1[name]), sku.integer("capacity")),))
    if name == "Basic":
        return Spare(why, ((AzureMeter(APP_GATEWAYS, BASIC_V2, "Basic Fixed Cost"), 1),))
    if name not in ("Standard_v2", "WAF_v2"):
        raise UnexpectedResponse(f"{name} gateways are not priced")
    product = STANDARD_V2 if name == "Standard_v2" else waf_product(others, row)
    instances = sku.integer("capacity") if scaling is None else scaling.integer("minCapacity")
    fixed = AzureMeter(APP_GATEWAYS, product, "Standard Fixed Cost")
    units = AzureMeter(APP_GATEWAYS, product, "Standard Capacity Units")
    return Spare(why, ((fixed, 1), (units, INSTANCE_UNITS * instances)))


def waf_product(others: Others, row: Record) -> str:
    """Give what a WAF v2 gateway is priced as: the cheaper one, unless its network is known to lack DDoS protection."""
    subnets = [network.record("properties").optional_record("subnet") for network in records(row, "networks")]
    networks = {id_of(subnet).split("/subnets/")[0] for subnet in subnets}
    return WAF_V2 if networks & others.unprotected else WAF_V2_PROTECTED


def firewall(others: Others, row: Record) -> Optional[Spare]:
    """Find a running firewall with no rules, that answers no DNS, by its own settings and its policy's."""
    hub = row.optional_record("virtualHub") is not None
    if not hub and not row.integer("addresses"):
        # A firewall with no address is stopped, and not charged.
        return None
    settings = row.optional_text_map("settings") or {}
    if row.integer("collections") or settings.get(DNS_PROXY, "").lower() == "true" or policy_used(others, row):
        return None
    tier = row.record("sku").text("tier")
    meter = AzureMeter(FIREWALLS, "Azure Firewall", HUB_FIREWALLS.get(tier, tier) if hub else f"{tier} Deployment")
    return Spare("firewall with no rules", ((meter, 1),))


def policy_used(others: Others, row: Record) -> bool:
    """Tell whether a firewall's policy, or one it inherits from, has rules or answers DNS."""
    policy = id_of(row.optional_record("firewallPolicy"))
    while policy:
        found = others.policies.get(policy)
        if found is None:
            raise UnexpectedResponse("its policy is not readable")
        dns = found.optional_record("dns")
        if found.integer("groups") or (dns is not None and dns.optional_flag("enableProxy")):
            return True
        policy = id_of(found.optional_record("basePolicy"))
    return False


def plan(others: Others, row: Record) -> Optional[Spare]:
    """Find an App Service plan that is charged and runs no app and no deployment slot."""
    sku = row.record("sku")
    tier = sku.text("tier").lower()
    if not (INSTANCE_TIERS.match(tier) or tier in SIZED_TIERS) or row.optional_flag("spot"):
        return None
    if row.integer("sites") or row.text("id").lower() in others.slotted:
        return None
    why = "App Service plan with no apps"
    environment = id_of(row.optional_record("environment"))
    if environment:
        found = others.environments.get(environment)
        if found is None:
            raise UnexpectedResponse("its App Service Environment is not readable")
        if found.optional_integer("hosts"):
            # On hosts of its own, the hosts are charged instead of the plans.
            return None
        if environment not in others.busy:
            # An environment with no plan is charged too.
            why += "; delete its App Service Environment with it"
    return Spare(why, plan_charges(sku, tier, row))


def plan_charges(sku: Record, tier: str, row: Record) -> Tuple[Tuple[AzureMeter, float], ...]:
    """Give the prices a plan is charged: its instances' own, or that of their vCPUs and their memory."""
    name, instances = sku.text("name"), sku.integer("capacity")
    if tier not in SIZED_TIERS:
        system = "Linux" if row.optional_flag("linux") else "Windows"
        dev_test = DEV_TEST_OFFER.search(row.optional_text("offer") or "") is not None
        return ((AzureMeter(APP_SERVICE, system, name.lower(), dev_test), instances),)
    service, product, start = SIZED_TIERS[tier]
    if name[-1:] not in SIZES:
        raise UnexpectedResponse(f"{name} plans are not priced")
    vcpus, memory = SIZES[name[-1:]]
    return (
        (AzureMeter(service, product, f"{start} vCPU Duration"), vcpus * instances),
        (AzureMeter(service, product, f"{start} Memory Duration"), memory * instances),
    )


def reservation(others: Others, row: Record) -> Optional[Spare]:
    """Find a reservation of machines with more than its VMs; a VM that is deallocated keeps its own."""
    group_id = row.text("id").lower().split("/capacityreservations/")[0]
    group = others.groups.get(group_id)
    if group is None:
        raise UnexpectedResponse("its group is not readable")
    sharing = group.optional_record("sharing")
    if sharing is not None and sharing.optional_records("subscriptionIds"):
        # Another subscription's VMs use it too.
        return None
    if group.optional_text("reservation") not in TARGETED or row.optional_record("schedule") is not None:
        # Paid ahead, promised for a time, or used by VMs that don't name it.
        return None
    vms = others.vms[row.text("id")]
    if isinstance(vms, AssessmentError):
        raise UnexpectedResponse(f"its VMs can't be read: {vms}")
    sku = row.record("sku")
    size, machines = sku.text("name"), sku.integer("capacity")
    free = machines - vms
    if free <= 0:
        return None
    if group_id in others.scaled:
        # It may use them at other hours.
        raise UnexpectedResponse("a scale set uses its group")
    return Spare(part_unused(free, machines, size), ((AzureMeter(MACHINES, "", size), free),))


@dataclass(frozen=True)
class Rule:
    """A kind of resource: its type, what it is called, and the test that finds one that nothing uses."""

    kind: str
    what: str
    test: Callable[[Record], Optional[Spare]]

    def read(self, clusters: Mapping[Tuple[str, str], str], row: Record) -> Optional[Unused[AzureMeter]]:
        """Read one resource of the kind; None for one that isn't found unused."""
        spare = self.test(row)
        if spare is None:
            return None
        subscription = row.text("subscriptionId")
        cluster = clusters.get((subscription, row.text("resourceGroup").lower()), "")
        place = Place(AZURE, subscription, region_of(row.text("location")), cluster)
        return Unused(self.what, row.text("name"), place, spare.why, spare.charges)


def rules(others: Others) -> Tuple[Rule, ...]:
    """Give the rule of each kind of resource, with what the other resources say."""
    return (
        Rule(ADDRESS, "public IP", address),
        Rule(BALANCER, "load balancer", partial(balancer, others)),
        Rule(NAT_GATEWAY, "NAT gateway", nat_gateway),
        Rule(VPN_GATEWAY, "VPN gateway", partial(vpn_gateway, others)),
        Rule(APP_GATEWAY, "application gateway", partial(app_gateway, others)),
        Rule(FIREWALL, "firewall", partial(firewall, others)),
        Rule(PLAN, "App Service plan", partial(plan, others)),
        Rule(RESERVATION, "machine reservation", partial(reservation, others)),
    )
