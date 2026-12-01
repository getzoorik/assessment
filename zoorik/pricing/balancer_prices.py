"""Application Load Balancer list prices per hour, from the AWS Price List."""

from dataclasses import dataclass

from zoorik.errors import PriceNotFound
from zoorik.pricing.price_list import BALANCER_HOURS, ELB_PRICES, PriceList, hourly_prices, lowest

# The operation that charges for an Application Load Balancer, and what its usage types call a capacity unit's hour.
APP_BALANCERS = (("operation", "LoadBalancing:Application"),)
UNIT_HOURS = "LCUUsage"


@dataclass(frozen=True)
class BalancerRate:
    """What an Application Load Balancer costs: an hour of it, and an hour of each capacity unit it uses."""

    hour: float
    unit: float


class BalancerPrices:
    """AWS's Application Load Balancer prices."""

    def __init__(self, listed: PriceList) -> None:
        """Take the prices from listed."""
        self._listed = listed

    def rate(self, region: str) -> BalancerRate:
        """Give the region's prices; PriceNotFound when its price list doesn't have both.

        Of an hour that is the lowest one above 0, and of a unit, which is a cost, the highest.
        """
        hours, units = (
            self._listed.prices(ELB_PRICES, region, APP_BALANCERS, usage) for usage in (BALANCER_HOURS, UNIT_HOURS)
        )
        hour = lowest(hourly_prices(hours))
        unit = max((price.usd for price in units), default=0.0)
        if hour is None or unit <= 0:
            raise PriceNotFound(f"no Application Load Balancer list price in {region}")
        return BalancerRate(hour, unit)
