"""What an AKS machine costs besides its price, at West Europe's list prices worked out by hand."""

import unittest
from dataclasses import replace
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, Union
from unittest import mock

from tests.unit.clis import Page, PriceServer
from tests.unit.fleet import TYPE
from tests.unit.test_azure_disks import URL, item
from tests.unit.test_cheaper_types import kind
from tests.unit.test_collect import TYPE_LABEL, aks_read, node, snapshot
from tests.unit.test_fees import DEFENDER_URL, vcpu
from zoorik.cloud.azure import AzureCli, Container, OsDisk
from zoorik.cloud.keys import AZURE
from zoorik.errors import AccessDenied, AssessmentError, PriceListUnreachable
from zoorik.kubectl.objects import Node
from zoorik.kubernetes.azure_extras import AksExtras, AzureExtras, default_size
from zoorik.kubernetes.catalogue import MachineType
from zoorik.kubernetes.collect import collect
from zoorik.kubernetes.extras import UNKNOWN_DISK, Extra
from zoorik.kubernetes.model import ClusterId, ClusterRead, Hold
from zoorik.kubernetes.placement import OS_LABEL
from zoorik.pricing.azure_disks import AzureDiskPrices
from zoorik.pricing.fees import AzureFees

CLUSTER = ClusterId(AZURE, "sub-one", "westeurope", "cluster-one")
APPS = "node pool apps"
TIERS = {"P10": 21.68, "P15": 41.811428, "P20": 80.54, "P30": 148.68}
ITEMS = [
    *(item("Premium SSD Managed Disks", f"{tier} LRS Disk", "1/Month", price) for tier, price in TIERS.items()),
    item("Standard SSD Managed Disks", "E10 LRS Disk", "1/Month", 9.6),
]
# A price list no fee is read from.
NO_FEES = AzureFees(PriceServer({}))
PREMIUM = OsDisk("Premium_LRS", 128, False, True)
D8S, D16S, D4DS, D8DS = "Standard_D8s_v5", "Standard_D16s_v5", "Standard_D4ds_v5", "Standard_D8ds_v5"
D4AS, D4ADS, D4 = "Standard_D4as_v4", "Standard_D4ads_v5", "Standard_D4_v5"
KINDS = (
    kind(TYPE),
    kind(D8S, 8),
    kind(D16S, 16),
    kind(D4DS, os_disk_gb=150),
    kind(D8DS, 8, os_disk_gb=300),
    kind(D4AS, os_disk_gb=100),
    kind(D4ADS, os_disk_gb=150),
    kind(D4, premium_io=False),
)
TYPES: Mapping[str, MachineType] = {each.name.lower(): each for each in KINDS}


def local(size_gb: int) -> OsDisk:
    """Make a machine's own disk of a size on its local storage."""
    return OsDisk("Standard_LRS", size_gb, True, True)


def aks_node(name: str, machine_type: str = TYPE, vcpus: int = 4, pool: str = "apps") -> Node:
    """Make a node of an AKS pool, whose machine's id has capitals as AKS writes them."""
    labels = {TYPE_LABEL: machine_type, "kubernetes.azure.com/agentpool": pool}
    made = node(name, labels, f"azure:///subscriptions/sub-one/resourceGroups/Group-One/machines/{name}")
    return replace(made, capacity={**made.capacity, "cpu": vcpus * 1000})


def made_cli(covered: Union[bool, AssessmentError]) -> mock.Mock:
    """Make an AzureCli of a subscription whose containers Defender covers or not, or why that can't be read."""
    cli: mock.Mock = mock.create_autospec(AzureCli, instance=True)
    cli.readable_subscriptions.side_effect = lambda asked: asked
    if isinstance(covered, AssessmentError):
        cli.containers_plan.side_effect = covered
    else:
        cli.containers_plan.return_value = covered
    return cli


