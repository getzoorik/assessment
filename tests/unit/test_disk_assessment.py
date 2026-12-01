"""The disk part's judgement: what rules a pool out, what a pool saves, and what the data disks cost today."""

import threading
import unittest
from dataclasses import replace
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from tests.replay.fake_cloud import CapturingConsole, VirtualClock
from tests.replay.replay import ReplayPrompt
from tests.replay.scenarios import FACTS
from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS, AZURE
from zoorik.console import Progress
from zoorik.disks.assessment import (
    ENCRYPTION,
    NO_SLOTS,
    NOT_MOUNTED,
    SHARED,
    DiskCloud,
    DisksAssessment,
    Figures,
    activity_of,
    assess,
    groups,
    inventory_lines,
    measured_disks,
    screen,
    unreachable,
)
from zoorik.disks.aws_inventory import MANAGED, NO_SSM
from zoorik.disks.model import (
    Activity,
    AzureLimits,
    DataDisk,
    Disk,
    DisksResult,
    EbsLimits,
    Guest,
    Inside,
    Inventory,
    NotAssessed,
    Price,
    Saving,
    ScopeRead,
    Unread,
    Vm,
    VmResult,
)
from zoorik.disks.pools import TOO_BUSY
from zoorik.errors import AccessDenied, NotMeasured, PriceListUnreachable
from zoorik.metrics.model import Hourly, Load, MachineUse, MetricKey, metric_window
from zoorik.pricing.disks import DiskSpec

GIB = 2**30
REGION = "westeurope"
KERNEL = "5.15.0-1057-azure"
# A VM size of 16 data-disk slots where Premium SSD v2 isn't offered, so its pool goes on Premium SSD.
PREMIUM_SSD = AzureLimits(slots=16, uncached_iops=12800, uncached_mbps=290, premium=True, v2=False)
CLUSTER_NODES = "could not tell which VMs are cluster nodes: access denied"
NO_LIMITS = "VM size limits not readable: access denied"
UNMEASURED = "metrics not readable: access denied"
WINDOW = metric_window(VirtualClock(FACTS.started))
UNPRICED = "no list price for E30 LRS in westeurope"


def disk(name: str, region: str = REGION, *, shared: bool = False, ade: bool = False) -> Disk:
    """Make a 512 GB Premium SSD managed disk whose id is its name."""
    return Disk(name, AZURE, region, "Premium_LRS", 512, "", None, None, ade, shared)


def attached(lun: int, record: Optional[Disk], note: str = "") -> DataDisk:
    """Make a data disk at a LUN, with its record, or why it has none."""
    return DataDisk(lun, None if record is None else record.size_gb, record, note, "")


def vm(name: str, *data: DataDisk) -> Vm:
    """Make a running Linux VM of 16 slots in no zone, with data disks."""
    return Vm(
        f"/vms/{name}",
        name,
        AZURE,
        "sub-one",
        REGION,
        None,
        False,
        "Standard_D8s_v5",
        "Linux",
        "Running",
        data,
        None,
        None,
        PREMIUM_SSD,
        "",
    )


def guest(luns: Mapping[int, Tuple[str, ...]], used_gib: Mapping[str, int], kernel: str = KERNEL) -> Guest:
    """Make what the read inside a VM found: the mount points on each LUN, and each mount's used GiB."""
    return Guest(kernel, "module", luns, {mount: gib * GIB for mount, gib in used_gib.items()})


def busy(iops: float, mbps: float = 10) -> Activity:
    """Make a disk's metrics: one hour at iops and mbps, half of them writes."""
    return Activity({"10:00": Load(iops, mbps * 1e6, iops / 2, mbps / 2 * 1e6)}, "")


class DollarPerGib:
    """A price list that charges a dollar a month for each GiB of a pool's members."""

    def monthly(self, region: str, disk: DiskSpec) -> float:
        """Give the member's size in dollars."""
        return float(disk.size_gb)


def figures(prices: Mapping[str, Optional[float]], activity: Mapping[str, Activity]) -> Figures:
    """Make the disks' prices and metrics, by disk id; a disk with no price has the price list's reason."""
    listed = {name: Price(price, "" if price is not None else UNPRICED) for name, price in prices.items()}
    return Figures(listed, activity, DollarPerGib())


def result_of(*vms: Vm, monthly: Mapping[str, int]) -> DisksResult:
    """Give the part's result of VMs that nothing was found on."""
    return DisksResult(tuple(VmResult(each, (), (), None, None, "", None) for each in vms), (), (), {}, monthly)


