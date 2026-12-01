"""Machine list prices per hour."""

import json
import urllib.parse
from typing import Dict, List

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, Page, PriceServer, answer, aws, failing
from zoorik.cloud.aws import AwsCli, PriceDimension
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, PriceListUnreachable, PriceNotFound, UnexpectedResponse
from zoorik.pricing.machines import (
    HOURS_PER_MONTH,
    AwsMachinePrices,
    AzureMachinePrices,
    Capacity,
    Committed,
    MachineMeter,
    System,
)
from zoorik.pricing.retail import RETAIL_PRICES_URL

REGION = "westeurope"


def retail_url(query: str) -> str:
    """Give the Azure Retail Prices API's URL for an OData filter."""
    return RETAIL_PRICES_URL + "?" + urllib.parse.urlencode({"$filter": query})


# The region's list: a filter of three comparisons, since the API refuses one of more than 20.
QUERY = (
    f"armRegionName eq '{REGION}' and serviceName eq 'Virtual Machines' and "
    "(priceType eq 'Consumption' or (priceType eq 'Reservation' and reservationTerm eq '1 Year'))"
)
URL = retail_url(QUERY)
# The region's list with the prices of savings plans, which only this version of the API gives.
PLAN_QUERY = f"armRegionName eq '{REGION}' and serviceName eq 'Virtual Machines' and priceType eq 'Consumption'"
PLAN_URL = (
    RETAIL_PRICES_URL + "?" + urllib.parse.urlencode({"api-version": "2023-01-01-preview", "$filter": PLAN_QUERY})
)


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


def reservation(sku: str, meter: str, price: float) -> Dict[str, object]:
    """Make the retail item of a machine type's 1-year reservation: the price is the year's, though it says an hour."""
    return {**item(sku, meter, price), "type": "Reservation", "reservationTerm": "1 Year"}