def read(
    nodes: Sequence[Node],
    disks: Union[Mapping[str, OsDisk], AssessmentError],
    prices: Optional[AzureDiskPrices] = None,
    types: Mapping[str, MachineType] = TYPES,
) -> AksExtras:
    """Read what a cluster's machines cost besides their price: their disks by node name, or why they aren't read."""
    cli = made_cli(covered=False)
    if isinstance(disks, AssessmentError):
        cli.os_disks.side_effect = disks
    else:
        prefix = "/subscriptions/sub-one/resourcegroups/group-one/machines/"
        cli.os_disks.return_value = {f"{prefix}{name}": disk for name, disk in disks.items()}
    source = aks_read(nodes, [])
    served = AzureDiskPrices(PriceServer({URL: {"Items": ITEMS}}))
    cli.readable_subscriptions.side_effect = lambda asked: asked[:2]
    reader = AzureExtras(cli, ["sub-one", "sub-two", "sub-three"], served if prices is None else prices, NO_FEES)
    found = reader.read(CLUSTER, source, collect(CLUSTER, source).state, types)
    cli.readable_subscriptions.assert_called_once_with(("sub-one", "sub-two", "sub-three"))
    cli.os_disks.assert_called_once_with(("sub-one", "sub-two"))
    return found


def new(disk: OsDisk, machine_type: str, vcpus: int, *kinds: str) -> Dict[str, Optional[Extra]]:
    """Give what a new machine of each of kinds costs in a pool of one machine, with disk."""
    found = read([aks_node("aks-0", machine_type, vcpus)], {"aks-0": disk})
    return {each: found.new(APPS, TYPES[each.lower()]) for each in kinds}


class HoldTest(unittest.TestCase):
    """What keeps a machine charged for while it doesn't run."""

    def test_its_pool_says_it(self) -> None:
        """As its cluster's record does; nothing keeps a machine of another pool so."""
        nodes = [aks_node("aks-0"), aks_node("aks-1", pool="hosts")]
        source = ClusterRead(snapshot(nodes), {}, holds={"node pool hosts": Hold.HOST})
        cli = made_cli(covered=False)
        cli.os_disks.return_value = {}
        served = AzureDiskPrices(PriceServer({URL: {"Items": ITEMS}}))
        state = collect(CLUSTER, source).state
        found = AzureExtras(cli, ["sub-one"], served, NO_FEES).read(CLUSTER, source, state, TYPES)
        self.assertEqual([found.hold(each) for each in state.machines], [None, Hold.HOST])


