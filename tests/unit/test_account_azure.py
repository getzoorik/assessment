"""Azure's disks and VMs for the account part, on made-up answers of Resource Graph and the Compute SKUs."""

import json
from dataclasses import dataclass, field, replace
from typing import Dict, List, Mapping, Sequence

from tests.replay.disks import (
    D8S,
    SKUS_ARGS,
    attached,
    bare_terms,
    disk_id,
    disk_row,
    graph_args,
    set_id,
    skus,
    vm_id,
    vm_row,
    vm_size,
)
from tests.replay.recording import Call
from tests.replay.scenarios import AZURE_SCOPE, GROUP, REGION, SUB, TENANT, Json, az_call, az_failure
from tests.unit.clis import CloudTestCase, WatchingRunner
from zoorik.account.azure_inventory import AzureAccount
from zoorik.account.model import (
    AccountDisk,
    AccountEstate,
    DiskState,
    DiskTrait,
    Feature,
    Held,
    Machine,
    MachineDisk,
    Power,
    Stays,
)
from zoorik.cloud import azure as azure_cloud
from zoorik.cloud.azure import AzureCli, Subscription
from zoorik.cloud.keys import AZURE
from zoorik.cloud.started import StartedCommands
from zoorik.metrics.model import OS_DISK, MetricKey, metric_window
from zoorik.pricing.disks import DiskSpec
from zoorik.pricing.machines import Capacity
from zoorik.savings import Place

HERE = Place(AZURE, SUB, REGION)
REFUSED = "ERROR: (AuthorizationFailed) The client does not have authorization to perform this action.\n"
# The metric window starts at 2025-12-22T09:00:00Z.
BEFORE = "2025-12-22T08:59:59.9999999+00:00"
WITHIN = "2025-12-22T09:00:00.0000001+00:00"
WEB_VM = f"{set_id('web')}/virtualMachines/0"


def ignore(done: int, total: int) -> None:
    """Take a read's progress, which these tests don't check."""


def container(name: str, *, group: bool = True, tags: Mapping[str, object], offer: str = "") -> Json:
    """Make a subscription's or a resource group's row."""
    kind = "microsoft.resources/subscriptions" + ("/resourcegroups" if group else "")
    return {"type": kind, "subscriptionId": SUB, "name": name, "tags": tags, "offer": offer}


def managed_group(name: str, kind: str) -> Json:
    """Make the row of a resource group that a resource of a type manages."""
    return {"subscriptionId": SUB, "name": name, "managedBy": f"/subscriptions/{SUB}/providers/{kind}/one"}


def scale_set(name: str, **changed: object) -> Json:
    """Make a scale set's row, with changes."""
    return {"id": set_id(name), "size": "Standard_D8s_v5", **bare_terms(), **changed}


GROUPS = [
    managed_group("group-nodes", "Microsoft.ContainerService/managedClusters"),
    managed_group("group-lake", "Microsoft.Databricks/workspaces"),
]
SUBSCRIPTION = container("subscription-one", group=False, tags={}, offer="EnterpriseAgreement_2014-09-01")
CONTAINERS = [SUBSCRIPTION, container(GROUP, tags={}), container("group-nodes", tags={})]
QUERIES = {
    "subs": azure_cloud.SUBSCRIPTIONS_QUERY,
    "disks": azure_cloud.DISK_QUERY,
    "vms": azure_cloud.VM_QUERY,
    "set_vms": azure_cloud.SET_VM_QUERY,
    "sets": azure_cloud.SCALE_SET_QUERY,
    "autoscale": azure_cloud.AUTOSCALE_QUERY,
    "groups": azure_cloud.MANAGED_GROUPS_QUERY,
    "containers": azure_cloud.CONTAINERS_QUERY,
    "changes": azure_cloud.CHANGES_QUERY,
}


@dataclass
class Account:
    """A made-up directory: what Resource Graph's queries give, those that fail, and the region's sizes."""

    rows: Mapping[str, Sequence[Json]] = field(default_factory=dict)
    failing: Sequence[str] = ()
    skus: Sequence[Call] = field(default_factory=lambda: [skus()])
    # The subscriptions the run reads.
    scope: Sequence[str] = (SUB,)

    @property
    def calls(self) -> List[Call]:
        """Give the answers to every call."""
        rows: Dict[str, Sequence[Json]] = {
            "subs": [{"subscriptionId": SUB}],
            "groups": GROUPS,
            "containers": CONTAINERS,
        }
        rows.update(self.rows)
        found = []
        for name, query in QUERIES.items():
            asked = rows["subs"] if name != "subs" else [{"subscriptionId": sub} for sub in self.scope]
            subs = json.dumps([row["subscriptionId"] for row in asked])
            args = [arg.replace(json.dumps([SUB]), subs) for arg in graph_args(query)]
            given = {"data": list(rows.get(name, ()))}
            found.append(az_failure(args, REFUSED) if name in self.failing else az_call(args, given))
        return [*found, *self.skus]


class AccountCase(CloudTestCase):
    """A test that reads a made-up subscription."""

    runner: WatchingRunner

    def estate(self, account: Account) -> AccountEstate:
        """Read the subscription's disks and VMs."""
        host, self.runner = self.host(account.calls)
        scope = replace(AZURE_SCOPE, subscriptions=tuple(Subscription(sub, sub, TENANT) for sub in account.scope))
        return AzureAccount(AzureCli(host, StartedCommands()), scope).read(metric_window(self.clock), ignore)

    def disks(self, *rows: Json, failing: Sequence[str] = (), **others: Sequence[Json]) -> Dict[str, AccountDisk]:
        """Read disks by their names; others are the other queries' rows."""
        estate = self.estate(Account({"disks": rows, **others}, failing))
        return {disk.name: disk for disk in estate.disks}

    def disk(self, row: Json, failing: Sequence[str] = (), **others: Sequence[Json]) -> AccountDisk:
        """Read one disk."""
        (found,) = self.disks(row, failing=failing, **others).values()
        return found

    def machines(self, *rows: Json, failing: Sequence[str] = (), **others: Sequence[Json]) -> Dict[str, Machine]:
        """Read VMs by their names; others are the other queries' rows."""
        estate = self.estate(Account({"vms": rows, **others}, failing))
        return {machine.name: machine for machine in estate.machines}

    def machine(self, row: Json, failing: Sequence[str] = (), **others: Sequence[Json]) -> Machine:
        """Read one VM."""
        (found,) = self.machines(row, failing=failing, **others).values()
        return found


