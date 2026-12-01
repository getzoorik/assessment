"""Disks attached to nothing: what each costs, and which ones aren't counted."""

import unittest
from typing import List, Tuple

from tests.unit.account import EASTUS, VIRGINIA, EbsPrices, azure_prices, disk, free, quiet, spec
from zoorik.account.free_disks import free_disks
from zoorik.account.model import AccountDisk, DiskState, Held
from zoorik.cloud.keys import AWS, AZURE
from zoorik.errors import PriceListUnreachable
from zoorik.pricing.disks import DiskSpec
from zoorik.savings import Item, Kind, Saving

P30 = spec("Premium_LRS", 1024, "P30")
P10 = spec("Premium_LRS", 128, "P10")
GP3 = spec("gp3", 100, iops=3000, mbps=125)


class Closed:
    """A price list that gives nothing."""

    def monthly(self, region: str, disk: DiskSpec) -> float:
        """Fail as a list that can't be read does."""
        raise PriceListUnreachable("prices.azure.com is not reachable")


def counted(*disks: AccountDisk) -> Saving:
    """Give the row of disks, with East US's and us-east-1's prices."""
    return free_disks(disks, {AZURE: azure_prices(), AWS: EbsPrices()}, quiet)


class FreeDisksTest(unittest.TestCase):
    """free_disks."""

    def test_a_disk_attached_to_nothing_saves_its_whole_list_price(self) -> None:
        """A P30 is $135.17 and 100 GiB of gp3 100 x 0.08 = $8.00: 143.17, $143. The largest comes first."""
        row = counted(free("logs", GP3, VIRGINIA), free("old-data", P30, EASTUS))
        items = (Item(Kind.DISK, "old-data", EASTUS, "", 135.17), Item(Kind.DISK, "logs", VIRGINIA, "", 8.0))
        text = "Delete them. Take a snapshot of any you are unsure of."
        self.assertEqual(
            row, Saving("Disks attached to nothing", "nobody needs what is on them", text, items, unread=())
        )
        self.assertEqual(row.month, 143)

    def test_a_disk_is_priced_with_all_it_is_charged_for(self) -> None:
        """Its higher tier, and the IOPS and MB/s set on it, are paid for whether or not a VM uses them.

        A 128 GiB Premium SSD at tier P30 is $135.17. 1,024 GiB of Premium SSD v2 at 5,000 IOPS and 200 MB/s is
        (1,024 x 0.00011 + 2,000 x 0.000007 + 75 x 0.000055) x 730 = (0.11264 + 0.014 + 0.004125) x 730 = $95.45845,
        $95.46. 100 GiB of gp3 at 6,000 IOPS and 250 MB/s is 8 + 3,000 x 0.005 + 125 x 0.04 = $28. 200 GiB of io2 at
        40,000 IOPS is 25 + 32,000 x 0.065 + 8,000 x 0.0455 = 25 + 2,080 + 364 = $2,469. 100 GiB of magnetic is $5.
        """
        row = counted(
            free("a", spec("Premium_LRS", 128, "P30"), EASTUS),
            free("b", spec("PremiumV2_LRS", 1024, "", 5000, 200), EASTUS),
            free("c", spec("gp3", 100, "", 6000, 250), VIRGINIA),
            free("d", spec("io2", 200, "", 40000), VIRGINIA),
            free("e", spec("standard", 100), VIRGINIA),
        )
        found = {item.name: item.dollars for item in row.items}
        self.assertEqual(found, {"d": 2469.0, "a": 135.17, "b": 95.46, "c": 28.0, "e": 5.0})

    def test_a_disk_that_something_holds_or_may_hold_is_not_counted(self) -> None:
        """A stopped VM's disk is attached, and one that is copied from, uploaded to or exported is busy."""
        row = counted(disk("stopped", P10, EASTUS), disk("export", P10, EASTUS, state=DiskState.BUSY))
        self.assertEqual((row.items, row.unread), ((), ()))

    def test_a_disk_made_for_a_volume_claim_says_so(self) -> None:
        """Nothing holds it, so it counts, and its owner can look at the claim first."""
        row = counted(free("pvc-1", P10, EASTUS, claim="shop/data-db-0"))
        self.assertEqual(
            row.items, (Item(Kind.DISK, "pvc-1", EASTUS, "made for the volume claim shop/data-db-0", 19.71),)
        )

    def test_a_disk_of_another_service_is_not_the_customers_to_delete(self) -> None:
        """One whose owner can't be told is named, by how many there are."""
        row = counted(
            free("lake", P30, EASTUS, held=Held.SERVICE),
            free("unsure-1", P10, EASTUS, held=Held.UNKNOWN),
            free("unsure-2", P10, EASTUS, held=Held.UNKNOWN),
            free("mine", P10, EASTUS),
        )
        self.assertEqual([item.name for item in row.items], ["mine"])
        self.assertEqual(
            row.unread, ("2 unattached disks not counted: could not tell what a cluster or another service manages",)
        )

    def test_a_disk_with_no_price_is_named_by_its_reason(self) -> None:
        """Two have no price in the region's list, and one is of a type the list doesn't know; the fourth counts."""
        row = counted(
            free("a", spec("Premium_LRS", 512), EASTUS),
            free("b", spec("Premium_LRS", 512), EASTUS),
            free("c", spec("io9", 10), VIRGINIA),
            free("d", GP3, VIRGINIA),
        )
        self.assertEqual([item.name for item in row.items], ["d"])
        self.assertEqual(
            row.unread,
            (
                "1 unattached disk not counted: no io9 list price in us-east-1",
                "2 unattached disks not counted: no list price for P20 LRS in eastus",
            ),
        )

    def test_a_price_list_that_cannot_be_read_is_named_with_its_region(self) -> None:
        """The other cloud's disks still count."""
        disks = [free("a", P10, EASTUS), free("b", GP3, VIRGINIA)]
        row = free_disks(disks, {AZURE: Closed(), AWS: EbsPrices()}, quiet)
        self.assertEqual([item.name for item in row.items], ["b"])
        reason = "price list not readable for eastus: prices.azure.com is not reachable"
        self.assertEqual(row.unread, (f"1 unattached disk not counted: {reason}",))

    def test_the_progress_is_shown(self) -> None:
        """Each free disk priced moves it on; a disk that isn't counted has no price read."""
        shown: List[Tuple[int, int]] = []
        disks = [free("a", P10, EASTUS), disk("b", P10, EASTUS), free("c", P10, EASTUS)]
        free_disks(disks, {AZURE: azure_prices()}, lambda *done: shown.append(done))
        self.assertEqual(shown, [(0, 2), (1, 2), (2, 2)])