class NewDiskTest(unittest.TestCase):
    """The disk a new machine of a pool has at most: West Europe's P10 $21.68, P15 $41.81, P20 $80.54, E10 $9.60."""

    def test_a_machine_of_more_vcpus_has_akss_default_size(self) -> None:
        """A pool of D4s v5 at 128 GB Premium: 4 vCPUs P10, 8 vCPUs 256 GB (P15), 16 vCPUs 512 GB (P20)."""
        found = new(PREMIUM, TYPE, 4, TYPE, D8S, D16S)
        self.assertEqual(found, {TYPE: Extra(21.68), D8S: Extra(41.81), D16S: Extra(80.54)})

    def test_a_machine_of_no_more_vcpus_has_the_pools_size(self) -> None:
        """A pool of D16s v5 at 512 GB: a D4s v5 has 512 too, P20; at 128 GB, P10, as the pool may set either size."""
        large = OsDisk("Premium_LRS", 512, False, True)
        self.assertEqual(new(large, D16S, 16, TYPE), {TYPE: Extra(80.54)})
        self.assertEqual(new(PREMIUM, D16S, 16, TYPE, D16S), {TYPE: Extra(21.68), D16S: Extra(21.68)})

    def test_a_pools_size_above_akss_default_holds_for_every_machine(self) -> None:
        """A pool of D4s v5 at 1,024 GB: a D8s v5, 256 GB by default, has 1,024 too, P30 $148.68."""
        self.assertEqual(new(OsDisk("Premium_LRS", 1024, False, True), TYPE, 4, D8S), {D8S: Extra(148.68)})

    def test_the_pools_machine_of_most_vcpus_shows_its_size(self) -> None:
        """A D4s v5 and a D16s v5, both at 128 GB: the pool sets the size, so a D8s v5 has 128 GB too, P10."""
        nodes = [aks_node("aks-0"), aks_node("aks-1", D16S, 16)]
        found = read(nodes, {"aks-0": PREMIUM, "aks-1": PREMIUM})
        self.assertEqual(found.new(APPS, TYPES[D8S.lower()]), Extra(21.68))

    def test_a_pool_of_local_disks_has_local_ones_where_there_is_room(self) -> None:
        """A D8ds v5 whose local disk of 300 GB fills it: AKS sizes the next by its type, so 128 GB is what it needs.

        A D4ds v5 (150) has one, $0. A D8s v5 has none: 300 GB, P20. A D4as v4 has 100, below 128: 300 GB, P20.
        """
        found = new(local(300), D8DS, 8, D4DS, D8S, D4AS)
        self.assertEqual(found, {D4DS: Extra(), D8S: Extra(80.54), D4AS: Extra(80.54)})

    def test_the_local_disk_that_needs_most_room_holds_for_the_pool(self) -> None:
        """One D8ds v5's 300 GB fill it and need 128, another's 200 don't and need 200: a D4ds v5 has 150, so P20."""
        nodes = [aks_node("aks-0", D8DS, 8), aks_node("aks-1", D8DS, 8)]
        found = read(nodes, {"aks-0": local(300), "aks-1": local(200)})
        self.assertEqual(found.new(APPS, TYPES[D4DS.lower()]), Extra(80.54))

    def test_a_local_disk_that_does_not_fill_its_machine_needs_its_size(self) -> None:
        """128 GB of a D4ads v5's 150: D4ads v5 and D8ds v5 have room. 139 GB: a type with 140 has, one with 128 not.

        It has a managed disk of 139 GB then, P15.
        """
        self.assertEqual(new(local(128), D4ADS, 4, D4ADS, D8DS), {D4ADS: Extra(), D8DS: Extra()})
        types = {**TYPES, "room-128": kind("room-128", os_disk_gb=128), "room-140": kind("room-140", os_disk_gb=140)}
        found = read([aks_node("aks-0", D4ADS)], {"aks-0": local(139)}, types=types)
        self.assertEqual(found.new(APPS, types["room-128"]), Extra(41.81))
        self.assertEqual(found.new(APPS, types["room-140"]), Extra())

    def test_room_for_just_the_disk_is_not_enough(self) -> None:
        """A machine with Trusted Launch takes 1 GiB of it: 128 GB of local storage holds no disk of 128."""
        types = {**TYPES, "room-128": kind("room-128", os_disk_gb=128), "room-129": kind("room-129", os_disk_gb=129)}
        found = read([aks_node("aks-0", D4ADS)], {"aks-0": local(128)}, types=types)
        self.assertEqual(found.new(APPS, types["room-128"]), Extra(21.68))
        self.assertEqual(found.new(APPS, types["room-129"]), Extra())

    def test_a_local_disk_of_a_type_not_listed_needs_its_size(self) -> None:
        """Nothing says that 220 GB fill the machine, so a D4ds v5 (150) has a managed disk: 220 GB, P15."""
        found = new(local(220), "Standard_D4ads_v6", 4, D4DS, D8DS)
        self.assertEqual(found, {D4DS: Extra(41.81), D8DS: Extra()})

    def test_a_pool_of_both_has_a_managed_disk_of_the_largest_size(self) -> None:
        """One D8ds v5 with 300 GB of local disk and one with a 128 GB Standard SSD: 300 GB, and no E20 is listed."""
        nodes = [aks_node("aks-0", D8DS, 8), aks_node("aks-1", D8DS, 8)]
        found = read(nodes, {"aks-0": local(300), "aks-1": OsDisk("StandardSSD_LRS", 128, False, True)})
        self.assertIsNone(found.new(APPS, TYPES[D4DS.lower()]))
        self.assertEqual(found.notes, ("machine disks not priced: no list price for E20 LRS in westeurope",))

    def test_the_dearest_of_a_pools_kinds_of_disk_counts(self) -> None:
        """One machine with a Standard SSD, E10 $9.60, and one with a Premium one, P10 $21.68: $21.68."""
        nodes = [aks_node("aks-0"), aks_node("aks-1")]
        found = read(nodes, {"aks-0": OsDisk("StandardSSD_LRS", 128, False, True), "aks-1": PREMIUM})
        self.assertEqual(found.new(APPS, TYPES[TYPE.lower()]), Extra(21.68))

    def test_a_kind_of_disk_with_no_list_price_leaves_no_new_machine(self) -> None:
        """One machine with a Premium SSD, P10 $21.68, and one with a zone-redundant one, which isn't listed here.

        A new machine may have the second, and nothing says what that costs.
        """
        nodes = [aks_node("aks-0"), aks_node("aks-1")]
        found = read(nodes, {"aks-0": PREMIUM, "aks-1": OsDisk("Premium_ZRS", 128, False, True)})
        self.assertIsNone(found.new(APPS, TYPES[TYPE.lower()]))

    def test_a_type_that_takes_premium_disks_has_one_where_the_pools_types_take_none(self) -> None:
        """D4 v5 takes no premium disk, so AKS gave it a Standard SSD, E10; a D4s v5 may get a P10, a D4 v5 doesn't.

        A pool whose D4s v5 have Standard SSDs has them by choice: its new machines have one too.
        """
        standard = OsDisk("StandardSSD_LRS", 128, False, True)
        self.assertEqual(new(standard, D4, 4, TYPE, D4), {TYPE: Extra(21.68), D4: Extra(9.6)})
        self.assertEqual(new(standard, TYPE, 4, TYPE, D4), {TYPE: Extra(9.6), D4: Extra(9.6)})
        both = read([aks_node("aks-0"), aks_node("aks-1", D4)], {"aks-0": standard, "aks-1": standard})
        self.assertEqual(both.new(APPS, TYPES[TYPE.lower()]), Extra(9.6))

    def test_a_type_not_listed_may_take_no_premium_disks(self) -> None:
        """Nothing says why its machine has a Standard SSD, E10, so a D4s v5 in its pool may get a P10."""
        standard = OsDisk("StandardSSD_LRS", 128, False, True)
        self.assertEqual(new(standard, "Standard_D4s_v7", 4, TYPE), {TYPE: Extra(21.68)})

    def test_a_pool_with_no_known_disk_has_akss_default_and_it_is_uncounted(self) -> None:
        """4 vCPUs 128 GB, P10, and 8 vCPUs 256 GB, P15: one disk more than the run can price today's at."""
        found = read([aks_node("aks-0")], {})
        self.assertEqual(found.new(APPS, TYPES[TYPE.lower()]), Extra(21.68, uncounted=UNKNOWN_DISK))
        self.assertEqual(found.new(APPS, TYPES[D8DS.lower()]), Extra(41.81, uncounted=UNKNOWN_DISK))

    def test_akss_default_sizes(self) -> None:
        """1 to 7 vCPUs 128 GB, 8 to 15 256, 16 to 63 512, 64 and more 1,024."""
        sizes = {vcpus: default_size(vcpus) for vcpus in (1, 7, 8, 15, 16, 63, 64, 416)}
        self.assertEqual(sizes, {1: 128, 7: 128, 8: 256, 15: 256, 16: 512, 63: 512, 64: 1024, 416: 1024})