def planned(sku: str, meter: str, price: float, plans: Dict[str, float]) -> Dict[str, object]:
    """Make one retail item of a machine type with its savings plans' prices, by their term."""
    listed = [{"term": term, "unitPrice": plan, "retailPrice": plan} for term, plan in plans.items()]
    return {**item(sku, meter, price), "savingsPlan": listed}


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
        self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR, System.LINUX), 0.096)
        self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.SPOT, System.LINUX), 0.0192)
        self.assertEqual(prices.hourly(REGION, "Standard_D4s_v5", Capacity.REGULAR, System.LINUX), 0.192)
        with self.assertRaisesRegex(PriceNotFound, r"^no spot price for Standard_D4s_v5 in westeurope$"):
            prices.hourly(REGION, "Standard_D4s_v5", Capacity.SPOT, System.LINUX)
        self.assertEqual(server.urls, [URL])

    def test_a_machine_type_is_found_in_any_case(self) -> None:
        """A node's label may write its type in another case than the price list; a reason writes it as the label."""
        server = PriceServer({URL: {"Items": [item("Standard_D2s_v5", "D2s v5", 0.096)]}})
        prices = AzureMachinePrices(server)
        self.assertEqual(prices.hourly(REGION, "standard_d2S_V5", Capacity.REGULAR, System.LINUX), 0.096)
        with self.assertRaisesRegex(PriceNotFound, r"^no list price for STANDARD_Z1 in westeurope$"):
            prices.hourly(REGION, "STANDARD_Z1", Capacity.REGULAR, System.LINUX)

    def test_a_machine_type_with_no_price_is_not_found(self) -> None:
        """A type the price list doesn't price raises PriceNotFound."""
        server = PriceServer({URL: {"Items": []}})
        with self.assertRaisesRegex(PriceNotFound, r"^no list price for Standard_Z1 in westeurope$"):
            AzureMachinePrices(server).hourly(REGION, "Standard_Z1", Capacity.REGULAR, System.LINUX)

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
        self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR, System.LINUX), 0.096)
        self.assertEqual(prices.hourly(REGION, "Standard_D4s_v5", Capacity.REGULAR, System.LINUX), 0.192)
        self.assertEqual(server.urls, [URL, second, third])

    def test_an_empty_next_link_ends_the_list(self) -> None:
        """A last page whose link is an empty text ends the list, as one whose link is null does."""
        server = PriceServer({URL: {"Items": [item("Standard_D2s_v5", "D2s v5", 0.096)], "NextPageLink": ""}})
        self.assertEqual(
            AzureMachinePrices(server).hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR, System.LINUX), 0.096
        )
        self.assertEqual(server.urls, [URL])

    def test_a_page_without_its_items_fails_the_region(self) -> None:
        """A page that holds no list of items leaves the region with no prices: what it held isn't known."""
        second = URL + "&$skip=1000"
        items = [item("Standard_D2s_v5", "D2s v5", 0.096)]
        server = PriceServer({URL: {"Items": items, "NextPageLink": second}, second: {"NextPageLink": None}})
        reason = r"^unexpected answer: the Azure Retail Prices API\.Items is missing$"
        with self.assertRaisesRegex(UnexpectedResponse, reason):
            AzureMachinePrices(server).hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR, System.LINUX)

    def test_an_item_that_cannot_be_read_prices_nothing(self) -> None:
        """An item without a field its price needs, or with one of another kind, costs its type that price only."""
        whole = item("Standard_D4s_v5", "D4s v5", 0.192)
        others = [item("Standard_D4s_v5", "D4s v5 Spot", 0.04), item("Standard_D2s_v5", "D2s v5", 0.096)]
        for field in ("armSkuName", "productName", "meterName", "unitOfMeasure", "unitPrice"):
            for odd in ({key: value for key, value in whole.items() if key != field}, {**whole, field: ["odd"]}):
                with self.subTest(field, odd=odd.get(field)):
                    prices = AzureMachinePrices(PriceServer({URL: {"Items": [odd, *others]}}))
                    self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR, System.LINUX), 0.096)
                    self.assertEqual(prices.hourly(REGION, "Standard_D4s_v5", Capacity.SPOT, System.LINUX), 0.04)
                    with self.assertRaisesRegex(PriceNotFound, r"^no list price for Standard_D4s_v5 in westeurope$"):
                        prices.hourly(REGION, "Standard_D4s_v5", Capacity.REGULAR, System.LINUX)

    def test_a_machine_item_needs_only_what_its_price_comes_from(self) -> None:
        """A machine has one price whatever its use, so an item that doesn't say the use its price starts at is read."""
        bare = item("Standard_D2s_v5", "D2s v5", 0.096)
        del bare["tierMinimumUnits"]
        prices = AzureMachinePrices(PriceServer({URL: {"Items": [bare]}}))
        self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR, System.LINUX), 0.096)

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
                    prices.hourly(REGION, "Standard_E64ads_v5", Capacity.REGULAR, System.LINUX)

    def test_a_windows_machine_has_its_own_price(self) -> None:
        """D2s v5 costs 0.096 an hour with Linux and 0.188 with Windows, whichever way the product's name says so.

        On spot it costs 0.0192, and 0.0376 with Windows. D4s v5 isn't sold with Windows here.
        """
        for product_name in ("Virtual Machines Dsv5 Series Windows", "DCasv7 Series Windows VM", "Dsv5 Srs Win"):
            with self.subTest(product_name):
                items = [
                    item("Standard_D2s_v5", "D2s v5", 0.096),
                    item("Standard_D2s_v5", "D2s v5 Spot", 0.0192),
                    item("Standard_D2s_v5", "D2s v5", 0.192, product=product_name),
                    item("Standard_D2s_v5", "D2s v5", 0.188, product=product_name),
                    item("Standard_D2s_v5", "D2s v5 Low Priority", 0.075, product=product_name),
                    item("Standard_D2s_v5", "D2s v5 Spot", 0.0376, product=product_name),
                    item("Standard_D4s_v5", "D4s v5", 0.192),
                ]
                server = PriceServer({URL: {"Items": items}})
                prices = AzureMachinePrices(server)
                self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR, System.LINUX), 0.096)
                self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR, System.WINDOWS), 0.188)
                self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.SPOT, System.WINDOWS), 0.0376)
                with self.assertRaisesRegex(
                    PriceNotFound, r"^no Windows list price for Standard_D4s_v5 in westeurope$"
                ):
                    prices.hourly(REGION, "Standard_D4s_v5", Capacity.REGULAR, System.WINDOWS)
                self.assertEqual(server.urls, [URL])

    def test_a_reservations_year_is_8760_hours_of_the_linux_price(self) -> None:
        """D4s v5: 1,038 / 8,760 = 0.1184932 an hour instead of 0.192, and the same with Windows, 0.376 in all.

        A reservation pays for the machine, never for the Windows licence: 0.192 becomes 0.1184932 both ways. The
        year's price is never the type's price for an hour, though its item says 1 Hour.
        """
        items = [
            reservation("Standard_D4s_v5", "D4s v5", 1038.0),
            reservation("Standard_D4s_v5", "D4s v5", 1100.0),
            item("Standard_D4s_v5", "D4s v5", 0.192),
            item("Standard_D4s_v5", "D4s v5", 0.376, product="Virtual Machines Dsv5 Series Windows"),
            reservation("Standard_D8s_v5", "D8s v5", 0.05),
            item("Standard_D8s_v5", "D8s v5", 0.384),
        ]
        server = PriceServer({URL: {"Items": items}})
        prices = AzureMachinePrices(server)
        for system in System:
            committed = prices.committed(REGION, "standard_d4s_v5", system)
            self.assertEqual(committed.regular, 0.192)
            self.assertAlmostEqual(committed.hourly, 0.1184932, places=7)
        self.assertEqual(prices.hourly(REGION, "Standard_D8s_v5", Capacity.REGULAR, System.LINUX), 0.384)
        self.assertEqual(server.urls, [URL])

    def test_a_type_with_no_reservation_takes_its_savings_plan(self) -> None:
        """D4s v5 has no reservation: its 1-year plan lowers 0.192 to 0.1316736, and the others have no part in it.

        Those are the 3-year plan, the plan of a Windows machine and that of a spot one. The region's plans are read
        once, when the first type asks, and only then: D2s v5 has a reservation.
        """
        items = [
            item("Standard_D4s_v5", "D4s v5", 0.192),
            item("Standard_F4s_v2", "F4s v2", 0.169),
            item("Standard_D2s_v5", "D2s v5", 0.096),
            reservation("Standard_D2s_v5", "D2s v5", 519.0),
        ]
        windows = planned("Standard_D4s_v5", "D4s v5", 0.376, {"1 Year": 0.05})
        plans = [
            planned("Standard_D4s_v5", "D4s v5", 0.192, {"3 Years": 0.0886, "1 Year": 0.1316736}),
            {**windows, "productName": "Virtual Machines Dsv5 Series Windows"},
            planned("Standard_D4s_v5", "D4s v5 Spot", 0.04, {"1 Year": 0.02}),
            planned("Standard_F4s_v2", "F4s v2", 0.169, {"1 Year": 0.1406}),
        ]
        server = PriceServer({URL: {"Items": items}, PLAN_URL: {"Items": plans}})
        prices = AzureMachinePrices(server)
        self.assertEqual(prices.committed(REGION, "Standard_D2s_v5", System.LINUX).regular, 0.096)
        self.assertEqual(server.urls, [URL])
        self.assertEqual(
            prices.committed(REGION, "Standard_D4s_v5", System.WINDOWS), Committed(regular=0.192, hourly=0.1316736)
        )
        self.assertEqual(
            prices.committed(REGION, "Standard_F4s_v2", System.LINUX), Committed(regular=0.169, hourly=0.1406)
        )
        self.assertEqual(server.urls, [URL, PLAN_URL])

    def test_the_lowest_positive_plan_is_a_types_1_year_price(self) -> None:
        """Two meters of D4s v5 are on a plan, as two may be for its regular price: 0.1316736, whichever is last.

        One at 0 isn't a price: it would make all of the machine's cost a saving.
        """
        machine = item("Standard_D4s_v5", "D4s v5", 0.192)
        plans = [0.1316736, 0.1404, 0.0]
        for order in (plans, plans[::-1]):
            items = [planned("Standard_D4s_v5", "D4s v5", 0.192, {"1 Year": plan}) for plan in order]
            server = PriceServer({URL: {"Items": [machine]}, PLAN_URL: {"Items": items}})
            committed = AzureMachinePrices(server).committed(REGION, "Standard_D4s_v5", System.LINUX)
            self.assertEqual(committed, Committed(regular=0.192, hourly=0.1316736))
        server = PriceServer({URL: {"Items": [machine]}, PLAN_URL: {"Items": items[:1]}})
        with self.assertRaisesRegex(PriceNotFound, r"^no 1-year price for Standard_D4s_v5 in westeurope$"):
            AzureMachinePrices(server).committed(REGION, "Standard_D4s_v5", System.LINUX)

    def test_a_type_sold_on_no_commitment_has_no_1_year_price(self) -> None:
        """Its price list has neither form: it is on no savings plan, or on the 3-year one only."""
        machine = item("Standard_D4s_v5", "D4s v5", 0.192)
        for other in (machine, planned("Standard_D4s_v5", "D4s v5", 0.192, {"3 Years": 0.0886})):
            server = PriceServer({URL: {"Items": [machine]}, PLAN_URL: {"Items": [other]}})
            with self.assertRaisesRegex(PriceNotFound, r"^no 1-year price for Standard_D4s_v5 in westeurope$"):
                AzureMachinePrices(server).committed(REGION, "Standard_D4s_v5", System.LINUX)

    def test_a_type_with_no_list_price_has_no_1_year_price(self) -> None:
        """What a commitment lowers isn't known without the price it lowers, whatever the reservation costs."""
        server = PriceServer({URL: {"Items": [reservation("Standard_D4s_v5", "D4s v5", 1038.0)]}})
        with self.assertRaisesRegex(PriceNotFound, r"^no list price for Standard_D4s_v5 in westeurope$"):
            AzureMachinePrices(server).committed(REGION, "Standard_D4s_v5", System.LINUX)

    def test_plans_that_cannot_be_read_cost_only_the_1_year_price(self) -> None:
        """The machines' own prices don't come from that version of the API."""
        failure = PriceListUnreachable("the public price list (prices.azure.com) is not reachable")
        server = PriceServer({URL: {"Items": [item("Standard_D4s_v5", "D4s v5", 0.192)]}, PLAN_URL: failure})
        prices = AzureMachinePrices(server)
        with self.assertRaisesRegex(PriceListUnreachable, "is not reachable"):
            prices.committed(REGION, "Standard_D4s_v5", System.LINUX)
        self.assertEqual(prices.hourly(REGION, "Standard_D4s_v5", Capacity.REGULAR, System.LINUX), 0.192)

    def test_a_meter_charges_its_price_with_linux(self) -> None:
        """A bill names a meter by its id, in either case. A Windows meter's price with Linux is its size's own.

        D4s v5 and the two sizes made of it, with fewer CPUs, share one meter and one price.
        """
        windows = "Virtual Machines Dsv5 Series Windows"
        items = [
            {**item("Standard_D4s_v5", "D4s v5", 0.192), "meterId": "AAAA-1"},
            {**item("Standard_D4-1s_v5", "D4s v5", 0.192), "meterId": "AAAA-1"},
            {**item("Standard_D4-2s_v5", "D4s v5", 0.192), "meterId": "AAAA-1"},
            {**item("Standard_D4s_v5", "D4s v5", 0.376, product=windows), "meterId": "aaaa-2"},
            {**reservation("Standard_D4s_v5", "D4s v5", 1038.0), "meterId": "AAAA-1"},
        ]
        server = PriceServer({URL: {"Items": items}})
        prices = AzureMachinePrices(server)
        meters = {"aaaa-1": MachineMeter(System.LINUX, 0.192), "aaaa-2": MachineMeter(System.WINDOWS, 0.192)}
        self.assertEqual(prices.meters(REGION), meters)
        self.assertEqual(prices.hourly(REGION, "Standard_D4s_v5", Capacity.REGULAR, System.LINUX), 0.192)
        self.assertEqual(server.urls, [URL])

    def test_only_a_meter_of_regular_machines_with_one_price_is_known(self) -> None:
        """One is spot, one is Cloud Services, one has two prices, and one is of a size not sold with Linux.

        Two are whole hosts, whose products write it both ways. The last item has no id: it is its size's price, and
        no meter's.
        """
        items = [
            {**item("Standard_D4s_v5", "D4s v5", 0.192), "meterId": "regular"},
            {**item("Standard_D4s_v5", "D4s v5 Spot", 0.04), "meterId": "spot"},
            {**item("Standard_D4s_v5", "D4s v5", 0.3, product="Dsv5 Series Cloud Services"), "meterId": "cloud"},
            {**item("DSv5_Type1", "DSv5_Type1", 5.0, product="Dsv5 Series DedicatedHost"), "meterId": "host"},
            {**item("DSv3_Type4", "DSv3_Type4", 4.0, product="DSv3 Series Dedicated Host"), "meterId": "old host"},
            {**item("Standard_F4s_v2", "F4s v2", 0.169), "meterId": "two"},
            {**item("Standard_F8s_v2", "F8s v2", 0.338), "meterId": "two"},
            {**item("Standard_Z1", "Z1", 0.5, product="Virtual Machines Z Series Windows"), "meterId": "windows"},
            item("Standard_D2s_v5", "D2s v5", 0.096),
        ]
        prices = AzureMachinePrices(PriceServer({URL: {"Items": items}}))
        self.assertEqual(prices.meters(REGION), {"regular": MachineMeter(System.LINUX, 0.192)})
        self.assertEqual(prices.hourly(REGION, "Standard_D2s_v5", Capacity.REGULAR, System.LINUX), 0.096)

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
                prices.hourly(REGION, sku, Capacity.REGULAR, System.LINUX)
        self.assertEqual(prices.hourly("northeurope", "Standard_D2s_v5", Capacity.REGULAR, System.LINUX), 0.1)
        self.assertEqual(server.urls, [URL, north])

    def test_a_month_is_730_hours(self) -> None:
        """A month of list price is 730 hours of it."""
        self.assertEqual(HOURS_PER_MONTH, 730)


