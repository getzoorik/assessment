"""The hourly list prices of resources that nothing uses."""

import json
import unittest
import urllib.parse
from typing import Dict, List, Sequence, Tuple

from tests.replay.recording import Call
from tests.unit.clis import CloudTestCase, Page, PriceServer, answer, aws, failing
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, PriceListUnreachable, PriceNotFound
from zoorik.pricing.retail import RETAIL_PRICES_URL
from zoorik.pricing.unused_prices import (
    ADDRESSES,
    APP_SERVICE,
    BALANCERS,
    ELB_PRICES,
    FIREWALLS,
    FUNCTIONS,
    MACHINES,
    NAT_GATEWAYS,
    VPC_PRICES,
    AwsMeter,
    AwsUnusedPrices,
    AzureMeter,
    AzureUnusedPrices,
)

ADDRESS = AzureMeter(ADDRESSES, "IP Addresses", "Standard IPv4 Static Public IP")


def url(region: str, service: str) -> str:
    """Give the address of a service's list in a region."""
    query = (
        f"armRegionName eq '{region}' and serviceName eq '{service}' "
        "and (priceType eq 'Consumption' or priceType eq 'DevTestConsumption')"
    )
    return RETAIL_PRICES_URL + "?" + urllib.parse.urlencode({"$filter": query})


def item(service: str, product: str, name: str, price: float, **changes: object) -> Dict[str, object]:
    """Make one item of a service's prices: a regular price of one hour, with changes."""
    kept: Dict[str, object] = {
        "serviceName": service,
        "productName": product,
        "meterName": name,
        "skuName": "",
        "type": "Consumption",
        "unitOfMeasure": "1 Hour",
        "unitPrice": price,
    }
    return {**kept, **changes}


def plan(product: str, sku: str, price: float, **changes: object) -> Dict[str, object]:
    """Make one App Service price, whose meter's name is its SKU's or one with App added."""
    return item(APP_SERVICE, product, f"{sku} App", price, skuName=sku, **changes)


def no_machine(region: str, size: str) -> float:
    """Price no machine."""
    raise PriceNotFound(f"no {size} list price in {region}")


