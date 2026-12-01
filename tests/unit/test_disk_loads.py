"""What the disks of a VM did together."""

import unittest
from typing import List, Mapping, Optional, Sequence, Union

from tests.unit.account import EASTUS, azure_prices, disk, spec
from tests.unit.vms import WINDOW, VmUses, machine
from zoorik.account.azure_disk_types import AzureDiskTypes
from zoorik.account.cheaper_disks import CloudDisks
from zoorik.account.disk_loads import DiskLoads
from zoorik.account.machines import UNKNOWN, DiskLoad
from zoorik.account.model import AccountDisk, Machine, MachineDisk
from zoorik.errors import AssessmentError, CommandFailed, NotMeasured
from zoorik.metrics.model import OS_DISK, QUIET, Hourly, Load

P10 = spec("Premium_LRS", 128, "P10", 500, 100)
OS, DATA = MachineDisk("/disks/os", OS_DISK, cached=True), MachineDisk("/disks/DATA", 3, cached=False)
BOTH = machine(disks=(OS, DATA))
OS_HOURS: Hourly = {"10:00": Load(100, 10e6, 0, 0), "11:00": Load(300, 5e6, 0, 0)}
DATA_HOURS: Hourly = {"10:00": Load(250, 20e6, 0, 0), "11:00": Load(40, 40e6, 0, 0)}
HOURS = {"os": OS_HOURS, "DATA": DATA_HOURS}
KNOWN = (disk("os", P10, EASTUS), disk("data", P10, EASTUS))


def load_of(
    vm: Machine = BOTH,
    hours: Mapping[str, Union[Hourly, AssessmentError]] = HOURS,
    known: Sequence[AccountDisk] = KNOWN,
) -> Optional[DiskLoad]:
    """Work out what a VM's disks did."""
    prices, uses = azure_prices(), VmUses({}, hours)
    clouds = {EASTUS.cloud: CloudDisks(prices, AzureDiskTypes(prices, uses), uses)}
    return DiskLoads(clouds, known, WINDOW).load(vm)


class DiskLoadsTest(unittest.TestCase):
    """DiskLoads."""

    def test_the_busiest_hour_of_the_disks_together(self) -> None:
        """Together 100 + 250 = 350 IOPS and 30 MB/s, then 340 and 45. Uncached 250 and 40, cached 300 and 10."""
        every, plain, cached = Load(350, 45, 0, 0), Load(250, 40, 0, 0), Load(300, 10, 0, 0)
        self.assertEqual(load_of(), DiskLoad(every, plain, cached))

    def test_a_vm_without_disks_did_nothing_with_them(self) -> None:
        """And one whose disks are all cached, nothing with the others."""
        self.assertEqual(load_of(machine(disks=())), DiskLoad(QUIET, QUIET, QUIET))
        found = load_of(machine(disks=(OS,)))
        assert found is not None
        self.assertEqual(found.plain, QUIET)

    def test_each_disk_is_asked_for_at_its_place(self) -> None:
        """By its id and LUN, on its VM, over the window."""
        prices, uses = azure_prices(), VmUses({}, HOURS)
        clouds = {EASTUS.cloud: CloudDisks(prices, AzureDiskTypes(prices, uses), uses)}
        DiskLoads(clouds, KNOWN, WINDOW).load(BOTH)
        asked = [("/disks/os", BOTH.key, OS_DISK, WINDOW), ("/disks/DATA", BOTH.key, 3, WINDOW)]
        self.assertEqual(uses.disks_asked, asked)

    def test_a_disk_whose_activity_is_not_known_leaves_the_vms_unknown(self) -> None:
        """It isn't measured, or has no hours."""
        cases: List[Union[Hourly, AssessmentError]] = [NotMeasured("moved"), {}]
        for found in cases:
            with self.subTest(found):
                self.assertIsNone(load_of(hours={"os": OS_HOURS, "DATA": found}))

    def test_metrics_that_cannot_be_read_say_why(self) -> None:
        """Which the row names."""
        with self.assertRaisesRegex(CommandFailed, "^no metrics$"):
            load_of(hours={"os": OS_HOURS, "DATA": CommandFailed("no metrics")})

    def test_a_disk_that_came_to_the_vm_in_the_window(self) -> None:
        """What it did before isn't in the VM's hours. A scale set's VM comes with disks of its own."""
        for name in ("data", "Data"):
            self.assertIsNone(load_of(known=(KNOWN[0], disk(name, P10, EASTUS, new=True))))
        known = (KNOWN[0], disk("data", P10, EASTUS, new=True))
        self.assertIsNotNone(load_of(machine(disks=(OS, DATA), group="/sets/one"), known=known))

    def test_a_cached_disk_that_did_more_than_it_can_alone(self) -> None:
        """A P10 does 500 IOPS and bursts to 3,500, and to 170 MB/s: what the cache of another VM adds isn't known."""
        for busy, relies in (
            (Load(3500, 1e6, 0, 0), False),
            (Load(3501, 1e6, 0, 0), True),
            (Load(10, 170e6, 0, 0), False),
            (Load(10, 171e6, 0, 0), True),
        ):
            found = load_of(hours={"os": {"10:00": busy}, "DATA": DATA_HOURS})
            assert found is not None
            with self.subTest(busy):
                self.assertIs(found.cached is UNKNOWN, relies)

    def test_a_cached_disk_is_found_however_its_id_is_written(self) -> None:
        """The VM's record writes it in capitals, and the disk's own does not."""
        vm = machine(disks=(MachineDisk("/disks/OS", OS_DISK, cached=True),))
        found = load_of(vm, {"OS": OS_HOURS})
        assert found is not None
        self.assertEqual(found.cached, Load(300, 10, 0, 0))

    def test_a_standard_hdd_bursts_no_higher_than_it_says(self) -> None:
        """500 IOPS and 60 MB/s are its own."""
        hdd = disk("os", spec("Standard_LRS", 128, "S10", 500, 60), EASTUS)
        for iops, relies in ((500, False), (501, True)):
            found = load_of(hours={"os": {"10:00": Load(iops, 1e6, 0, 0)}, "DATA": DATA_HOURS}, known=(hdd,))
            assert found is not None
            with self.subTest(iops):
                self.assertIs(found.cached is UNKNOWN, relies)

    def test_a_cached_disk_that_nothing_says_the_speed_of(self) -> None:
        """It isn't among the account's disks, or its type has no price; an uncached one needs neither."""
        odd = disk("os", spec("Odd_LRS", 128), EASTUS)
        for known in ((), (odd,)):
            found = load_of(known=known)
            assert found is not None
            with self.subTest(len(known)):
                self.assertIs(found.cached, UNKNOWN)
        uncached = load_of(machine(disks=(DATA,)), known=())
        assert uncached is not None
        self.assertEqual(uncached.cached, QUIET)
