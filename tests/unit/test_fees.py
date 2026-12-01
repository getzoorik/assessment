"""The list prices of the fees a machine pays."""

import json
from typing import Dict, Sequence

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, PriceServer, answer, aws, failing
from tests.unit.test_machines import retail_url
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, PriceNotFound
from zoorik.pricing.fees import AwsFees, AzureFees

DEFENDER_URL = retail_url(
    "armRegionName eq 'westeurope' and productName eq 'Microsoft Defender for Containers' "
    "and meterName eq 'Standard vCore vCore Pack' and priceType eq 'Consumption'"
)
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
    return {"unitOfMeasure": unit, "unitPrice": price}


def fee(machine_type: str, usd: str, unit: str = "hours") -> str:
    """Make the Price List product of EKS Auto Mode's fee on a machine type."""
    dimension = {"unit": unit, "pricePerUnit": {"USD": usd}}
    terms = {"OnDemand": {"offer": {"priceDimensions": {"rate": dimension}}}}
    return json.dumps({"product": {"attributes": {"instancetype": machine_type}}, "terms": terms})


class AzureFeesTest(CloudTestCase):
    """AzureFees."""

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


class AwsFeesTest(CloudTestCase):
    """AwsFees."""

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
                fee("m6i.large", "0.0128400000", "Hrs"),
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
