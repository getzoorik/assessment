"""The hourly list prices of resources that are charged for though nothing uses them, each read once.

A price is the lowest positive one its list gives. Azure lists its load balancers and NAT gateways once for all its
regions, and once for its US Government regions.
"""

import re
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Protocol, Tuple, TypeVar

from zoorik.cloud.aws import AwsCli
from zoorik.cloud.fields import Record, listed
from zoorik.errors import PriceNotFound
from zoorik.pricing.retail import retail_items
from zoorik.system.http import HttpClient
from zoorik.system.memo import Memo

Meter = TypeVar("Meter")
AskedMeter_contra = TypeVar("AskedMeter_contra", contravariant=True)

# The services of the Azure list.
ADDRESSES = "Virtual Network"
BALANCERS = "Load Balancer"
NAT_GATEWAYS = "NAT Gateway"
VPN_GATEWAYS = "VPN Gateway"
APP_GATEWAYS = "Application Gateway"
FIREWALLS = "Azure Firewall"
APP_SERVICE = "Azure App Service"
FUNCTIONS = "Functions"
LOGIC_APPS = "Logic Apps"
MACHINES = "Virtual Machines"
# The services the list prices for all regions at once, under these names.
WORLDWIDE = (BALANCERS, NAT_GATEWAYS)
ALL_REGIONS = "Global"
US_GOVERNMENT = "US Gov"
US_GOVERNMENT_REGIONS = ("usgov", "usdod")
# The clouds of their own whose regions the list doesn't have.
OTHER_CLOUDS = ("china",)
REGULAR = "Consumption"
DEV_TEST = "DevTestConsumption"
AZURE_UNITS = ("1 Hour", "1/Hour", "1 GiB Hour")
LINUX_ENDING = " - Linux"
# The services of the AWS list, besides EC2.
ELB_PRICES = "AWSELB"
VPC_PRICES = "AmazonVPC"
# A usage type opens with its region, such as EU- or APS3-, or with nothing in us-east-1. Outposts-, for a load balancer
# on the customer's own premises, and TS-, for a trust store, are other prices.
USAGE_REGION = r"(?:EU-|[A-Z]{3}\d+-)?"


class UnusedPrices(Protocol[AskedMeter_contra]):
    """A cloud's hourly list prices."""

    def hourly(self, region: str, meter: AskedMeter_contra) -> float:
        """Give the meter's hourly list price in a region; PriceNotFound when the list has none."""


@dataclass(frozen=True)
class AzureMeter:
    """One price of the Azure list: its service, product and name; an App Service plan's are its system and its SKU."""

    service: str
    product: str
    name: str
    # The rate of a subscription for development and testing, where the list has one.
    dev_test: bool = False


@dataclass(frozen=True)
class AwsMeter:
    """One price of the AWS list: its service, the fields that narrow the list to it, and its usage type."""

    service: str
    terms: Tuple[Tuple[str, str], ...]
    usage: str


@dataclass(frozen=True)
class AzureItem:
    """One price of a service in a region, in US dollars an hour."""

    kind: str
    product: str
    name: str
    usd: float


# A service, and the region whose list prices it.
ServiceList = Tuple[str, str]
# A service's prices, by their kind (regular or Dev/Test), product and name.
AzurePrices = Dict[Tuple[str, str, str], float]


def list_region(service: str, region: str) -> str:
    """Give the region whose list prices the service in region."""
    if service not in WORLDWIDE or region.startswith(OTHER_CLOUDS):
        return region
    return US_GOVERNMENT if region.startswith(US_GOVERNMENT_REGIONS) else ALL_REGIONS


def azure_item(record: Record) -> AzureItem:
    """Read one item of a service's prices; one that isn't charged by the hour costs nothing an hour."""
    product, name = record.text("productName"), record.text("meterName")
    if record.text("serviceName") == APP_SERVICE:
        # A plan's meters are named in two ways; its SKU, such as P1 v3, is named in one.
        product = "Linux" if product.endswith(LINUX_ENDING) else "Windows"
        name = record.text("skuName").replace(" ", "").lower()
    by_hour = record.text("unitOfMeasure") in AZURE_UNITS
    return AzureItem(record.text("type"), product, name, record.number("unitPrice") if by_hour else 0.0)


class AzureUnusedPrices:
    """Azure's hourly list prices: each service's list in each region, in the Azure Retail Prices API."""

    def __init__(self, http: HttpClient, machine: Callable[[str, str], float]) -> None:
        """Read prices through http; machine gives the hourly price of a region's VM size."""
        self._http = http
        self._machine = machine
        self._lists: Memo[ServiceList, AzurePrices] = Memo(self._read)

    def hourly(self, region: str, meter: AzureMeter) -> float:
        """Give the meter's hourly list price in a region; PriceNotFound when the list has none."""
        if meter.service == MACHINES:
            return self._machine(region, meter.name)
        prices = self._lists.get((meter.service, list_region(meter.service, region)))
        for kind in (DEV_TEST, REGULAR) if meter.dev_test else (REGULAR,):
            price = prices.get((kind, meter.product, meter.name))
            if price is not None:
                return price
        raise PriceNotFound(f"no {meter.name} list price in {region}")

    def _read(self, key: ServiceList) -> AzurePrices:
        """Read the lowest positive price of each of a service's meters in a region; an unreadable item prices none."""
        service, region = key
        kinds = f"(priceType eq '{REGULAR}' or priceType eq '{DEV_TEST}')"
        query = f"armRegionName eq '{region}' and serviceName eq '{service}' and {kinds}"
        lowest: AzurePrices = {}
        for item in listed(retail_items(self._http, query), azure_item).read:
            if item.usd > 0:
                named = (item.kind, item.product, item.name)
                lowest[named] = min(item.usd, lowest.get(named, item.usd))
        return lowest


class AwsUnusedPrices:
    """AWS's hourly list prices, in the Price List."""

    def __init__(self, aws: AwsCli) -> None:
        """Read prices through aws."""
        self._aws = aws
        self._prices: Memo[Tuple[str, AwsMeter], Optional[float]] = Memo(self._read)

    def hourly(self, region: str, meter: AwsMeter) -> float:
        """Give the meter's hourly list price in a region; PriceNotFound when the list has none."""
        price = self._prices.get((region, meter))
        if price is None:
            raise PriceNotFound(f"no {meter.usage} list price in {region}")
        return price

    def _read(self, key: Tuple[str, AwsMeter]) -> Optional[float]:
        """Read the lowest positive price an hour of one usage type in a region; None when the list has none."""
        region, meter = key
        usage = re.compile(USAGE_REGION + re.escape(meter.usage))
        prices: List[float] = []
        for product in self._aws.price_products(meter.service, (("regionCode", region), *meter.terms)):
            if usage.fullmatch(product.attributes.get("usagetype", "")):
                prices += [price.usd for price in product.on_demand if price.unit == "Hrs" and price.usd > 0]
        return min(prices, default=None)