class AzureUnusedPricesTest(unittest.TestCase):
    """AzureUnusedPrices."""

    def prices(self, pages: Dict[str, Page]) -> Tuple[AzureUnusedPrices, PriceServer]:
        """Give the prices of pages, and the server that answers them."""
        server = PriceServer(pages)
        return AzureUnusedPrices(server, no_machine), server

    def of(self, region: str, service: str, items: List[Dict[str, object]], meter: AzureMeter) -> float:
        """Give a meter's price in a region whose list has items."""
        return self.prices({url(region, service): {"Items": items}})[0].hourly(region, meter)

    def test_the_price_is_the_one_of_its_region_product_and_meter(self) -> None:
        """Another meter, or the same meter of another product, isn't the address's price."""
        items = [
            item(ADDRESSES, "IP Addresses", "Standard IPv4 Static Public IP", 0.005),
            item(ADDRESSES, "IP Addresses", "Basic IPv4 Static Public IP", 0.0036),
            item(ADDRESSES, "IP Prefix", "Standard IPv4 Static Public IP", 0.006),
        ]
        self.assertEqual(self.of("westeurope", ADDRESSES, items, ADDRESS), 0.005)

    def test_the_lowest_price_above_zero_counts(self) -> None:
        """Free hours and other rates stand beside the price: 0, 0.007 and 0.006 beside 0.005."""
        name = "Standard IPv4 Static Public IP"
        items = [item(ADDRESSES, "IP Addresses", name, price) for price in (0.0, 0.007, 0.005, 0.006)]
        self.assertEqual(self.of("westeurope", ADDRESSES, items, ADDRESS), 0.005)

    def test_only_a_price_by_the_hour_counts(self) -> None:
        """The same meter by the GB or by the month is no hourly price; the list writes an hour in two ways."""
        name = "Standard IPv4 Static Public IP"
        for unit in ("1 GB", "1/Month", "1 Day"):
            with self.subTest(unit), self.assertRaises(PriceNotFound):
                items = [item(ADDRESSES, "IP Addresses", name, 0.005, unitOfMeasure=unit)]
                self.of("westeurope", ADDRESSES, items, ADDRESS)
        items = [item(ADDRESSES, "IP Addresses", name, 0.005, unitOfMeasure="1/Hour")]
        self.assertEqual(self.of("westeurope", ADDRESSES, items, ADDRESS), 0.005)

    def test_memory_is_priced_by_the_gib_and_the_hour(self) -> None:
        """A plan priced by its memory has its GiB's price of one hour."""
        meter = AzureMeter(FUNCTIONS, "Premium Functions", "Premium Memory Duration")
        items = [item(FUNCTIONS, "Premium Functions", meter.name, 0.0123, unitOfMeasure="1 GiB Hour")]
        self.assertEqual(self.of("westeurope", FUNCTIONS, items, meter), 0.0123)

    def test_a_price_the_list_does_not_have_is_named(self) -> None:
        """The reason names the meter and the region."""
        with self.assertRaises(PriceNotFound) as caught:
            self.of("westeurope", ADDRESSES, [], ADDRESS)
        self.assertEqual(str(caught.exception), "no Standard IPv4 Static Public IP list price in westeurope")

    def test_an_item_that_cannot_be_read_prices_nothing(self) -> None:
        """An item without a price leaves the others as they are."""
        broken = item(ADDRESSES, "IP Addresses", "Standard IPv4 Static Public IP", 0.001)
        del broken["unitPrice"]
        whole = item(ADDRESSES, "IP Addresses", "Standard IPv4 Static Public IP", 0.005)
        self.assertEqual(self.of("westeurope", ADDRESSES, [broken, whole], ADDRESS), 0.005)

    def test_balancers_and_nat_gateways_are_listed_for_all_regions_at_once(self) -> None:
        """Every region asks for Global, and those of US Government for US Gov; another service has its own region."""
        for service in (BALANCERS, NAT_GATEWAYS):
            for region, listed in (
                ("westeurope", "Global"),
                ("centralindia", "Global"),
                ("usgovvirginia", "US Gov"),
                ("usdodeast", "US Gov"),
            ):
                with self.subTest(service=service, region=region):
                    prices, _ = self.prices({url(listed, service): {"Items": [item(service, "Product", "Gateway", 2)]}})
                    self.assertEqual(prices.hourly(region, AzureMeter(service, "Product", "Gateway")), 2)
        firewall = AzureMeter(FIREWALLS, "Azure Firewall", "Standard Deployment")
        items = [item(FIREWALLS, "Azure Firewall", "Standard Deployment", 1.25)]
        self.assertEqual(self.of("usgovvirginia", FIREWALLS, items, firewall), 1.25)

    def test_a_region_of_another_cloud_never_gets_the_worldwide_price(self) -> None:
        """China's regions are priced apart, in another currency: the list has nothing for them."""
        prices, _ = self.prices({url("chinanorth3", NAT_GATEWAYS): {"Items": []}})
        with self.assertRaisesRegex(PriceNotFound, "no Standard Gateway list price in chinanorth3"):
            prices.hourly("chinanorth3", AzureMeter(NAT_GATEWAYS, "NAT Gateway", "Standard Gateway"))

    def test_a_plan_is_priced_by_its_system_and_its_sku(self) -> None:
        """The list writes P1v3 as P1 v3; Linux has a product of its own, and other products are Windows'."""
        items = [
            plan("Azure App Service Premium v3 Plan", "P1 v3", 0.315),
            plan("Azure App Service Premium v3 Plan - Linux", "P1 v3", 0.155),
        ]
        self.assertEqual(self.of("westeurope", APP_SERVICE, items, AzureMeter(APP_SERVICE, "Windows", "p1v3")), 0.315)
        self.assertEqual(self.of("westeurope", APP_SERVICE, items, AzureMeter(APP_SERVICE, "Linux", "p1v3")), 0.155)

    def test_a_dev_test_subscription_pays_the_dev_test_price_where_there_is_one(self) -> None:
        """P1v3 has one, 0.113, and S1 has none: it costs the same 0.1 as anywhere."""
        product = "Azure App Service Plan"
        items = [
            plan(product, "P1 v3", 0.315),
            plan(product, "P1 v3", 0.113, type="DevTestConsumption"),
            plan(product, "S1", 0.1),
        ]
        prices, server = self.prices({url("westeurope", APP_SERVICE): {"Items": items}})
        asked = [
            AzureMeter(APP_SERVICE, "Windows", "p1v3", dev_test=True),
            AzureMeter(APP_SERVICE, "Windows", "p1v3"),
            AzureMeter(APP_SERVICE, "Windows", "s1", dev_test=True),
        ]
        self.assertEqual([prices.hourly("westeurope", meter) for meter in asked], [0.113, 0.315, 0.1])
        # One read of the service's list in the region priced all three.
        self.assertEqual(len(server.urls), 1)

    def test_a_machine_is_priced_by_the_machine_prices(self) -> None:
        """A reserved machine's price comes from outside, and nothing is read for it."""
        asked: List[Tuple[str, str]] = []

        def machine(region: str, size: str) -> float:
            asked.append((region, size))
            return 0.192

        prices = AzureUnusedPrices(PriceServer({}), machine)
        self.assertEqual(prices.hourly("westeurope", AzureMeter(MACHINES, "", "Standard_D4s_v5")), 0.192)
        self.assertEqual(asked, [("westeurope", "Standard_D4s_v5")])

    def test_a_list_that_cannot_be_read_prices_nothing(self) -> None:
        """Its failure is the reason of everything it would price."""
        prices, _ = self.prices({url("westeurope", ADDRESSES): PriceListUnreachable("the price list is unreachable")})
        with self.assertRaisesRegex(PriceListUnreachable, "the price list is unreachable"):
            prices.hourly("westeurope", ADDRESS)