LINUX_TERMS = {
    "regionCode": "eu-west-1",
    "operatingSystem": "Linux",
    "tenancy": "Shared",
    "preInstalledSw": "NA",
    "capacitystatus": "Used",
    "operation": "RunInstances",
}
WINDOWS_TERMS = {
    **LINUX_TERMS,
    "operatingSystem": "Windows",
    "operation": "RunInstances:0002",
    "licenseModel": "No License required",
}


def price_list(terms: Dict[str, str]) -> List[str]:
    """Give the Price List call for a region's machines that match terms."""
    filters = json.dumps([{"Type": "TERM_MATCH", "Field": field, "Value": value} for field, value in terms.items()])
    listed = ("pricing", "get-products", "--service-code", "AmazonEC2", "--format-version", "aws_v1")
    return aws(*listed, "--filters", filters, "--region", "us-east-1")


PRICE_LIST = price_list(LINUX_TERMS)
WINDOWS_LIST = price_list(WINDOWS_TERMS)


def dimensions(unit: str, *prices: str) -> Dict[str, object]:
    """Make the prices of one Price List term, in unit."""
    return {
        f"dimension-{index}": {"unit": unit, "pricePerUnit": {"USD": price}, "beginRange": "0", "endRange": "Inf"}
        for index, price in enumerate(prices)
    }


