"""Machine list prices per hour: Azure's retail prices, and AWS's Price List and spot price history.

The rule for every machine type, with Linux or with Windows, is the lowest positive price the price list gives it. Each
region's list is read once, and so is its spot price history on AWS, where a spot price is the average, over the
region's zones, of each zone's latest price. What a 1-year commitment lowers a price to comes from the same lists, and
for a type that they sell on no reservation from the savings plans' prices.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Mapping, Optional, Protocol, Sequence, Set, Tuple

from zoorik.cloud.aws import EC2_PRICES, AwsCli, PriceDimension
from zoorik.cloud.fields import Record, listed
from zoorik.errors import PriceNotFound
from zoorik.pricing.billed import one_price
from zoorik.pricing.price_list import hourly_prices, lowest
from zoorik.pricing.retail import retail_items, savings_plan_items
from zoorik.system.clock import Clock
from zoorik.system.http import HttpClient
from zoorik.system.memo import Memo

HOURS_PER_MONTH = 730
# The hours of the year an Azure reservation's price is for.
HOURS_PER_YEAR = 8760
ONE_YEAR = "1 Year"
# A product that sells a machine type in Azure Cloud Services, or a whole host, holds one of these.
OTHER_PRODUCTS = ("Cloud Services", "CloudServices", "Dedicated Host", "DedicatedHost")
# One that sells it with Windows holds the first of these, or ends with the second.
WINDOWS = "Windows"
WINDOWS_ENDING = " Win"


class Capacity(Enum):
    """How a machine is bought: at its regular price, or as spot capacity the cloud may take back."""

    REGULAR = "regular"
    SPOT = "spot"


class System(Enum):
    """The operating system a machine's price holds: Linux, which costs nothing, or Windows with its licence."""

    LINUX = "Linux"
    WINDOWS = "Windows"


# A machine on shared hardware with no software in its price but its system, as the Price List names it.
ON_DEMAND_TERMS: Mapping[System, Tuple[Tuple[str, str], ...]] = {
    System.LINUX: (
        ("operatingSystem", "Linux"),
        ("tenancy", "Shared"),
        ("preInstalledSw", "NA"),
        ("capacitystatus", "Used"),
        ("operation", "RunInstances"),
    ),
    System.WINDOWS: (
        ("operatingSystem", "Windows"),
        ("tenancy", "Shared"),
        ("preInstalledSw", "NA"),
        ("capacitystatus", "Used"),
        ("operation", "RunInstances:0002"),
        ("licenseModel", "No License required"),
    ),
}
# The same machine as the spot price history names it.
SPOT_PRODUCTS: Mapping[System, str] = {System.LINUX: "Linux/UNIX", System.WINDOWS: "Windows"}


@dataclass(frozen=True)
class Committed:
    """What a 1-year commitment, with nothing paid upfront, lowers: a machine type's price per hour, and to what."""

    regular: float
    hourly: float


@dataclass(frozen=True)
class AllDay:
    """Machines of one type and system in a region that run every hour of the month at their regular price."""

    cloud: str
    region: str
    kind: str
    count: int
    system: System


class MachinePrices(Protocol):
    """A cloud's machine list prices."""

    def read(self, region: str) -> None:
        """Read the region's price list ahead of hourly; a failure is kept, and hourly raises it for each type."""

    def hourly(self, region: str, machine_type: str, capacity: Capacity, system: System) -> float:
        """Give the machine type's hourly list price; PriceNotFound when the price list has none."""

    def committed(self, region: str, machine_type: str, system: System) -> Committed:
        """Give what a 1-year commitment lowers; PriceNotFound when the price list sells the machine type on none."""


def missing(machine_type: str, region: str, capacity: Capacity, system: System) -> PriceNotFound:
    """Make the failure for a machine type the price list has no price for."""
    windows = "Windows " if system is System.WINDOWS else ""
    kind = "spot" if capacity is Capacity.SPOT else "list"
    return PriceNotFound(f"no {windows}{kind} price for {machine_type} in {region}")