def data(name: str = "data-one", holder: str = vm_id("vm-one"), **changed: object) -> Json:
    """Make the row of a data disk of 512 GB on a VM, with changes."""
    return {**disk_row(name, 512, "P20"), "holder": holder, **changed}


def vm(name: str = "vm-one", **changed: object) -> Json:
    """Make the row of a VM with one data disk, with changes."""
    return vm_row(name, [attached(3, "data-one", 512)], **changed)


class DisksTest(AccountCase):
    """The disks."""

    def test_a_disk_has_its_price_its_place_and_its_vm(self) -> None:
        """A P20 in zone 1 at LUN 3 of a VM whose size takes premium disks."""
        found = self.disk(data(), vms=[vm()])
        expected = AccountDisk(
            id=disk_id("data-one"),
            name="data-one",
            place=HERE,
            spec=DiskSpec("Premium_LRS", 512, "P20", 2300, 150),
            state=DiskState.ATTACHED,
            vm=MetricKey(vm_id("vm-one"), SUB, REGION),
            lun=3,
            cached=False,
            new=False,
            held=None,
            claim="",
            has=frozenset(
                (
                    DiskTrait.DATA,
                    DiskTrait.SECTORS_512,
                    DiskTrait.NO_IMAGE,
                    DiskTrait.NO_ADE,
                    DiskTrait.ONE_ENCRYPTION,
                    DiskTrait.V2_OFFERED,
                    DiskTrait.PREMIUM_VM,
                )
            ),
            vm_iops=12_800,
            vm_mbps=290,
        )
        self.assertEqual(found, expected)

    def test_a_vms_os_disk_goes_with_it(self) -> None:
        """A disk attached to it doesn't, nor one whose VM has no record."""
        self.assertTrue(self.disk(data("vm-one-os"), vms=[vm()]).goes)
        self.assertFalse(self.disk(data(), vms=[vm()]).goes)
        self.assertFalse(self.disk(data(holder=vm_id("vm-two")), vms=[vm()]).goes)

    def test_each_state_says_what_holds_the_disk(self) -> None:
        """A deallocated VM's disk is Reserved: it is that VM's. One that is copied from or to is nobody's to change."""
        holder = vm_id("vm-one")
        for state, held_by, expected in (
            ("Attached", holder, DiskState.ATTACHED),
            ("Reserved", holder, DiskState.ATTACHED),
            ("Unattached", "", DiskState.FREE),
            ("Unattached", holder, DiskState.BUSY),
            ("ActiveSAS", "", DiskState.BUSY),
            ("ActiveSASFrozen", holder, DiskState.BUSY),
            ("ReadyToUpload", "", DiskState.BUSY),
            ("ActiveUpload", "", DiskState.BUSY),
            ("Frozen", holder, DiskState.BUSY),
            ("", "", DiskState.BUSY),
        ):
            with self.subTest(state, holder=held_by):
                self.assertIs(self.disk(data(state=state, holder=held_by)).state, expected)

    def test_a_copy_that_site_recovery_or_backup_writes_to_is_not_free(self) -> None:
        """By its tag, whatever its case, or by how its name starts; another tag or name says nothing."""
        for name, tags, expected in (
            ("data-one", {"ASR-ReplicaDisk": "x"}, DiskState.BUSY),
            ("data-one", {"asrseeddisk": ""}, DiskState.BUSY),
            ("data-one", {"RSVaultBackup": "policy"}, DiskState.BUSY),
            ("ms-asr-0123", None, DiskState.BUSY),
            ("ASRSeedDisk-data", None, DiskState.BUSY),
            ("data-ms-asr-", {"asr": "no"}, DiskState.FREE),
        ):
            row = data(name, "", state="Unattached", tags=tags)
            with self.subTest(name, tags=tags):
                self.assertIs(self.disk(row).state, expected)

    def test_an_os_disk_is_measured_by_its_vm_and_is_no_data_disk(self) -> None:
        """Its LUN is OS_DISK, and its caching is the VM's record of it."""
        row = data("vm-one-os", osType="Linux")
        os_disk = {**attached(0, "vm-one-os", 30), "caching": "ReadWrite"}
        found = self.disk(row, vms=[vm(osDisk=os_disk)])
        self.assertEqual((found.lun, found.cached), (OS_DISK, True))
        self.assertEqual(found.vm, MetricKey(vm_id("vm-one"), SUB, REGION))
        self.assertNotIn(DiskTrait.DATA, found.has)

    def test_an_os_disk_is_one_whatever_its_record_says(self) -> None:
        """A VM starts from it, so it can't become a type that only data disks have."""
        self.assertNotIn(DiskTrait.DATA, self.disk(data("vm-one-os", osType=""), vms=[vm()]).has)

    def test_a_disk_whose_vm_is_not_known_is_not_measured_and_may_be_cached(self) -> None:
        """Its VM has no record, or its VM's record doesn't list it: it gets no type that asks for its VM."""
        elsewhere = vm_row("vm-one", [attached(3, "data-other", 512)])
        for vms in ([], [elsewhere]):
            found = self.disk(data(), vms=vms)
            with self.subTest(vms=len(vms)):
                self.assertEqual((found.vm, found.cached, found.held), (None, True, None))
                self.assertFalse(found.has & {DiskTrait.V2_OFFERED, DiskTrait.PREMIUM_VM})

    def test_a_disk_beside_one_that_is_not_managed_is_found(self) -> None:
        """Its VM's record lists the other by where it is kept, and the VM takes it along."""
        row = vm_row("vm-one", [{"lun": 0, "caching": "ReadOnly", "vhd": {}}, attached(3, "data-one", 512)])
        self.assertEqual(self.disk(data(), vms=[row]).lun, 3)
        found = self.machine(row, disks=[data()])
        self.assertEqual(
            [(disk.id, disk.lun, disk.cached) for disk in found.disks[1:]],
            [("", 0, True), (disk_id("data-one", GROUP.upper()), 3, False)],
        )
        self.assertIn(Feature.PREMIUM, found.has)

    def test_how_fast_a_disks_vm_is_without_its_cache_may_not_be_known(self) -> None:
        """Its size isn't listed, or doesn't say."""
        silent = {**vm_size("Standard_D8_v5", 16, 12800, 290_000_000), "capabilities": []}
        for size in ("Standard_Gone", "Standard_D8_v5"):
            account = Account({"disks": [data()], "vms": [vm(size=size)]}, skus=[skus(D8S, silent)])
            (found,) = self.estate(account).disks
            with self.subTest(size):
                self.assertEqual((found.vm_iops, found.vm_mbps), (0, 0))

    def test_a_cached_disk_says_so(self) -> None:
        """As the VM's record lists it."""
        ref = {**attached(3, "data-one", 512), "caching": "ReadOnly"}
        self.assertTrue(self.disk(data(), vms=[vm_row("vm-one", [ref])]).cached)

    def test_a_disk_with_write_accelerator_says_so(self) -> None:
        """A data disk and an OS disk, as the VM's record lists them."""
        ref = {**attached(3, "data-one", 512), "writeAcceleratorEnabled": True}
        self.assertIn(DiskTrait.ACCELERATED, self.disk(data(), vms=[vm_row("vm-one", [ref])]).has)
        os_disk = {**attached(0, "vm-one-os", 30), "writeAcceleratorEnabled": True}
        found = self.disk(data("vm-one-os", osType="Linux"), vms=[vm(osDisk=os_disk)])
        self.assertIn(DiskTrait.ACCELERATED, found.has)
        self.assertNotIn(DiskTrait.ACCELERATED, self.disk(data(), vms=[vm()]).has)

    def test_a_shared_disk_is_not_measured(self) -> None:
        """Its load is spread over its VMs; a disk that only one VM may hold isn't shared."""
        shared, alone = (self.disk(data(maxShares=shares), vms=[vm()]) for shares in (2, 1))
        self.assertIsNone(shared.vm)
        self.assertIn(DiskTrait.SHARED, shared.has)
        self.assertIsNotNone(alone.vm)
        self.assertNotIn(DiskTrait.SHARED, alone.has)

    def test_a_disk_made_attached_or_moved_in_the_window_is_new(self) -> None:
        """The window starts at 9:00:00 on 22 Dec, to the second. A disk that doesn't say when it was made is new."""
        moved: Json = {"id": disk_id("data-one").lower(), "heldBy": ""}
        for created, changes, new in ((BEFORE, [], False), (WITHIN, [], True), ("", [], True), (BEFORE, [moved], True)):
            with self.subTest(created, changes=len(changes)):
                self.assertIs(self.disk(data(created=created), vms=[vm()], changes=changes).new, new)

    def test_each_thing_that_keeps_a_disk_from_a_type(self) -> None:
        """Each field alone takes its trait away, or adds one."""
        usual = self.disk(data(), vms=[vm()]).has
        for changed, lost in (
            ({"osType": "Windows"}, DiskTrait.DATA),
            ({"sector": 4096}, DiskTrait.SECTORS_512),
            ({"image": "/images/one"}, DiskTrait.NO_IMAGE),
            ({"ade": "true"}, DiskTrait.NO_ADE),
            ({"encryption": "EncryptionAtRestWithPlatformAndCustomerKeys"}, DiskTrait.ONE_ENCRYPTION),
        ):
            with self.subTest(lost):
                self.assertEqual(usual - self.disk(data(**changed), vms=[vm()]).has, {lost})
        bursting = self.disk(data(bursting="true", sector=512), vms=[vm()]).has
        self.assertEqual(bursting, usual | {DiskTrait.BURSTING})

    def test_premium_ssd_v2_and_premium_disks_are_where_the_vm_is(self) -> None:
        """A VM in no zone that the region's v2 doesn't reach, one in an availability set, and one on a size without."""
        basic = {**vm_size("Standard_D8_v5", 16, 12800, 290_000_000), "capabilities": []}
        for changed, has in (
            ({"zones": ["9"]}, {DiskTrait.PREMIUM_VM}),
            ({"zones": None}, {DiskTrait.PREMIUM_VM, DiskTrait.V2_OFFERED}),
            ({"zones": None, "availabilitySet": "/sets/one"}, {DiskTrait.PREMIUM_VM}),
            ({"size": "Standard_D8_v5"}, {DiskTrait.V2_OFFERED}),
            ({"size": "Standard_Gone"}, {DiskTrait.V2_OFFERED}),
        ):
            account = Account({"disks": [data()], "vms": [vm(**changed)]}, skus=[skus(D8S, basic)])
            (found,) = self.estate(account).disks
            with self.subTest(changed):
                self.assertEqual(found.has & {DiskTrait.PREMIUM_VM, DiskTrait.V2_OFFERED}, has)

    def test_a_disk_of_another_service_or_of_a_clusters_machine_is_held(self) -> None:
        """A cluster's volume is the customer's, and so is a data disk or an OS disk in a group nothing manages."""
        for group, os_type, held in (
            ("Group-Nodes", "Linux", Held.MACHINE),
            ("Group-Nodes", "", None),
            ("group-lake", "", Held.SERVICE),
            ("group-lake", "Linux", Held.SERVICE),
            (GROUP, "Linux", None),
        ):
            with self.subTest(group, os_type=os_type):
                self.assertIs(self.disk(data(resourceGroup=group, osType=os_type)).held, held)

    def test_an_os_disk_that_a_cluster_left_behind_is_free(self) -> None:
        """No machine holds it."""
        found = self.disk(data(holder="", state="Unattached", resourceGroup="group-nodes", osType="Linux"))
        self.assertEqual((found.state, found.held), (DiskState.FREE, None))

    def test_a_uniform_scale_sets_own_disks_are_held(self) -> None:
        """Its OS disk, a disk of its model, and one it has no record of; a disk attached to its VM isn't its own."""
        for ref, held in (
            ({**attached(3, "data-one", 512), "createOption": "Empty"}, Held.SCALE_SET),
            (attached(3, "data-other", 512), Held.SCALE_SET),
            (attached(3, "data-one", 512), None),
        ):
            row = vm_row("web_0", [ref], id=WEB_VM)
            with self.subTest(ref["createOption"]):
                self.assertIs(self.disk(data(holder=WEB_VM), set_vms=[row], sets=[scale_set("web")]).held, held)
        row = vm_row("web_0", [], id=WEB_VM, osDisk=attached(0, "data-one", 30))
        self.assertIs(self.disk(data(holder=WEB_VM), set_vms=[row], sets=[scale_set("web")]).held, Held.SCALE_SET)

    def test_a_disk_on_a_clusters_machine_is_measured_there(self) -> None:
        """A volume at LUN 3 of a node, which is a Uniform set's VM."""
        node = vm_row("nodes_0", [attached(3, "data-one", 512)], id=WEB_VM, resourceGroup="group-nodes")
        found = self.disk(data(holder=WEB_VM.upper()), set_vms=[node])
        self.assertEqual((found.vm, found.lun), (MetricKey(WEB_VM, SUB, REGION), 3))
        self.assertIn(DiskTrait.V2_OFFERED, found.has)

    def test_a_disk_made_for_a_volume_claim_says_which(self) -> None:
        """By both of its tags."""
        namespace, name = "kubernetes.io-created-for-pvc-namespace", "kubernetes.io-created-for-pvc-name"
        for tags, claim in (
            ({namespace: "shop", name: "data-db-0"}, "shop/data-db-0"),
            ({namespace: "shop"}, ""),
            ({name: "data-db-0"}, ""),
        ):
            with self.subTest(tags):
                self.assertEqual(self.disk(data(tags=tags)).claim, claim)

    def test_where_the_managed_groups_cant_be_read_every_disk_is_held(self) -> None:
        """Whether another service manages one can't be told."""
        found = self.disks(data(), data("data-free", "", state="Unattached"), failing=["groups"], vms=[vm()])
        self.assertEqual({disk.held for disk in found.values()}, {Held.UNKNOWN})


