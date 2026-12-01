"""Azure's disk types: how fast each can be, what a disk may become, what it costs more, and what the change asks."""

import unittest
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from tests.unit.account import EASTUS, TO_V2, VM, Uses, azure_prices, disk, spec
from zoorik.account.azure_disk_types import AzureDiskTypes
from zoorik.account.disk_types import Offer, Speed
from zoorik.account.model import AccountDisk, DiskTrait
from zoorik.cloud.cli import Window
from zoorik.cloud.premium_v2 import PREMIUM_V2
from zoorik.metrics.model import OS_DISK, Average, MetricKey
from zoorik.pricing.disks import DiskSpec

TYPES = AzureDiskTypes(azure_prices(), Uses({}))
P10 = spec("Premium_LRS", 128)
P30 = spec("Premium_LRS", 1024, "P30")
E10 = spec("StandardSSD_LRS", 128)
V2 = spec(PREMIUM_V2, 1024, "", 5000, 200)
ULTRA = spec("UltraSSD_LRS", 1024, "", 5000, 300)
AVERAGE = Average(3.0, 200_000.0)
WINDOW = Window(datetime(2026, 11, 17, tzinfo=timezone.utc), datetime(2026, 12, 1, tzinfo=timezone.utc))
SHARED = TO_V2 | {DiskTrait.SHARED}


def data(priced_as: DiskSpec, *more: DiskTrait, cached: bool = False, claim: str = "") -> AccountDisk:
    """Make a data disk that has all a disk may become a Premium SSD v2 with, and more."""
    return disk("data", priced_as, EASTUS, has=TO_V2 | frozenset(more), cached=cached, claim=claim)


def offers(found: AccountDisk, iops: int = 0, mbps: int = 0) -> List[Offer]:
    """Give what a disk that must do that many IOPS and MB/s may become."""
    return TYPES.offers(found, Speed(iops, mbps))


def changes(found: AccountDisk, iops: int = 0, mbps: int = 0) -> List[str]:
    """Give what changes in each of a disk's offers."""
    return [offer.change for offer in offers(found, iops, mbps)]


class MostTest(unittest.TestCase):
    """AzureDiskTypes.most."""

    def test_a_disk_can_do_what_its_type_gives_it_and_its_bursts(self) -> None:
        """A Premium SSD its tier's figures, and 3,500 IOPS and 170 MB/s up to 512 GiB.

        On demand, where that is on, 30,000 and 1,000. A Standard SSD bursts to 600 and 150 up to 512 GiB and to 1,000
        and 250 up to 1,024. A Premium SSD v2 and an Ultra Disk do what they are set to.
        """
        cases: Tuple[Tuple[DiskSpec, Tuple[int, int]], ...] = (
            (P10, (3500, 170)),
            (spec("Premium_LRS", 512), (3500, 170)),
            (spec("Premium_LRS", 513), (5000, 200)),
            (spec("Premium_LRS", 1025), (7500, 250)),
            (spec("Premium_LRS", 32767), (20000, 900)),
            (spec("Premium_ZRS", 128), (3500, 170)),
            # On a higher tier, and with performance plus.
            (spec("Premium_LRS", 128, "P30"), (5000, 200)),
            (spec("Premium_LRS", 1024, "P30", 8000, 300), (8000, 300)),
            (E10, (600, 150)),
            (spec("StandardSSD_LRS", 512), (600, 150)),
            (spec("StandardSSD_LRS", 513), (1000, 250)),
            (spec("StandardSSD_LRS", 1024), (1000, 250)),
            (spec("StandardSSD_ZRS", 1025), (500, 100)),
            (spec("StandardSSD_LRS", 4096), (500, 100)),
            (spec("StandardSSD_LRS", 4097), (2000, 400)),
            (spec("StandardSSD_LRS", 8193), (4000, 600)),
            (spec("StandardSSD_LRS", 32767), (6000, 750)),
            (V2, (5000, 200)),
            (ULTRA, (5000, 300)),
        )
        for found, most in cases:
            with self.subTest(sku=found.sku, size=found.size_gb, tier=found.tier):
                self.assertEqual(TYPES.most(disk("data", found, EASTUS)), Speed(*most))

    def test_bursting_on_demand_is_more_and_a_shared_disk_has_no_bursts(self) -> None:
        """30,000 IOPS and 1,000 MB/s; a shared P10 does its 500 and 100."""
        bursting = disk("data", P30, EASTUS, has=frozenset({DiskTrait.BURSTING}))
        shared = disk("data", P10, EASTUS, has=frozenset({DiskTrait.SHARED}))
        self.assertEqual((TYPES.most(bursting), TYPES.most(shared)), (Speed(30000, 1000), Speed(500, 100)))

    def test_nothing_is_cheaper_than_a_standard_hdd(self) -> None:
        """So it isn't asked what it can do."""
        self.assertIsNone(TYPES.most(disk("data", spec("Standard_LRS", 128), EASTUS)))


