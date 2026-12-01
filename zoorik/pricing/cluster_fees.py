"""What AKS and EKS charge for a cluster itself per hour, from the public price lists, each region's read once.

A fee is the lowest positive price its region's list gives it.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Dict

from zoorik.cloud.aws import EKS_PRICES, AwsCli
from zoorik.cloud.fields import Record, listed
from zoorik.errors import PriceNotFound
from zoorik.pricing.retail import retail_items
from zoorik.system.http import HttpClient
from zoorik.system.memo import Memo

# The units of a price per hour, as the two clouds' lists write them.
PER_HOUR = ("1 Hour", "Hours", "hours")
# The Price List's operations that charge for an EKS cluster: the cluster, its extended support, a provisioned tier.
EKS_OPERATIONS = ("CreateOperation", "ExtendedSupport", "ProvisionedControlPlaneUsage")
# What their usage types hold ahead of the fee's name; those of a cluster on Outposts don't.
EKS_HOURS = "AmazonEKS-Hours:"
EKS_CLUSTER = "perCluster"
EKS_SUPPORT = "extendedSupport"


class AksFee(Enum):
    """A fee an AKS cluster pays, by the product and the meter that charge it."""

    STANDARD = ("Azure Kubernetes Service", "Standard Uptime SLA")
    LONG_TERM = ("Azure Kubernetes Service", "Standard Long Term Support")
    AUTOMATIC = ("Azure Kubernetes Service - Automatic", "Automatic Hosted Control Plane")


@dataclass(frozen=True)
class MeterPrice:
    """One meter's price in the Azure Retail Prices API, in US dollars."""

    product: str
    meter: str
    unit: str
    price: float


def meter_price(record: Record) -> MeterPrice:
    """Read one item of a region's AKS prices."""
    return MeterPrice(
        product=record.text("productName"),
        meter=record.text("meterName"),
        unit=record.text("unitOfMeasure"),
        price=record.number("unitPrice"),
    )


class AksFees:
    """What AKS charges for a cluster, from the Azure Retail Prices API."""

    def __init__(self, http: HttpClient) -> None:
        """Read prices through http."""
        self._http = http
        self._regions: Memo[str, Dict[AksFee, float]] = Memo(self._read_region)

    def hourly(self, region: str, fee: AksFee) -> float:
        """Give a fee's price."""
        price = self._regions.get(region).get(fee)
        if price is None:
            raise PriceNotFound(f"no list price for {fee.value[1]} in {region}")
        return price

    def _read_region(self, region: str) -> Dict[AksFee, float]:
        """Read the price of each fee in the region; an item that can't be read prices nothing."""
        query = f"armRegionName eq '{region}' and serviceName eq 'Azure Kubernetes Service'"
        fees = {fee.value: fee for fee in AksFee}
        lowest: Dict[AksFee, float] = {}
        for item in listed(retail_items(self._http, f"{query} and priceType eq 'Consumption'"), meter_price).read:
            fee = fees.get((item.product, item.meter))
            if fee is not None and item.unit in PER_HOUR and item.price > 0:
                lowest[fee] = min(item.price, lowest.get(fee, item.price))
        return lowest


class EksFees:
    """What EKS charges for a cluster, from the AWS Price List."""

    def __init__(self, aws: AwsCli) -> None:
        """Read prices through aws."""
        self._aws = aws
        self._regions: Memo[str, Dict[str, float]] = Memo(self._read_region)

    def cluster(self, region: str) -> float:
        """Give the price every cluster pays."""
        return self._hourly(region, EKS_CLUSTER)

    def support(self, region: str) -> float:
        """Give the price a cluster whose version is in extended support pays on top."""
        return self._hourly(region, EKS_SUPPORT)

    def tier(self, region: str, tier: str) -> float:
        """Give the price a cluster with a provisioned control plane pays on top, by its tier, such as tier-2xl."""
        return self._hourly(region, f"{tier.replace('tier-', '').upper()}-ProvisionedTier")

    def _hourly(self, region: str, name: str) -> float:
        """Give a fee's price, by its name in the usage types."""
        price = self._regions.get(region).get(name)
        if price is None:
            raise PriceNotFound(f"no list price for {EKS_PRICES} {name} in {region}")
        return price

    def _read_region(self, region: str) -> Dict[str, float]:
        """Read the price of each fee in the region."""
        lowest: Dict[str, float] = {}
        for operation in EKS_OPERATIONS:
            for product in self._aws.price_products(EKS_PRICES, (("regionCode", region), ("operation", operation))):
                name = product.attributes.get("usagetype", "").partition(EKS_HOURS)[2]
                for price in product.on_demand:
                    if name and price.unit in PER_HOUR and price.usd > 0:
                        lowest[name] = min(price.usd, lowest.get(name, price.usd))
        return lowest
