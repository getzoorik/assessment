"""The fees a cluster and its machines pay besides the machines' prices, from the public price lists, each read once.

AKS and EKS charge for a cluster itself. Defender for Containers charges for each vCPU of an AKS machine, and EKS Auto
Mode for each machine it runs, by its type. A fee is the lowest positive price an hour that its region's list gives it.
"""

from enum import Enum
from typing import Dict, List, Mapping, Sequence

from zoorik.cloud.aws import EKS_PRICES, AwsCli, PriceDimension, PriceProduct
from zoorik.errors import PriceNotFound
from zoorik.pricing.price_list import hourly_prices, lowest
from zoorik.pricing.retail import hourly_items
from zoorik.system.http import HttpClient
from zoorik.system.memo import Memo

# The product and the meter that charge a vCPU that Defender for Containers covers.
DEFENDER = "Microsoft Defender for Containers"
DEFENDER_VCPU = "Standard vCore vCore Pack"
# The Price List's operation that charges for a machine that EKS Auto Mode runs.
AUTO_MODE_USAGE = "EKSAutoUsage"
# Its operations that charge for an EKS cluster: the cluster, its extended support, a provisioned tier.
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


class AzureFees:
    """What AKS charges for a cluster, and what an AKS machine pays besides its price, from the Retail Prices API."""

    def __init__(self, http: HttpClient) -> None:
        """Read prices through http."""
        self._http = http
        self._clusters: Memo[str, Dict[AksFee, float]] = Memo(self._read_clusters)
        self._defender: Memo[str, float] = Memo(self._read_defender)

    def cluster(self, region: str, fee: AksFee) -> float:
        """Give a cluster's fee; PriceNotFound when the price list has none."""
        price = self._clusters.get(region).get(fee)
        if price is None:
            raise PriceNotFound(f"no list price for {fee.value[1]} in {region}")
        return price

    def defender(self, region: str) -> float:
        """Give what Defender for Containers charges for a vCPU; PriceNotFound when the price list has no price."""
        return self._defender.get(region)

    def _read_clusters(self, region: str) -> Dict[AksFee, float]:
        """Read the price of each fee a cluster may pay in the region."""
        query = f"armRegionName eq '{region}' and serviceName eq 'Azure Kubernetes Service'"
        fees = {fee.value: fee for fee in AksFee}
        lowest: Dict[AksFee, float] = {}
        for item in hourly_items(self._http, f"{query} and priceType eq 'Consumption'"):
            fee = fees.get((item.product, item.meter))
            if fee is not None:
                lowest[fee] = min(item.usd, lowest.get(fee, item.usd))
        return lowest

    def _read_defender(self, region: str) -> float:
        """Read the region's price of a vCPU."""
        query = (
            f"armRegionName eq '{region}' and productName eq '{DEFENDER}' and meterName eq '{DEFENDER_VCPU}'"
            " and priceType eq 'Consumption'"
        )
        prices = [item.usd for item in hourly_items(self._http, query)]
        if not prices:
            raise PriceNotFound(f"no list price in {region}")
        return min(prices)


class AwsFees:
    """What EKS charges for a cluster, and what an EKS machine pays besides its price, from the AWS Price List."""

    def __init__(self, aws: AwsCli) -> None:
        """Read prices through aws."""
        self._aws = aws
        self._clusters: Memo[str, Dict[str, float]] = Memo(self._read_clusters)
        self._auto_mode: Memo[str, Mapping[str, float]] = Memo(self._read_auto_mode)

    def cluster(self, region: str) -> float:
        """Give the price every cluster pays."""
        return self._hourly(region, EKS_CLUSTER)

    def support(self, region: str) -> float:
        """Give the price a cluster whose version is in extended support pays on top."""
        return self._hourly(region, EKS_SUPPORT)

    def tier(self, region: str, tier: str) -> float:
        """Give the price a cluster with a provisioned control plane pays on top, by its tier, such as tier-2xl."""
        return self._hourly(region, f"{tier.replace('tier-', '').upper()}-ProvisionedTier")

    def auto_mode(self, region: str) -> Mapping[str, float]:
        """Give EKS Auto Mode's fee by machine type, for those it runs; PriceNotFound when the price list has none."""
        return self._auto_mode.get(region)

    def _hourly(self, region: str, name: str) -> float:
        """Give a cluster's fee, by its name in the usage types."""
        price = self._clusters.get(region).get(name)
        if price is None:
            raise PriceNotFound(f"no list price for {EKS_PRICES} {name} in {region}")
        return price

    def _read_clusters(self, region: str) -> Dict[str, float]:
        """Read the price of each fee a cluster may pay in the region."""
        found: Dict[str, List[PriceDimension]] = {}
        for operation in EKS_OPERATIONS:
            for product in self._products(region, operation):
                name = product.attributes.get("usagetype", "").partition(EKS_HOURS)[2]
                found.setdefault(name, []).extend(hourly_prices(product.on_demand))
        return _lowest(found)

    def _read_auto_mode(self, region: str) -> Dict[str, float]:
        """Read the fee of each machine type in the region."""
        found: Dict[str, List[PriceDimension]] = {}
        for product in self._products(region, AUTO_MODE_USAGE):
            machine_type = product.attributes.get("instancetype", "")
            found.setdefault(machine_type, []).extend(hourly_prices(product.on_demand))
        fees = _lowest(found)
        if not fees:
            raise PriceNotFound(f"no list price in {region}")
        return fees

    def _products(self, region: str, operation: str) -> List[PriceProduct]:
        """Read what one operation of EKS charges for in the region."""
        return self._aws.price_products(EKS_PRICES, (("regionCode", region), ("operation", operation)))


def _lowest(found: Mapping[str, Sequence[PriceDimension]]) -> Dict[str, float]:
    """Give the lowest price of everything that has a name and a price."""
    prices = {name: lowest(each) for name, each in found.items() if name}
    return {name: price for name, price in prices.items() if price is not None}
