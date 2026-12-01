"""AWS's disk types: how fast each can be, and what a volume may become."""

import unittest
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from tests.unit.account import VIRGINIA, disk, spec
from zoorik.account.aws_disk_types import AwsDiskTypes
from zoorik.account.disk_types import Offer, Speed
from zoorik.account.model import AccountDisk, DiskTrait
from zoorik.cloud.cli import Window
from zoorik.pricing.disks import DiskSpec

TYPES = AwsDiskTypes()
NITRO = frozenset({DiskTrait.NITRO})
DATA = frozenset({DiskTrait.DATA})
WINDOW = Window(datetime(2026, 11, 17, tzinfo=timezone.utc), datetime(2026, 12, 1, tzinfo=timezone.utc))


def offers(found: AccountDisk, iops: int = 0, mbps: int = 0) -> List[Offer]:
    """Give what a volume that must do that many IOPS and MB/s may become."""
    return TYPES.offers(found, Speed(iops, mbps))


class MostTest(unittest.TestCase):
    """AwsDiskTypes.most."""

    def test_a_volume_can_do_what_its_type_gives_it_and_its_bursts(self) -> None:
        """gp2 has 3 IOPS for each GiB, 3,000 at least with its bursts and 16,000 at most, and 128 or 250 MB/s.

        io1's MB/s are a quarter of its IOPS up to 500, and a sixty-fourth of them above 32,000 IOPS; io2's are a
        quarter of them up to 4,000. A volume on hard disks is at its bursts.
        """
        cases: Tuple[Tuple[DiskSpec, Tuple[int, int]], ...] = (
            (spec("gp2", 170, "", 510), (3000, 128)),
            (spec("gp2", 171, "", 513), (3000, 250)),
            (spec("gp2", 1001, "", 3003), (3003, 250)),
            (spec("gp2", 5334, "", 16000), (16000, 250)),
            (spec("gp3", 100, "", 6000, 250), (6000, 250)),
            (spec("io1", 100, "", 1001), (1001, 251)),
            (spec("io1", 200, "", 8000), (8000, 500)),
            (spec("io1", 800, "", 32000), (32000, 500)),
            (spec("io1", 1280, "", 64000), (64000, 1000)),
            (spec("io2", 200, "", 8000), (8000, 2000)),
            (spec("io2", 200, "", 20000), (20000, 4000)),
            (spec("st1", 500), (500, 500)),
            (spec("standard", 500), (200, 90)),
        )
        for found, most in cases:
            with self.subTest(kind=found.sku, size=found.size_gb, iops=found.iops):
                self.assertEqual(TYPES.most(disk("data", found, VIRGINIA)), Speed(*most))

    def test_nothing_is_cheaper_than_sc1(self) -> None:
        """So it isn't asked what it can do; nor is a volume of a type that isn't known."""
        for kind in ("sc1", "io9"):
            self.assertIsNone(TYPES.most(disk("data", spec(kind, 500), VIRGINIA)))


class Gp3Test(unittest.TestCase):
    """What gp2 and gp3 volumes may become."""

    def test_gp2_becomes_gp3_also_where_it_is_the_root(self) -> None:
        """The same size, with the fewest IOPS and MB/s that do what is needed, 3,000 and 125 at least."""
        (found,) = offers(disk("root", spec("gp2", 500, "", 1500), VIRGINIA), 1170, 91)
        self.assertEqual(found, Offer("gp3", spec("gp3", 500, "", 3000, 125), "gp2 to gp3, 3,000 IOPS, 125 MB/s"))
        (busy,) = offers(disk("root", spec("gp2", 2000, "", 6000), VIRGINIA), 6000, 250)
        self.assertEqual(busy.spec, spec("gp3", 2000, "", 6000, 250))

    def test_gp3_is_set_to_less(self) -> None:
        """Its change says both settings."""
        (found,) = offers(disk("data", spec("gp3", 100, "", 6000, 250), VIRGINIA), 2600, 78)
        change = "gp3, 6,000 IOPS, 250 MB/s to 3,000 IOPS, 125 MB/s"
        self.assertEqual(found, Offer("gp3", spec("gp3", 100, "", 3000, 125), change))

    def test_gp3_has_limits(self) -> None:
        """500 IOPS for each GiB, though 3,000 for any size; 80,000; 2,000 MB/s; and 4 IOPS for each MB/s."""
        cases: Tuple[Tuple[int, int, int, Optional[Tuple[int, int]]], ...] = (
            (8, 4000, 10, (4000, 125)),
            (8, 4001, 10, None),
            (4, 3000, 10, (3000, 125)),
            (4, 3001, 10, None),
            (200, 80000, 10, (80000, 125)),
            (200, 80001, 10, None),
            (200, 10, 2000, (8000, 2000)),
            (200, 10, 2001, None),
            (200, 3001, 751, (3004, 751)),
        )
        for size_gb, iops, mbps, speed in cases:
            with self.subTest(size=size_gb, iops=iops, mbps=mbps):
                found = offers(disk("data", spec("gp2", size_gb), VIRGINIA), iops, mbps)
                self.assertEqual([(each.spec.iops, each.spec.mbps) for each in found], [speed] if speed else [])