class CostTodayTest(unittest.TestCase):
    """The cost today of a result, and a result without some of its VMs."""

    def test_each_priced_disk_counts_once(self) -> None:
        """A disk two VMs share counts once, and a VM with an unpriced disk adds its priced one: 70 + 130 + 21."""
        shared = disk("shared-one", shared=True)
        vms = [
            vm("vm-one", attached(0, shared), attached(1, disk("data-one"))),
            vm("vm-two", attached(0, shared)),
            vm("vm-three", attached(0, disk("priced")), attached(1, disk("unpriced")), attached(2, None, "no record")),
        ]
        monthly = {"shared-one": 70, "data-one": 130, "priced": 21}
        self.assertEqual(result_of(*vms, monthly=monthly).today, 221)

    def test_a_clusters_machine_counts_nothing(self) -> None:
        """Its own disk's 130 goes, and what it shares with another VM, 70, stays."""
        shared = disk("shared-one", shared=True)
        node = vm("node", attached(0, shared), attached(1, disk("data-one")))
        whole = result_of(node, vm("vm-two", attached(0, shared)), monthly={"shared-one": 70, "data-one": 130})
        self.assertEqual((whole.today, whole.without({node.id}).today), (200, 70))
        self.assertEqual(whole.without({"/vms/another"}), whole)


class InventoryLinesTest(unittest.TestCase):
    """inventory_lines."""

    def test_scopes_say_what_they_held_and_the_vms_left_out_are_counted_by_reason(self) -> None:
        """Scopes not read share a line for each reason; empty scopes are counted; plurals follow the counts."""
        unsure = [NotAssessed(AZURE, "sub-one", REGION, name, CLUSTER_NODES) for name in ("vm-a", "vm-b")]
        unread = [
            Unread(AZURE, "five", "access denied"),
            Unread(AZURE, "six", "access denied"),
            Unread(AZURE, "seven", "Resource Graph cannot read it (no Reader access?)"),
        ]
        read = [ScopeRead("one", 1, 2), ScopeRead("two", 0, 0), ScopeRead("three", 0, 0), ScopeRead("four", 3, 1)]
        inventory = Inventory((), tuple(unsure), tuple(read), tuple(unread), {})
        self.assertEqual(
            inventory_lines(AZURE, inventory),
            [
                "Subscription five, six: VMs not listed, access denied",
                "Subscription seven: VMs not listed, Resource Graph cannot read it (no Reader access?)",
                "Subscription one: 1 VM, 2 disks",
                "Subscription four: 3 VMs, 1 disk",
                "2 subscriptions with no VMs or disks.",
                f"2 VMs not assessed, {CLUSTER_NODES}",
            ],
        )

    def test_aws_lines_name_regions_instances_and_volumes(self) -> None:
        """One instance and one volume in a region, and one region with neither."""
        inventory = Inventory((), (), (ScopeRead("eu-west-1", 1, 1), ScopeRead("us-east-1", 0, 0)), (), {})
        self.assertEqual(
            inventory_lines(AWS, inventory),
            ["Region eu-west-1: 1 instance, 1 volume", "1 region with no instances or volumes."],
        )


class ScreenTest(unittest.TestCase):
    """screen and unreachable."""

    def test_what_the_cloud_reports_can_rule_a_pool_out(self) -> None:
        """Not Linux, run by another service, too few slots, no premium disks, or an older instance type."""
        xen = EbsLimits(slots=21, free_slots=20, uncached_iops=6000, uncached_mbps=93, nitro=False)
        cases = [
            (replace(vm("vm-one"), os_type="Windows"), "Windows VM: not estimated by this assessment yet"),
            (replace(vm("vm-one"), os_type=""), "Non-Linux VM: not estimated by this assessment yet"),
            (
                replace(vm("vm-one"), managed_by="Microsoft.Databricks/workspaces"),
                "run by another Azure service (Databricks): it is left to that service",
            ),
            (
                replace(vm("vm-one"), limits=AzureLimits(4, 3750, 85, True, True)),
                "too few data-disk slots (4): a pool needs 8 or more",
            ),
            (
                replace(vm("vm-one"), size="Standard_D8_v5", limits=replace(PREMIUM_SSD, premium=False)),
                "its size (Standard_D8_v5) takes no premium disks: a pool needs them",
            ),
            (
                replace(vm("i-01"), cloud=AWS, size="m4.xlarge", limits=xen),
                "m4.xlarge is an older instance type: a pool needs a Nitro instance type",
            ),
        ]
        for machine, reason in cases:
            with self.subTest(reason):
                self.assertEqual(screen(machine), (reason,))
        self.assertEqual(screen(vm("vm-one")), ())

    def test_the_run_reads_inside_a_running_vm_with_a_disk_record_and_a_way_in(self) -> None:
        """A stopped VM, one with no disk record, or one with no way in says why; the rest are read."""
        one = attached(0, disk("data-one"))
        self.assertEqual(unreachable(replace(vm("vm-one", one), power="Deallocated")), "VM is not running")
        self.assertEqual(unreachable(vm("vm-one", attached(0, None, "unmanaged (VHD) disk"))), "no managed data disk")
        self.assertEqual(unreachable(replace(vm("i-01", attached(0, None)), cloud=AWS)), "data volumes not readable")
        self.assertEqual(unreachable(replace(vm("i-01", one), cloud=AWS, channel=NO_SSM)), NO_SSM)
        self.assertIsNone(unreachable(vm("vm-one", one)))

    def test_a_vm_whose_power_is_not_reported_is_read(self) -> None:
        """Only a state that isn't running stops the read; none at all, or one Azure doesn't know, says nothing."""
        one = vm("vm-one", attached(0, disk("data-one")))
        cases = {"": None, "Unknown": None, "Stopped": "VM is not running", "Starting": "VM is not running"}
        for power, why in cases.items():
            with self.subTest(power):
                self.assertEqual(unreachable(replace(one, power=power)), why)


