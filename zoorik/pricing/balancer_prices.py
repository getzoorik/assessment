"""Application Load Balancer list prices per hour, from the AWS Price List, read once per region."""

from dataclasses import dataclass
from typing import List

from zoorik.cloud.aws import AwsCli
from zoorik.errors import PriceNotFound
from zoorik.system.memo import Memo

# The Price List's code for Elastic Load Balancing, and what it calls an Application Load Balancer's charges.
BALANCER_PRICES = "AWSELB"
OPERATION = "LoadBalancing:Application"
HOUR_USAGE = "LoadBalancerUsage"
UNIT_USAGE = "LCUUsage"
# A usage type may start with its region's short name, such as EU-LoadBalancerUsage; with one of these it is a trust
# store's or a load balancer's on the customer's own hardware.
OTHER_USAGE = frozenset(("TS", "Outposts"))


@dataclass(frozen=True)
class BalancerRate:
    """What an Application Load Balancer costs: an hour of it, and an hour of each capacity unit it uses."""

    hour: float
    unit: float


class BalancerPrices:
    """AWS's Application Load Balancer prices."""

    def __init__(self, aws: AwsCli) -> None:
        """Read each region's prices through aws, once."""
        self._aws = aws
        self._regions: Memo[str, BalancerRate] = Memo(self._read)

    def rate(self, region: str) -> BalancerRate:
        """Give the region's prices; PriceNotFound when its price list doesn't have both."""
        return self._regions.get(region)

    def _read(self, region: str) -> BalancerRate:
        """Read the region's prices: of an hour the lowest one above 0, and of a unit, which is a cost, the highest."""
        hours: List[float] = []
        units: List[float] = []
        for product in self._aws.price_products(BALANCER_PRICES, (("regionCode", region), ("operation", OPERATION))):
            *before, usage = product.attributes.get("usagetype", "").split("-")
            if OTHER_USAGE.intersection(before):
                continue
            prices = [dimension.usd for dimension in product.on_demand if dimension.usd > 0]
            if usage == HOUR_USAGE:
                hours += prices
            elif usage == UNIT_USAGE:
                units += prices
        if not hours or not units:
            raise PriceNotFound(f"no Application Load Balancer list price in {region}")
        return BalancerRate(min(hours), max(units))