class PremiumSsdV2Test(unittest.TestCase):
    """What becomes a Premium SSD v2."""

    def speed(self, size_gb: int, iops: int, mbps: int) -> Optional[Tuple[Optional[int], Optional[int]]]:
        """Give what the Premium SSD v2 of a Premium SSD that must do that much is set to; None for no such offer."""
        found = offers(data(spec("Premium_LRS", size_gb)), iops, mbps)
        return (found[0].spec.iops, found[0].spec.mbps) if found else None

    def test_it_has_the_fewest_iops_and_mbps_that_do_what_is_needed(self) -> None:
        """At least 3,000 and 125, which its price holds; 2,000 MB/s take 8,000 IOPS, a quarter of a MB/s each."""
        cases = (
            ((128, 260, 52), (3000, 125)),
            ((128, 3500, 170), (3500, 170)),
            ((128, 3001, 751), (3004, 751)),
            ((128, 100, 2000), (8000, 2000)),
        )
        for need, speed in cases:
            with self.subTest(need=need):
                self.assertEqual(self.speed(*need), speed)

    def test_a_disk_that_needs_more_than_it_can_be_set_to_stays(self) -> None:
        """500 IOPS for each GiB, though 3,000 for any size; 80,000; and 2,000 MB/s."""
        self.assertEqual(self.speed(8, 4000, 10), (4000, 125))
        self.assertIsNone(self.speed(8, 4001, 10))
        self.assertEqual(self.speed(4, 3000, 10), (3000, 125))
        self.assertIsNone(self.speed(4, 3001, 10))
        self.assertEqual(self.speed(1024, 80000, 10), (80000, 125))
        self.assertIsNone(self.speed(1024, 80001, 10))
        self.assertIsNone(self.speed(1024, 10, 2001))

    def test_the_offer_is_the_disk_of_the_same_size(self) -> None:
        """Its type, its settings, and what changes."""
        (found,) = offers(data(P30), 2340, 78)
        change = "P30 to Premium SSD v2, 3,000 IOPS, 125 MB/s"
        self.assertEqual(found, Offer("Premium SSD v2", spec(PREMIUM_V2, 1024, "", 3000, 125), change, cached=False))

    def test_a_standard_ssd_is_named_by_its_sizes_tier(self) -> None:
        """40 GiB is an E6, and a Premium SSD v2 of 40 GiB costs less."""
        found = changes(data(spec("StandardSSD_LRS", 40)), 600, 150)
        self.assertEqual(found, ["E6 to Premium SSD v2, 3,000 IOPS, 150 MB/s"])

    def test_azure_refuses_a_disk_that_lacks_one_of_what_it_asks(self) -> None:
        """Data, 512-byte sectors, no gallery image, no ADE, one encryption, and a VM where v2 disks are offered."""
        for lacks in TO_V2:
            with self.subTest(lacks=lacks.value):
                self.assertEqual(offers(disk("data", P10, EASTUS, has=TO_V2 - {lacks})), [])
        self.assertEqual(len(offers(disk("data", P10, EASTUS, has=TO_V2))), 1)

    def test_a_zone_redundant_disk_stays(self) -> None:
        """Premium SSD v2 is locally redundant only."""
        self.assertEqual(offers(data(spec("Premium_ZRS", 128))), [])

    def test_the_change_says_what_it_asks_for(self) -> None:
        """What it can't have is turned off first; a cluster's volume is made anew from a snapshot."""
        to = "P30 to Premium SSD v2, 3,000 IOPS, 125 MB/s"
        self.assertEqual(changes(data(P30, cached=True)), [f"{to}, with host caching off"])
        self.assertEqual(changes(data(P30, DiskTrait.BURSTING)), [f"{to}, with bursting off"])
        both = data(P30, DiskTrait.BURSTING, cached=True)
        self.assertEqual(changes(both), [f"{to}, with host caching off, with bursting off"])
        fast = data(P30, DiskTrait.BURSTING, DiskTrait.ACCELERATED)
        self.assertEqual(changes(fast), [f"{to}, with Write Accelerator off, with bursting off"])
        volume = data(P30, DiskTrait.BURSTING, cached=True, claim="shop/data-db-0")
        self.assertEqual(changes(volume), [f"{to}, through a snapshot"])

    def test_a_shared_disk_pays_for_the_vms_that_only_read_it_too(self) -> None:
        """A P10's 500 IOPS and 100 MB/s take the 3,000 and 125 that a v2's price holds, and 500 and 100 read-only."""
        (found,) = offers(data(P10, DiskTrait.SHARED), 500, 100)
        change = "P10 to Premium SSD v2, 3,000 IOPS, 125 MB/s, and 500 IOPS, 100 MB/s read-only, detached from its VMs"
        self.assertEqual(found, Offer("Premium SSD v2", spec(PREMIUM_V2, 128, "", 3500, 225), change, cached=False))

    def test_one_with_more_than_it_needs_is_set_to_less(self) -> None:
        """Whatever it has: it stays the type it is."""
        (found,) = offers(disk("data", V2, EASTUS), 3600, 90)
        change = "Premium SSD v2, 5,000 IOPS, 200 MB/s to 3,600 IOPS, 125 MB/s"
        self.assertEqual(found, Offer("Premium SSD v2", spec(PREMIUM_V2, 1024, "", 3600, 125), change))
        self.assertEqual(offers(disk("data", V2, EASTUS), 5000, 2001), [])


