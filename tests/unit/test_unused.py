"""Unused resources as one saving: what each costs a month, and what is said of those that aren't counted."""

import unittest
from typing import List, Tuple

from zoorik.account.unused import Found, Unused, priced, unused_resources
from zoorik.errors import PriceListUnreachable, PriceNotFound
from zoorik.savings import Item, Kind, Place, Saving

PLACE = Place("azure", "sub-1", "westeurope")
PRICES = {"first": 0.025, "more": 0.01, "basic": 0.0036}


class Prices:
    """Hourly prices by their names; "down" is in a list that can't be read."""

    def hourly(self, region: str, meter: str) -> float:
        """Give the price of a name."""
        if meter == "down":
            raise PriceListUnreachable("the price list is unreachable")
        if meter not in PRICES:
            raise PriceNotFound(f"no {meter} list price in {region}")
        return PRICES[meter]


def thing(name: str, *charges: Tuple[str, float], what: str = "load balancer") -> Unused[str]:
    """Make an unused resource of name that is charged charges."""
    return Unused(what, name, PLACE, f"{what} with nothing behind it", charges)


def found(*things: Unused[str]) -> Found:
    """Price things, showing no progress."""
    return priced(things, Prices(), lambda done, total: None)


def item(name: str, dollars: float) -> Item:
    """Make the item of a load balancer."""
    return Item(Kind.RESOURCE, name, PLACE, "load balancer with nothing behind it", dollars)


class PricedTest(unittest.TestCase):
    """The price of each resource."""

    def test_a_resource_costs_the_sum_of_what_it_is_charged_over_a_month(self) -> None:
        """(0.025 + 3 x 0.01) x 730 = 0.055 x 730 = $40.15, and 0.0036 x 730 = $2.628, $2.63."""
        result = found(thing("a", ("first", 1), ("more", 3)), thing("b", ("basic", 1)))
        self.assertEqual(result, Found((item("a", 40.15), item("b", 2.63)), ()))

    def test_a_resource_is_not_counted_without_all_its_prices(self) -> None:
        """The price it has would be only a part of its cost."""
        result = found(thing("a", ("first", 1), ("gone", 1)))
        self.assertEqual(result, Found((), ("1 load balancer not counted: no gone list price in westeurope",)))

    def test_resources_of_a_kind_share_a_reason(self) -> None:
        """Two balancers and an address lack a price, and another balancer's list is down: three lines."""
        result = found(
            thing("a", ("gone", 1), what="public IP"),
            thing("b", ("down", 1)),
            thing("c", ("gone", 1)),
            thing("d", ("gone", 1)),
            thing("e", ("first", 1)),
        )
        # 0.025 x 730 = $18.25.
        self.assertEqual(result.items, (item("e", 18.25),))
        self.assertEqual(
            result.unread,
            (
                "2 load balancers not counted: no gone list price in westeurope",
                "1 load balancer not counted: the price list is unreachable",
                "1 public IP not counted: no gone list price in westeurope",
            ),
        )

    def test_the_progress_is_shown(self) -> None:
        """Each resource priced moves it on."""
        shown: List[Tuple[int, int]] = []
        priced([thing("a", ("first", 1)), thing("b", ("more", 1))], Prices(), lambda *done: shown.append(done))
        self.assertEqual(shown, [(0, 2), (1, 2), (2, 2)])


class UnusedResourcesTest(unittest.TestCase):
    """The saving."""

    def test_the_clouds_resources_are_one_saving(self) -> None:
        """The largest first, whichever cloud it is of, and none of less than a cent: 18.25 + 7.30 = $25.55, $26."""
        here = Found((item("small", 7.3), item("nothing", 0.0)), ("one thing",))
        there = Found((item("large", 18.25),), ("another thing",))
        saving = unused_resources([here, there])
        self.assertEqual(
            saving,
            Saving(
                "Unused resources",
                "nobody has kept it for later use",
                "Delete them. Lower a machine reservation that is partly used.",
                (item("large", 18.25), item("small", 7.3)),
                ("one thing", "another thing"),
            ),
        )
        self.assertEqual(saving.month, 26)

    def test_no_cloud_is_no_saving(self) -> None:
        """A run that reads no account counts nothing."""
        self.assertEqual(unused_resources([]).month, 0)


if __name__ == "__main__":
    unittest.main()