class MachinesTest(AccountCase):
    """The VMs."""

    def test_a_vm_has_its_size_its_place_and_its_disks(self) -> None:
        """A running Linux VM in zone 1, with an OS disk and a data disk."""
        os_disk = {**attached(0, "vm-one-os", 30), "caching": "ReadWrite"}
        disks = [disk_row("data-one", 512, "P20"), disk_row("vm-one-os", 128, "E30", "StandardSSD_LRS")]
        expected = Machine(
            id=vm_id("vm-one"),
            name="vm-one",
            place=HERE,
            zone="1",
            kind="Standard_D8s_v5",
            linux=True,
            windows=False,
            capacity=Capacity.REGULAR,
            power=Power.ON,
            stays=frozenset(),
            group="",
            fixed=True,
            new=False,
            disks=(
                MachineDisk(disk_id("vm-one-os", GROUP.upper()), OS_DISK, cached=True),
                MachineDisk(disk_id("data-one", GROUP.upper()), 3, cached=False),
            ),
            slots=1,
            nics=1,
            addresses=0,
            has=frozenset((Feature.SCSI, Feature.GENERATION_2, Feature.PREMIUM)),
            non_production=False,
        )
        found = self.machine(vm(osDisk=os_disk), disks=disks)
        self.assertEqual(found, expected)
        self.assertEqual(found.key, MetricKey(vm_id("vm-one"), SUB, REGION))

    def test_a_clusters_machines_are_left_out(self) -> None:
        """Those of its scale sets and those node auto-provisioning made, whatever case their group is written in."""
        node = vm_row("nodes_0", [], id=WEB_VM, resourceGroup="Group-Nodes")
        rows = [vm(), vm("vm-node", resourceGroup="GROUP-NODES")]
        self.assertEqual(list(self.machines(*rows, set_vms=[node], sets=[scale_set("web")])), ["vm-one"])

    def test_where_the_managed_groups_cant_be_read_no_vm_is_counted(self) -> None:
        """Any of them may be a cluster's machine."""
        self.assertEqual(self.machines(vm(), failing=["groups"]), {})

    def test_each_power_state(self) -> None:
        """A VM stopped from inside is still charged for; one whose state Azure doesn't give counts as off."""
        for said, power in (
            ("PowerState/running", Power.ON),
            ("PowerState/starting", Power.ON),
            ("PowerState/stopped", Power.STOPPED),
            ("PowerState/stopping", Power.OFF),
            ("PowerState/deallocating", Power.OFF),
            ("PowerState/deallocated", Power.OFF),
            ("", Power.OFF),
        ):
            with self.subTest(said):
                self.assertIs(self.machine(vm(power=said)).power, power)

    def test_each_thing_that_keeps_a_vm_as_it_is(self) -> None:
        """Each field alone."""
        host_disk = {"diffDiskSettings": {"option": "Local"}, "caching": "ReadOnly"}
        cases: List[Json] = [{"priority": "Spot"}, {"priority": "Low"}, {"host": "/hosts/one"}]
        cases += [{"reservation": "/reservations/one"}, {"proximity": "/placements/one"}]
        cases += [{"security": "ConfidentialVM"}, {"osDisk": host_disk}, {"resourceGroup": "Group-Lake"}]
        keeps = [Stays.SPOT, Stays.SPOT, Stays.HOST, Stays.RESERVATION, Stays.PLACEMENT, Stays.CONFIDENTIAL]
        keeps += [Stays.OS_ON_HOST, Stays.SERVICE]
        cases.append({"hibernation": "true"})
        keeps.append(Stays.HIBERNATION)
        for changed, stay in zip(cases, keeps):
            with self.subTest(changed):
                found = self.machine({**vm(), **changed})
                self.assertEqual(found.stays, {stay})
                self.assertIs(found.capacity, Capacity.SPOT if stay is Stays.SPOT else Capacity.REGULAR)

    def test_a_vm_with_nvme_disks_of_its_own_stays(self) -> None:
        """By its size's NvmeDiskSizeInMiB, where the sizes could be read."""
        for mib, stays in (("1831420", {Stays.LOCAL_DISK}), ("0", set())):
            size = vm_size("Standard_L8s_v3", 16, 12800, 290_000_000)
            size["capabilities"] = [{"name": "NvmeDiskSizeInMiB", "value": mib}]
            (found,) = self.estate(Account({"vms": [vm(size="Standard_L8s_v3")]}, skus=[skus(size)])).machines
            with self.subTest(mib):
                self.assertEqual(found.stays, stays)

    def test_windows_is_what_the_vm_pays_for(self) -> None:
        """A licence of the customer's own, or an offer that pays no Windows price, leaves the price of Linux.

        So does an offer that isn't known: a Windows price would overstate what the VM costs.
        """
        windows = {"osType": "Windows"}
        for changed, offer, pays in (
            (windows, "PayAsYouGo_2014-09-01", True),
            ({**windows, "licence": "Windows_Server"}, "PayAsYouGo_2014-09-01", False),
            ({**windows, "licence": "Windows_Client"}, "PayAsYouGo_2014-09-01", False),
            ({}, "PayAsYouGo_2014-09-01", False),
            (windows, "MSDNDevTest_2014-09-01", False),
            (windows, "CSPDEVTEST_2018-05-01", False),
            (windows, "MSDN_2014-09-01", False),
            (windows, "MPN_2014-09-01", False),
            (windows, "BizSparkPlus_2014-09-01", False),
            (windows, "", False),
        ):
            containers = [{**SUBSCRIPTION, "offer": offer}, container(GROUP, tags={})]
            with self.subTest(changed, offer=offer):
                self.assertIs(self.machine(vm(**changed), containers=containers).windows, pays)
        self.assertFalse(self.machine(vm(**windows), failing=["containers"]).windows)

    def test_whether_a_vm_runs_linux_is_known_apart_from_what_it_pays(self) -> None:
        """A Windows VM on a licence of the customer's own pays no Windows price."""
        for changed, linux in (({}, True), ({"osType": "Windows", "licence": "Windows_Server"}, False)):
            with self.subTest(changed):
                found = self.machine(vm(**changed))
                self.assertEqual((found.linux, found.windows), (linux, False))

    def test_what_a_size_must_offer(self) -> None:
        """Each field alone; a VM whose generation isn't known needs both, and one with no controller named has SCSI."""
        accelerated = {**attached(0, "vm-one-os", 30), "writeAcceleratorEnabled": True}
        for changed, has in (
            ({"controller": "NVMe"}, {Feature.NVME, Feature.GENERATION_2}),
            ({"controller": ""}, {Feature.SCSI, Feature.GENERATION_2}),
            ({"generation": "V1"}, {Feature.SCSI, Feature.GENERATION_1}),
            ({"generation": ""}, {Feature.SCSI, Feature.GENERATION_1, Feature.GENERATION_2}),
            ({"ultra": "true"}, {Feature.SCSI, Feature.GENERATION_2, Feature.ULTRA}),
            ({"hostEncryption": "true"}, {Feature.SCSI, Feature.GENERATION_2, Feature.HOST_ENCRYPTION}),
            ({"security": "TrustedLaunch"}, {Feature.SCSI, Feature.GENERATION_2, Feature.TRUSTED_LAUNCH}),
            ({"osDisk": accelerated}, {Feature.SCSI, Feature.GENERATION_2, Feature.WRITE_ACCELERATOR}),
            (
                {
                    "dataDisks": [
                        attached(2, "data-two", 512),
                        {**attached(3, "data-one", 512), "writeAcceleratorEnabled": True},
                    ]
                },
                {Feature.SCSI, Feature.GENERATION_2, Feature.WRITE_ACCELERATOR},
            ),
        ):
            disks = [disk_row(name, 128, "E30", "StandardSSD_LRS") for name in ("data-one", "data-two", "vm-one-os")]
            with self.subTest(changed):
                self.assertEqual(self.machine(vm(**changed), disks=disks).has, has)

    def test_a_vm_needs_premium_disks_when_one_of_its_disks_is_or_may_be_premium(self) -> None:
        """Premium SSD, v2 and Ultra, in either place; a disk with no record, or that isn't managed, may be."""
        os_disk, vhd = disk_row("vm-one-os", 128, "E30", "StandardSSD_LRS"), {"vhd": {"uri": "https://one.test/d.vhd"}}
        for sku, premium in (
            ("Premium_LRS", True),
            ("PremiumV2_LRS", True),
            ("UltraSSD_LRS", True),
            ("Premium_ZRS", True),
            ("StandardSSD_LRS", False),
            ("Standard_LRS", False),
        ):
            found = self.machine(vm(), disks=[os_disk, disk_row("data-one", 512, "P20", sku)])
            with self.subTest(sku):
                self.assertIs(Feature.PREMIUM in found.has, premium)
        self.assertIn(Feature.PREMIUM, self.machine(vm(), disks=[os_disk]).has)
        standard = disk_row("data-one", 512, "P20", "Standard_LRS")
        self.assertIn(Feature.PREMIUM, self.machine(vm(osDisk=vhd), disks=[standard]).has)

    def test_a_vm_made_or_resized_in_the_window_is_new(self) -> None:
        """The window starts at 9:00:00 on 22 Dec, to the second. A VM that doesn't say when it was made is new."""
        resized: Json = {"id": vm_id("vm-one").lower(), "heldBy": ""}
        for created, changes, new in (
            (BEFORE, [], False),
            (WITHIN, [], True),
            ("", [], True),
            (BEFORE, [resized], True),
        ):
            with self.subTest(created, changes=len(changes)):
                self.assertIs(self.machine(vm(created=created), changes=changes).new, new)

    def test_a_vm_in_no_scale_set_is_as_old_as_itself(self) -> None:
        """An older VM beside it, in no set either, says nothing of it."""
        found = self.machines(vm("vm-one", created=WITHIN), vm("vm-two"))
        self.assertEqual({name: machine.new for name, machine in found.items()}, {"vm-one": True, "vm-two": False})

    def test_where_the_changes_cant_be_read_everything_is_new(self) -> None:
        """Nothing tells the disk that moved and the VM that took another size from the others."""
        estate = self.estate(Account({"disks": [data()], "vms": [vm()]}, ["changes"]))
        self.assertEqual([disk.new for disk in estate.disks], [True])
        self.assertEqual([machine.new for machine in estate.machines], [True])

    def test_a_vm_takes_a_place_for_each_data_disk(self) -> None:
        """Its OS disk takes none."""
        for number in (0, 1, 2):
            row = vm_row("vm-one", [attached(lun, f"data-{lun}", 512) for lun in range(number)])
            with self.subTest(number):
                self.assertEqual(self.machine(row).slots, number)

    def test_a_vm_that_a_scheduler_fills_isnt_fixed(self) -> None:
        """A machine of a cluster that AKS doesn't run; what its VM uses doesn't say what the scheduler asks of it."""
        for tags, fixed in (({"kubernetes.io_cluster_one": "owned"}, False), ({"team": "web"}, True)):
            with self.subTest(tags):
                self.assertIs(self.machine(vm(tags=tags)).fixed, fixed)

    def test_how_many_network_interfaces_a_vm_has_may_not_be_known(self) -> None:
        """Azure gives none of a VM it lists no network profile of."""
        self.assertEqual([self.machine(vm(interfaces=n)).nics for n in (2, None)], [2, None])


