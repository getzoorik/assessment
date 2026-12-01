"""Cheaper disk types: how fast each disk must stay, what it may become, what that saves, and what isn't counted."""

import io
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import AbstractSet, Any, List, Optional, Sequence, Tuple

from tests.replay.fake_cloud import CapturingConsole
from tests.unit.account import EASTUS, TO_V2, VIRGINIA, VM, EbsPrices, Uses, azure_prices, busy, disk, free, spec
from zoorik.account.aws_disk_types import AwsDiskTypes
from zoorik.account.azure_disk_types import AzureDiskTypes
from zoorik.account.cheaper_disks import CheaperDisks, CloudDisks
from zoorik.account.model import AccountDisk, DiskState, DiskTrait, Held
from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS, AZURE
from zoorik.console import Console, ConsolePart
from zoorik.errors import CommandFailed, NotMeasured, PriceNotFound
from zoorik.metrics.model import OS_DISK, Average, MetricKey
from zoorik.pricing.disks import DiskPrices, DiskSpec
from zoorik.savings import Item, Kind, Saving

END = datetime(2026, 12, 1, tzinfo=timezone.utc)
WINDOW = Window(END - timedelta(days=14), END)
P10 = spec("Premium_LRS", 128)
P30 = spec("Premium_LRS", 1024)
GP2 = spec("gp2", 500, "", 1500)
NOTHING = Uses({})
FAILED = CommandFailed("Azure Monitor gave no metrics")
CACHE = "host caching is on, and without 14 days of metrics what it answers is not known"


class NoIo2:
    """us-east-1's EBS price list, without io2."""

    def monthly(self, region: str, disk: DiskSpec) -> float:
        """Give a volume's price a month, or say that io2 has none."""
        if disk.sku == "io2":
            raise PriceNotFound(f"no io2 list price in {region}")
        return EbsPrices().monthly(region, disk)


def rows(
    disks: Sequence[AccountDisk],
    uses: Uses,
    ebs: Optional[DiskPrices] = None,
    part: Optional[ConsolePart] = None,
    elsewhere: AbstractSet[str] = frozenset(),
) -> Tuple[Saving, Saving]:
    """Give the two rows of disks, with East US's and us-east-1's prices and what each disk did.

    The disks in elsewhere, by their ids, are saved on elsewhere.
    """
    clouds = {
        AZURE: CloudDisks(azure_prices(), AzureDiskTypes(azure_prices(), uses), uses),
        AWS: CloudDisks(ebs or EbsPrices(), AwsDiskTypes(), uses),
    }
    return CheaperDisks(clouds, WINDOW, part or CapturingConsole().part("Account")).savings(disks, elsewhere)


def row(disks: Sequence[AccountDisk], uses: Uses, ebs: Optional[DiskPrices] = None) -> Saving:
    """Give the row of the types that are as good."""
    return rows(disks, uses, ebs)[0]


def measured(found: AccountDisk, iops: float, mbps: float) -> Uses:
    """Make the metrics of one disk whose busiest minute was at iops and mbps."""
    return Uses({found.name: busy(found.place, iops, mbps)})


def saved(found: AccountDisk, uses: Uses = NOTHING) -> List[Tuple[str, float]]:
    """Give what changes for one disk and what that saves; without uses, it has no metrics."""
    return [(item.change, item.dollars) for item in row([found], uses).items]


def data(name: str, priced_as: DiskSpec, **changes: Any) -> AccountDisk:
    """Make an Azure data disk that Azure lets become a Premium SSD v2."""
    return disk(name, priced_as, EASTUS, **{"has": TO_V2, **changes})


