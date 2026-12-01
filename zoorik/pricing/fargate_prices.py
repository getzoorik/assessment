"""Fargate list prices per hour for EKS pods, from the AWS Price List, read once per region."""

from dataclasses import dataclass
from typing import List

from zoorik.cloud.aws import EKS_PRICES, AwsCli
from zoorik.errors import PriceNotFound
from zoorik.system.memo import Memo

# What the Price List calls the two products of a region that Fargate is charged by, and their unit.
TENANCY = "Shared"
VCPU = ("cputype", "perCPU")
GB = ("memorytype", "perGB")
UNIT = "hours"


@dataclass(frozen=True)
class FargateRate:
    """What a pod on Fargate costs an hour: each vCPU and each GB of memory of its size."""

    vcpu: float
    gb: float


class FargatePrices:
    """AWS's Fargate prices for EKS pods."""

    def __init__(self, aws: AwsCli) -> None:
        """Read each region's prices through aws, once."""
        self._aws = aws
        self._regions: Memo[str, FargateRate] = Memo(self._read)

    def rate(self, region: str) -> FargateRate:
        """Give the region's prices; PriceNotFound when its price list doesn't have both."""
        return self._regions.get(region)

    def _read(self, region: str) -> FargateRate:
        """Read the region's prices, of each the lowest one above 0."""
        vcpu: List[float] = []
        gb: List[float] = []
        for product in self._aws.price_products(EKS_PRICES, (("regionCode", region), ("tenancy", TENANCY))):
            for (attribute, value), prices in ((VCPU, vcpu), (GB, gb)):
                if product.attributes.get(attribute) == value:
                    prices += [price.usd for price in product.on_demand if price.unit == UNIT and price.usd > 0]
        if not vcpu or not gb:
            raise PriceNotFound(f"no Fargate list price in {region}")
        return FargateRate(min(vcpu), min(gb))
