"""Fargate's list prices."""

import json
from typing import Dict, Mapping, Sequence

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, answer, aws, failing
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, PriceNotFound
from zoorik.pricing.fargate_prices import FargatePrices, FargateRate


def price_read(region: str) -> Sequence[str]:
    """Give the call that reads a region's Fargate prices."""
    filters = [
        {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
        {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
    ]
    return aws(
        *("pricing", "get-products", "--service-code", "AmazonEKS", "--format-version", "aws_v1"),
        *("--filters", json.dumps(filters), "--region", "us-east-1"),
    )


def product(attributes: Mapping[str, str], usd: str, unit: str = "hours") -> str:
    """Make a Price List product with one on-demand price."""
    dimension = {"unit": unit, "pricePerUnit": {"USD": usd}}
    terms = {"OnDemand": {"offer": {"priceDimensions": {"rate": dimension}}}}
    return json.dumps({"product": {"attributes": attributes}, "terms": terms})


def vcpu(usd: str, unit: str = "hours") -> str:
    """Make the product of a vCPU of Fargate's."""
    return product({"cputype": "perCPU", "usagetype": "EU-Fargate-vCPU-Hours:perCPU"}, usd, unit)


def gb(usd: str, unit: str = "hours") -> str:
    """Make the product of a GB of Fargate's memory."""
    return product({"memorytype": "perGB", "usagetype": "EU-Fargate-GB-Hours"}, usd, unit)


def served(*products: str, region: str = "eu-west-1") -> Call:
    """Make the answer that gives a region products."""
    body: Dict[str, Sequence[str]] = {"PriceList": products}
    return answer(price_read(region), body)


class FargatePricesTest(CloudTestCase):
    """FargatePrices."""

    def prices(self, *calls: Call) -> FargatePrices:
        """Make the reader on the calls' answers."""
        host, _ = self.host(calls)
        return FargatePrices(AwsCli(host, StartedCommands()))

    def test_a_regions_prices_are_read_once(self) -> None:
        """One call; of each the lowest price above 0 of an hour, and nothing of another product or unit."""
        other = product({"operation": "EKSAutoUsage"}, "0.0001")
        listed = [vcpu("0.0696"), vcpu("0.04048"), vcpu("0"), vcpu("0.01", "GB-Hours"), other]
        prices = self.prices(served(*listed, gb("0.004445"), gb("0.0076"), gb("0"), gb("0.0001", "Hrs")))
        self.assertEqual([prices.rate("eu-west-1") for _ in range(2)], [FargateRate(0.04048, 0.004445)] * 2)

    def test_a_region_without_both_prices_says_so(self) -> None:
        """A pod is billed for both, so one alone prices nothing."""
        for products in ((), (vcpu("0.04048"),), (gb("0.004445"),), (vcpu("0.04048"), gb("0"))):
            with self.subTest(products), self.assertRaisesRegex(PriceNotFound, r"^no Fargate list price in eu-west-1$"):
                self.prices(served(*products)).rate("eu-west-1")

    def test_a_price_list_that_cannot_be_read_is_a_failure(self) -> None:
        """The failure comes back each time, from one call."""
        denied = "An error occurred (AccessDeniedException) when calling the GetProducts operation: not authorized"
        prices = self.prices(failing(price_read("eu-west-1"), denied))
        for _ in range(2):
            with self.assertRaises(AccessDenied):
                prices.rate("eu-west-1")