class MeasuredTest(unittest.TestCase):
    """Disks with 14 days of metrics: each must go on doing its busiest minute x 1.3."""

    def test_a_premium_ssd_becomes_a_v2(self) -> None:
        """1,800 x 1.3 = 2,340 IOPS and 60 x 1.3 = 78 MB/s: a v2 of 1,024 GiB has them in its price.

        1,024 x 0.00011 x 730 = 82.2272, $82.23, and the P30 is $135.17: $52.94.
        """
        found = data("db", P30)
        self.assertEqual(
            saved(found, measured(found, 1800, 60)), [("P30 to Premium SSD v2, 3,000 IOPS, 125 MB/s", 52.94)]
        )

    def test_what_is_needed_above_what_the_price_holds_is_paid_for(self) -> None:
        """4,000 x 1.3 = 5,200 IOPS, and 5,000 is all a P30 can do; 110 x 1.3 = 143 MB/s.

        82.2272 + 2,000 x 0.000007 x 730 + 18 x 0.000055 x 730 = 82.2272 + 10.22 + 0.7227 = 93.1699, $93.17: $42.00.
        """
        found = data("db", P30)
        self.assertEqual(
            saved(found, measured(found, 4000, 110)), [("P30 to Premium SSD v2, 5,000 IOPS, 143 MB/s", 42.0)]
        )

    def test_part_of_an_iops_takes_a_whole_one(self) -> None:
        """2,308 x 1.3 = 3,000.4 IOPS, so 3,001: 82.2272 + 0.00511 = 82.23231, $82.23. 100.1 x 1.3 = 130.13 MB/s: 131.

        6 x 0.000055 x 730 = 0.2409: 82.47321, $82.47: $52.70. 3,000 and 130 would be 82.2272 + 0.20075, $82.43.
        """
        found = data("db", P30)
        self.assertEqual(
            saved(found, measured(found, 2308, 100.1)), [("P30 to Premium SSD v2, 3,001 IOPS, 131 MB/s", 52.70)]
        )

    def test_a_disk_goes_back_to_its_sizes_tier(self) -> None:
        """200 x 1.3 = 260 IOPS and 40 x 1.3 = 52 MB/s, which P10 does: 135.17 - 19.71 = $115.46."""
        found = disk("os", spec("Premium_LRS", 128, "P30"), EASTUS, lun=OS_DISK, cached=True)
        self.assertEqual(saved(found, measured(found, 200, 40)), [("P30 to P10", 115.46)])

    def test_the_cheapest_change_counts(self) -> None:
        """A v2 of 128 GiB is 128 x 0.00011 x 730 = 10.2784, $10.28, and P10 $19.71: 135.17 - 10.28 = $124.89."""
        found = data("db", spec("Premium_LRS", 128, "P30"))
        self.assertEqual(
            saved(found, measured(found, 200, 40)), [("P30 to Premium SSD v2, 3,000 IOPS, 125 MB/s", 124.89)]
        )

    def test_gp2_becomes_gp3(self) -> None:
        """500 x 0.10 = $50.00. 900 x 1.3 = 1,170 IOPS and 70 x 1.3 = 91 MiB/s: 500 x 0.08 = $40.00, so $10.00.

        100 MiB/s x 1.3 = 130: 5 x 0.04 = $0.20 more, so $9.80.
        """
        found = disk("root", GP2, VIRGINIA, lun=OS_DISK)
        self.assertEqual(saved(found, measured(found, 900, 70)), [("gp2 to gp3, 3,000 IOPS, 125 MB/s", 10.0)])
        self.assertEqual(saved(found, measured(found, 900, 100)), [("gp2 to gp3, 3,000 IOPS, 130 MB/s", 9.8)])

    def test_gp3_and_io1_are_set_to_less(self) -> None:
        """100 GiB of gp3 at 6,000 IOPS and 250 MiB/s: 8 + 15 + 5 = $28. 2,000 x 1.3 = 2,600 and 78: $8, so $20.00.

        200 GiB of io1 at 8,000: 25 + 520 = $545. 5,000 x 1.3 = 6,500: 25 + 422.50 = $447.50, so $97.50.
        """
        gp3 = disk("logs", spec("gp3", 100, "", 6000, 250), VIRGINIA)
        change = "gp3, 6,000 IOPS, 250 MB/s to 3,000 IOPS, 125 MB/s"
        self.assertEqual(saved(gp3, measured(gp3, 2000, 60)), [(change, 20.0)])
        io1 = disk("db", spec("io1", 200, "", 8000), VIRGINIA)
        self.assertEqual(saved(io1, measured(io1, 5000, 90)), [("io1, 8,000 IOPS to 6,500 IOPS", 97.5)])

    def test_st1_becomes_sc1(self) -> None:
        """2,048 x (0.045 - 0.015) = $61.44: 15 x 1.3 = 19.5 IOPS and MiB/s, and 2 TiB of sc1 have 24."""
        found = disk("archive", spec("st1", 2048), VIRGINIA, has=frozenset({DiskTrait.DATA}))
        self.assertEqual(saved(found, measured(found, 15, 15)), [("st1 to sc1", 61.44)])

    def test_ultra_becomes_a_v2(self) -> None:
        """100 GiB at 5,000 IOPS and 300 MB/s: (0.0164 + 0.34 + 0.1437) x 730 = 365.073, $365.07.

        1,000 x 1.3 = 1,300 and 65: as Ultra (0.0164 + 0.0884 + 0.031135) x 730 = 99.23; as v2 100 x 0.0803 = $8.03.
        """
        found = data("db", spec("UltraSSD_LRS", 100, "", 5000, 300))
        change = "Ultra Disk to Premium SSD v2, 3,000 IOPS, 125 MB/s, through a snapshot"
        self.assertEqual(saved(found, measured(found, 1000, 50)), [(change, 357.04)])
        stays = data("db", spec("UltraSSD_LRS", 100, "", 5000, 300), has=frozenset())
        change = "Ultra Disk, 5,000 IOPS, 300 MB/s to 1,300 IOPS, 65 MB/s"
        self.assertEqual(saved(stays, measured(stays, 1000, 50)), [(change, 265.84)])

    def test_a_change_that_saves_nothing_does_not_count(self) -> None:
        """A P10 ZRS has no cheaper type; 100 GiB of gp3 with what its price holds is at its least.

        An E10 is $9.60, and 128 GiB of v2 $10.28.
        """
        for found in (
            data("a", spec("Premium_ZRS", 128)),
            disk("b", spec("gp3", 100, "", 3000, 125), VIRGINIA),
            data("c", spec("StandardSSD_LRS", 128)),
        ):
            with self.subTest(found.name):
                result = row([found], measured(found, 1, 1))
                self.assertEqual((result.items, result.unread), ((), ()))

    def test_a_cached_disk_must_do_what_its_host_answers_too(self) -> None:
        """9,000 x 1.3 = 11,700 IOPS are more than a P10 can do, so its cache answers them.

        A v2 with 11,700 is 10.2784 + 8,700 x 0.000007 x 730 = 54.7354: more than $19.71. A disk with no cache need do
        no more than 3,500: 10.2784 + 2.555 = 12.8334, $12.83: $6.88. Nor more than 170 MB/s when it did 200: 10.2784 +
        45 x 0.000055 x 730 = 12.08515, $12.09: $7.62.
        """
        cached = data("db", P10, cached=True)
        self.assertEqual(saved(cached, measured(cached, 9000, 10)), [])
        plain = data("db", P10)
        self.assertEqual(
            saved(plain, measured(plain, 9000, 10)), [("P10 to Premium SSD v2, 3,500 IOPS, 125 MB/s", 6.88)]
        )
        self.assertEqual(
            saved(plain, measured(plain, 10, 200)), [("P10 to Premium SSD v2, 3,000 IOPS, 170 MB/s", 7.62)]
        )

    def test_a_cached_disk_that_is_measured_counts(self) -> None:
        """1,800 and 60 count the reads its host answered: the P30 saves its $52.94, with the caching off."""
        found = data("db", P30, cached=True)
        change = "P30 to Premium SSD v2, 3,000 IOPS, 125 MB/s, with host caching off"
        self.assertEqual(saved(found, measured(found, 1800, 60)), [(change, 52.94)])

    def test_a_cached_disks_vm_must_do_what_its_host_answers_too(self) -> None:
        """4,923 x 1.3 = 6,399.9 IOPS, and the VM does 6,400 without its cache; 111 x 1.3 = 144.3 MB/s, and it does 145.

        82.2272 + 3,400 x 0.000007 x 730 = 99.6012, $99.60: $35.57. 82.2272 + 20 x 0.000055 x 730 = 83.0302, $83.03:
        $52.14. 4,924 x 1.3 = 6,401.2 and 112 x 1.3 = 145.6 are more than it does. A disk with no cache asks that of its
        VM today: 5,000 IOPS and 145.6, so 146 MB/s, are 82.2272 + 10.22 + 0.84315 = 93.29035, $93.29: $41.88.
        """
        found = data("db", P30, cached=True)
        change = "P30 to Premium SSD v2, 6,400 IOPS, 125 MB/s, with host caching off"
        self.assertEqual(saved(found, measured(found, 4923, 10)), [(change, 35.57)])
        change = "P30 to Premium SSD v2, 3,000 IOPS, 145 MB/s, with host caching off"
        self.assertEqual(saved(found, measured(found, 10, 111)), [(change, 52.14)])
        self.assertEqual(saved(found, measured(found, 4924, 10)), [])
        self.assertEqual(saved(found, measured(found, 10, 112)), [])
        plain = data("db", P30)
        change = "P30 to Premium SSD v2, 5,000 IOPS, 146 MB/s"
        self.assertEqual(saved(plain, measured(plain, 4924, 112)), [(change, 41.88)])

    def test_a_vms_disks_count_together_for_one_that_is_cached(self) -> None:
        """Each needs 3,900 IOPS, and the VM does 6,400 without its cache; on VMs of their own both have room.

        82.2272 + 900 x 0.000007 x 730 = 86.8262, $86.83: $48.34.
        """
        uses = Uses({"a": busy(EASTUS, 3000, 10), "b": busy(EASTUS, 3000, 10)})
        one, other = data("a", P30, cached=True), data("b", P30, cached=True)
        self.assertEqual(row([one, other], uses).items, ())
        apart = replace(other, vm=MetricKey("/vms/vm-two", "sub-one", "eastus"))
        self.assertEqual([item.dollars for item in row([one, apart], uses).items], [48.34, 48.34])
        # The one that isn't cached asks for its own today, so it may change; the other may not.
        plain = replace(other, cached=False)
        self.assertEqual([item.name for item in row([one, plain], uses).items], ["b"])

    def test_a_cached_disks_vm_must_do_what_its_other_disks_need_too(self) -> None:
        """Those of a pool, of a cluster's machine and hard disks, which are in no row: 3,900 and 3,900 are over 6,400.

        3,000 x 1.3 = 3,900 IOPS of the cached one leave 2,500: 1,923 x 1.3 = 2,499.9 fits and 1,924 x 1.3 = 2,501.2
        does not. 82.2272 + 900 x 0.000007 x 730 = 86.8262, $86.83: $48.34. A hard disk without metrics may do its 500,
        and a P10 its 3,500.
        """
        cached = data("a", P30, cached=True)
        for other in (
            data("pool", P30),
            data("os", P30, held=Held.MACHINE),
            data("hdd", spec("Standard_LRS", 128, "", 3000, 60)),
        ):
            for iops, count in ((1923, 1), (1924, 0)):
                with self.subTest(other.name, iops=iops):
                    uses = Uses({"a": busy(EASTUS, 3000, 10), other.name: busy(EASTUS, iops, 10)})
                    found = rows([cached, other], uses, elsewhere={"/disks/pool"})[0]
                    self.assertEqual([(item.name, item.dollars) for item in found.items], [("a", 48.34)][:count])
        cached = data("a", P30, cached=True, vm_mbps=1000)
        hdd = data("hdd", spec("Standard_LRS", 128, "", 500, 60))
        os_disk = data("os", P10, held=Held.SCALE_SET)
        # 4,538 x 1.3 = 5,899.4, and with 500 that is 6,400; 4,539 x 1.3 = 5,900.7.
        # 2,230 x 1.3 = 2,899, and with 3,500 that is 6,399; 2,231 x 1.3 = 2,900.3.
        for other, most in ((hdd, 4538), (os_disk, 2230)):
            for iops, count in ((most, 1), (most + 1, 0)):
                with self.subTest(other.name, iops=iops):
                    for uses in (measured(cached, iops, 10), Uses({"a": busy(EASTUS, iops, 10), other.name: FAILED})):
                        self.assertEqual(len(row([cached, other], uses).items), count)
                        self.assertEqual(row([cached, other], uses).unread, ())

    def test_what_other_disks_do_is_read_only_beside_a_cached_one_that_is_measured(self) -> None:
        """Nothing else goes by it."""
        held = data("os", P10, lun=OS_DISK, held=Held.MACHINE)
        for found, asked in (
            (data("a", P30, cached=True), ["/disks/a", "/disks/os"]),
            (data("a", P30), ["/disks/a"]),
            (data("a", P30, cached=True, new=True), []),
            (data("a", P30, cached=True, vm=MetricKey("/vms/vm-two", "sub-one", "eastus")), ["/disks/a"]),
        ):
            uses = Uses({"a": busy(EASTUS, 100, 10)})
            row([found, held], uses)
            self.assertEqual([disk for disk, _, _, _ in uses.asked], asked)

    def test_a_cached_disk_may_take_a_lower_tier_whatever_its_vm_does(self) -> None:
        """Its host goes on caching it: 200 x 1.3 = 260 IOPS are in a P10."""
        found = disk("os", spec("Premium_LRS", 128, "P30"), EASTUS, lun=OS_DISK, cached=True, vm_iops=0, vm_mbps=0)
        self.assertEqual(saved(found, measured(found, 200, 40)), [("P30 to P10", 115.46)])

    def test_each_disk_is_asked_for_the_window_by_its_vm_and_lun(self) -> None:
        """Once, if it may have a cheaper type and has been on its VM for all of the window."""
        uses = Uses({})
        disks = [
            data("a", P10, lun=3),
            data("moved", P10, new=True),
            data("unknown", P10, vm=None),
            data("hdd", spec("Standard_LRS", 128)),
            free("free", P10, EASTUS),
        ]
        row(disks, uses)
        self.assertEqual(uses.asked, [("/disks/a", MetricKey(VM, "sub-one", "eastus"), 3, WINDOW)])


