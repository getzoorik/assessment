"""The account part of the run: what it reads, and the rows it gives, on made-up accounts."""

import io
import threading
from dataclasses import replace
from typing import AbstractSet, List, Sequence, Set, cast

from tests.replay.bills import DAYS
from tests.replay.disks import instance_type, skus, vm_size
from tests.replay.fake_cloud import CapturingConsole, VirtualClock
from tests.replay.scenarios import ACCOUNT, AZURE_SCOPE, EU, FACTS, Json, aws_call
from tests.unit import test_account_aws as aws_account_tests
from tests.unit import test_account_azure as azure_account_tests
from tests.unit.account import (
    EASTUS,
    TO_V2,
    VIRGINIA,
    EbsPrices,
    Inventory,
    Uses,
    azure_prices,
    busy,
    disk,
    estate,
    free,
    spec,
)
from tests.unit.clis import CloudTestCase
from tests.unit.vms import Prices, Types, VmUses, machine, use, vm_type
from zoorik.account.assessment import AccountAssessment, AccountCloud, aws_account, azure_account
from zoorik.account.aws_disk_types import AwsDiskTypes
from zoorik.account.azure_disk_types import AzureDiskTypes
from zoorik.account.billing import Billing, Bills, Paid
from zoorik.account.cheaper_disks import CloudDisks
from zoorik.account.machines import CloudMachines
from zoorik.account.model import AccountEstate, Held
from zoorik.cloud.aws import AwsCli, AwsScope
from zoorik.cloud.azure import AzureCli
from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS, AZURE
from zoorik.cloud.started import StartedCommands
from zoorik.console import Console, Progress
from zoorik.metrics.model import Average, Hourly, Load, MachineUse, MetricKey, UseMetrics, metric_window
from zoorik.pricing.machines import AllDay, Committed, System
from zoorik.savings import Saving

P10 = spec("Premium_LRS", 128, "P10")
GP3 = spec("gp3", 100, iops=3000, mbps=125)


WINDOW = metric_window(VirtualClock(FACTS.started))
NOTHING = Uses({})
NO_BILLS = Bills(DAYS, {}, (), {})
NOTHING_PAID = Paid(0.0, 0.0)
# A VM of 8 vCPUs and 32 GiB, and the half as large type that does what it did: 28% of its CPU and 9.5 GiB.
LARGE, SMALL = vm_type("large", 8, 32), vm_type("small", 4, 16)
VM_PRICES = Prices({"large": 0.384, "small": 0.172})


def machines_of(uses: UseMetrics) -> CloudMachines:
    """Make what a cloud's VMs are counted by."""
    return CloudMachines(VM_PRICES, Types(LARGE, SMALL), uses)


def azure_cloud(found: AccountEstate, uses: UseMetrics = NOTHING) -> AccountCloud:
    """Make an Azure account that holds found, with East US's disk prices."""
    prices = azure_prices()
    disks = CloudDisks(prices, AzureDiskTypes(prices, uses), uses)
    return AccountCloud(AZURE, Inventory(found), "VM size lists", disks, machines_of(uses))


def aws_cloud(found: AccountEstate, uses: UseMetrics = NOTHING) -> AccountCloud:
    """Make an AWS account that holds found, with us-east-1's disk prices."""
    disks = CloudDisks(EbsPrices(), AwsDiskTypes(), uses)
    return AccountCloud(AWS, Inventory(found), "regions", disks, machines_of(uses))


class Together(VmUses):
    """Metrics whose first read of a VM and whose first read of a disk wait for each other."""

    def __init__(self, both: threading.Barrier) -> None:
        """Wait at both."""
        super().__init__({"one": use(28.0, 22.5)})
        self._both = both
        self._begun: Set[str] = set()

    def _wait(self, kind: str) -> None:
        """Wait for the other kind, the first time."""
        if kind not in self._begun:
            self._begun.add(kind)
            self._both.wait()

    def machine(self, vm: MetricKey, window: Window) -> MachineUse:
        """Wait for a disk's, then give what the VM did."""
        self._wait("VM")
        return super().machine(vm, window)

    def disk(self, disk: str, vm: MetricKey, lun: int, window: Window) -> Hourly:
        """Wait for a VM's, then give the disk's hours."""
        self._wait("disk")
        return super().disk(disk, vm, lun, window)


