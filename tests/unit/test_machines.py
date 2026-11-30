"""Machine list prices per hour."""

import json
import urllib.parse
from typing import Dict, List

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, Page, PriceServer, answer, aws, failing
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, PriceListUnreachable, PriceNotFound, UnexpectedResponse
from zoorik.pricing.machines import HOURS_PER_MONTH, AwsMachinePrices, AzureMachinePrices, Capacity
from zoorik.pricing.retail import RETAIL_PRICES_URL

REGION = "westeurope"


def retail_url(query: str) -> str:
    """Give the Azure Retail Prices API's URL for an OData filter."""
    return RETAIL_PRICES_URL + "?" + urllib.parse.urlencode({"$filter": query})


# The region's list: a filter of three comparisons, since the API refuses one of more than 20.
QUERY = f"armRegionName eq '{REGION}' and serviceName eq 'Virtual Machines' and priceType eq 'Consumption'"
URL = retail_url(QUERY)


def item(sku: str, meter: str, price: float, product: str = "Virtual Machines Dsv5 Series") -> Dict[str, object]:
    """Make one retail item of a machine type, priced per hour."""
    return {
        "armSkuName": sku,
        "productName": product,
        "meterName": meter,
        "unitOfMeasure": "1 Hour",
        "unitPrice": price,
        "tierMinimumUnits": 0.0,
        "currencyCode": "USD",
    }