class TiersTest(unittest.TestCase):
    """A Premium SSD on a higher performance tier than its size's."""

    def test_it_goes_down_to_any_lower_tier_that_does_what_is_needed(self) -> None:
        """128 GiB on P30: P10 does 500 IOPS and 100 MB/s, P15 1,100 and 125, P20 2,300 and 150."""
        found = disk("os", spec("Premium_LRS", 128, "P30"), EASTUS)
        self.assertEqual(changes(found, 500, 100), ["P30 to P10", "P30 to P15", "P30 to P20"])
        self.assertEqual(changes(found, 501, 100), ["P30 to P15", "P30 to P20"])
        self.assertEqual(changes(found, 500, 126), ["P30 to P20"])
        self.assertEqual(changes(found, 2301, 100), [])

    def test_the_lower_tier_is_what_it_is_priced_at(self) -> None:
        """The same disk, with its own size's tier set on it; the change needs no step of its own."""
        (found,) = offers(disk("os", spec("Premium_ZRS", 128, "P15"), EASTUS), 260, 52)
        self.assertEqual(found, Offer("P10", spec("Premium_ZRS", 128, "P10"), "P15 to P10"))

    def test_one_on_its_sizes_tier_stays(self) -> None:
        """A tier below its size's can't be set, and the bursts of a lower one don't last."""
        self.assertEqual(offers(disk("os", spec("Premium_LRS", 1024, "P30"), EASTUS)), [])
        self.assertEqual(changes(disk("os", spec("Premium_LRS", 128, "P15"), EASTUS), 3500, 170), [])

    def test_a_shared_one_goes_down_with_its_vms_stopped(self) -> None:
        """P50's 7,500 IOPS and 250 MB/s are P40's too."""
        found = disk("data", spec("Premium_LRS", 2048, "P50"), EASTUS, has=frozenset({DiskTrait.SHARED}))
        self.assertEqual(changes(found, 7500, 250), ["P50 to P40, with its VMs stopped"])


class UltraDiskTest(unittest.TestCase):
    """What an Ultra Disk may become."""

    def test_it_is_set_to_the_least_that_azure_allows_and_that_does_what_is_needed(self) -> None:
        """At least 1 IOPS for each GiB, and 100; a MB/s takes 4 IOPS; and 1,024 IOPS take 4.19 MB/s, so 5."""
        quiet = offers(disk("data", ULTRA, EASTUS))[0]
        change = "Ultra Disk, 5,000 IOPS, 300 MB/s to 1,024 IOPS, 5 MB/s"
        self.assertEqual(quiet, Offer("Ultra Disk", spec("UltraSSD_LRS", 1024, "", 1024, 5), change))
        small = disk("data", spec("UltraSSD_LRS", 8, "", 2400, 300), EASTUS)
        settings = [(each.spec.iops, each.spec.mbps) for each in (offers(small)[0], offers(small, 150, 60)[0])]
        self.assertEqual(settings, [(100, 1), (240, 60)])
        self.assertEqual(offers(disk("data", ULTRA, EASTUS), 5000, 300)[0].spec, ULTRA)

    def test_it_becomes_a_premium_ssd_v2_through_a_snapshot(self) -> None:
        """Its sectors may be of either size, and the disk's caching and bursts have no part in it."""
        found = offers(disk("data", ULTRA, EASTUS, has=TO_V2 - {DiskTrait.SECTORS_512}), 3900, 130)
        change = "Ultra Disk to Premium SSD v2, 3,900 IOPS, 130 MB/s, through a snapshot"
        self.assertEqual(
            found[1:], [Offer("Premium SSD v2", spec(PREMIUM_V2, 1024, "", 3900, 130), change, cached=False)]
        )

    def test_one_that_lacks_what_azure_asks_or_is_shared_becomes_none(self) -> None:
        """What the VMs that only read a shared one can do isn't read."""
        for has in (TO_V2 - {DiskTrait.NO_ADE}, SHARED):
            with self.subTest(shared=DiskTrait.SHARED in has):
                self.assertEqual(len(offers(disk("data", ULTRA, EASTUS, has=has))), 1)