class AccountAssessmentTest(CloudTestCase):
    """AccountAssessment."""

    def assessed(
        self,
        clouds: Sequence[AccountCloud],
        taken: AbstractSet[str] = frozenset(),
        pooled_vms: AbstractSet[str] = frozenset(),
        all_day: Sequence[AllDay] = (),
        bills: Bills = NO_BILLS,
    ) -> List[Saving]:
        """Count the accounts of clouds, without the disks in taken, which are on the VMs in pooled_vms.

        The rows are those of the disks, those of the VMs, the schedule and the commitment.
        """
        part = AccountAssessment(clouds, WINDOW, CapturingConsole().part("Account"))
        read = part.read()
        rows = part.count(read, taken, pooled_vms)
        committed = part.commitment(read, [*all_day, *rows.all_day], bills)
        return [*rows.disks, *rows.machines, rows.scheduled, committed]

    def test_both_clouds_disks_are_in_one_row(self) -> None:
        """19.71 + 8.00 = 27.71, $28. What couldn't be read comes first, then what isn't counted."""
        azure = estate(free("a", P10, EASTUS), free("b", P10, EASTUS, held=Held.UNKNOWN), unread=("one not read",))
        aws = estate(free("c", GP3, VIRGINIA), unread=("another not read",))
        row = self.assessed([azure_cloud(azure), aws_cloud(aws)])[0]
        self.assertEqual((row.row, row.month), ("Disks attached to nothing", 28))
        self.assertEqual([(item.name, item.place.cloud) for item in row.items], [("a", AZURE), ("c", AWS)])
        unsure = "1 unattached disk not counted: could not tell what a cluster or another service manages"
        self.assertEqual(row.unread, ("one not read", "another not read", unsure))

    def test_the_attached_disks_are_a_row_of_their_own(self) -> None:
        """Both clouds': 9.43 for a P10 and 10.00 for 500 GiB of gp2. What couldn't be read comes first in it too."""
        azure = estate(disk("a", P10, EASTUS, has=TO_V2), unread=("one not read",))
        aws = estate(disk("b", spec("gp2", 500), VIRGINIA, held=Held.UNKNOWN), disk("c", spec("gp2", 500), VIRGINIA))
        uses = Uses({"a": busy(EASTUS, 100, 10), "c": busy(VIRGINIA, 100, 10)})
        row = self.assessed([azure_cloud(azure, uses), aws_cloud(aws, uses)])[1]
        self.assertEqual((row.row, [item.name for item in row.items]), ("Cheaper disk types", ["c", "a"]))
        self.assertEqual(sum(item.dollars for item in row.items), 19.43)
        unsure = "1 attached disk not counted: could not tell what a cluster or another service manages"
        self.assertEqual(row.unread, ("one not read", unsure))

    def test_a_disk_that_is_saved_on_elsewhere_is_in_no_row(self) -> None:
        """The disk part's pool takes it, so its whole cost is in that saving, however its id is written."""
        azure = estate(disk("A", P10, EASTUS, has=TO_V2), free("b", P10, EASTUS))
        rows = self.assessed([azure_cloud(azure)], taken={"/disks/a", "/DISKS/b"})
        self.assertEqual({row.items for row in rows}, {()})

    def test_a_disk_in_a_pool_still_asks_for_what_it_needs_of_its_vm(self) -> None:
        """3,000 x 1.3 = 3,900 IOPS of it and 3,900 of one that is cached are over the VM's 6,400; 1,300 are not."""
        for iops, count in ((3000, 0), (1000, 1)):
            azure = estate(disk("a", P10, EASTUS, has=TO_V2, cached=True), disk("B", P10, EASTUS))
            uses = Uses({"a": busy(EASTUS, 3000, 10), "B": busy(EASTUS, iops, 10)})
            row = self.assessed([azure_cloud(azure, uses)], taken={"/DISKS/b"})[1]
            self.assertEqual(len(row.items), count)

    def test_the_rows_in_their_order(self) -> None:
        """Those of the disks, then those of the VMs; each says first what couldn't be read of its own."""
        found = replace(estate(unread=("a disk not read",)), machines_unread=("a VM not read",))
        rows = [(row.row, row.unread) for row in self.assessed([azure_cloud(found)])]
        expected = [
            ("Disks attached to nothing", ("a disk not read",)),
            ("Cheaper disk types", ("a disk not read",)),
            ("Cheaper disks with a 99% speed promise", ("a disk not read",)),
            ("Stopped VMs still billed", ("a VM not read",)),
            ("Cheaper VM types", ("a VM not read",)),
            ("ARM VM types", ("a VM not read",)),
            ("Non-production off at nights and weekends", ("a VM not read",)),
            ("A 1-year commitment", ("a VM not read",)),
        ]
        self.assertEqual(rows, expected)

    def test_both_clouds_vms_are_in_one_row(self) -> None:
        """(0.384 - 0.172) x 730 = $154.76 each."""
        uses = VmUses({"one": use(28.0, 22.5), "two": use(28.0, 22.5)})
        azure = estate(machines=(machine("one", "large", EASTUS),))
        aws = estate(machines=(machine("two", "large", VIRGINIA),))
        row = self.assessed([azure_cloud(azure, uses), aws_cloud(aws, uses)])[4]
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("one", 154.76), ("two", 154.76)])

    def test_a_vm_that_goes_off_at_nights_does_so_at_its_cheaper_types_price(self) -> None:
        """0.172 x (730 - 730 x 60 / 168) = 0.172 x 469.2857 = $80.72."""
        uses = VmUses({"one": use(28.0, 22.5)})
        azure = estate(machines=(machine("one", "large", EASTUS, non_production=True),))
        row = self.assessed([azure_cloud(azure, uses)])[6]
        self.assertEqual(row.row, "Non-production off at nights and weekends")
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("one", 80.72)])

    def test_a_vm_and_the_clusters_machines_are_committed_to_together(self) -> None:
        """The VM at the type it takes: (0.172 - 0.1) x 730 = $52.56, three times; $125.56 covered is one of them."""
        uses = VmUses({"one": use(28.0, 22.5)})
        prices = Prices({"large": 0.384, "small": 0.172}, {"small": Committed(0.172, 0.1)})
        cloud = azure_cloud(estate(machines=(machine("one", "large", EASTUS),)), uses)
        cloud = replace(cloud, machines=replace(cloud.machines, prices=prices))
        all_day = [AllDay(AZURE, EASTUS.region, "small", 2, System.LINUX)]
        row = self.assessed([cloud], all_day=all_day)[7]
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("3 \xd7 small", 157.68)])
        covered = replace(NO_BILLS, read={(AZURE, "one"): Billing(NOTHING_PAID, NOTHING_PAID, 125.56)})
        row = self.assessed([cloud], all_day=all_day, bills=covered)[7]
        self.assertEqual([item.dollars for item in row.items], [105.12])

    def test_the_disks_of_a_vm_are_known_whether_or_not_they_are_saved_on_elsewhere(self) -> None:
        """One came to it in the window, so what its disks did isn't known; 10,000 IOPS are what both types give.

        In a pool the VM keeps its 8 places for disks, which only its own type of these has.
        """
        uses = VmUses({"one": use(28.0, 22.5)}, {"one-os": {"10:00": Load(1900, 60e6, 0, 0)}})
        held = estate(machines=(machine("one", "large", slots=1),))
        self.assertEqual(len(self.assessed([azure_cloud(held, uses)])[4].items), 1)
        new = disk("one-os", P10, EASTUS, new=True)
        small = replace(SMALL, gives=SMALL.gives._replace(iops=9_999))
        cloud = azure_cloud(estate(new, machines=held.machines), uses)
        cloud = replace(cloud, machines=replace(cloud.machines, types=Types(LARGE, small)))
        self.assertEqual(self.assessed([cloud], taken={"/disks/one-os"})[4].items, ())

    def test_a_vm_whose_disks_are_in_a_pool_keeps_what_they_need(self) -> None:
        """Its 8 places for disks: the smaller type has 4."""
        uses = VmUses({"one": use(28.0, 22.5)})
        small = replace(SMALL, gives=SMALL.gives._replace(slots=4))
        cloud = azure_cloud(estate(machines=(machine("one", "large", slots=1),)), uses)
        cloud = replace(cloud, machines=replace(cloud.machines, types=Types(LARGE, small)))
        for pooled, items in ((frozenset(), 1), (frozenset(("/vms/one",)), 0)):
            with self.subTest(pooled):
                self.assertEqual(len(self.assessed([cloud], pooled_vms=pooled)[4].items), items)

    def test_the_metrics_are_those_of_the_runs_window(self) -> None:
        """Every one that is read."""
        uses = Uses({})
        self.assessed([azure_cloud(estate(disk("a", P10, EASTUS)), uses)])
        self.assertEqual([asked[3] for asked in uses.asked], [WINDOW])

    def test_a_99_percent_promise_is_a_row_of_its_own(self) -> None:
        """An OS disk's E10 with no operations is $9.60: 19.71 - 9.60 = $10.11. What couldn't be read is in it too."""
        azure = estate(disk("a", P10, EASTUS), unread=("one not read",))
        uses = Uses({"a": busy(EASTUS, 100, 10)}, {0: Average(0.0, 0.0)})
        row = self.assessed([azure_cloud(azure, uses)])[2]
        self.assertEqual(row.row, "Cheaper disks with a 99% speed promise")
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("a", 10.11)])
        self.assertEqual(row.unread, ("one not read",))

    def test_the_account_is_read_for_the_runs_window(self) -> None:
        """Every cloud; the status line shows each read."""
        inventory = Inventory(estate())
        out = io.StringIO()
        console = Console(out, terminal=True)
        cloud = replace(azure_cloud(estate()), inventory=inventory)
        found = AccountAssessment([cloud], WINDOW, console.part("Account")).read()
        self.assertEqual((found.estates, inventory.windows), ((estate(),), [WINDOW]))
        self.assertIn("Account 1/1 VM size lists", out.getvalue())

    def test_both_clouds_are_read_side_by_side(self) -> None:
        """And what they hold keeps the clouds' order."""
        both = threading.Barrier(2, timeout=10)

        class Waits(Inventory):
            """A cloud that is read when the other one is."""

            def read(self, window: Window, progress: Progress) -> AccountEstate:
                """Wait for the other cloud, then give the estate."""
                both.wait()
                return super().read(window, progress)

        azure, aws = estate(disk("a", P10, EASTUS)), estate(disk("b", GP3, VIRGINIA))
        clouds = [
            replace(azure_cloud(azure), inventory=Waits(azure)),
            replace(aws_cloud(aws), inventory=Waits(aws)),
        ]
        found = AccountAssessment(clouds, WINDOW, CapturingConsole().part("Account")).read()
        self.assertEqual(found.estates, (azure, aws))

    def test_the_vms_and_the_disks_are_counted_side_by_side(self) -> None:
        """The VM's metrics and the disk's are asked for before either is there."""
        account = estate(disk("a", spec("gp2", 500), VIRGINIA), machines=(machine("one", "large", place=VIRGINIA),))
        uses = Together(threading.Barrier(2, timeout=10))
        rows = self.assessed([aws_cloud(account, uses)])
        self.assertEqual([len(rows[each].items) for each in (1, 4)], [1, 1])

    def test_azures_disks_from_its_records(self) -> None:
        """One of two unattached P10s counts, $19.71, as one is uploaded to.

        The attached one needs 130 IOPS and 13 MB/s: 19.71 - 128 x 0.00011 x 730 = 19.71 - 10.28 = $9.43.
        """
        rows = [
            azure_account_tests.data("left", "", tier="P10", sizeGb=128, state="Unattached"),
            azure_account_tests.data("upload", "", tier="P10", sizeGb=128, state="ActiveUpload"),
            azure_account_tests.data(tier="P10", sizeGb=128),
        ]
        account = azure_account_tests.Account({"disks": rows, "vms": [azure_account_tests.vm()]})
        host, _ = self.host(account.calls)
        uses = Uses({"data-one": busy(EASTUS, 100, 10)})
        cloud = azure_account(AzureCli(host, StartedCommands()), AZURE_SCOPE, azure_prices(), VM_PRICES, uses)
        free_row, cheaper_row = self.assessed([cloud])[:2]
        self.assertEqual([(item.name, item.dollars) for item in free_row.items], [("left", 19.71)])
        self.assertEqual([(item.name, item.dollars) for item in cheaper_row.items], [("data-one", 9.43)])
        self.assertEqual((free_row.unread, cheaper_row.unread), ((), ()))

    def test_awss_volumes_from_its_records(self) -> None:
        """The available 500 GiB of gp3 is $40.00, and the instance's gp2 saves 500 x 0.02 = $10.00."""
        rows = [
            aws_account_tests.data("vol-left", State="available"),
            aws_account_tests.data("vol-data-01", aws_account_tests.on(), State="in-use", VolumeType="gp2", Iops=1500),
        ]
        host, _ = self.host(aws_account_tests.Account([aws_account_tests.vm()], rows).calls)
        cli = AwsCli(host, StartedCommands())
        uses = Uses({"vol-data-01": busy(VIRGINIA, 100, 10)})
        cloud = aws_account(cli, AwsScope(ACCOUNT, (EU,)), EbsPrices(), VM_PRICES, uses)
        free_row, cheaper_row = self.assessed([cloud])[:2]
        self.assertEqual([(item.name, item.dollars) for item in free_row.items], [("vol-left", 40.0)])
        self.assertEqual([(item.name, item.dollars) for item in cheaper_row.items], [("vol-data-01", 10.0)])
        self.assertEqual((free_row.unread, cheaper_row.unread), ((), ()))

    def test_azures_vms_from_its_records(self) -> None:
        """Its 2.912 vCPUs, 12.35 GiB, 2,470 IOPS and 78 MB/s fit half of it: (0.384 - 0.172) x 730 = $154.76."""
        sizes = [azure_size("Standard_D8s_v5", 8, 32, 12_800), azure_size("Standard_D4as_v5", 4, 16, 6_400)]
        rows = {"vms": [azure_account_tests.vm()], "disks": [azure_account_tests.data()]}
        host, _ = self.host(azure_account_tests.Account(rows, skus=[skus(*sizes)]).calls)
        uses = VmUses({"vm-one": use(28.0, 22.5)}, {"data-one": {"10:00": Load(1900, 60e6, 0, 0)}})
        prices = Prices({"Standard_D8s_v5": 0.384, "Standard_D4as_v5": 0.172})
        cloud = azure_account(AzureCli(host, StartedCommands()), AZURE_SCOPE, azure_prices(), prices, uses)
        row = self.assessed([cloud])[4]
        expected = [("vm-one", "Standard_D8s_v5 to Standard_D4as_v5", 154.76)]
        self.assertEqual([(item.name, item.change, item.dollars) for item in row.items], expected)
        self.assertEqual(row.unread, ())

    def test_azures_stopped_vms_from_its_records(self) -> None:
        """0.096 x 730 = $70.08. One that is deallocated costs nothing."""
        vms = [
            azure_account_tests.vm(power="PowerState/stopped"),
            azure_account_tests.vm("vm-two", power="PowerState/deallocated"),
        ]
        host, _ = self.host(azure_account_tests.Account({"vms": vms}).calls)
        prices = Prices({"Standard_D8s_v5": 0.096})
        cloud = azure_account(AzureCli(host, StartedCommands()), AZURE_SCOPE, azure_prices(), prices, NOTHING)
        row = self.assessed([cloud])[3]
        self.assertEqual([(item.name, item.dollars) for item in row.items], [("vm-one", 70.08)])
        self.assertEqual(row.unread, ())

    def test_awss_vms_from_its_records(self) -> None:
        """The same on m5.2xlarge at $0.384 and m5.xlarge at $0.192: (0.384 - 0.192) x 730 = $140.16."""
        kinds = [aws_type("m5.2xlarge", 8, 32), aws_type("m5.xlarge", 4, 16)]
        zone = {"AvailabilityZone": f"{EU}a", "Tenancy": "default"}
        account = aws_account_tests.Account([aws_account_tests.vm(kind="m5.2xlarge", Placement=zone)])
        offered = ["ec2", "describe-instance-type-offerings", "--location-type", "availability-zone", "--region", EU]
        offers = [{"InstanceType": name, "Location": f"{EU}a"} for name in ("m5.2xlarge", "m5.xlarge")]
        types = aws_call(aws_account_tests.ARGS["types"], {"InstanceTypes": kinds})
        calls = [types, *account.calls, aws_call(offered, {"InstanceTypeOfferings": offers})]
        host, _ = self.host(calls)
        hours = {"10:00": Load(950, 30e6, 0, 0)}
        uses = VmUses({"i-01": use(28.0, 22.5)}, {"vol-root-01": hours, "vol-data-01": hours})
        prices = Prices({"m5.2xlarge": 0.384, "m5.xlarge": 0.192})
        cloud = aws_account(AwsCli(host, StartedCommands()), AwsScope(ACCOUNT, (EU,)), EbsPrices(), prices, uses)
        row = self.assessed([cloud])[4]
        expected = [("i-01", "m5.2xlarge to m5.xlarge", 140.16)]
        self.assertEqual([(item.name, item.change, item.dollars) for item in row.items], expected)
        self.assertEqual(row.unread, ())