class NotMeasuredTest(unittest.TestCase):
    """Disks without 14 days of metrics: each must go on doing all that its type can do."""

    def test_a_disk_must_do_its_bursts_too(self) -> None:
        """A P10 does 3,500 IOPS and 170 MB/s: a v2 with them is 10.2784 + 2.555 + 45 x 0.000055 x 730 = 14.64015.

        19.71 - 14.64 = $5.07. 500 GiB of gp2 does 3,000 and 250: 40 + 125 x 0.04 = $45.00, so $5.00.
        """
        change = ("P10 to Premium SSD v2, 3,500 IOPS, 170 MB/s", 5.07)
        for found in (
            data("new", P10, new=True),
            data("unknown", P10, vm=None),
            data("quiet", P10),
        ):
            with self.subTest(found.name):
                uses = Uses({} if found.name == "quiet" else {found.name: busy(EASTUS, 1, 1)})
                self.assertEqual(saved(found, uses), [change])
        self.assertEqual(saved(disk("root", GP2, VIRGINIA)), [("gp2 to gp3, 3,000 IOPS, 250 MB/s", 5.0)])

    def test_a_disk_whose_metrics_do_not_say_counts_that_way_too(self) -> None:
        """That is a rule of its cloud's, and no failure, so it isn't named."""
        found = disk("xen", GP2, VIRGINIA)
        result = row([found], Uses({"xen": NotMeasured("not on a Nitro instance")}))
        self.assertEqual([item.dollars for item in result.items], [5.0])
        self.assertEqual(result.unread, ())

    def test_metrics_that_cannot_be_read_are_named(self) -> None:
        """The disk counts by what its type can do; the third's type has no cheaper one, so it isn't named."""
        disks = [data("a", P10), data("b", P10), data("c", spec("Standard_LRS", 128))]
        result = row(disks, Uses({"a": FAILED, "b": FAILED, "c": FAILED}))
        self.assertEqual([(item.name, item.dollars) for item in result.items], [("a", 5.07), ("b", 5.07)])
        text = "2 attached disks not measured: Azure Monitor gave no metrics"
        self.assertEqual(result.unread, (text,))

    def test_a_cached_disk_stays_and_is_named(self) -> None:
        """Its host may answer more than it can do itself; two that would save nothing aren't named."""
        disks = [
            data("db", P10, cached=True),
            data("logs", P10, cached=True, new=True),
            data("os", P10, cached=True, has=frozenset()),
            data("hot", spec("StandardSSD_LRS", 128), cached=True),
        ]
        result = row(disks, NOTHING)
        self.assertEqual((result.items, result.unread), ((), (f"2 attached disks not counted: {CACHE}",)))


