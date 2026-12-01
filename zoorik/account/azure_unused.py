"""Azure's resources that nothing uses, each kind by its own test, and what they are charged by the hour.

A resource whose record lacks what its test needs is counted among those that can't be read, and saves nothing.
"""

import re
from collections import Counter
from dataclasses import dataclass
from functools import partial
from typing import (
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
)

from zoorik.account.reading import left_out
from zoorik.account.unused import Found, Reasons, Unused, not_counted, part_unused, priced
from zoorik.cloud.azure import MANAGED_CLUSTER, NO_GRAPH, AzureCli, ManagedGroup, ReservedMachines, region_of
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
# The id of a cluster, which manages the resource group of its nodes.
CLUSTER_ID = re.compile(r"/providers/microsoft\.containerservice/managedclusters/([^/]+)$", re.IGNORECASE)

# How a cluster says that nobody may change what that group holds. An older cluster says nothing.
LOCKED = "ReadOnly"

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

Value = TypeVar("Value")

# How much of each reservation of machines is used, or why that can't be read, by the reservation's id.
Reserved = Mapping[str, Union[ReservedMachines, AssessmentError]]


@dataclass(frozen=True)
class Spare:
    """Why a resource counts as unused, and each price it is charged and how often."""

    why: str
    charges: Tuple[Tuple[AzureMeter, float], ...]


@dataclass(frozen=True)
class Uses:
    """The ids, in lowercase, of the resources that some kind of resource is known to use."""

    known: FrozenSet[str]
    # Why the use of any other isn't known, where one of the kind can't be read; "" where each one can.
    doubt: str

    def use(self, resource: str) -> bool:
        """Tell whether a resource is used, unless that can't be known."""
        if self.doubt and resource not in self.known:
            raise UnexpectedResponse(self.doubt)
        return resource in self.known


@dataclass(frozen=True)
class Policy:
    """A firewall policy: whether it has rules or answers DNS, and the id of the one it inherits from, or ""."""

    used: bool
    base: str


@dataclass(frozen=True)
class Others:
    """What other resources say of one, by its id in lowercase. One that can't be read isn't in its map."""

    # The virtual network gateways with a connection.
    connected: Uses
    # The virtual networks known to have no DDoS protection.
    unprotected: FrozenSet[str]
    policies: Mapping[str, Policy]
    # How many hosts of its own each App Service Environment has.
    environments: Mapping[str, int]
    # The App Service Environments a plan of which runs apps.
    busy: Uses
    # The App Service plans that run a deployment slot.
    slotted: Uses
    # Whether only VMs that name each reservation group, and are in its subscription, use it.
    groups: Mapping[str, bool]
    reserved: Reserved
    # The load balancers and application gateways a scale set is behind, and the reservation groups one uses: scaled to
    # no machines, it keeps them.
    scaled: Uses
    # The id of what manages a resource group, by the group's subscription and lowercase name.
    managers: Mapping[Tuple[str, str], str]
    # Whether each AKS cluster locks the resource group of its nodes.
    locked: Mapping[str, bool]


class AzureUnused:
    """Azure's unused resources, in those of the subscriptions given that Resource Graph can read."""

    def __init__(self, cli: AzureCli, prices: UnusedPrices[AzureMeter], subscriptions: Tuple[str, ...]) -> None:
        """Read through cli, in subscriptions, and price at prices."""
        self._cli = cli
        self._prices = prices
        self._subscriptions = subscriptions

    def read(self, progress: Progress) -> Found:
        """Find the resources that nothing uses, and price them."""
        try:
            subscriptions = self._cli.readable_subscriptions(self._subscriptions)
        except AssessmentError as error:
            return Found((), (f"Azure's subscriptions not read: {error}",))
        closed = left_out("subscription", len(self._subscriptions) - len(subscriptions), NO_GRAPH)
        try:
            rows = self._cli.resources(subscriptions)
            reservations = listed(of_type(rows, RESERVATION), lambda row: row.text("id")).read
            reserved = dict(zip(reservations, parallel(self._cli.reserved_machines, reservations, progress)))
            others = others_of(rows, self._cli.managed_groups(subscriptions), reserved)
        except AssessmentError as error:
            return Found((), (*closed, f"Azure's unused resources not read: Resource Graph: {error}"))
        things: List[Unused[AzureMeter]] = []
        unreadable: Reasons = Counter()
        for rule in rules(others):
            found = listed(of_type(rows, rule.kind), partial(rule.read, others))
            things += [thing for thing in found.read if thing is not None]
            unreadable.update((rule.what, row.reason) for row in found.unreadable)
        result = priced(things, self._prices, progress)
        return Found(result.items, (*closed, *not_counted(unreadable), *result.unread))