class ScaleSetsTest(AccountCase):
    """The VMs of scale sets."""

    def member(self, *sets: Json, failing: Sequence[str] = (), **others: Sequence[Json]) -> Machine:
        """Read the VM of a Uniform scale set."""
        rows = {"set_vms": [vm_row("web_0", [], id=WEB_VM)], "sets": sets, **others}
        (found,) = self.estate(Account(rows, failing)).machines
        return found

    def test_a_uniform_sets_vm_has_its_sets_terms(self) -> None:
        """Its own row gives none of them."""
        for changed, stay in (
            ({"priority": "Spot"}, Stays.SPOT),
            ({"host": "/hosts/one"}, Stays.HOST),
            ({"reservation": "/reservations/one"}, Stays.RESERVATION),
            ({"proximity": "/placements/one"}, Stays.PLACEMENT),
            ({"size": "Mix"}, Stays.MIXED),
        ):
            with self.subTest(changed):
                self.assertEqual(self.member(scale_set("web", **changed)).stays, {stay})
        self.assertIs(self.member(scale_set("web", priority="Spot")).capacity, Capacity.SPOT)

    def test_a_windows_licence_of_the_sets_is_its_vms(self) -> None:
        """Its VMs run Windows on a licence of the customer's own."""
        row = vm_row("web_0", [], id=WEB_VM, osType="Windows")
        for licence, pays in (("Windows_Server", False), ("", True)):
            found = self.member(scale_set("web", licence=licence), set_vms=[row])
            with self.subTest(licence):
                self.assertIs(found.windows, pays)

    def test_a_set_whose_size_follows_no_autoscale_setting_is_fixed(self) -> None:
        """The setting names the set, and is on; where the settings can't be read, no set is fixed."""
        target: Json = {"target": set_id("web").lower(), "enabled": "true"}
        elsewhere: Json = {"target": set_id("api").lower(), "enabled": "true"}
        for rows, fixed in (
            ([], True),
            ([target], False),
            ([{**target, "enabled": "false"}], True),
            ([elsewhere], True),
        ):
            with self.subTest(rows):
                self.assertIs(self.member(scale_set("web"), autoscale=rows).fixed, fixed)
        self.assertFalse(self.member(scale_set("web"), failing=["autoscale"]).fixed)

    def test_a_set_that_a_scheduler_fills_isnt_fixed(self) -> None:
        """Its own tags say so, or its VM's."""
        tags: Json = {"kubernetes.io_cluster_one": "owned"}
        row = vm_row("web_0", [], id=WEB_VM, tags=tags)
        self.assertFalse(self.member(scale_set("web", tags=tags)).fixed)
        self.assertFalse(self.member(scale_set("web"), set_vms=[row]).fixed)

    def test_a_sets_vm_is_as_old_as_the_oldest_of_its_vms(self) -> None:
        """One that the set made in the window does what an older one of the same set did, and no other."""
        young = vm_row("web_0", [], id=WEB_VM, created=WITHIN)
        for sibling, created, new in (
            (f"{set_id('web')}/virtualMachines/1", BEFORE, False),
            (f"{set_id('WEB')}/virtualMachines/1", BEFORE, False),
            (f"{set_id('web')}/virtualMachines/1", WITHIN, True),
            (f"{set_id('web')}/virtualMachines/1", "", True),
            (f"{set_id('api')}/virtualMachines/1", BEFORE, True),
            (vm_id("vm-two"), BEFORE, True),
        ):
            other = vm_row("other", [], id=sibling, created=created)
            rows = {"set_vms": [young, other], "sets": [scale_set("web"), scale_set("api")]}
            machines = {machine.id: machine for machine in self.estate(Account(rows)).machines}
            with self.subTest(sibling, created=created):
                self.assertIs(machines[WEB_VM].new, new)

    def test_a_set_resized_in_the_window_has_new_vms(self) -> None:
        """Each of them took the other size."""
        resized: Json = {"id": set_id("web").lower(), "heldBy": ""}
        self.assertTrue(self.member(scale_set("web"), changes=[resized]).new)

    def test_a_flexible_sets_vm_is_in_its_group(self) -> None:
        """Its row names its set; one whose set can't be read isn't fixed, and may mix sizes."""
        rows = [vm(scaleSet=set_id("Flex"), created=WITHIN), vm("vm-two", scaleSet=set_id("flex"))]
        known = self.machines(*rows, sets=[scale_set("Flex")])["vm-one"]
        self.assertEqual((known.group, known.fixed, known.new), (set_id("flex").lower(), True, False))
        self.assertEqual(known.stays, frozenset())
        unknown = self.machines(*rows)["vm-one"]
        self.assertEqual((unknown.group, unknown.fixed, unknown.new), (set_id("flex").lower(), False, False))
        self.assertEqual(unknown.stays, {Stays.MIXED})

    def test_a_flexible_sets_vm_keeps_terms_of_its_own(self) -> None:
        """Its set says none of them."""
        for changed, stay in (({"priority": "Spot"}, Stays.SPOT), ({"host": "/hosts/one"}, Stays.HOST)):
            found = self.machine(vm(scaleSet=set_id("flex"), **changed), sets=[scale_set("flex")])
            with self.subTest(changed):
                self.assertEqual(found.stays, {stay})

    def test_a_flexible_sets_vm_resized_in_the_window_is_new(self) -> None:
        """Its own size changes apart from the set's."""
        resized: Json = {"id": vm_id("vm-one").lower(), "heldBy": ""}
        found = self.machine(vm(scaleSet=set_id("flex")), sets=[scale_set("flex")], changes=[resized])
        self.assertTrue(found.new)

    def test_a_uniform_sets_vm_is_in_its_group(self) -> None:
        """Its id holds its set's."""
        self.assertEqual(self.member(scale_set("web")).group, set_id("web").lower())

    def test_a_sets_tags_are_its_vms_too(self) -> None:
        """Beside its own tags, so production in either wins."""
        row = vm_row("web_0", [], id=WEB_VM, tags={"env": "dev"})
        for tags, non_production in ({}, True), ({"env": "prod"}, False):
            with self.subTest(tags):
                found = self.member(scale_set("web", tags=tags), set_vms=[row])
                self.assertIs(found.non_production, non_production)

    def test_a_uniform_sets_vm_whose_set_cant_be_read_is_left_out_by_number(self) -> None:
        """Whether it is spot, or pays for Windows, can't be told."""
        rows = [vm_row(f"web_{n}", [], id=f"{set_id('web')}/virtualMachines/{n}") for n in (0, 1)]
        estate = self.estate(Account({"set_vms": rows}))
        self.assertEqual(estate.machines, ())
        self.assertEqual(estate.machines_unread, ("2 VMs not counted: scale set not readable",))