def no_commitment(machine_type: str, region: str) -> PriceNotFound:
    """Make the failure for a machine type the price list sells on no 1-year commitment."""
    return PriceNotFound(f"no 1-year price for {machine_type} in {region}")


@dataclass(frozen=True)
class MachineItem:
    """One machine meter's price in the Azure Retail Prices API, in US dollars."""

    sku: str
    product: str
    meter: str
    unit: str
    price: float
    # The length of a reservation, whose price is for the whole of it; None for pay-as-you-go.
    reservation: Optional[str]
    # The name a bill gives the meter; None when the list gives none.
    meter_id: Optional[str]


def machine_item(record: Record) -> MachineItem:
    """Read one item of a region's machine prices."""
    return MachineItem(
        sku=record.text("armSkuName"),
        product=record.text("productName"),
        meter=record.text("meterName"),
        unit=record.text("unitOfMeasure"),
        price=record.number("unitPrice"),
        reservation=record.optional_text("reservationTerm"),
        meter_id=record.optional_text("meterId"),
    )


@dataclass(frozen=True)
class PlanItem:
    """One machine meter sold on savings plans in the Azure Retail Prices API."""

    item: MachineItem
    # Its price on the 1-year plan; None when it is on other plans only.
    one_year: Optional[float]


def plan_item(record: Record) -> PlanItem:
    """Read one item of a region's machine prices, with its savings plans; one on no plan can't be read."""
    plans = {plan.text("term"): plan.number("unitPrice") for plan in record.records("savingsPlan")}
    return PlanItem(machine_item(record), plans.get(ONE_YEAR))


def price_system(item: MachineItem) -> Optional[System]:
    """Give the system in a machine's price per hour; None for Cloud Services, a host, low priority and other prices."""
    other = "Low Priority" in item.meter or any(name in item.product for name in OTHER_PRODUCTS)
    if other or item.unit != "1 Hour" or item.price <= 0:
        return None
    windows = WINDOWS in item.product or item.product.endswith(WINDOWS_ENDING)
    return System.WINDOWS if windows else System.LINUX


def item_capacity(item: MachineItem) -> Capacity:
    """Give how a pay-as-you-go item's machine is bought."""
    return Capacity.SPOT if item.meter.endswith("Spot") else Capacity.REGULAR


@dataclass(frozen=True)
class MachineMeter:
    """What a meter of machines at their regular price charges an hour: the system in it, and the price without one."""

    system: System
    linux: float


# Regular and spot prices, by each machine type's name in lowercase.
AzureHourly = Mapping[Tuple[str, Capacity, System], float]


def machine_meters(items: Sequence[MachineItem], hourly: AzureHourly) -> Dict[str, MachineMeter]:
    """Give each meter of machines at their regular price, by its id in lowercase.

    The sizes that share a meter have one price.
    """
    found: Dict[str, Set[MachineMeter]] = {}
    for item in items:
        system = price_system(item)
        linux = hourly.get((item.sku.lower(), Capacity.REGULAR, System.LINUX))
        regular = item_capacity(item) is Capacity.REGULAR
        if system is not None and linux is not None and regular and item.meter_id is not None:
            found.setdefault(item.meter_id.lower(), set()).add(MachineMeter(system, linux))
    return one_price(found)


@dataclass(frozen=True)
class AzureMachines:
    """One region's machine list prices per hour on Azure."""

    hourly: AzureHourly
    # What an hour of a 1-year reservation costs, by each machine type's name in lowercase.
    reserved: Mapping[str, float]
    meters: Mapping[str, MachineMeter]