class RowTest(unittest.TestCase):
    """CheaperDisks."""

    def test_the_row(self) -> None:
        """P30 $52.94 and gp2 $10.00 of both clouds: 62.94, $63; the largest comes first."""
        uses = Uses({"db": busy(EASTUS, 1800, 60), "root": busy(VIRGINIA, 900, 70)})
        todo = (
            "Change each disk's type or speed. On Azure, deallocate the VM before a new type; a cluster's volume or "
            "an Ultra Disk gets it through a snapshot."
        )
        items = (
            Item(Kind.DISK, "db", EASTUS, "P30 to Premium SSD v2, 3,000 IOPS, 125 MB/s", 52.94),
            Item(Kind.DISK, "root", VIRGINIA, "gp2 to gp3, 3,000 IOPS, 125 MB/s", 10.0),
        )
        found = row([disk("root", GP2, VIRGINIA), data("db", P30)], uses)
        assumption = "the next 14 days are like the last 14"
        self.assertEqual(found, Saving("Cheaper disk types", assumption, todo, items))
        self.assertEqual(found.month, 63)

    def test_a_disk_that_is_not_the_customers_to_change_or_not_attached_stays(self) -> None:
        """Only one whose owner can't be told is named."""
        disks = [
            data("node", P10, held=Held.MACHINE),
            data("lake", P10, held=Held.SERVICE),
            data("unsure", P10, held=Held.UNKNOWN),
            data("export", P10, state=DiskState.BUSY),
            free("left", P10, EASTUS, has=TO_V2),
        ]
        result = row(disks, NOTHING)
        text = "1 attached disk not counted: could not tell what a cluster or another service manages"
        self.assertEqual((result.items, result.unread), ((), (text,)))

    def test_a_disk_with_no_price_is_named_and_not_measured(self) -> None:
        """Its region's list has no P20."""
        uses = Uses({})
        result = row([data("a", spec("Premium_LRS", 512))], uses)
        text = "1 attached disk not counted: no list price for P20 LRS in eastus"
        self.assertEqual((result.items, result.unread, uses.asked), ((), (text,), []))

    def test_a_change_with_no_price_is_named_and_the_others_count(self) -> None:
        """1,000 GiB of io1 at 50,000 IOPS would be cheaper as io2; with fewer IOPS it saves 10,000 x 0.065 = $650."""
        found = disk("db", spec("io1", 1000, "", 50000), VIRGINIA, has=frozenset({DiskTrait.NITRO}))
        uses = measured(found, 40000 / 1.3, 10)
        result = row([found], uses, ebs=NoIo2())
        change = "io1, 50,000 IOPS to 40,000 IOPS"
        self.assertEqual([(item.change, item.dollars) for item in result.items], [(change, 650.0)])
        self.assertEqual(result.unread, ("1 attached disk not counted as io2: no io2 list price in us-east-1",))
        # As io2: 8,000 of the 40,000 at 0.0455 instead of 0.065 save 8,000 x 0.0195 = $156 more.
        self.assertEqual(saved(found, uses), [("io1 to io2, 40,000 IOPS", 806.0)])

    def test_each_read_moves_the_status_line(self) -> None:
        """The prices and the metrics."""
        out = io.StringIO()
        rows([data("a", P10)], NOTHING, part=Console(out, terminal=True).part("Account"))
        for what in ("prices", "metrics", "types"):
            self.assertIn(f"Account 1/1 attached disk {what}", out.getvalue())