class NonProductionTest(AccountCase):
    """Whether a VM is production."""

    def test_the_nearest_level_that_says_something_decides(self) -> None:
        """The VM's tags, its name, its resource group's tags and name, its subscription's tags and name, its offer."""
        dev, prod = {"env": "dev"}, {"env": "prod"}
        for changed, group, subscription, expected in (
            ({"tags": dev}, prod, prod, True),
            ({"tags": prod, "name": "vm-dev"}, dev, dev, False),
            ({"name": "vm-dev"}, prod, prod, True),
            ({}, dev, prod, True),
            ({}, prod, dev, False),
            ({}, {}, dev, True),
            ({}, {}, {}, False),
        ):
            containers = [{**SUBSCRIPTION, "tags": subscription}, container(GROUP.upper(), tags=group)]
            with self.subTest(changed, group=group, subscription=subscription):
                self.assertIs(self.machine(vm(**changed), containers=containers).non_production, expected)

    def test_the_names_of_the_group_and_the_subscription_count(self) -> None:
        """A resource group named for tests, and a subscription named for development."""
        rows = [SUBSCRIPTION, container("shop-test", tags={})]
        self.assertTrue(self.machine(vm(resourceGroup="Shop-Test"), containers=rows).non_production)
        rows = [{**SUBSCRIPTION, "name": "Shop Dev"}, container(GROUP, tags={})]
        self.assertTrue(self.machine(vm(), containers=rows).non_production)

    def test_a_dev_test_offer_counts_where_nothing_else_says(self) -> None:
        """In either case of its id; an offer for Visual Studio subscribers alone says nothing."""
        for offer, expected in (
            ("MSDNDevTest_2014-09-01", True),
            ("CSPDEVTEST_2018-05-01", True),
            ("MSDN_2014-09-01", False),
        ):
            rows = [{**SUBSCRIPTION, "offer": offer}, container(GROUP, tags={})]
            with self.subTest(offer):
                self.assertIs(self.machine(vm(), containers=rows).non_production, expected)

    def test_where_the_group_or_the_subscription_isnt_known_only_the_vms_own_words_count(self) -> None:
        """The level that can't be read may say production, so no level behind it is asked."""
        dev = {**SUBSCRIPTION, "tags": {"env": "dev"}, "offer": "MSDNDevTest_2014-09-01"}
        for rows in ([dev], [container(GROUP, tags={"env": "dev"})], []):
            with self.subTest(len(rows)):
                self.assertFalse(self.machine(vm(), containers=rows).non_production)
                self.assertTrue(self.machine(vm("vm-dev"), containers=rows).non_production)