class TodayTest(unittest.TestCase):
    """What goes when one of today's machines goes."""

    def extras(self, found: AksExtras, nodes: Sequence[Node]) -> Dict[str, Extra]:
        """Give what each machine of nodes takes with it."""
        source = aks_read(nodes, [])
        return {each.name: found.machine(each) for each in collect(CLUSTER, source).state.machines}

    def test_its_disk_goes_with_it(self) -> None:
        """A P10 goes; one that stays when its VM goes, a local one and an unknown one beside known ones count $0."""
        names = ("goes", "stays", "local", "unknown")
        nodes = [aks_node(name) for name in names]
        found = read(nodes, {"goes": PREMIUM, "stays": replace(PREMIUM, goes=False), "local": local(128)})
        self.assertEqual(
            self.extras(found, nodes),
            {"goes": Extra(21.68), "stays": Extra(), "local": Extra(), "unknown": Extra()},
        )
        self.assertEqual(found.notes, ("machine disks not known for 1 machine",))

    def test_a_pool_with_no_known_disk_has_one_uncounted_for_each_machine(self) -> None:
        """The other pool's are known, so only this one's number of machines may not rise."""
        nodes = [aks_node("aks-0"), aks_node("aks-1", pool="batch")]
        found = read(nodes, {"aks-0": PREMIUM})
        self.assertEqual(self.extras(found, nodes), {"aks-0": Extra(21.68), "aks-1": Extra(uncounted=UNKNOWN_DISK)})

    def test_disks_that_can_not_be_read_are_unknown_and_named(self) -> None:
        """Resource Graph refuses: each machine has one uncounted, and the reason is named once."""
        nodes = [aks_node("aks-0"), aks_node("aks-1")]
        found = read(nodes, AccessDenied("access denied"))
        unknown = Extra(uncounted=UNKNOWN_DISK)
        self.assertEqual(self.extras(found, nodes), {"aks-0": unknown, "aks-1": unknown})
        self.assertEqual(found.notes, ("machine disks not readable: access denied",))

    def test_a_price_list_that_can_not_be_read_prices_no_disk(self) -> None:
        """Today's disks count nothing, no type with a managed disk is offered, and the reason is named once."""
        prices = AzureDiskPrices(PriceServer({URL: PriceListUnreachable("the price list could not be reached")}))
        nodes = [aks_node("aks-0")]
        found = read(nodes, {"aks-0": PREMIUM}, prices)
        self.assertEqual(self.extras(found, nodes), {"aks-0": Extra()})
        self.assertIsNone(found.new(APPS, TYPES[TYPE.lower()]))
        self.assertEqual(found.notes, ("machine disks not priced: the price list could not be reached",))

    def test_a_node_with_no_id_has_no_known_disk(self) -> None:
        """Nothing names its machine."""
        nodes = [replace(aks_node("aks-0"), provider_id=None)]
        found = read(nodes, {"aks-0": PREMIUM})
        self.assertEqual(self.extras(found, nodes), {"aks-0": Extra(uncounted=UNKNOWN_DISK)})

    def test_a_cluster_with_no_machine_that_may_have_a_price_reads_nothing(self) -> None:
        """One whose system isn't priced: neither its disk nor its subscription's plan is read."""
        nodes = [replace(aks_node("odd-0"), labels={OS_LABEL: "plan9"})]
        cli = made_cli(covered=False)
        source = replace(aks_read(nodes, []), vcpu_fee=True)
        reader = AzureExtras(cli, ["sub-one"], AzureDiskPrices(PriceServer({URL: {"Items": ITEMS}})), NO_FEES)
        found = reader.read(CLUSTER, source, collect(CLUSTER, source).state, TYPES)
        cli.os_disks.assert_not_called()
        cli.containers_plan.assert_not_called()
        cli.containers.assert_not_called()
        self.assertEqual(found.notes, ())