class ProvisionedIopsTest(unittest.TestCase):
    """What io1 and io2 volumes may become."""

    def test_they_are_set_to_fewer_iops(self) -> None:
        """100 at least, and as many as their MB/s take."""
        io1 = disk("data", spec("io1", 200, "", 8000), VIRGINIA)
        change = "io1, 8,000 IOPS to 6,500 IOPS"
        self.assertEqual(offers(io1, 6500, 117), [Offer("io1", spec("io1", 200, "", 6500), change)])
        io2 = disk("data", spec("io2", 200, "", 8000), VIRGINIA)
        self.assertEqual(offers(io2, 10, 10), [Offer("io2", spec("io2", 200, "", 100), "io2, 8,000 IOPS to 100 IOPS")])

    def test_their_mbps_take_iops(self) -> None:
        """4 for each on io2, and on io1 up to 500; above that 64: 501 x 64 = 32,064."""
        for kind, mbps, iops in (("io1", 300, 1200), ("io1", 500, 2000), ("io1", 501, 32064), ("io2", 501, 2004)):
            with self.subTest(kind=kind, mbps=mbps):
                self.assertEqual(
                    offers(disk("data", spec(kind, 2000, "", 64000), VIRGINIA), 10, mbps)[0].spec.iops, iops
                )

    def test_io1_becomes_io2_on_a_nitro_instance_also_where_it_is_shared(self) -> None:
        """io2 costs less for the IOPS above 32,000."""
        io1 = spec("io1", 1000, "", 50000)
        for has in (NITRO, NITRO | {DiskTrait.SHARED}):
            found = offers(disk("data", io1, VIRGINIA, has=has), 50000, 782)
            self.assertEqual(found[1:], [Offer("io2", spec("io2", 1000, "", 50000), "io1 to io2, 50,000 IOPS")])
        self.assertEqual(len(offers(disk("data", io1, VIRGINIA), 50000, 782)), 1)
        self.assertEqual(len(offers(disk("data", spec("io2", 1000, "", 50000), VIRGINIA, has=NITRO))), 1)


class SlowerTest(unittest.TestCase):
    """The gp3 volume that an io1 volume may become."""

    def slower(self, priced_as: DiskSpec, *has: DiskTrait, iops: int = 6500, mbps: int = 117) -> List[Offer]:
        """Give what a volume may become that keeps its speed 99% of the time."""
        found = disk("data", priced_as, VIRGINIA, has=frozenset(has))
        return TYPES.slower(found, Speed(iops, mbps), WINDOW)

    def test_io1_becomes_gp3(self) -> None:
        """With the IOPS and MB/s it needs, and no charges besides its price."""
        offer = Offer("gp3", spec("gp3", 200, "", 6500, 125), "io1 to gp3, 6,500 IOPS, 125 MB/s")
        self.assertEqual(self.slower(spec("io1", 200, "", 8000)), [offer])

    def test_gp3_has_limits(self) -> None:
        """No more than 500 IOPS for each GiB."""
        self.assertEqual(self.slower(spec("io1", 100, "", 64000), iops=50001), [])

    def test_aws_refuses_it_for_a_shared_volume(self) -> None:
        """One on several instances may become io2, and nothing else."""
        self.assertEqual(self.slower(spec("io1", 200, "", 8000), DiskTrait.SHARED, DiskTrait.NITRO), [])

    def test_no_other_type_becomes_a_slower_one(self) -> None:
        """io2 answers sooner than gp3, and gp2 and gp3 keep their speed 99% of the time today."""
        for found in (
            spec("io2", 200, "", 8000),
            spec("gp2", 200, "", 600),
            spec("gp3", 200, "", 8000, 125),
            spec("st1", 200),
        ):
            with self.subTest(found.sku):
                self.assertEqual(self.slower(found, iops=1, mbps=1), [])


class HardDiskTest(unittest.TestCase):
    """What the volumes on hard disks may become."""

    def kinds(self, found: AccountDisk, iops: int, mbps: int) -> List[str]:
        """Give what changes in each offer."""
        return [offer.change for offer in offers(found, iops, mbps)]

    def test_st1_becomes_sc1_when_its_figures_without_bursts_do_what_is_needed(self) -> None:
        """2 TiB of sc1 have 24 MB/s, of which each operation takes at most 1: 24 IOPS and 24 MB/s fit, 25 don't."""
        found = disk("data", spec("st1", 2048), VIRGINIA, has=DATA)
        self.assertEqual(offers(found, 24, 24), [Offer("sc1", spec("sc1", 2048), "st1 to sc1")])
        self.assertEqual((offers(found, 25, 24), offers(found, 24, 25)), ([], []))

    def test_a_magnetic_volume_becomes_st1_or_sc1(self) -> None:
        """512 GiB of st1 have 20 MB/s, and of sc1 6."""
        found = disk("data", spec("standard", 512), VIRGINIA, has=DATA)
        self.assertEqual(self.kinds(found, 6, 6), ["standard to st1", "standard to sc1"])
        self.assertEqual(self.kinds(found, 7, 6), ["standard to st1"])
        self.assertEqual(self.kinds(found, 21, 6), [])

    def test_a_root_volume_or_one_below_125_gib_stays(self) -> None:
        """Neither st1 nor sc1 can be either."""
        self.assertEqual(self.kinds(disk("root", spec("standard", 512), VIRGINIA), 1, 1), [])
        self.assertEqual(self.kinds(disk("data", spec("standard", 124), VIRGINIA, has=DATA), 1, 1), [])
        self.assertEqual(len(self.kinds(disk("data", spec("standard", 125), VIRGINIA, has=DATA), 1, 1)), 2)