class UnreadTest(AccountCase):
    """What couldn't be read."""

    def test_nothing_is_named_when_everything_is_read(self) -> None:
        """Neither for the disks nor for the VMs."""
        estate = self.estate(Account({"disks": [data()], "vms": [vm()]}))
        self.assertEqual((estate.disks_unread, estate.machines_unread), ((), ()))

    def test_each_read_that_fails_is_named_once_and_leaves_the_others(self) -> None:
        """For the disks, for the VMs or for both, by what it tells of them."""
        for name, what, of_disks, of_machines in (
            ("subs", "Azure's subscriptions", True, True),
            ("disks", "Azure's disks", True, False),
            ("vms", "Azure's VMs", True, True),
            ("set_vms", "Azure's scale-set VMs", True, True),
            ("groups", "Azure's managed resource groups", True, True),
            ("sets", "Azure's scale sets", False, True),
            ("autoscale", "Azure's autoscale settings", False, True),
            ("containers", "Azure's tags and offers", False, True),
            ("changes", "What changed on Azure in the last 14 days", True, True),
        ):
            rows = {"disks": [data()], "vms": [vm()]}
            estate = self.estate(Account(rows, [name]))
            text = (f"{what} not read: access denied",)
            with self.subTest(name):
                self.assertEqual(estate.disks_unread, text if of_disks else ())
                self.assertEqual(estate.machines_unread, text if of_machines else ())
                self.assertEqual(len(estate.disks), 0 if name in ("subs", "disks") else 1)
                self.assertEqual(len(estate.machines), 0 if name in ("subs", "vms", "groups") else 1)

    def test_a_subscription_resource_graph_cant_read_is_counted(self) -> None:
        """The run reads two, and Resource Graph one of them."""
        estate = self.estate(Account({"disks": [data()], "vms": [vm()]}, scope=(SUB, "sub-two")))
        text = ("1 subscription not counted: Resource Graph cannot read it (no Reader access?)",)
        self.assertEqual((estate.disks_unread, estate.machines_unread), (text, text))
        self.assertEqual((len(estate.disks), len(estate.machines)), (1, 1))

    def test_rows_that_cant_be_read_are_counted_by_the_reason(self) -> None:
        """Two disks and one VM; a VM of a cluster's group isn't one of these, as the others of its group aren't."""
        bad_disk, bad_vm = data(sizeGb="512 GB"), vm("vm-two", size=None)
        node = vm("vm-node", size=None, resourceGroup="Group-Nodes")
        estate = self.estate(Account({"disks": [bad_disk, bad_disk, data()], "vms": [bad_vm, node, vm()]}))
        reason = "its record can't be read: sizeGb is not a whole number"
        self.assertEqual(estate.disks_unread, (f"2 disks not counted: {reason}",))
        self.assertEqual(estate.machines_unread, ("1 VM not counted: its record can't be read: size is missing",))
        self.assertEqual((len(estate.disks), len(estate.machines)), (1, 1))

    def test_a_vm_row_is_named_where_the_managed_groups_cant_be_read_too(self) -> None:
        """It may be a cluster's, and nothing says so."""
        estate = self.estate(Account({"vms": [vm(size=None)]}, ["groups"]))
        groups = "Azure's managed resource groups not read: access denied"
        row = "1 VM not counted: its record can't be read: size is missing"
        self.assertEqual(estate.machines_unread, (groups, row))

    def test_a_disk_that_doesnt_say_its_size_is_counted(self) -> None:
        """Azure leaves it out of a disk that is being made."""
        estate = self.estate(Account({"disks": [data(sizeGb=None)]}))
        self.assertEqual(estate.disks, ())
        self.assertEqual(estate.disks_unread, ("1 disk not counted: disk size not reported",))

    def test_where_a_regions_sizes_cant_be_read_it_is_named_once(self) -> None:
        """Its disks and VMs stay, with nothing that the sizes say; a VM may have a local disk."""
        refused = az_failure(SKUS_ARGS, REFUSED)
        estate = self.estate(Account({"disks": [data()], "vms": [vm()]}, skus=[refused]))
        text = (f"Azure's VM sizes in {REGION} not read: access denied",)
        self.assertEqual((estate.disks_unread, estate.machines_unread), (text, text))
        (disk,) = estate.disks
        self.assertFalse(disk.has & {DiskTrait.V2_OFFERED, DiskTrait.PREMIUM_VM})
        self.assertEqual([machine.stays for machine in estate.machines], [{Stays.LOCAL_DISK}])

    def test_a_region_that_two_subscriptions_cant_read_is_named_once(self) -> None:
        """Both are refused the region's sizes."""
        both: List[Json] = [{"subscriptionId": sub} for sub in (SUB, "sub-two")]
        rows = {"subs": both, "vms": [vm(subscriptionId=sub) for sub in (SUB, "sub-two")]}
        refused = [az_failure([arg.replace(SUB, sub) for arg in SKUS_ARGS], REFUSED) for sub in (SUB, "sub-two")]
        estate = self.estate(Account(rows, scope=(SUB, "sub-two"), skus=refused))
        text = (f"Azure's VM sizes in {REGION} not read: access denied",)
        self.assertEqual((estate.disks_unread, estate.machines_unread), (text, text))

    def test_without_subscriptions_nothing_is_asked(self) -> None:
        """Every subscription is in another directory."""
        self.assertEqual(self.estate(Account(scope=())), AccountEstate((), (), (), ()))
        self.assertEqual(self.runner.runs, [])

    def test_sizes_are_read_only_where_something_needs_them(self) -> None:
        """A disk that nothing holds needs none."""
        self.estate(Account({"disks": [data("data-free", "", state="Unattached")]}))
        self.assertNotIn("skus", " ".join(" ".join(argv) for argv in self.runner.argvs))