class AzureMachinePricesTest(CloudTestCase):
    """AzureMachinePrices."""

    def test_a_regions_list_is_read_once_for_every_type(self) -> None:
        """One fetch prices every type; each capacity's price is its lowest positive Linux meter."""
        items = [
            item("Standard_D2s_v5", "D2s v5", 0.101),
            item("Standard_D2s_v5", "D2s v5", 0.096),
            item("Standard_D2s_v5", "D2s v5", 0.115),
            item("Standard_D2s_v5", "D2s v5", 0.188, product="Virtual Machines Dsv5 Series Windows"),
            item("Standard_D2s_v5", "D2s v5 Low Priority", 0.019),
            item("Standard_D2s_v5", "D2s v5 Spot", 0.0192),
            item("Standard_D2s_v5", "D2s v5", 0.0),
            {**item("Standard_D2s_v5", "D2s v5", 0.05), "unitOfMeasure": "1/Month"},
            item("Standard_D4s_v5", "D4s v5", 0.192),
        ]
        server = PriceServer({URL: {"Items": items}})
        prices = AzureMachinePrices(server)
        prices.read(REGION)
        self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR), 0.096)
        self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.SPOT), 0.0192)
        self.assertEqual(prices.hourly(REGION, "Standard_D4s_v5", Capacity.REGULAR), 0.192)
        with self.assertRaisesRegex(PriceNotFound, r"^no spot price for Standard_D4s_v5 in westeurope$"):
            prices.hourly(REGION, "Standard_D4s_v5", Capacity.SPOT)
        self.assertEqual(server.urls, [URL])

    def test_a_machine_type_is_found_in_any_case(self) -> None:
        """A node's label may write its type in another case than the price list; a reason writes it as the label."""
        server = PriceServer({URL: {"Items": [item("Standard_D2s_v5", "D2s v5", 0.096)]}})
        prices = AzureMachinePrices(server)
        self.assertEqual(prices.hourly(REGION, "standard_d2S_V5", Capacity.REGULAR), 0.096)
        with self.assertRaisesRegex(PriceNotFound, r"^no list price for STANDARD_Z1 in westeurope$"):
            prices.hourly(REGION, "STANDARD_Z1", Capacity.REGULAR)

    def test_a_machine_type_with_no_price_is_not_found(self) -> None:
        """A type the price list doesn't price raises PriceNotFound."""
        server = PriceServer({URL: {"Items": []}})
        with self.assertRaisesRegex(PriceNotFound, r"^no list price for Standard_Z1 in westeurope$"):
            AzureMachinePrices(server).hourly(REGION, "Standard_Z1", Capacity.REGULAR)

    def test_every_page_of_the_list_is_read(self) -> None:
        """A page's next link is followed, and a type's price is the lowest of all pages."""
        second, third = URL + "&$skip=1000", URL + "&$skip=2000"
        pages: Dict[str, Page] = {
            URL: {"Items": [item("Standard_D2s_v5", "D2s v5", 0.101)], "NextPageLink": second},
            second: {"Items": [item("Standard_D2s_v5", "D2s v5", 0.096)], "NextPageLink": third},
            third: {"Items": [item("Standard_D4s_v5", "D4s v5", 0.192)], "NextPageLink": None},
        }
        server = PriceServer(pages)
        prices = AzureMachinePrices(server)
        self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR), 0.096)
        self.assertEqual(prices.hourly(REGION, "Standard_D4s_v5", Capacity.REGULAR), 0.192)
        self.assertEqual(server.urls, [URL, second, third])

    def test_an_empty_next_link_ends_the_list(self) -> None:
        """A last page whose link is an empty text ends the list, as one whose link is null does."""
        server = PriceServer({URL: {"Items": [item("Standard_D2s_v5", "D2s v5", 0.096)], "NextPageLink": ""}})
        self.assertEqual(AzureMachinePrices(server).hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR), 0.096)
        self.assertEqual(server.urls, [URL])

    def test_a_page_without_its_items_fails_the_region(self) -> None:
        """A page that holds no list of items leaves the region with no prices: what it held isn't known."""
        second = URL + "&$skip=1000"
        items = [item("Standard_D2s_v5", "D2s v5", 0.096)]
        server = PriceServer({URL: {"Items": items, "NextPageLink": second}, second: {"NextPageLink": None}})
        reason = r"^unexpected answer: the Azure Retail Prices API\.Items is missing$"
        with self.assertRaisesRegex(UnexpectedResponse, reason):
            AzureMachinePrices(server).hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR)

    def test_an_item_that_cannot_be_read_prices_nothing(self) -> None:
        """An item without a field its price needs, or with one of another kind, costs its type that price only."""
        whole = item("Standard_D4s_v5", "D4s v5", 0.192)
        others = [item("Standard_D4s_v5", "D4s v5 Spot", 0.04), item("Standard_D2s_v5", "D2s v5", 0.096)]
        for field in ("armSkuName", "productName", "meterName", "unitOfMeasure", "unitPrice"):
            for odd in ({key: value for key, value in whole.items() if key != field}, {**whole, field: ["odd"]}):
                with self.subTest(field, odd=odd.get(field)):
                    prices = AzureMachinePrices(PriceServer({URL: {"Items": [odd, *others]}}))
                    self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR), 0.096)
                    self.assertEqual(prices.hourly(REGION, "Standard_D4s_v5", Capacity.SPOT), 0.04)
                    with self.assertRaisesRegex(PriceNotFound, r"^no list price for Standard_D4s_v5 in westeurope$"):
                        prices.hourly(REGION, "Standard_D4s_v5", Capacity.REGULAR)

    def test_a_machine_item_needs_only_what_its_price_comes_from(self) -> None:
        """A machine has one price whatever its use, so an item that doesn't say the use its price starts at is read."""
        bare = item("Standard_D2s_v5", "D2s v5", 0.096)
        del bare["tierMinimumUnits"]
        prices = AzureMachinePrices(PriceServer({URL: {"Items": [bare]}}))
        self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR), 0.096)

    def test_windows_and_cloud_services_are_never_a_types_price(self) -> None:
        """A type whose own item can't be read has no price, whatever else the list sells under its name.

        E64ads v5 costs 5.056 an hour; at 8.00, its Cloud Services price, its cost and its saving would be overstated.
        """
        unreadable = {**item("Standard_E64ads_v5", "E64ads v5", 5.056), "unitPrice": None}
        for product_name in (
            "Eadsv5 Series CloudServices",
            "Bsv2 Series Cloud Services",
            "Virtual Machines NCCadsv5 Srs Win",
            "Virtual Machines Eadsv5 Series Windows",
        ):
            with self.subTest(product_name):
                other = item("Standard_E64ads_v5", "E64ads v5", 8.0, product=product_name)
                prices = AzureMachinePrices(PriceServer({URL: {"Items": [unreadable, other]}}))
                with self.assertRaisesRegex(PriceNotFound, r"^no list price for Standard_E64ads_v5 in westeurope$"):
                    prices.hourly(REGION, "Standard_E64ads_v5", Capacity.REGULAR)

    def test_a_failure_is_raised_for_every_type_of_the_region(self) -> None:
        """A list whose read failed is kept, not raised, by the read ahead; every type raises it, and none reads again.

        Another region's types have their prices.
        """
        failure = PriceListUnreachable("the public price list (prices.azure.com) is not reachable")
        north = retail_url(QUERY.replace(REGION, "northeurope"))
        server = PriceServer({URL: failure, north: {"Items": [item("Standard_D2s_v5", "D2s v5", 0.1)]}})
        prices = AzureMachinePrices(server)
        prices.read(REGION)
        for sku in ("Standard_D2s_v5", "Standard_D4s_v5", "Standard_D2s_v5"):
            with self.assertRaisesRegex(PriceListUnreachable, "is not reachable"):
                prices.hourly(REGION, sku, Capacity.REGULAR)
        self.assertEqual(prices.hourly("northeurope", "Standard_D2s_v5", Capacity.REGULAR), 0.1)
        self.assertEqual(server.urls, [URL, north])

    def test_a_month_is_730_hours(self) -> None:
        """A month of list price is 730 hours of it."""
        self.assertEqual(HOURS_PER_MONTH, 730)