class AzureMachinePrices:
    """Azure's machine prices: each region's list in the Azure Retail Prices API, read once."""

    def __init__(self, http: HttpClient) -> None:
        """Read prices through http."""
        self._http = http
        self._regions: Memo[str, AzureMachines] = Memo(self._read_region)
        self._plans: Memo[str, Dict[str, float]] = Memo(self._read_plans)

    def read(self, region: str) -> None:
        """Read the region's list, which holds every machine type at its regular price and at spot."""
        self._regions.fill(region)

    def hourly(self, region: str, machine_type: str, capacity: Capacity, system: System) -> float:
        """Give the machine type's lowest regular or spot price, whichever case its name is written in."""
        price = self._regions.get(region).hourly.get((machine_type.lower(), capacity, system))
        if price is None:
            raise missing(machine_type, region, capacity, system)
        return price

    def committed(self, region: str, machine_type: str, system: System) -> Committed:
        """Give what a reservation lowers, or a savings plan where the type has none: the Linux price, on any system.

        Neither pays for the Windows licence. A plan's price is never below the reservation's.
        """
        regular = self.hourly(region, machine_type, Capacity.REGULAR, System.LINUX)
        hourly = self._regions.get(region).reserved.get(machine_type.lower())
        if hourly is None:
            hourly = self._plans.get(region).get(machine_type.lower())
        if hourly is None:
            raise no_commitment(machine_type, region)
        return Committed(regular, hourly)

    def meters(self, region: str) -> Mapping[str, MachineMeter]:
        """Give the region's meters of machines at their regular price, by the id a bill names them by, in lowercase."""
        return self._regions.get(region).meters

    def _read_region(self, region: str) -> AzureMachines:
        """Read the lowest price of every machine type in the region, regular, spot and reserved for a year.

        The filter names no machine type: the API refuses one of more than 20 comparisons, and compares with case. An
        item that can't be read prices nothing.
        """
        query = (
            f"armRegionName eq '{region}' and serviceName eq 'Virtual Machines' and "
            f"(priceType eq 'Consumption' or (priceType eq 'Reservation' and reservationTerm eq '{ONE_YEAR}'))"
        )
        hourly: Dict[Tuple[str, Capacity, System], float] = {}
        reserved: Dict[str, float] = {}
        items = listed(retail_items(self._http, query), machine_item).read
        for item in items:
            system = price_system(item)
            if system is None:
                continue
            name = item.sku.lower()
            if item.reservation is None:
                key = (name, item_capacity(item), system)
                hourly[key] = min(item.price, hourly.get(key, item.price))
            else:
                price = item.price / HOURS_PER_YEAR
                reserved[name] = min(price, reserved.get(name, price))
        return AzureMachines(hourly, reserved, machine_meters(items, hourly))

    def _read_plans(self, region: str) -> Dict[str, float]:
        """Read every machine type's lowest positive price per hour on a 1-year savings plan, by its lowercase name."""
        query = f"armRegionName eq '{region}' and serviceName eq 'Virtual Machines' and priceType eq 'Consumption'"
        plans: Dict[str, float] = {}
        for found in listed(savings_plan_items(self._http, query), plan_item).read:
            name, price = found.item.sku.lower(), found.one_year
            regular = item_capacity(found.item) is Capacity.REGULAR
            if price is not None and price > 0 and regular and price_system(found.item) is System.LINUX:
                plans[name] = min(price, plans.get(name, price))
        return plans


@dataclass(frozen=True)
class AwsMachine:
    """One machine type's list prices per hour in a region and with one system: on demand, and for a year."""

    on_demand: float
    # As a Reserved Instance, with nothing paid upfront; None for a type sold on no such term.
    one_year: Optional[float]
    # What a bill and the savings plans call an hour of it.
    usage_type: str


@dataclass(frozen=True)
class AwsMachines:
    """One region's machine list prices on AWS with one system: by machine type, and by the usage type a bill names."""

    types: Mapping[str, AwsMachine]
    usage: Mapping[str, PriceDimension]