def windows_node(name: str) -> Node:
    """Make a Windows node of an AKS pool."""
    made = aks_node(name, pool="win")
    return replace(made, labels={**made.labels, OS_LABEL: "windows"})


class WindowsTest(unittest.TestCase):
    """What the price of an AKS cluster's Windows machines holds."""

    OFFER = "MS-AZR-0003P"

    def cli(self, offers: Union[Mapping[str, str], AssessmentError]) -> mock.Mock:
        """Make an AzureCli that gives the offer of each subscription, or says why it can't."""
        cli = made_cli(covered=False)
        cli.os_disks.return_value = {}
        if isinstance(offers, AssessmentError):
            cli.containers.side_effect = offers
        else:
            cli.containers.return_value = {
                (name, ""): Container(name, False, "", {}, offer) for name, offer in offers.items()
            }
        return cli

    def systems(self, cli: mock.Mock, nodes: Sequence[Node], licence: str = "", account: str = "Sub-One") -> List[str]:
        """Give the system that each machine's price holds, in a cluster with a Windows licence of the customer's."""
        reader = AzureExtras(cli, ["sub-one"], AzureDiskPrices(PriceServer({URL: {"Items": ITEMS}})), NO_FEES)
        cluster = replace(CLUSTER, account=account)
        source = replace(aks_read(nodes, []), licence=licence)
        state = collect(cluster, source).state
        found = reader.read(cluster, source, state, TYPES)
        return [found.system(machine).value for machine in state.machines]

    def test_a_windows_machine_pays_for_windows_and_a_linux_one_does_not(self) -> None:
        """Whatever case its subscription's id is in."""
        cli = self.cli({"sub-one": self.OFFER})
        nodes = [aks_node("aks-0"), windows_node("win-0")]
        self.assertEqual(self.systems(cli, nodes), ["Linux", "Windows"])
        cli.containers.assert_called_once_with(("sub-one",))

    def test_a_licence_of_the_customers_own_covers_windows(self) -> None:
        """Azure Hybrid Benefit for Windows Server, and the multi-tenant rights of Windows; "None" is no licence."""
        for licence, system in (("Windows_Server", "Linux"), ("Windows_Client", "Linux"), ("None", "Windows")):
            with self.subTest(licence):
                cli = self.cli({"sub-one": self.OFFER})
                self.assertEqual(self.systems(cli, [windows_node("win-0")], licence), [system])
                self.assertEqual(cli.containers.called, licence == "None")

    def test_an_offer_that_covers_windows_or_is_not_known_gives_the_price_of_linux(self) -> None:
        """A Dev/Test subscription, one in no list, one with no offer, and a list that can't be read."""
        offers: Sequence[Union[Mapping[str, str], AssessmentError]] = (
            {"sub-one": "MSDNDevTest_2014-09-01"},
            {"sub-two": self.OFFER},
            {"sub-one": ""},
            AccessDenied("access denied"),
        )
        for each in offers:
            with self.subTest(each):
                self.assertEqual(self.systems(self.cli(each), [windows_node("win-0")]), ["Linux"])

    def test_the_offers_are_not_read_for_a_cluster_with_no_windows_machine(self) -> None:
        """Its machines are Linux ones."""
        cli = self.cli({"sub-one": self.OFFER})
        self.assertEqual(self.systems(cli, [aks_node("aks-0")]), ["Linux"])
        cli.containers.assert_not_called()