ON_DEMAND = json.dumps(
    [
        {"Type": "TERM_MATCH", "Field": "regionCode", "Value": "eu-west-1"},
        {"Type": "TERM_MATCH", "Field": "operatingSystem", "Value": "Linux"},
        {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
        {"Type": "TERM_MATCH", "Field": "preInstalledSw", "Value": "NA"},
        {"Type": "TERM_MATCH", "Field": "capacitystatus", "Value": "Used"},
        {"Type": "TERM_MATCH", "Field": "operation", "Value": "RunInstances"},
    ]
)
PRICE_LIST = aws(
    "pricing",
    "get-products",
    "--service-code",
    "AmazonEC2",
    "--format-version",
    "aws_v1",
    "--filters",
    ON_DEMAND,
    "--region",
    "us-east-1",
)


def priced(attributes: Dict[str, str], unit: str, *prices: str) -> str:
    """Make one Price List product with its attributes and its on-demand prices in unit, as the text it gives."""
    dimensions = {
        f"dimension-{index}": {"unit": unit, "pricePerUnit": {"USD": price}, "beginRange": "0", "endRange": "Inf"}
        for index, price in enumerate(prices)
    }
    term = {"priceDimensions": dimensions}
    return json.dumps({"product": {"attributes": attributes}, "terms": {"OnDemand": {"term-one": term}}})


def product(machine_type: str, *prices: str) -> str:
    """Make one Price List product of a machine type, with its on-demand prices per hour."""
    return priced({"instanceType": machine_type}, "Hrs", *prices)


def spot_history(region: str, entries: List[Dict[str, str]]) -> Call:
    """Make a region's spot price history call, at the run's start, and its answer."""
    argv = aws(
        "ec2",
        "describe-spot-price-history",
        "--product-descriptions",
        "Linux/UNIX",
        "--start-time",
        "2026-01-05T09:30:00Z",
        "--region",
        region,
    )
    return answer(argv, {"SpotPriceHistory": entries})


class AwsMachinePricesTest(CloudTestCase):
    """AwsMachinePrices."""

    def prices(self, calls: List[Call]) -> AwsMachinePrices:
        """Make the AWS prices, reading through aws from calls."""
        host, self.runner = self.host(calls)
        return AwsMachinePrices(AwsCli(host, StartedCommands()), self.clock)

    def test_the_region_is_read_once_for_every_type(self) -> None:
        """One Price List read prices every type of the region at its lowest positive on-demand price."""
        price_list = [product("m5.large", "0.1100000000", "0.0000000000"), product("m5.large", "0.1070000000")]
        price_list += [product("m5.xlarge", "0.2140000000"), product("t3.nano", "0.0000000000")]
        prices = self.prices([answer(PRICE_LIST, {"PriceList": price_list})])
        prices.read("eu-west-1")
        self.assertEqual(prices.hourly("eu-west-1", "m5.large", Capacity.REGULAR), 0.107)
        self.assertEqual(prices.hourly("eu-west-1", "m5.xlarge", Capacity.REGULAR), 0.214)
        with self.assertRaisesRegex(PriceNotFound, r"^no list price for t3.nano in eu-west-1$"):
            prices.hourly("eu-west-1", "t3.nano", Capacity.REGULAR)
        self.assertEqual(len(self.runner.runs), 1)

    def test_only_a_machine_types_price_per_hour_counts(self) -> None:
        """A price for another unit is not the type's, and a product that names no type prices nothing."""
        price_list = [
            product("m5.large", "0.1070000000"),
            priced({"instanceType": "m5.large"}, "Quantity", "0.0010000000"),
            priced({"instanceFamily": "General purpose"}, "Hrs", "0.0500000000"),
        ]
        prices = self.prices([answer(PRICE_LIST, {"PriceList": price_list})])
        self.assertEqual(prices.hourly("eu-west-1", "m5.large", Capacity.REGULAR), 0.107)

    def test_a_failed_region_read_is_kept(self) -> None:
        """A failed Price List read is kept, not raised, by the read ahead; each price of the region raises it."""
        denied = "An error occurred (AccessDeniedException) when calling the GetProducts operation"
        prices = self.prices([failing(PRICE_LIST, denied)])
        prices.read("eu-west-1")
        for machine_type in ("m5.large", "m5.xlarge"):
            with self.assertRaisesRegex(AccessDenied, "^access denied$"):
                prices.hourly("eu-west-1", machine_type, Capacity.REGULAR)
        self.assertEqual(len(self.runner.runs), 1)

    def test_the_spot_price_averages_each_zones_latest_price(self) -> None:
        """Each zone's latest price counts once, whatever order the history comes in; the region is read once."""
        entries = [
            {"AvailabilityZone": "eu-west-1a", "SpotPrice": "0.040000", "Timestamp": "2026-01-05T09:00:00+00:00"},
            {"AvailabilityZone": "eu-west-1b", "SpotPrice": "0.044000", "Timestamp": "2026-01-05T07:00:00+00:00"},
            {"AvailabilityZone": "eu-west-1a", "SpotPrice": "0.050000", "Timestamp": "2026-01-05T08:00:00+00:00"},
        ]
        entries = [{"InstanceType": "m5.large", **entry} for entry in entries]
        entries.append(
            {
                "InstanceType": "m5.xlarge",
                "AvailabilityZone": "eu-west-1a",
                "SpotPrice": "0.090000",
                "Timestamp": "2026-01-05T06:00:00+00:00",
            }
        )
        prices = self.prices([spot_history("eu-west-1", entries)])
        self.assertAlmostEqual(prices.hourly("eu-west-1", "m5.large", Capacity.SPOT), 0.042, places=12)
        self.assertAlmostEqual(prices.hourly("eu-west-1", "m5.large", Capacity.SPOT), 0.042, places=12)
        self.assertEqual(prices.hourly("eu-west-1", "m5.xlarge", Capacity.SPOT), 0.09)
        self.assertEqual(len(self.runner.runs), 1)

    def test_a_spot_price_that_cannot_be_read_leaves_its_type_with_none(self) -> None:
        """m5.large is (0.02 + 0.03 + 0.10) / 3 = 0.05. m5.xlarge's zone c can't be read: the other two give 0.025."""
        zones = {"eu-west-1a": "0.02", "eu-west-1b": "0.03", "eu-west-1c": "0.10"}
        entries = [
            {"InstanceType": kind, "AvailabilityZone": zone, "SpotPrice": price, "Timestamp": "2026-01-05T09:00:00Z"}
            for kind in ("m5.large", "m5.xlarge")
            for zone, price in zones.items()
        ]
        entries[-1]["SpotPrice"] = "x"
        prices = self.prices([spot_history("eu-west-1", entries)])
        self.assertAlmostEqual(prices.hourly("eu-west-1", "m5.large", Capacity.SPOT), 0.05, places=12)
        with self.assertRaisesRegex(PriceNotFound, r"^no spot price for m5.xlarge in eu-west-1$"):
            prices.hourly("eu-west-1", "m5.xlarge", Capacity.SPOT)

    def test_a_type_with_no_spot_price_is_not_found(self) -> None:
        """A type the region's spot history doesn't name raises PriceNotFound."""
        prices = self.prices([spot_history("eu-west-2", [])])
        with self.assertRaisesRegex(PriceNotFound, r"^no spot price for m5.large in eu-west-2$"):
            prices.hourly("eu-west-2", "m5.large", Capacity.SPOT)