class TextsTest(AccountCase):
    """The texts of what keeps a disk or a VM as it is."""

    def test_each_reason_a_disk_is_held(self) -> None:
        """As the report prints them."""
        self.assertEqual(
            {held: held.value for held in Held},
            {
                Held.SERVICE: "another service manages it",
                Held.MACHINE: "it comes and goes with a cluster's machine",
                Held.SCALE_SET: "it comes and goes with a scale set's VM",
                Held.UNKNOWN: "could not tell what a cluster or another service manages",
            },
        )

    def test_each_reason_a_vm_stays(self) -> None:
        """As the report prints them."""
        self.assertEqual(
            {stay: stay.value for stay in Stays},
            {
                Stays.SPOT: "spot capacity",
                Stays.HOST: "a dedicated host",
                Stays.RESERVATION: "reserved capacity",
                Stays.OWN_PRICE: "capacity with a price of its own",
                Stays.PLACEMENT: "a placement group",
                Stays.CONFIDENTIAL: "a confidential VM",
                Stays.LOCAL_DISK: "a local disk",
                Stays.OS_ON_HOST: "its OS disk on the host",
                Stays.SERVICE: "another service manages it",
                Stays.MIXED: "a group of mixed sizes",
                Stays.HIBERNATION: "hibernation",
                Stays.ENCLAVE: "an enclave",
                Stays.IMAGE: "an image that not every size takes",
                Stays.PROCESSOR: "a processor feature that few sizes have",
                Stays.NETWORK: "a network interface of a special kind",
                Stays.ENDS: "a one-time spot request",
            },
        )