class GroupsTest(unittest.TestCase):
    """groups and measured_disks."""

    def test_mounts_that_share_a_data_disk_directly_or_through_others_are_one_group(self) -> None:
        """/a and /lv share a disk; /j joins /a and /b; /c and /d are on one disk; the disk at LUN 9 isn't listed."""
        machine = vm("vm-one", *(attached(lun, disk(f"data-{lun}")) for lun in range(5)))
        cases: Sequence[Tuple[Mapping[int, Tuple[str, ...]], Sequence[Sequence[str]]]] = [
            ({0: ("/a", "/lv"), 1: ("/lv",)}, [["/a", "/lv"]]),
            (
                {0: ("/a",), 1: ("/b",), 2: ("/c",), 3: ("/a", "/j"), 4: ("/b", "/j")},
                [["/a", "/b", "/j"], ["/c"]],
            ),
            ({0: ("/e",), 1: ("/c", "/d"), 9: ("/e", "/c")}, [["/e"], ["/c", "/d"]]),
            ({0: (), 1: ()}, []),
        ]
        for luns, expected in cases:
            with self.subTest(luns):
                self.assertEqual([list(group) for group in groups(machine, guest(luns, {}))], expected)

    def test_only_the_disks_of_groups_that_could_move_are_measured(self) -> None:
        """/b's disk has no price and /c's use isn't reported, so the run asks for /a's disk's metrics alone."""
        machine = vm("vm-one", *(attached(lun, disk(f"data-{lun}")) for lun in range(3)))
        found = guest({0: ("/a",), 1: ("/b",), 2: ("/c",)}, {"/a": 100, "/b": 100})
        prices = figures({"data-0": 130.0, "data-1": None, "data-2": 130.0}, {}).prices
        asked = measured_disks(machine, Inside(found, ""), prices)
        self.assertEqual([(one.disk.id, one.vm.id, one.lun) for one in asked], [("data-0", machine.id, 0)])
        self.assertEqual(measured_disks(machine, Inside(None, "declined at the prompt"), prices), [])