BALANCER = AwsMeter(ELB_PRICES, (("operation", "LoadBalancing:Application"),), "LoadBalancerUsage")


def products_argv(service: str, *terms: Tuple[str, str]) -> List[str]:
    """Give the Price List command for a service's products of eu-west-1 that match terms."""
    filters = [{"Type": "TERM_MATCH", "Field": f, "Value": v} for f, v in (("regionCode", "eu-west-1"), *terms)]
    listed = ("pricing", "get-products", "--service-code", service, "--format-version", "aws_v1")
    return aws(*listed, "--filters", json.dumps(filters), "--region", "us-east-1")


def product(usage: str, *prices: str, unit: str = "Hrs") -> str:
    """Make one Price List product of a usage type with its on-demand prices, as the text the Price List gives."""
    dimensions = {f"d{n}": {"unit": unit, "pricePerUnit": {"USD": price}} for n, price in enumerate(prices)}
    terms = {"OnDemand": {"term": {"priceDimensions": dimensions}}}
    return json.dumps({"product": {"attributes": {"usagetype": usage}}, "terms": terms})


class AwsUnusedPricesTest(CloudTestCase):
    """AwsUnusedPrices."""

    def prices(self, call: Call) -> AwsUnusedPrices:
        """Give the prices that call answers with."""
        host, _ = self.host([call])
        return AwsUnusedPrices(AwsCli(host, StartedCommands()))

    def of(self, products: Sequence[str]) -> float:
        """Give a load balancer's price where its list has products."""
        call = answer(products_argv(ELB_PRICES, ("operation", "LoadBalancing:Application")), {"PriceList": products})
        return self.prices(call).hourly("eu-west-1", BALANCER)

    def test_the_price_is_the_one_of_its_usage_type_in_the_region(self) -> None:
        """A usage type opens with its region, or with nothing in us-east-1."""
        for usage in "EU-LoadBalancerUsage", "APS3-LoadBalancerUsage", "LoadBalancerUsage":
            with self.subTest(usage):
                self.assertEqual(self.of([product(usage, "0.0252")]), 0.0252)

    def test_other_usage_types_have_prices_of_their_own(self) -> None:
        """A trust store, the customer's own premises, and what it handles, aren't a load balancer's hours."""
        others = [
            product("EU-TS-LoadBalancerUsage", "0.0056"),
            product("EU-Outposts-LoadBalancerUsage", "0.01"),
            product("TS-LoadBalancerUsage", "0.005"),
            product("EU-LCUUsage", "0.008"),
            product("EU-LoadBalancerUsage:reserved", "0.001"),
        ]
        self.assertEqual(self.of([*others, product("EU-LoadBalancerUsage", "0.0252")]), 0.0252)
        with self.assertRaises(PriceNotFound) as caught:
            self.of(others)
        self.assertEqual(str(caught.exception), "no LoadBalancerUsage list price in eu-west-1")

    def test_the_lowest_price_above_zero_by_the_hour_counts(self) -> None:
        """Free hours, a second rate and a price by the GB stand beside the price: 0, 0.03 and 0.001 beside 0.0252."""
        usage = "EU-LoadBalancerUsage"
        products = [product(usage, "0.0000000000", "0.0252", "0.03"), product(usage, "0.001", unit="GB")]
        self.assertEqual(self.of(products), 0.0252)

    def test_a_price_is_read_once_in_each_region(self) -> None:
        """The second balancer of the region asks nothing: there is one answer for both."""
        argv = products_argv(ELB_PRICES, ("operation", "LoadBalancing:Application"))
        prices = self.prices(answer(argv, {"PriceList": [product("EU-LoadBalancerUsage", "0.0252")]}))
        self.assertEqual([prices.hourly("eu-west-1", BALANCER) for _ in range(2)], [0.0252, 0.0252])

    def test_a_price_may_have_no_terms_but_its_region(self) -> None:
        """An idle address is priced by its usage type alone."""
        argv = products_argv(VPC_PRICES)
        used, idle = product("EU-PublicIPv4:InUseAddress", "0.004"), product("EU-PublicIPv4:IdleAddress", "0.005")
        prices = self.prices(answer(argv, {"PriceList": [used, idle]}))
        self.assertEqual(prices.hourly("eu-west-1", AwsMeter(VPC_PRICES, (), "PublicIPv4:IdleAddress")), 0.005)

    def test_a_list_that_cannot_be_read_prices_nothing(self) -> None:
        """Its failure is the reason of everything it would price."""
        denied = failing(products_argv(ELB_PRICES, ("operation", "LoadBalancing:Application")), "AccessDenied")
        with self.assertRaisesRegex(AccessDenied, "access denied"):
            self.prices(denied).hourly("eu-west-1", BALANCER)


if __name__ == "__main__":
    unittest.main()
