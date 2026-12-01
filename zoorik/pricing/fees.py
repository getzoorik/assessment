"""The fees a machine pays, from the public price lists, each region's read once.

Defender for Containers charges for each vCPU of an AKS machine, and EKS Auto Mode for each machine it runs, by its
type. Each fee is the lowest positive price an hour that its region's list gives it.
"""

from typing import Dict, List, Mapping, Tuple

from zoorik.cloud.aws import EKS_PRICES, AwsCli
from zoorik.cloud.fields import Record, listed
from zoorik.errors import PriceNotFound
from zoorik.pricing.retail import retail_items
from zoorik.system.http import HttpClient
from zoorik.system.memo import Memo

# The product and the meter that charge a vCPU that Defender for Containers covers, and the meter's unit.
DEFENDER = "Microsoft Defender for Containers"
DEFENDER_VCPU = "Standard vCore vCore Pack"
DEFENDER_UNIT = "1/Hour"
# The Price List's operation that charges for a machine that EKS Auto Mode runs, and its unit.
AUTO_MODE_USAGE = "EKSAutoUsage"
AUTO_MODE_UNIT = "hours"


class AzureFees:
    """What an AKS machine pays besides its price, from the Azure Retail Prices API."""

    def __init__(self, http: HttpClient) -> None:
        """Read prices through http."""
        self._http = http
        self._regions: Memo[str, float] = Memo(self._read_region)

    def defender(self, region: str) -> float:
        """Give what Defender for Containers charges for a vCPU; PriceNotFound when the price list has no price."""
        return self._regions.get(region)

    def _read_region(self, region: str) -> float:
        """Read the region's price of a vCPU; an item that can't be read prices nothing."""
        query = (
            f"armRegionName eq '{region}' and productName eq '{DEFENDER}' and meterName eq '{DEFENDER_VCPU}'"
            " and priceType eq 'Consumption'"
        )
        items = listed(retail_items(self._http, query), _unit_price).read
        prices = [price for unit, price in items if unit == DEFENDER_UNIT and price > 0]
        if not prices:
            raise PriceNotFound(f"no list price in {region}")
        return min(prices)


def _unit_price(record: Record) -> Tuple[str, float]:
    """Read an item's unit and price."""
    return (record.text("unitOfMeasure"), record.number("unitPrice"))


class AwsFees:
    """What an EKS machine pays besides its price, from the AWS Price List."""

    def __init__(self, aws: AwsCli) -> None:
        """Read prices through aws."""
        self._aws = aws
        self._regions: Memo[str, Mapping[str, float]] = Memo(self._read_region)

    def auto_mode(self, region: str) -> Mapping[str, float]:
        """Give EKS Auto Mode's fee by machine type, for those it runs; PriceNotFound when the price list has none."""
        return self._regions.get(region)

    def _read_region(self, region: str) -> Dict[str, float]:
        """Read the region's fees."""
        found: Dict[str, List[float]] = {}
        terms = (("regionCode", region), ("operation", AUTO_MODE_USAGE))
        for product in self._aws.price_products(EKS_PRICES, terms):
            machine_type = product.attributes.get("instancetype")
            hourly = [price.usd for price in product.on_demand if price.unit == AUTO_MODE_UNIT and price.usd > 0]
            if machine_type is not None and hourly:
                found.setdefault(machine_type, []).extend(hourly)
        if not found:
            raise PriceNotFound(f"no list price in {region}")
        return {kind: min(prices) for kind, prices in found.items()}