def of_type(rows: Iterable[Record], kind: str) -> List[Record]:
    """Give the rows of one resource type."""
    return [row for row in rows if row.known_text("type") == kind]


def me(row: Record) -> str:
    """Give a resource's id in lowercase, by which others name it."""
    return row.text("id").lower()


def id_of(record: Optional[Record]) -> str:
    """Give the id a reference holds, in lowercase; "" for no reference."""
    return "" if record is None else record.text("id").lower()


def others_of(rows: Sequence[Record], groups: Sequence[ManagedGroup], reserved: Reserved) -> Others:
    """Give what the resources that aren't priced say of those that are."""
    slotted = uses(rows, SLOT, slot_plan, "a deployment slot that may run in it can't be read")
    networks = facts(rows, NETWORK, lambda row: row.optional_flag("ddosProtection"))
    return Others(
        connected=uses(rows, CONNECTION, ends, "a connection that may be its own can't be read"),
        unprotected=frozenset(network for network, protected in networks.items() if protected is False),
        policies=facts(rows, POLICY, policy),
        environments=facts(rows, ENVIRONMENT, lambda row: row.optional_integer("hosts") or 0),
        busy=uses(rows, PLAN, partial(busy, slotted), "a plan that may run apps in its environment can't be read"),
        slotted=slotted,
        groups=facts(rows, RESERVATION_GROUP, named_only),
        reserved=reserved,
        scaled=uses(rows, SCALE_SET, kept, "a scale set that may use it can't be read"),
        managers={(group.subscription, group.name.lower()): group.managed_by for group in groups},
        locked=facts(rows, MANAGED_CLUSTER, lambda row: row.optional_text("restriction") == LOCKED),
    )


def uses(rows: Iterable[Record], kind: str, read: Callable[[Record], Iterable[str]], doubt: str) -> Uses:
    """Give the ids that the rows of one resource type use; doubt is why one that isn't among them may be used too."""
    found = listed(of_type(rows, kind), lambda row: frozenset(read(row)))
    return Uses(frozenset(used for row in found.read for used in row), doubt if found.unreadable else "")


def facts(rows: Iterable[Record], kind: str, read: Callable[[Record], Value]) -> Dict[str, Value]:
    """Give what read makes of each row of one resource type, by its id in lowercase."""
    return dict(listed(of_type(rows, kind), lambda row: (me(row), read(row))).read)


def ends(row: Record) -> Iterator[str]:
    """Give the ids, in lowercase, of the gateways at the ends of a connection."""
    for end in ("gateway1", "gateway2"):
        yield id_of(row.optional_record(end))


def slot_plan(row: Record) -> Iterator[str]:
    """Give the id, in lowercase, of the plan a deployment slot runs in."""
    yield (row.optional_text("plan") or "").lower()


def busy(slotted: Uses, row: Record) -> Iterator[str]:
    """Give the id, in lowercase, of the environment in which a plan runs apps or deployment slots."""
    if row.optional_integer("sites") != 0 or me(row) in slotted.known:
        yield id_of(row.optional_record("environment"))


def policy(row: Record) -> Policy:
    """Read a firewall policy."""
    dns = row.optional_record("dns")
    used = row.integer("groups") > 0 or (dns is not None and dns.optional_flag("enableProxy") is True)
    return Policy(used, id_of(row.optional_record("basePolicy")))


def named_only(row: Record) -> bool:
    """Tell whether only VMs that name a reservation group, and are in its subscription, use it."""
    sharing = row.optional_record("sharing")
    shared = sharing is not None and bool(sharing.optional_records("subscriptionIds"))
    return not shared and row.optional_text("reservation") in TARGETED


def kept(row: Record) -> Iterator[str]:
    """Give the ids, in lowercase, of what a scale set keeps in use: what its machines are behind, and their group."""
    yield id_of(row.optional_record("reservationGroup"))
    for card in row.any_records("cards"):
        for configuration in card.record("properties").any_records("ipConfigurations"):
            for pools in SCALE_SET_POOLS:
                for pool in configuration.record("properties").any_records(pools):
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
    return any(pool.record("properties").any_records(name) for pool in row.any_records("pools") for name in lists)


