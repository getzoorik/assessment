"""EBS list prices per month, from the AWS Price List, read once per region.

Each volume type charges for its GB. gp3 also charges for the IOPS above 3,000 and the MB/s above 125; io1 and io2
charge for every IOPS, io2 in bands whose tiers 2 and 3 start at 32,000 and 64,000. A type is priced only when the
price list gives one price for every unit it charges for, and every band of its IOPS. What magnetic (standard) volumes
also charge for each I/O request isn't counted.
"""

import math
import re
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set

from zoorik.cloud.aws import EC2_PRICES, AwsCli, PriceDimension, PriceProduct
from zoorik.errors import PriceNotFound
from zoorik.format import MIB_PER_GIB, cents
from zoorik.pricing.billed import one_price
from zoorik.pricing.disks import DiskSpec
from zoorik.system.memo import Memo

EBS_PRICE_FAMILIES = ("Storage", "System Operation", "Provisioned Throughput")
# The Price List writes a GB for a month both ways: io2's unit is GB-month in most regions, and GB-Mo in the others.
GB_MONTH_UNITS = frozenset(("gb-mo", "gb-month"))
IO2_TIER_STARTS = {2: 32000, 3: 64000}
IO2_TIER = re.compile(r"\.tier(\d+)$")
# An io2 tier this table has no start for, which leaves its type unpriced.
UNKNOWN_BAND = -1
GP3_BASE_IOPS = 3000
GP3_BASE_MBPS = 125


@dataclass(frozen=True)
class Charges:
    """What a volume type charges for besides its GB: its IOPS, by the band each price starts at, and its MB/s."""

    iops: FrozenSet[int] = frozenset()
    mbps: bool = False


ONE_BAND = frozenset((0,))
EBS_CHARGES: Mapping[str, Charges] = {
    "gp3": Charges(iops=ONE_BAND, mbps=True),
    "gp2": Charges(),
    "io1": Charges(iops=ONE_BAND),
    "io2": Charges(iops=frozenset((0, *IO2_TIER_STARTS.values()))),
    "st1": Charges(),
    "sc1": Charges(),
    "standard": Charges(),
}


@dataclass(frozen=True)
class EbsRate:
    """One volume type's prices per month: per GB, per IOPS by the band it starts at, per MB/s, above what it holds."""

    gib: float
    iops: Mapping[int, float] = field(default_factory=dict)
    included_iops: int = 0
    mbps: Optional[float] = None
    included_mbps: int = 0


@dataclass
class Served:
    """The prices the Price List serves for one volume type, by the unit each one is for."""

    gib: List[float] = field(default_factory=list)
    iops: Dict[int, List[float]] = field(default_factory=dict)
    mbps: List[float] = field(default_factory=list)


def single(prices: Sequence[float]) -> Optional[float]:
    """Give the one price a unit has; None when it has none, or when two products disagree."""
    return prices[0] if prices and all(price == prices[0] for price in prices) else None


def iops_band(usage: str) -> int:
    """Give the IOPS a price starts at: its io2 tier's start, or 0 for a price with no tier."""
    tier = IO2_TIER.search(usage)
    if tier is None:
        return 0
    return IO2_TIER_STARTS.get(int(tier.group(1)), UNKNOWN_BAND)


def add_product(served: Dict[str, Served], family: str, product: PriceProduct) -> None:
    """Add each positive on-demand price of one product to its volume type, by the unit it is for."""
    kind = product.attributes.get("volumeApiName")
    if kind is None:
        # Products with no volume type, such as snapshots, price no volume.
        return
    found = served.setdefault(kind.lower(), Served())
    for dimension in product.on_demand:
        unit = dimension.unit.lower()
        if dimension.usd <= 0:
            continue
        if family == "Storage" and unit in GB_MONTH_UNITS:
            found.gib.append(dimension.usd)
        elif family == "System Operation" and unit == "iops-mo":
            found.iops.setdefault(iops_band(product.attributes.get("usagetype", "")), []).append(dimension.usd)
        elif family == "Provisioned Throughput" and unit == "gibps-mo":
            found.mbps.append(dimension.usd / MIB_PER_GIB)


def iops_bands(served: Mapping[int, Sequence[float]]) -> Dict[int, float]:
    """Give the price of each IOPS band that has one."""
    prices = {start: single(found) for start, found in served.items()}
    return {start: price for start, price in prices.items() if price is not None}


def ebs_rate(served: Optional[Served], charges: Charges) -> Optional[EbsRate]:
    """Give a volume type's rate when the price list has one price for every unit it charges for, else None."""
    gib = None if served is None else single(served.gib)
    if served is None or gib is None:
        return None
    if not charges.iops:
        return EbsRate(gib=gib)
    bands = iops_bands(served.iops)
    if set(bands) != charges.iops:
        return None
    if not charges.mbps:
        return EbsRate(gib=gib, iops=bands)
    mbps = single(served.mbps)
    if mbps is None:
        return None
    return EbsRate(gib, bands, GP3_BASE_IOPS, mbps, GP3_BASE_MBPS)


def ebs_monthly(rate: EbsRate, disk: DiskSpec) -> float:
    """Price one volume: its GB, plus each IOPS and MB/s above what its type includes, at its band's price."""
    usd = rate.gib * disk.size_gb
    if disk.iops is not None and disk.iops > rate.included_iops:
        bands = sorted(rate.iops.items())
        for index, (start, price) in enumerate(bands):
            low = max(start, rate.included_iops)
            high = bands[index + 1][0] if index + 1 < len(bands) else math.inf
            if disk.iops > low:
                usd += (min(disk.iops, high) - low) * price
    if disk.mbps is not None and rate.mbps is not None and disk.mbps > rate.included_mbps:
        usd += (disk.mbps - rate.included_mbps) * rate.mbps
    return cents(usd)


@dataclass(frozen=True)
class RegionEbsPrices:
    """One region's EBS prices: each volume type's rate, and the price of each usage type of a volume."""

    rates: Mapping[str, EbsRate]
    usage: Mapping[str, PriceDimension]


class AwsEbsPrices:
    """AWS's EBS prices."""

    def __init__(self, aws: AwsCli) -> None:
        """Read each region's prices through aws, once."""
        self._aws = aws
        self._regions: Memo[str, RegionEbsPrices] = Memo(self._read)

    def monthly(self, region: str, disk: DiskSpec) -> float:
        """Give the volume's list price per month from its type, size, IOPS and MB/s."""
        rate = self._regions.get(region).rates.get(disk.sku.lower())
        if rate is None:
            raise PriceNotFound(f"no {disk.sku or 'unknown'} list price in {region}")
        return ebs_monthly(rate, disk)

    def usage(self, region: str) -> Mapping[str, PriceDimension]:
        """Give the price of each usage type of the region's volumes, as a bill names it."""
        return self._regions.get(region).usage

    def _read(self, region: str) -> RegionEbsPrices:
        """Read the rate of every volume type the region's price list prices in full, and every usage type's price."""
        served: Dict[str, Served] = {}
        usage: Dict[str, Set[PriceDimension]] = {}
        for family in EBS_PRICE_FAMILIES:
            for product in self._aws.price_products(EC2_PRICES, (("regionCode", region), ("productFamily", family))):
                add_product(served, family, product)
                if "volumeApiName" in product.attributes:
                    usage.setdefault(product.attributes.get("usagetype", ""), set()).update(product.on_demand)
        rates = {kind: ebs_rate(served.get(kind), charges) for kind, charges in EBS_CHARGES.items()}
        priced = {kind: rate for kind, rate in rates.items() if rate is not None}
        return RegionEbsPrices(priced, one_price(usage))
