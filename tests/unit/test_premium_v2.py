"""Where Azure takes Premium SSD v2 disks."""

import unittest
from typing import Optional, Tuple

from zoorik.cloud.azure import ComputeSku, RegionSkus
from zoorik.cloud.premium_v2 import takes_premium_v2


def region(zones: Optional[Tuple[str, ...]], offered: bool = True) -> RegionSkus:
    """Make a region's SKUs: Premium SSD v2 offered in zones, or nowhere where offered is False, or no v2 at all."""
    if zones is None:
        return RegionSkus({}, {})
    listed = ComputeSku("disks", "PremiumV2_LRS", None, {}, frozenset(zones), offered, frozenset())
    return RegionSkus({}, {listed.name: listed})


class TakesPremiumV2Test(unittest.TestCase):
    """takes_premium_v2."""

    def test_premium_ssd_v2_goes_where_the_vm_runs(self) -> None:
        """In the VM's zone; without a zone, only in the regions that take nonzonal disks, where it is offered."""
        self.assertTrue(takes_premium_v2(region(("1", "2")), "1", "westeurope", in_set=False))
        self.assertFalse(takes_premium_v2(region(("1", "2")), "3", "westeurope", in_set=False))
        for where in ("westus", "westeurope", "centralindia"):
            self.assertTrue(takes_premium_v2(region(()), None, where, in_set=False), where)
        self.assertFalse(takes_premium_v2(region(()), None, "westmoon", in_set=False))
        self.assertFalse(takes_premium_v2(region((), offered=False), None, "westus", in_set=False))
        self.assertFalse(takes_premium_v2(region(None), "1", "westeurope", in_set=False))

    def test_a_vm_in_an_availability_set_takes_no_premium_ssd_v2(self) -> None:
        """In no zone of a region that takes nonzonal disks, with and without zones of its own."""
        for where in ("westus", "westeurope"):
            self.assertFalse(takes_premium_v2(region(()), None, where, in_set=True), where)