class AssessTest(unittest.TestCase):
    """assess: a VM's reasons, used space and saving."""

    def assess(
        self,
        machine: Vm,
        found: Optional[Guest],
        prices: Mapping[str, Optional[float]],
        activity: Mapping[str, Activity],
    ) -> VmResult:
        """Assess the VM after a read inside it that found found."""
        return assess(machine, Inside(found, ""), figures(prices, activity))

    def test_a_vm_its_cloud_rules_out_keeps_its_reasons_and_its_cost(self) -> None:
        """A Windows VM is not read inside, so it has no entry; its disks still cost what they cost."""
        machine = replace(vm("vm-one", attached(0, disk("data-one"))), os_type="Windows")
        result = assess(machine, None, figures({"data-one": 130.0}, {}))
        self.assertEqual(result.reasons, ("Windows VM: not estimated by this assessment yet",))
        self.assertEqual((result.current, result.used_gb, result.saving), (130.0, None, None))

    def test_a_vm_not_read_inside_says_why(self) -> None:
        """A read declined, or one that matched no data disk, gives no used space."""
        machine = vm("vm-one", attached(0, disk("data-one")))
        declined = assess(machine, Inside(None, "declined at the prompt"), figures({"data-one": 130.0}, {}))
        self.assertEqual(declined.reasons, ("disk usage not read: declined at the prompt",))
        unmatched = self.assess(machine, guest({}, {}), {"data-one": 130.0}, {})
        self.assertEqual(unmatched.reasons, ("disk usage not read: its data disks could not be matched inside the VM",))

    def test_what_the_read_finds_can_rule_a_pool_out_or_ask_for_work_first(self) -> None:
        """No btrfs rules it out; an old kernel and Azure Disk Encryption need work first, listed after."""
        machine = vm("vm-one", attached(0, disk("data-one", ade=True)))
        found = replace(guest({0: ("/data",)}, {"/data": 100}, "5.4.0-1109-azure"), btrfs="absent")
        result = self.assess(machine, found, {"data-one": 130.0}, {})
        self.assertEqual(
            result.reasons,
            (
                "no btrfs in its Linux kernel (5.4.0-1109-azure): a pool needs btrfs",
                "needs work first: upgrade its Linux kernel (5.4.0-1109-azure) to 5.14 or later",
                ENCRYPTION,
            ),
        )
        self.assertEqual((result.left, result.used_gb, result.saving), ((), None, None))

    def test_a_vm_with_no_mount_a_pool_could_take_says_why(self) -> None:
        """Every mount on a shared disk, or no data disk mounted."""
        shared = vm("vm-one", attached(0, disk("shared-one", shared=True)))
        result = self.assess(shared, guest({0: ("/shared",)}, {"/shared": 100}), {"shared-one": 70.0}, {})
        self.assertEqual(result.reasons, (SHARED,))
        bare = vm("vm-one", attached(0, disk("data-one")))
        self.assertEqual(self.assess(bare, guest({0: ()}, {}), {"data-one": 130.0}, {}).reasons, (NOT_MOUNTED,))

    def test_a_pool_needs_the_vms_limits(self) -> None:
        """A size whose limits couldn't be read stops the estimate with its reason."""
        machine = replace(vm("vm-one", attached(0, disk("data-one"))), limits=None, facts_note="access denied")
        result = self.assess(machine, guest({0: ("/data",)}, {"/data": 100}), {"data-one": 130.0}, {})
        self.assertEqual((result.reasons, result.used_gb, result.saving), ((NO_LIMITS,), None, None))

    def test_a_group_that_cannot_move_stays_on_its_disks_and_the_pool_takes_the_others(self) -> None:
        """/b's use, or its disk's record, price or metrics are missing, or a service has it: the pool takes /a alone.

        Three 128 GiB members hold /a's 100 GiB and cost $384, so 500 - 384 = 116 comes off.
        """
        two = disk("data-two")
        unread = "disk details not readable"
        measured = {"data-one": busy(100), "data-two": busy(100)}
        denied = {"data-one": busy(100), "data-two": activity_of(AccessDenied("access denied"))}
        silent = {"data-one": busy(100), "data-two": activity_of({})}
        # The disk under /b and its price, the mounts with a reported use, and the metrics.
        cases: Sequence[Tuple[DataDisk, Optional[float], Sequence[str], Mapping[str, Activity], str]] = [
            (attached(1, two), 70.0, ["/a"], measured, "used space on /b not reported"),
            (attached(1, None, unread), 70.0, ["/a", "/b"], measured, f"/b stays on its disks: {unread}"),
            (attached(1, two, MANAGED), 70.0, ["/a", "/b"], measured, f"/b stays on its disks: {MANAGED}"),
            (attached(1, two), None, ["/a", "/b"], measured, f"/b stays on its disks: {UNPRICED}"),
            (attached(1, two), 70.0, ["/a", "/b"], denied, f"/b stays on its disks: {UNMEASURED}"),
            (
                attached(1, two),
                70.0,
                ["/a", "/b"],
                silent,
                "/b stays on its disks: no metric data in the last 14 days",
            ),
        ]
        for second, price, reported, activity, left in cases:
            with self.subTest(left):
                machine = vm("vm-one", attached(0, disk("data-one")), second)
                found = guest({0: ("/a",), 1: ("/b",)}, dict.fromkeys(reported, 100))
                result = self.assess(machine, found, {"data-one": 500.0, "data-two": price}, activity)
                self.assertEqual((result.reasons, result.left, result.used_gb), ((), (left,), 100.0))
                saving = result.saving
                if saving is None:
                    raise AssertionError("the pool takes /a")
                self.assertEqual(([item.id for item in saving.pooled], saving.monthly), (["data-one"], 116.0))

    def test_a_group_that_holds_the_root_stays_on_its_disks(self) -> None:
        """/ and /srv are on data-two: the pool takes /a alone, and the 70 of data-two is on both sides."""
        machine = vm("vm-one", attached(0, disk("data-one")), attached(1, disk("data-two")))
        found = guest({0: ("/a",), 1: ("/srv", "/")}, {"/": 8, "/a": 100, "/srv": 100})
        activity = {"data-one": busy(100), "data-two": busy(100)}
        result = self.assess(machine, found, {"data-one": 500.0, "data-two": 70.0}, activity)
        saving = result.saving
        if saving is None:
            raise AssertionError("the pool takes /a")
        self.assertEqual((result.left, saving.monthly, saving.staying_cost), (("/ stays on its disks",), 116.0, 70.0))

    def test_a_kubernetes_volume_stays_on_its_disk(self) -> None:
        """Its claim has that disk: the pool takes /a alone, 500 - 384 = 116. Other data of a kubelet is no volume.

        /var/lib/kubelet and /a hold 200 GiB, 240 with 20% of growth: three 128 GiB members, 570 - 384 = 186.
        """
        csi = "plugins/kubernetes.io/csi/ebs.csi.aws.com/0a1b/globalmount"
        pod = "pods/0a1b-2c3d/volumes/kubernetes.io~csi/pvc-1/mount"
        for mount in (
            f"/var/lib/kubelet/{csi}",
            f"/var/lib/kubelet/{pod}",
            f"/var/lib/k0s/kubelet/{csi}",
        ):
            with self.subTest(mount):
                saving, left = self._beside_a(mount)
                kept = (f"{mount} stays on its disks: it is a Kubernetes volume",)
                self.assertEqual((saving.monthly, saving.staying_cost, left), (116.0, 70.0, kept))
        for mount in ("/var/lib/kubelet", "/srv/kubelet/pods", "/data/pods/a"):
            with self.subTest(mount):
                saving, left = self._beside_a(mount)
                self.assertEqual((saving.monthly, saving.staying_cost, left), (186.0, 0.0, ()))

    def _beside_a(self, mount: str) -> Tuple[Saving, Tuple[str, ...]]:
        """Give the saving of a VM with /a on a disk of $500 and a mount on one of $70, and why a mount stays."""
        machine = vm("vm-one", attached(0, disk("data-one")), attached(1, disk("data-two")))
        found = guest({0: ("/a",), 1: (mount,)}, {"/a": 100, mount: 100})
        activity = {"data-one": busy(100), "data-two": busy(100)}
        result = self.assess(machine, found, {"data-one": 500.0, "data-two": 70.0}, activity)
        if result.saving is None:
            raise AssertionError("the pool takes /a")
        return result.saving, result.left

    def test_a_vm_whose_every_group_stays_says_why_for_each(self) -> None:
        """/a's use isn't reported and /b's disk has no price: no pool, and both are named."""
        machine = vm("vm-one", attached(0, disk("data-one")), attached(1, disk("data-two")))
        found = guest({0: ("/a",), 1: ("/b",)}, {"/b": 100})
        result = self.assess(machine, found, {"data-one": 500.0, "data-two": None}, {})
        self.assertEqual(result.left, ("used space on /a not reported", f"/b stays on its disks: {UNPRICED}"))
        self.assertEqual((result.reasons, result.used_gb, result.saving), ((), None, None))

    def test_a_group_names_the_first_of_its_mounts_with_no_reported_use_before_its_disks(self) -> None:
        """Of /a, /b and /c on one disk with no price, /b and /c have no reported use: /b is named, once."""
        machine = vm("vm-one", attached(0, disk("data-one")))
        result = self.assess(machine, guest({0: ("/a", "/b", "/c")}, {"/a": 100}), {"data-one": None}, {})
        self.assertEqual(result.left, ("used space on /b not reported",))

    def test_mounts_that_share_a_disk_stay_together_when_one_of_their_disks_has_no_price(self) -> None:
        """/a and /lv are on data-one, and /lv is on data-two too, which has no price.

        A pool for /a alone would free nothing: data-one still holds half of /lv.
        """
        machine = vm("vm-one", attached(0, disk("data-one")), attached(1, disk("data-two")))
        found = guest({0: ("/a", "/lv"), 1: ("/lv",)}, {"/a": 100, "/lv": 100})
        activity = {"data-one": busy(100), "data-two": busy(100)}
        result = self.assess(machine, found, {"data-one": 500.0, "data-two": None}, activity)
        self.assertEqual((result.left, result.saving), ((f"/a stays on its disks: {UNPRICED}",), None))

    def test_mounts_that_share_a_disk_stay_together_when_one_of_them_is_too_busy(self) -> None:
        """/lv needs 5,100 x 1.3 IOPS and three 128 GiB members carry 1,500; /a alone would free no disk.

        With /quiet on a third disk, the pool takes /quiet alone, 500 - 384 = 116, and the two disks stay at 1,000.
        """
        data = [attached(lun, disk(f"data-{lun}")) for lun in range(3)]
        luns: Dict[int, Tuple[str, ...]] = {0: ("/a", "/lv"), 1: ("/lv",)}
        used = {"/a": 100, "/lv": 100, "/quiet": 100}
        prices = {"data-0": 500.0, "data-1": 500.0, "data-2": 500.0}
        activity = {"data-0": busy(100), "data-1": busy(5000), "data-2": busy(100)}
        alone = self.assess(vm("vm-one", *data[:2]), guest(luns, used), prices, activity)
        self.assertEqual((alone.reasons, alone.saving), ((TOO_BUSY,), None))
        saving = self.assess(vm("vm-one", *data), guest({**luns, 2: ("/quiet",)}, used), prices, activity).saving
        if saving is None:
            raise AssertionError("the pool takes /quiet")
        self.assertEqual([item.id for item in saving.pooled], ["data-2"])
        self.assertEqual((saving.monthly, saving.staying_cost), (116.0, 1000.0))

    def test_a_mount_that_shares_a_disk_with_one_on_a_shared_disk_stays(self) -> None:
        """/lv is on data-one and a disk another VM shares, so /a, on data-one, frees no disk."""
        machine = vm("vm-one", attached(0, disk("data-one")), attached(1, disk("shared-one", shared=True)))
        found = guest({0: ("/a", "/lv"), 1: ("/lv",)}, {"/a": 100, "/lv": 100})
        activity = {"data-one": busy(100), "shared-one": busy(100)}
        result = self.assess(machine, found, {"data-one": 500.0, "shared-one": 70.0}, activity)
        self.assertEqual((result.reasons, result.left, result.saving), ((SHARED,), (), None))

    def test_too_few_free_slots_leave_no_room_for_the_pool(self) -> None:
        """Seven disks on an 8-slot VM leave one slot, which is held spare."""
        data = [attached(lun, disk(f"data-{lun}")) for lun in range(7)]
        machine = replace(vm("vm-one", *data), limits=AzureLimits(8, 12800, 290, True, False))
        prices = {f"data-{lun}": 130.0 for lun in range(7)}
        result = self.assess(machine, guest({0: ("/data",)}, {"/data": 100}), prices, {"data-0": busy(100)})
        self.assertEqual((result.reasons, result.saving), ((NO_SLOTS,), None))

    def test_the_busiest_group_stays_on_its_disks_while_the_pool_cannot_carry_it(self) -> None:
        """Three 128 GiB Premium SSD members carry 1,500 IOPS: /busy's 5,000 stays; /quiet's pool saves 500 - 384.

        /quiet's 20 MB/s is more than /busy's 10, but the IOPS are compared first.
        """
        machine = vm("vm-one", attached(0, disk("busy")), attached(1, disk("quiet")))
        found = guest({0: ("/busy",), 1: ("/quiet",)}, {"/busy": 100, "/quiet": 100})
        activity = {"busy": busy(5000), "quiet": busy(100, mbps=20)}
        result = self.assess(machine, found, {"busy": 500.0, "quiet": 500.0}, activity)
        saving = result.saving
        if saving is None:
            raise AssertionError(result.reasons)
        self.assertEqual([item.id for item in saving.pooled], ["quiet"])
        self.assertEqual((saving.today, saving.pool_gb, saving.pool_cost, saving.monthly), (500.0, 384, 384.0, 116.0))
        self.assertEqual(([item.id for item in saving.staying], saving.staying_cost), (["busy"], 500.0))
        self.assertEqual((result.reasons, result.left), ((), ()))
        self.assertEqual((result.used_gb, result.current), (100.0, 1000.0))

    def test_a_pool_too_busy_for_its_one_mount_is_not_estimated(self) -> None:
        """No group is left to stay behind, so the reason stands."""
        machine = vm("vm-one", attached(0, disk("busy")))
        result = self.assess(machine, guest({0: ("/busy",)}, {"/busy": 100}), {"busy": 500.0}, {"busy": busy(5000)})
        self.assertEqual((result.reasons, result.saving), ((TOO_BUSY,), None))

    def test_a_pool_that_costs_no_less_than_the_disks_saves_nothing(self) -> None:
        """Three 128 GiB members at $384 against a $100 disk."""
        machine = vm("vm-one", attached(0, disk("data-one")))
        result = self.assess(
            machine, guest({0: ("/data",)}, {"/data": 100}), {"data-one": 100.0}, {"data-one": busy(100)}
        )
        self.assertEqual(
            result.reasons, ("no saving: the pool would cost $384 a month, no less than these disks ($100)",)
        )
        self.assertEqual((result.used_gb, result.saving), (100.0, None))

    def test_a_saving_carries_the_vms_other_priced_disks_that_no_other_vm_shares(self) -> None:
        """An unmounted priced disk stays at its price; a shared disk and an unpriced one carry no cost over."""
        data = [
            attached(0, disk("data-one")),
            attached(1, disk("spare")),
            attached(2, disk("shared-one", shared=True)),
            attached(3, disk("unpriced")),
        ]
        prices = {"data-one": 500.0, "spare": 40.0, "shared-one": 70.0, "unpriced": None}
        result = self.assess(
            vm("vm-one", *data), guest({0: ("/data",)}, {"/data": 100}), prices, {"data-one": busy(100)}
        )
        saving = result.saving
        if saving is None:
            raise AssertionError(result.reasons)
        self.assertEqual(
            ([item.id for item in saving.staying], saving.staying_cost, saving.monthly), (["spare"], 40.0, 116.0)
        )
        self.assertEqual((result.current, result.price_note), (None, UNPRICED))

    def test_a_disk_with_no_metric_data_has_no_activity(self) -> None:
        """An empty answer is 14 days with no data point."""
        self.assertEqual(activity_of({}), Activity(None, "no metric data in the last 14 days"))

    def test_a_disk_whose_metrics_dont_say_what_it_did_keeps_the_reason_as_it_is(self) -> None:
        """Its metrics could be read, so nothing says they couldn't."""
        self.assertEqual(activity_of(NotMeasured("its disk moved")), Activity(None, "its disk moved"))


