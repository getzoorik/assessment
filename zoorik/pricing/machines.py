"""Machine list prices per hour: Azure's retail prices, and AWS's Price List and spot price history.

The rule for every machine type is the lowest positive price the price list gives it. Each region's list is read
once, and so is its spot price history on AWS, where a spot price is the average, over the region's zones, of each
zone's latest price.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Protocol, Tuple

from zoorik.cloud.aws import EC2_PRICES, AwsCli
from zoorik.cloud.fields import Record, listed
from zoorik.errors import PriceNotFound
from zoorik.pricing.retail import retail_items
from zoorik.system.clock import Clock
from zoorik.system.http import HttpClient
from zoorik.system.memo import Memo

HOURS_PER_MONTH = 730
# A Linux machine on shared hardware with no software in its price, as the Price List names it.
ON_DEMAND_TERMS = (
    ("operatingSystem", "Linux"),
    ("tenancy", "Shared"),
    ("preInstalledSw", "NA"),
    ("capacitystatus", "Used"),
    ("operation", "RunInstances"),
)
# The products that sell a machine type with Windows, or in Azure Cloud Services, hold one of these or end so.
OTHER_PRODUCTS = ("Windows", "Cloud Services", "CloudServices")
WINDOWS_ENDING = " Win"


class Capacity(Enum):
    """How a machine is bought: at its regular price, or as spot capacity the cloud may take back."""

    REGULAR = "regular"
    SPOT = "spot"


class MachinePrices(Protocol):
    """A cloud's machine list prices."""

    def read(self, region: str) -> None:
        """Read the region's price list ahead of hourly; a failure is kept, and hourly raises it for each type."""

    def hourly(self, region: str, machine_type: str, capacity: Capacity) -> float:
        """Give the machine type's hourly list price; PriceNotFound when the price list has none."""


def missing(machine_type: str, region: str, capacity: Capacity) -> PriceNotFound:
    """Make the failure for a machine type the price list has no price for."""
    kind = "spot" if capacity is Capacity.SPOT else "list"
    return PriceNotFound(f"no {kind} price for {machine_type} in {region}")


@dataclass(frozen=True)
class MachineItem:
    """One machine meter's price in the Azure Retail Prices API, in US dollars."""

    sku: str
    product: str
    meter: str
    unit: str
    price: float


def machine_item(record: Record) -> MachineItem:
    """Read one item of a region's machine prices."""
    return MachineItem(
        sku=record.text("armSkuName"),
        product=record.text("productName"),
        meter=record.text("meterName"),
        unit=record.text("unitOfMeasure"),
        price=record.number("unitPrice"),
    )


def linux_hourly(item: MachineItem) -> bool:
    """Tell whether an item is a Linux machine's price per hour; Windows, Cloud Services and low priority are not."""
    other = item.product.endswith(WINDOWS_ENDING) or any(name in item.product for name in OTHER_PRODUCTS)
    return not other and "Low Priority" not in item.meter and item.unit == "1 Hour" and item.price > 0


class AzureMachinePrices:
    """Azure's machine prices: each region's list in the Azure Retail Prices API, read once."""

    def __init__(self, http: HttpClient) -> None:
        """Read prices through http."""
        self._http = http
        self._regions: Memo[str, Dict[Tuple[str, Capacity], float]] = Memo(self._read_region)

    def read(self, region: str) -> None:
        """Read the region's list, which holds every machine type at its regular price and at spot."""
        self._regions.fill(region)

    def hourly(self, region: str, machine_type: str, capacity: Capacity) -> float:
        """Give the machine type's lowest regular or spot price, whichever case its name is written in."""
        price = self._regions.get(region).get((machine_type.lower(), capacity))
        if price is None:
            raise missing(machine_type, region, capacity)
        return price

    def _read_region(self, region: str) -> Dict[Tuple[str, Capacity], float]:
        """Read the lowest price of every machine type in the region, regular and spot, by its name in lowercase.

        The filter names no machine type: the API refuses one of more than 20 comparisons, and compares with case. An
        item that can't be read prices nothing.
        """
        query = f"armRegionName eq '{region}' and serviceName eq 'Virtual Machines' and priceType eq 'Consumption'"
        lowest: Dict[Tuple[str, Capacity], float] = {}
        for item in listed(retail_items(self._http, query), machine_item).read:
            if linux_hourly(item):
                capacity = Capacity.SPOT if item.meter.endswith("Spot") else Capacity.REGULAR
                key = (item.sku.lower(), capacity)
                lowest[key] = min(item.price, lowest.get(key, item.price))
        return lowest


class AwsMachinePrices:
    """AWS's machine prices: the region's on-demand Price List and its spot price history, each read once."""

    def __init__(self, aws: AwsCli, clock: Clock) -> None:
        """Read prices through aws; spot prices are those in effect at clock's time."""
        self._aws = aws
        self._clock = clock
        self._regular: Memo[str, Dict[str, float]] = Memo(self._read_region)
        self._spot: Memo[str, Dict[str, float]] = Memo(self._read_spot)

    def read(self, region: str) -> None:
        """Read the region's on-demand price list, which holds every machine type; spot prices wait for hourly."""
        self._regular.fill(region)

    def hourly(self, region: str, machine_type: str, capacity: Capacity) -> float:
        """Give the machine type's lowest on-demand price, or its spot price."""
        prices = self._spot.get(region) if capacity is Capacity.SPOT else self._regular.get(region)
        if machine_type not in prices:
            raise missing(machine_type, region, capacity)
        return prices[machine_type]

    def _read_region(self, region: str) -> Dict[str, float]:
        """Read the lowest positive on-demand price per hour of every machine type in the region.

        A product that names no machine type prices nothing.
        """
        found: Dict[str, List[float]] = {}
        for product in self._aws.price_products(EC2_PRICES, (("regionCode", region), *ON_DEMAND_TERMS)):
            machine_type = product.attributes.get("instanceType")
            hourly = [price.usd for price in product.on_demand if price.unit == "Hrs" and price.usd > 0]
            if machine_type is not None and hourly:
                found.setdefault(machine_type, []).extend(hourly)
        return {kind: min(prices) for kind, prices in found.items()}

    def _read_spot(self, region: str) -> Dict[str, float]:
        """Read each machine type's spot price: the average over the region's zones of each zone's latest price."""
        latest: Dict[str, Dict[str, float]] = {}
        for entry in sorted(self._aws.spot_prices(region, self._clock.now()), key=lambda each: each.stamp):
            latest.setdefault(entry.machine_type, {})[entry.zone] = entry.price
        return {kind: sum(zones.values()) / len(zones) for kind, zones in latest.items()}
