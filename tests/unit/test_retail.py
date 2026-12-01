"""The Azure Retail Prices API's items, of which a meter's lasting price counts."""

import unittest
from typing import Dict, List, Mapping, Tuple

from tests.unit.clis import PriceServer
from tests.unit.test_machines import REGION, URL, item, retail_url
from zoorik.pricing.machines import AzureMachinePrices, Capacity, System
from zoorik.pricing.retail import retail_items

TYPE = "Standard_M304bds_v4"
END = "effectiveEndDate"
ENDED = {END: "2026-11-30T23:59:00Z"}
LATER = {END: "2027-01-31T23:59:00Z"}
ODD: Tuple[object, ...] = (None, "", 7, ["odd"], {})


def priced(price: float, *changes: Mapping[str, object]) -> Dict[str, object]:
    """Make a price of one meter of TYPE that doesn't end, with changes."""
    made = {**item(TYPE, TYPE, price), "meterId": "meter-one", "type": "Consumption"}
    for each in changes:
        made.update(each)
    return made


def kept(*items: Dict[str, object]) -> List[float]:
    """Give the price of each item that counts."""
    served = PriceServer({retail_url("x"): {"Items": list(items)}})
    return [each.number("unitPrice") for each in retail_items(served, "x")]


class LastingTest(unittest.TestCase):
    """Around the day a price changes, the list holds a meter's old price beside its new one."""

    def test_a_machine_costs_what_the_price_that_lasts_says(self) -> None:
        """East US lists an M304bds v4 at $0.01, which ends on 30 November, beside its price from 1 December, $71.29.

        At $0.01, $7.30 a month, every app of a cluster would move to it. On spot it is $14.26, beside $0.002.
        """
        spot: Dict[str, object] = {"meterName": f"{TYPE} Spot", "meterId": "meter-two"}
        items = [priced(0.01, ENDED), priced(71.293534), priced(14.258707, spot), priced(0.002, spot, ENDED)]
        prices = AzureMachinePrices(PriceServer({URL: {"Items": items}}))
        self.assertEqual(prices.hourly(REGION, TYPE, Capacity.REGULAR, System.LINUX), 71.293534)
        self.assertEqual(prices.hourly(REGION, TYPE, Capacity.SPOT, System.LINUX), 14.258707)

    def test_of_prices_that_end_the_last_to_end_counts(self) -> None:
        """No other is in its place yet. A null end is none."""
        self.assertEqual(kept(priced(3.0, LATER), priced(2.0, ENDED)), [3.0])
        self.assertEqual(kept(priced(2.0, ENDED), priced(3.0, {END: None})), [3.0])

    def test_prices_of_something_else_stay(self) -> None:
        """Another meter's, another machine type's, a reservation's, and one for another part of what is used."""
        others: List[Mapping[str, object]] = [
            {"meterId": "meter-two"},
            {"armSkuName": "Standard_M64bds_1_v4"},
            {"type": "Reservation"},
            {"reservationTerm": "1 Year"},
            {"tierMinimumUnits": 3000.0},
        ]
        for other in others:
            with self.subTest(other):
                self.assertEqual(kept(priced(2.0, ENDED), priced(3.0, other)), [2.0, 3.0])

    def test_prices_that_do_not_end_all_stay(self) -> None:
        """Whichever field is null, empty or of another kind, in their order on the list."""
        self.assertEqual(kept(priced(2.0), priced(1.0), priced(3.0)), [2.0, 1.0, 3.0])
        for field in ("meterId", "armSkuName", "type", "reservationTerm", "tierMinimumUnits", END):
            for odd in ODD:
                with self.subTest(field, odd=odd):
                    self.assertEqual(kept(priced(2.0, {field: odd}), priced(1.0)), [2.0, 1.0])