class TakenTest(unittest.TestCase):
    """DisksResult.taken and DisksResult.pooled_vms."""

    def test_the_disks_that_a_pool_replaces_are_taken(self) -> None:
        """/busy's disk stays beside /quiet's pool, as does the disk of a VM with no saving."""
        pooled = vm("vm-one", attached(0, disk("busy")), attached(1, disk("quiet")))
        found = guest({0: ("/busy",), 1: ("/quiet",)}, {"/busy": 100, "/quiet": 100})
        prices = figures({"busy": 500.0, "quiet": 500.0}, {"busy": busy(5000), "quiet": busy(100)})
        none = vm("vm-two", attached(0, disk("alone")))
        results = (assess(pooled, Inside(found, ""), prices), assess(none, None, figures({"alone": 500.0}, {})))
        whole = DisksResult(results, (), (), {}, {})
        self.assertEqual((whole.taken, whole.pooled_vms), ({"quiet"}, {pooled.id}))


class Listed:
    """An inventory that gives the same VMs at each read."""

    def __init__(self, inventory: Inventory) -> None:
        """Give inventory."""
        self._inventory = inventory

    def read(self, progress: Progress) -> Inventory:
        """Give the inventory."""
        return self._inventory


class NotRead:
    """A cloud whose VMs the run must neither read inside nor measure."""

    def question(self, vms: Sequence[Vm]) -> str:
        """Fail: no VM here may be asked about."""
        raise AssertionError(f"asked about {[item.name for item in vms]}")

    def read(self, vm: Vm) -> Guest:
        """Fail: no VM here may be read inside."""
        raise AssertionError(f"read inside {vm.name}")

    def machine(self, vm: MetricKey, window: Window) -> MachineUse:
        """Fail: no VM here may be measured."""
        raise AssertionError(f"measured {vm.id}")

    def disk(self, disk: str, vm: MetricKey, lun: int, window: Window) -> Hourly:
        """Fail: no disk here may be measured."""
        raise AssertionError(f"measured {disk}")


