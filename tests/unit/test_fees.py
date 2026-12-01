"""The list prices of the fees a cluster and its machines pay."""

import json
import unittest
from typing import Dict, Optional, Sequence, Tuple
from unittest import mock

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, PriceServer, answer, aws, failing, hourly_item
from tests.unit.test_machines import retail_url
from zoorik.cloud.aws import AwsCli, PriceDimension, PriceProduct
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, PriceListUnreachable, PriceNotFound
from zoorik.pricing.fees import AksFee, AwsFees, AzureFees

DEFENDER_URL = retail_url(
    "armRegionName eq 'westeurope' and productName eq 'Microsoft Defender for Containers' "
    "and meterName eq 'Standard vCore vCore Pack' and priceType eq 'Consumption'"
)
AKS = "Azure Kubernetes Service"
CLUSTER_URL = retail_url(
    "armRegionName eq 'westeurope' and serviceName eq 'Azure Kubernetes Service' and priceType eq 'Consumption'"
)
EU = "eu-west-1"
FILTERS = json.dumps(
    [
        {"Type": "TERM_MATCH", "Field": "regionCode", "Value": "eu-west-1"},
        {"Type": "TERM_MATCH", "Field": "operation", "Value": "EKSAutoUsage"},
    ]
)
PRODUCTS = aws(
    *("pricing", "get-products", "--service-code", "AmazonEKS", "--format-version", "aws_v1"),
    *("--filters", FILTERS, "--region", "us-east-1"),
)


def vcpu(price: object, unit: str = "1/Hour") -> Dict[str, object]:
    """Make the retail item of a vCPU that Defender for Containers covers."""
    service, product = "Microsoft Defender for Cloud", "Microsoft Defender for Containers"
    return hourly_item(service, product, "Standard vCore vCore Pack", price, unitOfMeasure=unit)


def fee_item(meter: str, price: object, product: str = AKS, unit: str = "1 Hour") -> Dict[str, object]:
    """Make one retail item of an AKS meter."""
    return hourly_item(AKS, product, meter, price, unitOfMeasure=unit)


def fee(machine_type: str, usd: str, unit: str = "hours") -> str:
    """Make the Price List product of EKS Auto Mode's fee on a machine type."""
    dimension = {"unit": unit, "pricePerUnit": {"USD": usd}}
    terms = {"OnDemand": {"offer": {"priceDimensions": {"rate": dimension}}}}
    return json.dumps({"product": {"attributes": {"instancetype": machine_type}}, "terms": terms})


class AksFeesTest(unittest.TestCase):
    """What AzureFees gives for a cluster."""

    def test_a_regions_fees_are_read_once(self) -> None:
        """Each fee is its own product's meter; the other meters of those products price nothing."""
        items = [
            fee_item("Standard Uptime SLA", 0.1),
            fee_item("FreeTierInfrastructureCost Uptime SLA", 0.05),
            fee_item("Standard Long Term Support", 0.6),
            fee_item("Automatic Hosted Control Plane", 0.16, f"{AKS} - Automatic"),
            fee_item("Automatic General Purpose", 0.007841, f"{AKS} - Automatic"),
            fee_item("Standard Uptime SLA", 0.02, "Another Service"),
        ]
        server = PriceServer({CLUSTER_URL: {"Items": items}})
        fees = AzureFees(server)
        self.assertEqual([fees.cluster("westeurope", fee) for fee in AksFee], [0.1, 0.6, 0.16])
        self.assertEqual(server.urls, [CLUSTER_URL])

    def test_the_lowest_positive_price_an_hour_counts(self) -> None:
        """Of 0.12, 0.10 and 0.11 an hour, 0.10; a price of 0, one a month and one that can't be read price nothing."""
        meter = "Standard Uptime SLA"
        odd = fee_item(meter, None)
        hours = [fee_item(meter, price) for price in (0.12, 0.1, 0.11)]
        items = [*hours, fee_item(meter, 0.0), fee_item(meter, 0.05, unit="1/Month"), odd]
        self.assertEqual(
            AzureFees(PriceServer({CLUSTER_URL: {"Items": items}})).cluster("westeurope", AksFee.STANDARD), 0.1
        )

    def test_a_meter_that_isnt_listed_is_named(self) -> None:
        """The failure names the meter and the region."""
        fees = AzureFees(PriceServer({CLUSTER_URL: {"Items": []}}))
        with self.assertRaises(PriceNotFound) as raised:
            fees.cluster("westeurope", AksFee.LONG_TERM)
        self.assertEqual(str(raised.exception), "no list price for Standard Long Term Support in westeurope")

    def test_a_list_that_can_not_be_read_fails(self) -> None:
        """Its failure is the price list's own."""
        fees = AzureFees(PriceServer({CLUSTER_URL: PriceListUnreachable("not reachable")}))
        with self.assertRaisesRegex(PriceListUnreachable, "^not reachable$"):
            fees.cluster("westeurope", AksFee.STANDARD)


