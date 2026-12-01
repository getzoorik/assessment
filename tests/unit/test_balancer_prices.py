"""Application Load Balancer list prices."""

import json
from typing import List, Sequence, Tuple

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, answer, aws
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.started import StartedCommands
from zoorik.errors import PriceNotFound
from zoorik.pricing.balancer_prices import APP_BALANCERS, BalancerPrices, BalancerRate
from zoorik.pricing.price_list import BALANCER_HOURS, ELB_PRICES, PriceList
from zoorik.pricing.unused_prices import AwsMeter, AwsUnusedPrices

REGION = "eu-west-1"
# The Price List's products of the region, as it gives them: the usage type, the unit and the price.
USAGE = (
    ("EU-LoadBalancerUsage", "Hrs", "0.0252000000"),
    ("EU-LCUUsage", "LCU-Hrs", "0.0080000000"),
    ("EU-ReservedLCUUsage", "ReservedLCU-Hr", "0.0090000000"),
    ("EU-TS-LoadBalancerUsage", "Hrs", "0.0056000000"),
    ("EU-Outposts-LoadBalancerUsage", "Hrs", "0.0151000000"),
    ("EU-Outposts-LCUUsage", "LCU-Hrs", "0.0300000000"),
    ("EU-IdleProvisionedLBCapacity", "IdleLCU-Hr", "0.0100000000"),
)


def price_call(region: str, usage: Sequence[Tuple[str, str, str]]) -> Call:
    """Make the Price List read of a region's Application Load Balancers, and its answer."""
    filters = [
        {"Type": "TERM_MATCH", "Field": field, "Value": value}
        for field, value in (("regionCode", region), ("operation", "LoadBalancing:Application"))
    ]
    listing = ("pricing", "get-products", "--service-code", "AWSELB", "--format-version", "aws_v1")
    argv = aws(*listing, "--filters", json.dumps(filters), "--region", "us-east-1")
    items: List[str] = []
    for kind, unit, price in usage:
        terms = {"term-one": {"priceDimensions": {"one": {"unit": unit, "pricePerUnit": {"USD": price}}}}}
        product = {"product": {"attributes": {"usagetype": kind}}, "terms": {"OnDemand": terms}}
        items.append(json.dumps(product))
    return answer(argv, {"PriceList": items})


class BalancerPricesTest(CloudTestCase):
    """BalancerPrices."""

    def rate(self, *usage: Tuple[str, str, str]) -> BalancerRate:
        """Read the region's rate from a price list."""
        host, _ = self.host([price_call(REGION, usage)])
        return BalancerPrices(PriceList(AwsCli(host, StartedCommands()))).rate(REGION)

    def test_an_hour_and_a_capacity_unit(self) -> None:
        """A trust store, a load balancer on the customer's own hardware and reserved units are other charges."""
        self.assertEqual(self.rate(*USAGE), BalancerRate(hour=0.0252, unit=0.008))

    def test_a_region_whose_usage_has_no_short_name(self) -> None:
        """us-east-1's usage types have none, a trust store's too."""
        usage = [(kind.replace("EU-", ""), unit, price) for kind, unit, price in USAGE]
        self.assertEqual(self.rate(*usage), BalancerRate(hour=0.0252, unit=0.008))

    def test_of_two_prices_the_one_that_saves_less(self) -> None:
        """The lowest fee above 0, and the highest price of a unit."""
        more = [("EU-LoadBalancerUsage", "Hrs", price) for price in ("0.0000000000", "0.0300000000")]
        more.append(("EU-LCUUsage", "LCU-Hrs", "0.0090000000"))
        self.assertEqual(self.rate(*USAGE, *more), BalancerRate(hour=0.0252, unit=0.009))

    def test_a_region_without_both_prices_has_none(self) -> None:
        """A saving is worked out with both."""
        for usage in (USAGE[:1], USAGE[1:]):
            reason = r"^no Application Load Balancer list price in eu-west-1$"
            with self.subTest(usage), self.assertRaisesRegex(PriceNotFound, reason):
                self.rate(*usage)

    def test_a_region_is_read_once(self) -> None:
        """Its price list is asked for once, though what an unused load balancer costs comes from it too."""
        host, runner = self.host([price_call(REGION, USAGE)])
        listed = PriceList(AwsCli(host, StartedCommands()))
        unused = AwsUnusedPrices(listed).hourly(REGION, AwsMeter(ELB_PRICES, APP_BALANCERS, BALANCER_HOURS))
        self.assertEqual((BalancerPrices(listed).rate(REGION).hour, unused), (0.0252, 0.0252))
        self.assertEqual(len(runner.runs), 1)