def slower(found: AccountDisk, uses: Uses) -> List[Tuple[str, float]]:
    """Give what changes in the second row for one disk, and what that saves more."""
    return [(item.change, item.dollars) for item in rows([found], uses)[1].items]


class SlowerTest(unittest.TestCase):
    """The row of the types that keep their speed 99% of the time."""

    def test_a_premium_ssd_becomes_a_standard_ssd(self) -> None:
        """An OS disk's 260 IOPS and 52 MB/s are in an E10, whose operations cost $1.9778 (3 and 0.2 MB a second).

        19.71 - 9.60 - 1.9778 = 8.1322, $8.13; no type as good as its own costs less.
        """
        found = disk("os", P10, EASTUS, lun=OS_DISK, cached=True)
        uses = Uses({"os": busy(EASTUS, 200, 40)}, {OS_DISK: Average(3.0, 200_000.0)})
        self.assertEqual(saved(found, uses), [])
        self.assertEqual(slower(found, uses), [("P10 to Standard SSD E10", 8.13)])

    def test_only_what_it_saves_more_is_in_the_row(self) -> None:
        """200 GiB of io1 at 8,000 IOPS is $545, and at 6,500 $447.50: $97.50 in the first row.

        gp3 with 6,500 is 16 + 3,500 x 0.005 = $33.50: 511.50 - 97.50 = $414.00 more.
        """
        found = disk("db", spec("io1", 200, "", 8000), VIRGINIA)
        uses = measured(found, 5000, 90)
        self.assertEqual(saved(found, uses), [("io1, 8,000 IOPS to 6,500 IOPS", 97.5)])
        self.assertEqual(slower(found, uses), [("io1 to gp3, 6,500 IOPS, 125 MB/s", 414.0)])

    def test_a_type_that_saves_no_more_than_the_first_rows_is_not_in_it(self) -> None:
        """128 GiB of v2 is $10.28, which saves $9.43; an E10 with 10 operations a second is 9.60 + 5.26 = $14.86.

        10 x 2,628,000 / 10,000 x 0.002 = 5.256. With none it is $9.60, and saves 10.11 - 9.43 = $0.68 more.
        """
        found = data("db", P10)
        uses = Uses({"db": busy(EASTUS, 100, 1)}, {0: Average(10.0, 0.0)})
        self.assertEqual(saved(found, uses), [("P10 to Premium SSD v2, 3,000 IOPS, 125 MB/s", 9.43)])
        self.assertEqual(slower(found, uses), [])
        quiet = Uses({"db": busy(EASTUS, 100, 1)}, {0: Average(0.0, 0.0)})
        self.assertEqual(slower(found, quiet), [("P10 to Standard SSD E10", 0.68)])

    def test_a_disk_without_metrics_must_do_its_bursts_which_no_standard_ssd_does(self) -> None:
        """Though its VM's average is known; io1 has no bursts: gp3 with its 8,000 IOPS and 500 MB/s is enough.

        16 + 5,000 x 0.005 + 375 x 0.04 = $56: 545 - 56 = $489.00.
        """
        os_disk = disk("os", P10, EASTUS, new=True)
        self.assertEqual(slower(os_disk, Uses({}, {0: Average(0.0, 0.0)})), [])
        io1 = disk("db", spec("io1", 200, "", 8000), VIRGINIA)
        self.assertEqual(slower(io1, NOTHING), [("io1 to gp3, 8,000 IOPS, 500 MB/s", 489.0)])

    def test_averages_that_cannot_be_read_are_named_in_its_row(self) -> None:
        """Its first row still counts it."""
        uses = Uses({"db": busy(EASTUS, 100, 1)}, CommandFailed("Azure Monitor gave no metrics"))
        first, second = rows([data("db", P10)], uses)
        text = "1 attached disk not counted with a 99% speed promise: Azure Monitor gave no metrics"
        self.assertEqual((len(first.items), first.unread, second.items, second.unread), (1, (), (), (text,)))

    def test_a_standard_ssd_with_no_price_is_named_in_its_row(self) -> None:
        """Its region's list has no E30."""
        first, second = rows([data("db", P30)], Uses({"db": busy(EASTUS, 100, 1)}, {0: Average(0.0, 0.0)}))
        text = "1 attached disk not counted as Standard SSD: no list price for E30 LRS in eastus"
        self.assertEqual((len(first.items), first.unread, second.items, second.unread), (1, (), (), (text,)))

    def test_the_row(self) -> None:
        """What it assumes, and what to do."""
        _, saving = rows([disk("db", spec("io1", 200, "", 8000), VIRGINIA)], NOTHING)
        assumption = (
            "a disk may be slower 1% of the time instead of 0.1%; on Azure a VM on its own has a 99.5% uptime promise "
            "instead of 99.9%"
        )
        todo = (
            "Change each disk to this type, also where the row above has another one for it. On Azure, deallocate the "
            "VM first."
        )
        items = (Item(Kind.DISK, "db", VIRGINIA, "io1 to gp3, 8,000 IOPS, 500 MB/s", 489.0),)
        self.assertEqual(saving, Saving("Cheaper disks with a 99% speed promise", assumption, todo, items))
        self.assertEqual(saving.month, 489)