def azure_size(name: str, vcpus: int, memory: int, iops: int) -> Json:
    """Make a VM size's Compute SKU item, with all that a VM may need of a size."""
    made = vm_size(name, 16, iops, 290_000_000)
    listed = {
        "vCPUsAvailable": str(vcpus),
        "MemoryGB": str(memory),
        "CpuArchitectureType": "x64",
        "vCPUsPerCore": "2",
        "MaxNetworkInterfaces": "4",
        "HyperVGenerations": "V1,V2",
    }
    capabilities = cast(List[Json], made["capabilities"])
    return {**made, "capabilities": [*capabilities, *({"name": key, "value": listed[key]} for key in listed)]}


def aws_type(name: str, vcpus: int, memory: int) -> Json:
    """Make an instance type's record, with all that an instance may need of a type."""
    made = instance_type(name, "required", 12_000 * vcpus // 8, 287.5)
    card = {"NetworkCardIndex": 0, "MaximumNetworkInterfaces": 4, "BaselineBandwidthInGbps": 2.5}
    return {
        **made,
        "CurrentGeneration": True,
        "Hypervisor": "nitro",
        "SupportedBootModes": ["legacy-bios", "uefi"],
        "VCpuInfo": {"DefaultVCpus": vcpus, "DefaultThreadsPerCore": 2},
        "MemoryInfo": {"SizeInMiB": memory * 1024},
        "ProcessorInfo": {"SupportedArchitectures": ["x86_64"], "SustainedClockSpeedInGhz": 3.1},
        "NetworkInfo": {**cast(Json, made["NetworkInfo"]), "NetworkCards": [card]},
    }