class Unreachable:
    """A price list that never answers, with a reason that names the region."""

    def monthly(self, region: str, disk: DiskSpec) -> float:
        """Fail for region."""
        raise PriceListUnreachable(f"the price list did not answer for {region}")


class HalfADollar:
    """A price list on which each disk costs $20.50 a month."""

    def monthly(self, region: str, disk: DiskSpec) -> float:
        """Give $20.50."""
        return 20.5


class Together(NotRead):
    """Two clouds' VMs, whose reads wait for each other. It keeps what happened, in order."""

    def __init__(self) -> None:
        """Wait for two reads, and fail when the other one doesn't begin."""
        self._both = threading.Barrier(2, timeout=10)
        self.happened: List[str] = []

    def question(self, vms: Sequence[Vm]) -> str:
        """Name the VMs."""
        return ", ".join(each.name for each in vms)

    def ask(self, question: str) -> Optional[bool]:
        """Answer yes."""
        self.happened.append(f"asked about {question}")
        return True

    def read(self, vm: Vm) -> Guest:
        """Wait for the other cloud's read, then give nothing."""
        self.happened.append("read")
        self._both.wait()
        raise AccessDenied(f"{vm.name} answered nothing")


class InsideTest(unittest.TestCase):
    """The reads inside the VMs of two clouds."""

    def test_both_questions_come_first_then_both_clouds_are_read_side_by_side(self) -> None:
        """Reading inside many VMs takes long: nobody has to wait for the second question."""
        one = vm("vm-one", attached(0, disk("data-one")))
        two = replace(vm("i-01", attached(0, disk("vol-01"))), cloud=AWS)
        both = Together()
        clouds = [
            DiskCloud(each.cloud, Listed(Inventory((each,), (), (), (), {})), both, both, HalfADollar())
            for each in (one, two)
        ]
        result = DisksAssessment(clouds, WINDOW, both, CapturingConsole().part("Disks")).run()
        self.assertEqual(both.happened, ["asked about vm-one", "asked about i-01", "read", "read"])
        self.assertEqual(
            [each.reasons for each in result.vms],
            [(f"disk usage not read: {name} answered nothing",) for name in ("vm-one", "i-01")],
        )