def priced(attributes: Dict[str, str], unit: str, *prices: str) -> str:
    """Make one Price List product with its attributes and its on-demand prices in unit, as the text it gives."""
    term = {"priceDimensions": dimensions(unit, *prices)}
    return json.dumps({"product": {"attributes": attributes}, "terms": {"OnDemand": {"term-one": term}}})


def product(machine_type: str, *prices: str) -> str:
    """Make one Price List product of a machine type, with its on-demand prices per hour."""
    return priced({"instanceType": machine_type}, "Hrs", *prices)


def reserved(length: str, offering: str, option: str, unit: str, price: str) -> Dict[str, object]:
    """Make one reserved term of a Price List product, with its price in unit."""
    attributes = {"LeaseContractLength": length, "OfferingClass": offering, "PurchaseOption": option}
    return {"priceDimensions": dimensions(unit, price), "termAttributes": attributes}


def sold_by_the_year(machine_type: str, on_demand: str, *terms: Dict[str, object]) -> str:
    """Make one Price List product of a machine type, with its price per hour on demand and its reserved terms."""
    found = {f"term-{index}": term for index, term in enumerate(terms)}
    regular = {"term-one": {"priceDimensions": dimensions("Hrs", on_demand)}}
    attributes = {"attributes": {"instanceType": machine_type, "usagetype": f"EU-BoxUsage:{machine_type}"}}
    return json.dumps({"product": attributes, "terms": {"OnDemand": regular, "Reserved": found}})