class FeesTest(unittest.TestCase):
    """The fees on each vCPU: Defender for Containers at West Europe's $0.00941 an hour, and AKS Automatic's."""

    def fees(
        self, covered: Union[bool, AssessmentError], page: Page, automatic: bool = False
    ) -> Tuple[Extra, Optional[Extra], Tuple[str, ...]]:
        """Give what a machine of 4 vCPUs with a P10 costs besides its price, what one of 8 would, and the notes."""
        cli = made_cli(covered)
        cli.os_disks.return_value = {"/subscriptions/sub-one/resourcegroups/group-one/machines/aks-0": PREMIUM}
        source = replace(aks_read([aks_node("aks-0")], []), vcpu_fee=automatic)
        (machine,) = collect(CLUSTER, source).state.machines
        disks = AzureDiskPrices(PriceServer({URL: {"Items": ITEMS}}))
        reader = AzureExtras(cli, ["sub-one"], disks, AzureFees(PriceServer({DEFENDER_URL: page})))
        found = reader.read(CLUSTER, source, collect(CLUSTER, source).state, TYPES)
        cli.containers_plan.assert_called_once_with("sub-one")
        return found.machine(machine), found.new(APPS, TYPES[D8S.lower()]), found.notes

    def test_defender_charges_for_each_vcpu_of_a_covered_subscription(self) -> None:
        """4 x 0.00941 = $0.03764 an hour goes with a D4s v5, and 8 x 0.00941 = $0.07528 comes with a D8s v5."""
        found = self.fees(True, {"Items": [vcpu(0.00941)]})
        self.assertEqual(found, (Extra(21.68, 0.03764), Extra(41.81, 0.07528), ()))

    def test_it_counts_nothing_for_a_windows_machine(self) -> None:
        """Beside a Linux one of 4 vCPUs, which pays $0.03764 an hour; neither has a known disk."""
        cli = made_cli(True)
        cli.os_disks.return_value = {}
        nodes = [aks_node("aks-0"), windows_node("win-0")]
        state = collect(CLUSTER, aks_read(nodes, [])).state
        fees = AzureFees(PriceServer({DEFENDER_URL: {"Items": [vcpu(0.00941)]}}))
        reader = AzureExtras(cli, ["sub-one"], AzureDiskPrices(PriceServer({URL: {"Items": ITEMS}})), fees)
        found = reader.read(CLUSTER, aks_read(nodes, []), state, TYPES)
        self.assertEqual([found.machine(each).fee for each in state.machines], [0.03764, 0.0])

    def test_it_charges_nothing_where_its_plan_is_off(self) -> None:
        """No price is asked for either."""
        self.assertEqual(self.fees(False, AssessmentError("not asked")), (Extra(21.68), Extra(41.81), ()))

    def test_vcpus_whose_plan_can_not_be_read_are_uncounted(self) -> None:
        """4 of today's machine and 8 of the new one, so no step may leave more; the reason is named."""
        found = self.fees(AccessDenied("access denied"), AssessmentError("not asked"))
        uncounted = (Extra(21.68, uncounted=(0, 4)), Extra(41.81, uncounted=(0, 8)))
        self.assertEqual(found, (*uncounted, ("Defender for Containers fee not known: access denied",)))

    def test_vcpus_with_no_list_price_are_uncounted(self) -> None:
        """The region's list has no price, or can't be reached."""
        unreachable = "the price list could not be reached"
        pages: Dict[str, Page] = {
            "no list price in westeurope": {"Items": []},
            unreachable: PriceListUnreachable(unreachable),
        }
        for reason, page in pages.items():
            with self.subTest(reason):
                machine, made, notes = self.fees(True, page)
                self.assertEqual((machine.uncounted, machine.fee), ((0, 4), 0.0))
                self.assertEqual(made, Extra(41.81, uncounted=(0, 8)))
                self.assertEqual(notes, (f"Defender for Containers fee not known: {reason}",))

    def test_aks_automatics_fee_is_uncounted_and_named(self) -> None:
        """Beside what Defender charges, and once where that isn't known either."""
        page = {"Items": [vcpu(0.00941)]}
        note = "AKS Automatic's fee isn't counted"
        both = (Extra(21.68, 0.03764, (0, 4)), Extra(41.81, 0.07528, (0, 8)), (note,))
        self.assertEqual(self.fees(True, page, automatic=True), both)
        machine, _, notes = self.fees(AccessDenied("access denied"), page, automatic=True)
        self.assertEqual(machine, Extra(21.68, uncounted=(0, 4)))
        self.assertEqual(notes, (note, "Defender for Containers fee not known: access denied"))
        _, _, notes = self.fees(False, page, automatic=True)
        self.assertEqual(notes, (note,))
