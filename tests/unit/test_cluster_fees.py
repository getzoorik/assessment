"""What AKS and EKS charge for a cluster itself."""

import unittest
from typing import Dict, Optional, Sequence, Tuple
from unittest import mock

from tests.unit.clis import PriceServer
from tests.unit.test_machines import retail_url
from zoorik.cloud.aws import AwsCli, PriceDimension, PriceProduct
from zoorik.errors import AccessDenied, PriceListUnreachable, PriceNotFound
from zoorik.pricing.cluster_fees import AksFee, AksFees, EksFees

REGION = "westeurope"
URL = retail_url(
    f"armRegionName eq '{REGION}' and serviceName eq 'Azure Kubernetes Service' and priceType eq 'Consumption'"
)
AKS = "Azure Kubernetes Service"
EU = "eu-west-1"


def item(meter: str, price: float, product: str = AKS, unit: str = "1 Hour") -> Dict[str, object]:
    """Make one retail item of an AKS meter."""
    return {"productName": product, "meterName": meter, "unitOfMeasure": unit, "unitPrice": price}


class AksFeesTest(unittest.TestCase):
    """AksFees."""

    def test_a_regions_fees_are_read_once(self) -> None:
        """Each fee is its own product's meter; the other meters of those products price nothing."""
        items = [
            item("Standard Uptime SLA", 0.1),
            item("FreeTierInfrastructureCost Uptime SLA", 0.05),
            item("Standard Long Term Support", 0.6),
            item("Automatic Hosted Control Plane", 0.16, f"{AKS} - Automatic"),
            item("Automatic General Purpose", 0.007841, f"{AKS} - Automatic"),
            item("Standard Uptime SLA", 0.02, "Another Service"),
        ]
        server = PriceServer({URL: {"Items": items}})
        fees = AksFees(server)
        self.assertEqual([fees.hourly(REGION, fee) for fee in AksFee], [0.1, 0.6, 0.16])
        self.assertEqual(server.urls, [URL])

    def test_the_lowest_positive_price_an_hour_counts(self) -> None:
        """Of 0.12, 0.10 and 0.11 an hour, 0.10; a price of 0, one a month and one that can't be read price nothing."""
        meter = "Standard Uptime SLA"
        odd = {**item(meter, 0.01), "unitPrice": None}
        hours = [item(meter, price) for price in (0.12, 0.1, 0.11)]
        items = [*hours, item(meter, 0.0), item(meter, 0.05, unit="1/Month"), odd]
        self.assertEqual(AksFees(PriceServer({URL: {"Items": items}})).hourly(REGION, AksFee.STANDARD), 0.1)

    def test_a_meter_that_isnt_listed_is_named(self) -> None:
        """The failure names the meter and the region."""
        fees = AksFees(PriceServer({URL: {"Items": []}}))
        with self.assertRaises(PriceNotFound) as raised:
            fees.hourly(REGION, AksFee.LONG_TERM)
        self.assertEqual(str(raised.exception), "no list price for Standard Long Term Support in westeurope")

    def test_a_list_that_cant_be_read_fails(self) -> None:
        """Its failure is the price list's own."""
        fees = AksFees(PriceServer({URL: PriceListUnreachable("not reachable")}))
        with self.assertRaisesRegex(PriceListUnreachable, "^not reachable$"):
            fees.hourly(REGION, AksFee.STANDARD)


def product(usage: Optional[str], *prices: Tuple[float, str]) -> PriceProduct:
    """Make one EKS product, by its usage type after the region's prefix."""
    attributes = {} if usage is None else {"usagetype": f"EU-{usage}"}
    return PriceProduct(attributes, tuple(PriceDimension(usd, unit) for usd, unit in prices), ())


# The products of the three operations that charge for a cluster, as the Price List has them in eu-west-1: the units
# are written both ways, and a cluster on Outposts shares the operation of every other.
PRODUCTS: Dict[str, Sequence[PriceProduct]] = {
    "CreateOperation": (
        product("AmazonEKS-Local-Outposts-Hours:perCluster", (0.05, "Hours")),
        product("AmazonEKS-Hours:perCluster", (0.1, "Hours")),
        product(None, (0.01, "Hours")),
    ),
    "ExtendedSupport": (product("AmazonEKS-Hours:extendedSupport", (0.5, "hours")),),
    "ProvisionedControlPlaneUsage": (
        product("AmazonEKS-Hours:XL-ProvisionedTier", (1.65, "Hours")),
        product("AmazonEKS-Hours:2XL-ProvisionedTier", (3.4, "Hours")),
        product("AmazonEKS-Hours:4XL-ProvisionedTier", (6.9, "Hours")),
        product("AmazonEKS-Hours:8XL-ProvisionedTier", (0.0, "Hours"), (9.0, "Quantity"), (13.9, "Hours")),
    ),
}


class EksFeesTest(unittest.TestCase):
    """EksFees."""

    def setUp(self) -> None:
        """Answer each operation with its PRODUCTS."""
        self.cli = mock.create_autospec(AwsCli, instance=True)
        self.cli.price_products.side_effect = lambda service, terms: PRODUCTS[dict(terms)["operation"]]
        self.fees = EksFees(self.cli)

    def test_a_regions_fees_are_read_once(self) -> None:
        """Three reads give a cluster's fee, not the one on Outposts, its extended support and each provisioned tier."""
        tiers = [self.fees.tier(EU, tier) for tier in ("tier-xl", "tier-2xl", "tier-4xl", "tier-8xl")]
        self.assertEqual((self.fees.cluster(EU), self.fees.support(EU), tiers), (0.1, 0.5, [1.65, 3.4, 6.9, 13.9]))
        self.assertEqual(
            self.cli.price_products.mock_calls,
            [mock.call("AmazonEKS", (("regionCode", EU), ("operation", operation))) for operation in PRODUCTS],
        )

    def test_the_lowest_price_counts(self) -> None:
        """Of 0.12, 0.10 and 0.11 an hour, 0.10."""
        hours = [(0.12, "Hours"), (0.1, "Hours"), (0.11, "Hours")]
        self.cli.price_products.side_effect = None
        self.cli.price_products.return_value = [product("AmazonEKS-Hours:perCluster", *hours)]
        self.assertEqual(self.fees.cluster(EU), 0.1)

    def test_a_fee_that_isnt_listed_is_named(self) -> None:
        """The failure names the fee and the region."""
        with self.assertRaises(PriceNotFound) as raised:
            self.fees.tier(EU, "tier-16xl")
        self.assertEqual(str(raised.exception), "no list price for AmazonEKS 16XL-ProvisionedTier in eu-west-1")

    def test_a_list_that_cant_be_read_fails(self) -> None:
        """Its failure is aws's own."""
        self.cli.price_products.side_effect = AccessDenied("access denied")
        with self.assertRaisesRegex(AccessDenied, "^access denied$"):
            self.fees.cluster(EU)