def on_plans(machine_type: str, *rates: Dict[str, object], operation: str = "RunInstances") -> Call:
    """Make the call for a machine type's prices on EC2 Instance Savings Plans, and its answer."""
    plans = ("--savings-plan-types", "EC2Instance", "--savings-plan-payment-options", "No Upfront")
    usage = ("--usage-types", f"EU-BoxUsage:{machine_type}", "--operations", operation)
    argv = aws("savingsplans", "describe-savings-plans-offering-rates", *plans, *usage, "--region", "us-east-1")
    return answer(argv, {"searchResults": list(rates)})


def rate(usd: str, years: int = 1) -> Dict[str, object]:
    """Make the price per hour of one Savings Plan."""
    offering = {"planType": "EC2Instance", "durationSeconds": years * 31536000, "currency": "USD"}
    return {"savingsPlanOffering": offering, "rate": usd, "unit": "Hrs"}


def spot_history(region: str, entries: List[Dict[str, str]], machine: str = "Linux/UNIX") -> Call:
    """Make a region's spot price history call, at the run's start, and its answer."""
    argv = aws(
        "ec2",
        "describe-spot-price-history",
        "--product-descriptions",
        machine,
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
        products = [product("m5.large", "0.1100000000", "0.0000000000"), product("m5.large", "0.1070000000")]
        products += [product("m5.xlarge", "0.2140000000"), product("t3.nano", "0.0000000000")]
        prices = self.prices([answer(PRICE_LIST, {"PriceList": products})])
        prices.read("eu-west-1")
        self.assertEqual(prices.hourly("eu-west-1", "m5.large", Capacity.REGULAR, System.LINUX), 0.107)
        self.assertEqual(prices.hourly("eu-west-1", "m5.xlarge", Capacity.REGULAR, System.LINUX), 0.214)
        with self.assertRaisesRegex(PriceNotFound, r"^no list price for t3.nano in eu-west-1$"):
            prices.hourly("eu-west-1", "t3.nano", Capacity.REGULAR, System.LINUX)
        self.assertEqual(len(self.runner.runs), 1)

    def test_only_a_machine_types_price_per_hour_counts(self) -> None:
        """A price for another unit is not the type's, and a product that names no type prices nothing."""
        products = [
            product("m5.large", "0.1070000000"),
            priced({"instanceType": "m5.large"}, "Quantity", "0.0010000000"),
            priced({"instanceFamily": "General purpose"}, "Hrs", "0.0500000000"),
        ]
        prices = self.prices([answer(PRICE_LIST, {"PriceList": products})])
        self.assertEqual(prices.hourly("eu-west-1", "m5.large", Capacity.REGULAR, System.LINUX), 0.107)

    def test_a_failed_region_read_is_kept(self) -> None:
        """A failed Price List read is kept, not raised, by the read ahead; each price of the region raises it."""
        denied = "An error occurred (AccessDeniedException) when calling the GetProducts operation"
        prices = self.prices([failing(PRICE_LIST, denied)])
        prices.read("eu-west-1")
        for machine_type in ("m5.large", "m5.xlarge"):
            with self.assertRaisesRegex(AccessDenied, "^access denied$"):
                prices.hourly("eu-west-1", machine_type, Capacity.REGULAR, System.LINUX)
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
        self.assertAlmostEqual(prices.hourly("eu-west-1", "m5.large", Capacity.SPOT, System.LINUX), 0.042, places=12)
        self.assertAlmostEqual(prices.hourly("eu-west-1", "m5.large", Capacity.SPOT, System.LINUX), 0.042, places=12)
        self.assertEqual(prices.hourly("eu-west-1", "m5.xlarge", Capacity.SPOT, System.LINUX), 0.09)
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
        self.assertAlmostEqual(prices.hourly("eu-west-1", "m5.large", Capacity.SPOT, System.LINUX), 0.05, places=12)
        with self.assertRaisesRegex(PriceNotFound, r"^no spot price for m5.xlarge in eu-west-1$"):
            prices.hourly("eu-west-1", "m5.xlarge", Capacity.SPOT, System.LINUX)

    def test_a_type_with_no_spot_price_is_not_found(self) -> None:
        """A type the region's spot history doesn't name raises PriceNotFound."""
        prices = self.prices([spot_history("eu-west-2", [])])
        with self.assertRaisesRegex(PriceNotFound, r"^no spot price for m5.large in eu-west-2$"):
            prices.hourly("eu-west-2", "m5.large", Capacity.SPOT, System.LINUX)

    def test_a_windows_machine_has_its_own_price_list(self) -> None:
        """m6i.xlarge costs 0.2140 an hour with Linux and 0.3980 with Windows, whose list is read once, when asked.

        On spot it costs 0.0800, and 0.1900 with Windows. t4g.nano isn't sold with Windows.
        """
        zone = {"InstanceType": "m6i.xlarge", "AvailabilityZone": "eu-west-1a", "Timestamp": "2026-01-05T09:00:00Z"}
        prices = self.prices(
            [
                answer(PRICE_LIST, {"PriceList": [product("m6i.xlarge", "0.2140000000")]}),
                answer(WINDOWS_LIST, {"PriceList": [product("m6i.xlarge", "0.3980000000")]}),
                spot_history("eu-west-1", [{**zone, "SpotPrice": "0.080000"}]),
                spot_history("eu-west-1", [{**zone, "SpotPrice": "0.190000"}], "Windows"),
            ]
        )
        prices.read("eu-west-1")
        self.assertEqual(prices.hourly("eu-west-1", "m6i.xlarge", Capacity.REGULAR, System.LINUX), 0.214)
        self.assertEqual(len(self.runner.runs), 1)
        self.assertEqual(prices.hourly("eu-west-1", "m6i.xlarge", Capacity.REGULAR, System.WINDOWS), 0.398)
        with self.assertRaisesRegex(PriceNotFound, r"^no Windows list price for t4g.nano in eu-west-1$"):
            prices.hourly("eu-west-1", "t4g.nano", Capacity.REGULAR, System.WINDOWS)
        self.assertEqual(len(self.runner.runs), 2)
        self.assertEqual(prices.hourly("eu-west-1", "m6i.xlarge", Capacity.SPOT, System.LINUX), 0.08)
        self.assertEqual(prices.hourly("eu-west-1", "m6i.xlarge", Capacity.SPOT, System.WINDOWS), 0.19)
        with self.assertRaisesRegex(PriceNotFound, r"^no Windows spot price for t4g.nano in eu-west-1$"):
            prices.hourly("eu-west-1", "t4g.nano", Capacity.SPOT, System.WINDOWS)

    def test_a_commitment_is_a_standard_year_with_nothing_paid_upfront(self) -> None:
        """m6i.xlarge: 0.2140 an hour becomes 0.14156. Every other term costs less an hour, and none of them counts.

        With Windows, 0.3980 becomes 0.32556: the same 0.07244 less, since the licence stays.
        """
        others = (
            reserved("3yr", "standard", "No Upfront", "Hrs", "0.0900000000"),
            reserved("1yr", "convertible", "No Upfront", "Hrs", "0.0900000000"),
            reserved("1yr", "standard", "Partial Upfront", "Hrs", "0.0600000000"),
            reserved("1yr", "standard", "All Upfront", "Hrs", "0.0000000000"),
            reserved("1yr", "standard", "No Upfront", "Quantity", "0.0100000000"),
        )
        linux = reserved("1yr", "standard", "No Upfront", "Hrs", "0.1415600000")
        windows = reserved("1yr", "standard", "No Upfront", "Hrs", "0.3255600000")
        prices = self.prices(
            [
                answer(PRICE_LIST, {"PriceList": [sold_by_the_year("m6i.xlarge", "0.2140000000", *others, linux)]}),
                answer(WINDOWS_LIST, {"PriceList": [sold_by_the_year("m6i.xlarge", "0.3980000000", windows)]}),
            ]
        )
        self.assertEqual(
            prices.committed("eu-west-1", "m6i.xlarge", System.LINUX), Committed(regular=0.214, hourly=0.14156)
        )
        self.assertEqual(
            prices.committed("eu-west-1", "m6i.xlarge", System.WINDOWS), Committed(regular=0.398, hourly=0.32556)
        )
        self.assertEqual(len(self.runner.runs), 2)

    def test_a_type_sold_on_no_reserved_instance_has_its_savings_plans_price(self) -> None:
        """m8i.xlarge: 0.2360 an hour becomes 0.15611 on the 1-year plan; the 3-year plan's price isn't a year's.

        With Windows, 0.4200 becomes 0.34011: the same 0.07989 less, since the licence stays.
        """
        prices = self.prices(
            [
                answer(PRICE_LIST, {"PriceList": [sold_by_the_year("m8i.xlarge", "0.2360000000")]}),
                answer(WINDOWS_LIST, {"PriceList": [sold_by_the_year("m8i.xlarge", "0.4200000000")]}),
                on_plans("m8i.xlarge", rate("0.10699", years=3), rate("0.15611")),
                on_plans("m8i.xlarge", rate("0.34011"), operation="RunInstances:0002"),
            ]
        )
        self.assertEqual(
            prices.committed("eu-west-1", "m8i.xlarge", System.LINUX), Committed(regular=0.236, hourly=0.15611)
        )
        self.assertEqual(
            prices.committed("eu-west-1", "m8i.xlarge", System.WINDOWS), Committed(regular=0.42, hourly=0.34011)
        )

    def test_a_savings_plans_price_that_cannot_be_read_is_the_types_alone(self) -> None:
        """Another type's Reserved Instance has its price all the same."""
        denied = (
            "An error occurred (AccessDeniedException) when calling the DescribeSavingsPlansOfferingRates operation"
        )
        term = reserved("1yr", "standard", "No Upfront", "Hrs", "0.1415600000")
        products = [
            sold_by_the_year("m8i.xlarge", "0.2360000000"),
            sold_by_the_year("m6i.xlarge", "0.2140000000", term),
        ]
        calls = [answer(PRICE_LIST, {"PriceList": products}), failing(on_plans("m8i.xlarge").argv, denied)]
        prices = self.prices(calls)
        with self.assertRaisesRegex(AccessDenied, "^access denied$"):
            prices.committed("eu-west-1", "m8i.xlarge", System.LINUX)
        self.assertEqual(prices.committed("eu-west-1", "m6i.xlarge", System.LINUX).hourly, 0.14156)

    def test_a_type_sold_on_no_commitment_has_no_1_year_price(self) -> None:
        """One type has another term only, on both lists, one is on no plan, and one isn't in the list."""
        three_years = reserved("3yr", "standard", "No Upfront", "Hrs", "0.0900000000")
        products = [
            sold_by_the_year("m6i.xlarge", "0.2140000000", three_years),
            sold_by_the_year("a1.large", "0.0576000000"),
        ]
        plans = [on_plans("m6i.xlarge", rate("0.0900", years=3)), on_plans("a1.large")]
        prices = self.prices([answer(PRICE_LIST, {"PriceList": products}), *plans])
        for machine_type in ("m6i.xlarge", "a1.large", "m5.large"):
            with self.assertRaisesRegex(PriceNotFound, f"^no 1-year price for {machine_type} in eu-west-1$"):
                prices.committed("eu-west-1", machine_type, System.LINUX)

    def test_a_reserved_term_that_cannot_be_read_leaves_out_only_itself(self) -> None:
        """The type keeps its price on demand and its other term."""
        term = reserved("1yr", "standard", "No Upfront", "Hrs", "0.1415600000")
        odd = reserved("1yr", "standard", "No Upfront", "Hrs", "x")
        products = [
            sold_by_the_year("m6i.xlarge", "0.2140000000", odd, {"priceDimensions": {}}, term),
            sold_by_the_year("m5.large", "0.1070000000", odd),
        ]
        prices = self.prices([answer(PRICE_LIST, {"PriceList": products}), on_plans("m5.large")])
        self.assertEqual(prices.committed("eu-west-1", "m6i.xlarge", System.LINUX).hourly, 0.14156)
        self.assertEqual(prices.hourly("eu-west-1", "m5.large", Capacity.REGULAR, System.LINUX), 0.107)
        with self.assertRaisesRegex(PriceNotFound, r"^no 1-year price for m5.large in eu-west-1$"):
            prices.committed("eu-west-1", "m5.large", System.LINUX)

    def test_a_usage_type_has_its_price_with_each_system(self) -> None:
        """Linux and Windows machines share a usage type, so each system's list gives its own price of it.

        A usage type with two prices has none, and so has one whose price is 0.
        """

        def used(usage: str, *hourly: str) -> str:
            """Make one Price List product of a usage type, with its prices per hour."""
            return priced({"instanceType": usage.split(":")[1], "usagetype": usage}, "Hrs", *hourly)

        linux = [
            used("EU-BoxUsage:m6i.xlarge", "0.2140000000"),
            used("EU-BoxUsage:m5.large", "0.1070000000"),
            used("EU-BoxUsage:m5.large", "0.1100000000"),
            used("EU-BoxUsage:t3.nano", "0.0000000000"),
        ]
        windows = [used("EU-BoxUsage:m6i.xlarge", "0.3980000000")]
        prices = self.prices([answer(PRICE_LIST, {"PriceList": linux}), answer(WINDOWS_LIST, {"PriceList": windows})])
        for system, hourly in ((System.LINUX, 0.214), (System.WINDOWS, 0.398)):
            usage = {"EU-BoxUsage:m6i.xlarge": PriceDimension(hourly, "Hrs")}
            self.assertEqual(prices.usage("eu-west-1", system), usage)
        self.assertEqual(prices.hourly("eu-west-1", "m5.large", Capacity.REGULAR, System.LINUX), 0.107)
        self.assertEqual(len(self.runner.runs), 2)