class PricesTest(unittest.TestCase):
    """DisksAssessment's list prices."""

    def test_a_disks_month_rounds_half_up(self) -> None:
        """$20.50 is $21."""
        windows = replace(vm("vm-one", attached(0, disk("data-one"))), os_type="Windows")
        listed = Listed(Inventory((windows,), (), (ScopeRead("one", 1, 1),), (), {}))
        clouds = [DiskCloud(AZURE, listed, NotRead(), NotRead(), HalfADollar())]
        console = CapturingConsole().part("Disks")
        result = DisksAssessment(clouds, WINDOW, ReplayPrompt([]), console).run()
        self.assertEqual((result.monthly, result.today), ({"data-one": 21}, 21))

    def test_a_price_list_that_cannot_be_read_is_named_once_for_each_cloud(self) -> None:
        """Each disk says its region's price list was not read; each cloud's line gives the first reason in order."""
        windows = [
            replace(vm("vm-west", attached(0, disk("data-west"))), os_type="Windows"),
            replace(vm("vm-north", attached(0, disk("data-north", "northeurope"))), os_type="Windows"),
        ]
        volume = Disk("vol-01", AWS, "eu-west-1", "gp2", 500, "", 1500, None, False, False)
        instance = replace(vm("i-01", attached(0, volume)), cloud=AWS, os_type="Windows", limits=None)
        clouds = [
            DiskCloud(
                AZURE,
                Listed(Inventory(tuple(windows), (), (ScopeRead("one", 2, 2),), (), {})),
                NotRead(),
                NotRead(),
                Unreachable(),
            ),
            DiskCloud(
                AWS,
                Listed(Inventory((instance,), (), (ScopeRead("eu-west-1", 1, 2),), (), {})),
                NotRead(),
                NotRead(),
                Unreachable(),
            ),
        ]
        console = CapturingConsole()
        prompt = ReplayPrompt([])
        result = DisksAssessment(clouds, WINDOW, prompt, console.part("Disks")).run()
        self.assertEqual(
            console.lines["Disks"],
            [
                "Subscription one: 2 VMs, 2 disks",
                "Region eu-west-1: 1 instance, 2 volumes",
                "Disk list prices: the price list did not answer for northeurope",
                "Disk list prices: the price list did not answer for eu-west-1",
            ],
        )
        cause = "the price list did not answer for"
        self.assertEqual(
            [(item.vm.name, item.current, item.price_note) for item in result.vms],
            [
                ("vm-west", None, f"price list not readable for westeurope: {cause} westeurope"),
                ("vm-north", None, f"price list not readable for northeurope: {cause} northeurope"),
                ("i-01", None, f"price list not readable for eu-west-1: {cause} eu-west-1"),
            ],
        )
        self.assertEqual((result.today, prompt.unused()), (0, []))