def balancer(others: Others, row: Record) -> Optional[Spare]:
    """Find a load balancer charged for its rules, with no member, no scale set and no NAT rule to a machine."""
    sku, rules = row.record("sku"), row.integer("rules")
    if sku.text("name") not in ("Standard", "Gateway") or rules == 0:
        return None
    nat = any(
        rule.record("properties").optional_record("backendIPConfiguration") is not None
        for rule in row.any_records("natRules")
    )
    if nat or has_members(row, "backendIPConfigurations", "loadBalancerBackendAddresses") or others.scaled.use(me(row)):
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
    if row.text("gatewayType") != "Vpn":
        return None
    clients = row.optional_record("clients")
    if clients is not None:
        pool = clients.optional_record("vpnClientAddressPool")
        addresses = pool.optional_texts("addressPrefixes") if pool else None
        if addresses or clients.any_records("vngClientConnectionConfigurations"):
            return None
    if others.connected.use(me(row)):
        return None
    name = row.record("sku").text("name")
    meter = AzureMeter(VPN_GATEWAYS, "VPN Gateway", "Basic Gateway" if name == "Basic" else name)
    return Spare("VPN gateway with no connection", ((meter, 1),))


def app_gateway(others: Others, row: Record) -> Optional[Spare]:
    """Find a running application gateway with no member, no scale set and no redirect."""
    if row.text("state") != "Running" or row.integer("redirects"):
        return None
    if has_members(row, "backendAddresses", "backendIPConfigurations") or others.scaled.use(me(row)):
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
    subnets = [network.record("properties").optional_record("subnet") for network in row.any_records("networks")]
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
    name = id_of(row.optional_record("firewallPolicy"))
    seen = {""}
    while name not in seen:
        seen.add(name)
        found = others.policies.get(name)
        if found is None:
            raise UnexpectedResponse("its policy is not readable")
        if found.used:
            return True
        name = found.base
    return False


def plan(others: Others, row: Record) -> Optional[Spare]:
    """Find an App Service plan that is charged and runs no app and no deployment slot."""
    sku = row.record("sku")
    tier = sku.text("tier").lower()
    if not (INSTANCE_TIERS.match(tier) or tier in SIZED_TIERS) or row.optional_flag("spot"):
        return None
    if row.integer("sites") or others.slotted.use(me(row)):
        return None
    why = "App Service plan with no apps"
    environment = id_of(row.optional_record("environment"))
    if environment:
        hosts = others.environments.get(environment)
        if hosts is None:
            raise UnexpectedResponse("its App Service Environment is not readable")
        if hosts:
            # Besides the hosts, each vCPU of the plan is charged, at a rate the list doesn't name.
            raise UnexpectedResponse("plans on hosts of their own are not priced")
        if not others.busy.use(environment):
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
    group = me(row).split("/capacityreservations/")[0]
    if group not in others.groups:
        raise UnexpectedResponse("its group is not readable")
    if not others.groups[group] or row.optional_record("schedule") is not None:
        # Paid ahead, promised for a time, or used by VMs of another subscription or that don't name it.
        return None
    use = others.reserved[row.text("id")]
    if isinstance(use, AssessmentError):
        raise UnexpectedResponse(f"its VMs can't be read: {use}")
    size, free = row.record("sku").text("name"), use.charged - use.vms
    if free <= 0:
        return None
    if others.scaled.use(group):
        # It may use them at other hours.
        raise UnexpectedResponse("a scale set uses its group")
    return Spare(part_unused(free, use.charged, size), ((AzureMeter(MACHINES, "", size), free),))


def cluster_of(others: Others, manager: str) -> str:
    """Give the AKS cluster that manages a resource group, unless Azure denies changes to what the group holds."""
    match = CLUSTER_ID.search(manager)
    if match is None:
        raise UnexpectedResponse("another Azure service runs its resource group")
    locked = others.locked.get(manager.lower())
    if locked is None:
        raise UnexpectedResponse("its cluster is not readable")
    if locked:
        raise UnexpectedResponse("its cluster locks its resource group")
    return match.group(1)


@dataclass(frozen=True)
class Rule:
    """A kind of resource: its type, what it is called, and the test that finds one that nothing uses."""

    kind: str
    what: str
    test: Callable[[Record], Optional[Spare]]

    def read(self, others: Others, row: Record) -> Optional[Unused[AzureMeter]]:
        """Read one resource of the kind; None for one that isn't found unused."""
        spare = self.test(row)
        if spare is None:
            return None
        subscription = row.text("subscriptionId")
        manager = others.managers.get((subscription, row.text("resourceGroup").lower()))
        cluster = "" if manager is None else cluster_of(others, manager)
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