class AwsMachinePrices:
    """AWS's machine prices: the region's Price List and its spot price history for each system, each read once."""

    def __init__(self, aws: AwsCli, clock: Clock) -> None:
        """Read prices through aws; spot prices are those in effect at clock's time."""
        self._aws = aws
        self._clock = clock
        self._listed: Memo[Tuple[str, System], AwsMachines] = Memo(self._read_list)
        self._spot: Memo[Tuple[str, System], Dict[str, float]] = Memo(self._read_spot)

    def read(self, region: str) -> None:
        """Read the region's list of Linux machines, which holds every machine type; the others wait for hourly."""
        self._listed.fill((region, System.LINUX))

    def hourly(self, region: str, machine_type: str, capacity: Capacity, system: System) -> float:
        """Give the machine type's lowest on-demand price, or its spot price."""
        if capacity is Capacity.SPOT:
            price = self._spot.get((region, system)).get(machine_type)
        else:
            machine = self._listed.get((region, system)).types.get(machine_type)
            price = None if machine is None else machine.on_demand
        if price is None:
            raise missing(machine_type, region, capacity, system)
        return price

    def committed(self, region: str, machine_type: str, system: System) -> Committed:
        """Give what a 1-year EC2 Instance Savings Plan lowers: the on-demand price with the same system.

        A standard Reserved Instance costs the same, so the plan's price is read only for a type that has none of these,
        as the newest have.
        """
        machine = self._listed.get((region, system)).types.get(machine_type)
        if machine is None:
            raise no_commitment(machine_type, region)
        hourly = self._on_plan(machine, system) if machine.one_year is None else machine.one_year
        if hourly is None:
            raise no_commitment(machine_type, region)
        return Committed(machine.on_demand, hourly)

    def _on_plan(self, machine: AwsMachine, system: System) -> Optional[float]:
        """Give a machine type's lowest price on a 1-year EC2 Instance Savings Plan; None when it is on none."""
        operation = dict(ON_DEMAND_TERMS[system])["operation"]
        return lowest(hourly_prices(self._aws.plan_prices(machine.usage_type, operation)))

    def usage(self, region: str, system: System) -> Mapping[str, PriceDimension]:
        """Give the on-demand price of each usage type of the region's machines, as a bill names it."""
        return self._listed.get((region, system)).usage

    def _read_list(self, key: Tuple[str, System]) -> AwsMachines:
        """Read the lowest positive prices per hour of every machine type in the region, with one system.

        A product that names no machine type prices nothing.
        """
        region, system = key
        on_demand: Dict[str, List[PriceDimension]] = {}
        one_year: Dict[str, List[PriceDimension]] = {}
        usage: Dict[str, Set[PriceDimension]] = {}
        usage_types: Dict[str, str] = {}
        for product in self._aws.price_products(EC2_PRICES, (("regionCode", region), *ON_DEMAND_TERMS[system])):
            machine_type, regular = product.attributes.get("instanceType"), hourly_prices(product.on_demand)
            usage_type = product.attributes.get("usagetype", "")
            if machine_type is not None:
                usage_types[machine_type] = usage_type
                on_demand.setdefault(machine_type, []).extend(regular)
                one_year.setdefault(machine_type, []).extend(hourly_prices(product.one_year))
            usage.setdefault(usage_type, set()).update(regular)
        prices = {kind: lowest(found) for kind, found in on_demand.items()}
        types = {
            kind: AwsMachine(price, lowest(one_year[kind]), usage_types[kind])
            for kind, price in prices.items()
            if price is not None
        }
        return AwsMachines(types, one_price(usage))

    def _read_spot(self, key: Tuple[str, System]) -> Dict[str, float]:
        """Read each machine type's spot price: the average over the region's zones of each zone's latest price."""
        region, system = key
        history = self._aws.spot_prices(region, SPOT_PRODUCTS[system], self._clock.now())
        latest: Dict[str, Dict[str, float]] = {}
        for entry in sorted(history, key=lambda each: each.stamp):
            latest.setdefault(entry.machine_type, {})[entry.zone] = entry.price
        return {kind: sum(zones.values()) / len(zones) for kind, zones in latest.items()}