class StandardSsdTest(unittest.TestCase):
    """The Standard SSD that a Premium SSD may become."""

    def slower(self, found: AccountDisk, iops: int, mbps: int, average: Optional[Average] = AVERAGE) -> List[Offer]:
        """Give what a disk at LUN 0 that must do that much may become, when its average second is as given."""
        uses = Uses({}, {} if average is None else {found.lun: average})
        return AzureDiskTypes(azure_prices(), uses).slower(found, Speed(iops, mbps), WINDOW)

    def test_its_operations_are_charged_for(self) -> None:
        """3 operations and 200,000 bytes a second are at most 3 + 200,000 / 262,144 = 3.762939453125 operations.

        x 2,628,000 seconds = 9,889,004.8828 a month, at $0.002 for 10,000: $1.9778009766.
        """
        (found,) = self.slower(disk("os", P10, EASTUS, lun=OS_DISK), 260, 52)
        self.assertEqual((found.name, found.change), ("Standard SSD", "P10 to Standard SSD E10"))
        self.assertEqual(found.spec, spec("StandardSSD_LRS", 128))
        self.assertAlmostEqual(found.charges, 1.9778009766, places=9)

    def test_a_zone_redundant_disk_stays_so(self) -> None:
        """Its operations cost $0.003 for 10,000: $2.9667014648."""
        (found,) = self.slower(disk("data", spec("Premium_ZRS", 128), EASTUS), 260, 52)
        self.assertEqual((found.name, found.change), ("Standard SSD ZRS", "P10 to Standard SSD ZRS E10"))
        self.assertEqual(found.spec, spec("StandardSSD_ZRS", 128))
        self.assertAlmostEqual(found.charges, 2.9667014648, places=9)

    def test_it_must_do_what_is_needed_without_bursts(self) -> None:
        """500 IOPS and 100 MB/s up to 4,096 GiB, and 2,000 and 400 at 8,192."""
        cases = ((128, 500, 100, 1), (128, 501, 100, 0), (128, 500, 101, 0), (4097, 2000, 400, 1), (4096, 501, 1, 0))
        for size_gb, iops, mbps, offered in cases:
            with self.subTest(size=size_gb, iops=iops, mbps=mbps):
                found = self.slower(disk("data", spec("Premium_LRS", size_gb), EASTUS), iops, mbps)
                self.assertEqual(len(found), offered)

    def test_only_a_premium_ssd_becomes_one(self) -> None:
        """A Standard SSD is one; a Premium SSD v2 and an Ultra Disk answer sooner."""
        for found in (E10, V2, ULTRA):
            with self.subTest(found.sku):
                self.assertEqual(self.slower(disk("data", found, EASTUS), 1, 1), [])

    def test_one_with_write_accelerator_stays(self) -> None:
        """No Standard SSD has it, and it answers sooner."""
        self.assertEqual(self.slower(data(P10, DiskTrait.ACCELERATED), 1, 1), [])

    def test_a_disk_whose_operations_are_not_known_stays(self) -> None:
        """Its VM isn't known, or its VM's metrics have no average of it."""
        self.assertEqual(self.slower(disk("data", P10, EASTUS, vm=None), 1, 1), [])
        self.assertEqual(self.slower(disk("data", P10, EASTUS), 1, 1, average=None), [])

    def test_the_average_is_its_vms_at_its_lun_in_the_window(self) -> None:
        """Another disk's average says nothing of it."""
        uses = Uses({}, {1: Average(1.0, 0.0), 4: Average(2.0, 0.0)})
        types = AzureDiskTypes(azure_prices(), uses)
        (found,) = types.slower(disk("data", P10, EASTUS, lun=4), Speed(1, 1), WINDOW)
        # 2 x 2,628,000 / 10,000 x 0.002 = 1.0512.
        self.assertAlmostEqual(found.charges, 1.0512, places=9)
        self.assertEqual(uses.machines, [(MetricKey(VM, "sub-one", "eastus"), WINDOW)])

    def test_the_change_says_what_it_asks_for(self) -> None:
        """A Standard SSD has host caching too, so it stays on; a cluster's volume is free while its app is stopped."""
        cases = (
            (data(P30, cached=True), ""),
            (data(P30, DiskTrait.BURSTING), ", with bursting off"),
            (data(P30, claim="shop/data-db-0"), ", with its app stopped"),
            (data(P30, DiskTrait.BURSTING, claim="shop/a"), ", with its app stopped, with bursting off"),
        )
        for found, step in cases:
            with self.subTest(step):
                self.assertEqual(self.slower(found, 1, 1)[0].change, f"P30 to Standard SSD E30{step}")
