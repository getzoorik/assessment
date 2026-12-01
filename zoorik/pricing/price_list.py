"""The AWS Price List, which every AWS price list reads: what is charged by the hour, and by which usage type."""

import re
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from zoorik.cloud.aws import AwsCli, PriceDimension
from zoorik.system.memo import Memo

# How a product says that it is charged by the hour.
HOUR_UNITS = ("Hrs", "Hours", "hours")
# The service of the load balancers, and what its usage types call an hour of one.
ELB_PRICES = "AWSELB"
BALANCER_HOURS = "LoadBalancerUsage"
# A usage type opens with its region, such as EU- or APS3-, or with nothing in us-east-1. What else it may open with is
# another charge: Outposts- for what stands on the customer's own premises, TS- for a trust store.
USAGE_REGION = re.compile(r"(?:EU|[A-Z]{3}\d+)-")

# A service, its region, and the fields that narrow its list.
ListKey = Tuple[str, str, Tuple[Tuple[str, str], ...]]


def hourly_prices(prices: Iterable[PriceDimension]) -> List[PriceDimension]:
    """Give the positive prices per hour."""
    return [price for price in prices if price.unit in HOUR_UNITS and price.usd > 0]


def lowest(prices: Iterable[PriceDimension]) -> Optional[float]:
    """Give the lowest price; None when there is none."""
    return min((price.usd for price in prices), default=None)


class PriceList:
    """The on-demand prices of services in regions, by their usage type without its region."""

    def __init__(self, aws: AwsCli) -> None:
        """Read each list through aws, once."""
        self._aws = aws
        self._lists: Memo[ListKey, Mapping[str, Sequence[PriceDimension]]] = Memo(self._read)

    def prices(
        self, service: str, region: str, terms: Tuple[Tuple[str, str], ...], usage: str
    ) -> Sequence[PriceDimension]:
        """Give the prices of a usage type in the region, from the service's list that terms narrow."""
        return self._lists.get((service, region, terms)).get(usage, ())

    def _read(self, key: ListKey) -> Dict[str, List[PriceDimension]]:
        """Read one list."""
        service, region, terms = key
        found: Dict[str, List[PriceDimension]] = {}
        for product in self._aws.price_products(service, (("regionCode", region), *terms)):
            usage = product.attributes.get("usagetype", "")
            start = USAGE_REGION.match(usage)
            found.setdefault(usage[start.end() :] if start else usage, []).extend(product.on_demand)
        return found