class DefenderTest(unittest.TestCase):
    """What AzureFees gives for Defender for Containers."""

    def test_a_regions_price_of_a_vcpu_is_read_once(self) -> None:
        """One fetch; the lowest positive price an hour, $0.00941, and no item of another unit or with no price."""
        items = [vcpu(0.0118), vcpu(0.00941), vcpu(0.0), vcpu(0.001, "1"), vcpu("odd")]
        server = PriceServer({DEFENDER_URL: {"Items": items}})
        fees = AzureFees(server)
        self.assertEqual([fees.defender("westeurope") for _ in range(2)], [0.00941] * 2)
        self.assertEqual(server.urls, [DEFENDER_URL])

    def test_a_region_with_no_price_says_so(self) -> None:
        """A list with only the free meter has none."""
        with self.assertRaisesRegex(PriceNotFound, r"^no list price in westeurope$"):
            AzureFees(PriceServer({DEFENDER_URL: {"Items": [vcpu(0.0)]}})).defender("westeurope")


def product(usage: Optional[str], *prices: Tuple[float, str]) -> PriceProduct:
    """Make one EKS product, by its usage type after the region's prefix."""
    attributes = {} if usage is None else {"usagetype": f"EU-{usage}"}
    return PriceProduct(attributes, tuple(PriceDimension(usd, unit) for usd, unit in prices), ())


# The products of the three operations that charge for a cluster, as the Price List has them in eu-west-1: the units
# are written both ways, and a cluster on Outposts shares the operation of every other.
CLUSTER_PRODUCTS: Dict[str, Sequence[PriceProduct]] = {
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
    """What AwsFees gives for a cluster."""

    def setUp(self) -> None:
        """Answer each operation with its CLUSTER_PRODUCTS."""
        self.cli = mock.create_autospec(AwsCli, instance=True)
        self.cli.price_products.side_effect = lambda service, terms: CLUSTER_PRODUCTS[dict(terms)["operation"]]
        self.fees = AwsFees(self.cli)

    def test_a_regions_fees_are_read_once(self) -> None:
        """Three reads give a cluster's fee, not the one on Outposts, its extended support and each provisioned tier."""
        tiers = [self.fees.tier(EU, tier) for tier in ("tier-xl", "tier-2xl", "tier-4xl", "tier-8xl")]
        self.assertEqual((self.fees.cluster(EU), self.fees.support(EU), tiers), (0.1, 0.5, [1.65, 3.4, 6.9, 13.9]))
        self.assertEqual(
            self.cli.price_products.mock_calls,
            [mock.call("AmazonEKS", (("regionCode", EU), ("operation", operation))) for operation in CLUSTER_PRODUCTS],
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

    def test_a_list_that_can_not_be_read_fails(self) -> None:
        """Its failure is aws's own."""
        self.cli.price_products.side_effect = AccessDenied("access denied")
        with self.assertRaisesRegex(AccessDenied, "^access denied$"):
            self.fees.cluster(EU)


class AutoModeTest(CloudTestCase):
    """What AwsFees gives for EKS Auto Mode."""

    def fees(self, *calls: Call) -> AwsFees:
        """Make the reader on the calls' answers."""
        host, _ = self.host(calls)
        return AwsFees(AwsCli(host, StartedCommands()))

    def served(self, products: Sequence[str]) -> AwsFees:
        """Make the reader on the products of one read."""
        return self.fees(answer(PRODUCTS, {"PriceList": list(products)}))

    def test_a_regions_fees_are_read_once(self) -> None:
        """One call; a type's lowest positive price an hour, and no price of another unit or of no type."""
        no_type = json.dumps({"product": {"attributes": {}}, "terms": json.loads(fee("odd", "0.5"))["terms"]})
        fees = self.served(
            [
                fee("m5.large", "0.0130000000"),
                fee("m5.large", "0.0128400000"),
                fee("c6gn.large", "0.0117100000"),
                fee("m5.xlarge", "0.0000000000"),
                fee("m6i.large", "0.0128400000", "Quantity"),
                no_type,
            ]
        )
        expected = {"m5.large": 0.01284, "c6gn.large": 0.01171}
        self.assertEqual([fees.auto_mode("eu-west-1") for _ in range(2)], [expected, expected])

    def test_a_list_with_no_fee_says_so(self) -> None:
        """It isn't read as a list where every type is free."""
        with self.assertRaisesRegex(PriceNotFound, r"^no list price in eu-west-1$"):
            self.served([]).auto_mode("eu-west-1")

    def test_a_refused_list_is_kept_as_refused(self) -> None:
        """The second ask raises what the one call failed with."""
        fees = self.fees(failing(PRODUCTS, "An error occurred (AccessDeniedException)"))
        for _ in range(2):
            with self.assertRaisesRegex(AccessDenied, r"^access denied$"):
                fees.auto_mode("eu-west-1")
