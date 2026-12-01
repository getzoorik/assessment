"""Azure's disk types: how fast each can be, and what Azure lets a disk become.

The rules are those of Microsoft Learn's pages on managed disks, read on 1 Dec 2026: their types, changing a disk's type
(disks-convert-types), its tier (disks-change-performance) and its performance, bursting, and shared disks.
"""

import math
from dataclasses import replace
from typing import List, Optional

from zoorik.account.disk_types import Offer, Settable, Speed, settings
from zoorik.account.model import AccountDisk, DiskTrait
from zoorik.cloud.cli import Window
from zoorik.cloud.premium_v2 import PREMIUM_V2
from zoorik.metrics.model import Average, UseMetrics
from zoorik.pricing.azure_disks import (
    DISK_TYPES,
    OPERATIONS_PRICED,
    TIER_SIZES,
    AzureDiskPrices,
    DiskType,
    performance_tier,
)
from zoorik.pricing.disk_limits import (
    E_BURSTS,
    E_LARGE_PERFORMANCE,
    E_PERFORMANCE,
    ULTRA_MAX_MBPS_PER_IOPS,
    ULTRA_MIN_IOPS,
    ULTRA_MIN_IOPS_PER_GIB,
    ULTRA_MIN_MBPS_PER_IOPS,
    V1_BURST,
    V1_BURST_ON_DEMAND,
    V1_TIER_PERFORMANCE,
    V2_MAX_IOPS,
    V2_MAX_IOPS_PER_GIB,
    V2_MAX_MBPS,
    V2_MBPS_PER_IOPS,
    V2_MIN_IOPS,
    V2_MIN_MBPS,
)
from zoorik.pricing.disks import DiskSpec
from zoorik.pricing.machines import HOURS_PER_MONTH

V2 = DISK_TYPES[PREMIUM_V2.lower()]
V2_SETTABLE = Settable(
    Speed(V2_MIN_IOPS, V2_MIN_MBPS), Speed(V2_MAX_IOPS, V2_MAX_MBPS), V2_MAX_IOPS_PER_GIB, V2_MBPS_PER_IOPS
)
# What a disk has when Azure lets it become a Premium SSD v2. The sectors of one made from an Ultra Disk's snapshot may
# be of either size.
V2_TAKES = frozenset(
    (
        DiskTrait.DATA,
        DiskTrait.NO_IMAGE,
        DiskTrait.NO_ADE,
        DiskTrait.ONE_ENCRYPTION,
        DiskTrait.V2_OFFERED,
        DiskTrait.PREMIUM_VM,
    )
)
# The size tiers' sizes in GiB and numbers, smallest first.
SIZES = tuple(size for size, _ in TIER_SIZES)
NUMBERS = tuple(number for _, number in TIER_SIZES)
# An operation of a Standard SSD is at most this many bytes; a larger one is several.
OPERATION = 256 * 1024
SECONDS_PER_MONTH = 3600 * HOURS_PER_MONTH


class AzureDiskTypes:
    """Azure's managed-disk types."""

    def __init__(self, prices: AzureDiskPrices, metrics: UseMetrics) -> None:
        """Price what a Standard SSD's operations cost with prices, by what metrics say a disk did."""
        self._prices = prices
        self._metrics = metrics

    def most(self, disk: AccountDisk) -> Optional[Speed]:
        """Give the most a priced disk's type can do, its bursts too; None for Standard HDD."""
        family = kind_of(disk).family
        if family == "S":
            return None
        speeds = [Speed(disk.spec.iops or 0, disk.spec.mbps or 0)]
        if family == "P":
            speeds += premium_speeds(disk)
        elif family == "E":
            speeds += [standard_speed(disk.spec), *standard_bursts(disk.spec)]
        return Speed(max(speed.iops for speed in speeds), max(speed.mbps for speed in speeds))

    def offers(self, disk: AccountDisk, need: Speed) -> List[Offer]:
        """Give what Azure lets a disk become that is as good and does what is needed."""
        family = kind_of(disk).family
        if family == "V2":
            found = [slower_v2(disk.spec, need)]
        elif family == "ULTRA":
            found = [slower_ultra(disk.spec, need), to_v2(disk, need)]
        else:
            found = [to_v2(disk, need), *lower_tiers(disk, need)]
        return [offer for offer in found if offer is not None]

    def slower(self, disk: AccountDisk, need: Speed, window: Window) -> List[Offer]:
        """Give the Standard SSD that a Premium SSD may become when it does what is needed without bursts.

        Azure charges for its operations, so one whose average isn't known has none. Nor has one with Write Accelerator,
        which answers sooner.
        """
        kind = kind_of(disk)
        if kind.family != "P" or disk.vm is None or DiskTrait.ACCELERATED in disk.has:
            return []
        if not standard_speed(disk.spec).holds(need):
            return []
        average = self._metrics.machine(disk.vm, window).average.get(disk.lun)
        if average is None:
            return []
        price = self._prices.operations(disk.place.region, kind.redundancy)
        return [to_standard(disk, operations(average) / OPERATIONS_PRICED * price)]


def kind_of(disk: AccountDisk) -> DiskType:
    """Give how a priced disk is priced."""
    return DISK_TYPES[disk.spec.sku.lower()]


def size_place(spec: DiskSpec) -> int:
    """Give the place of a disk's own size among the size tiers."""
    return next(place for place, size in enumerate(SIZES) if spec.size_gb <= size)


def tier_place(spec: DiskSpec) -> int:
    """Give the place of the tier a Premium SSD is on among the size tiers: its size's, or a higher one set on it."""
    return NUMBERS.index(performance_tier(f"P{NUMBERS[size_place(spec)]}", spec)[1:])


def premium_speeds(disk: AccountDisk) -> List[Speed]:
    """Give how fast a Premium SSD's tier is, and its bursts; a shared one has none.

    The sizes above 512 GiB don't burst by credits, and are faster than those bursts.
    """
    tier = Speed(*V1_TIER_PERFORMANCE[SIZES[tier_place(disk.spec)]])
    if DiskTrait.SHARED in disk.has:
        return [tier]
    return [tier, Speed(*(V1_BURST_ON_DEMAND if DiskTrait.BURSTING in disk.has else V1_BURST))]


def standard_speed(spec: DiskSpec) -> Speed:
    """Give how fast a Standard SSD of a disk's size is without bursts."""
    return Speed(*E_LARGE_PERFORMANCE.get(SIZES[size_place(spec)], E_PERFORMANCE))


def standard_bursts(spec: DiskSpec) -> List[Speed]:
    """Give how fast a Standard SSD of a disk's size bursts to; a large one doesn't burst."""
    return [Speed(*burst) for largest, burst in E_BURSTS if spec.size_gb <= largest][:1]


def v2(size_gb: int, speed: Speed) -> DiskSpec:
    """Make a Premium SSD v2 of a size and speed."""
    return DiskSpec(PREMIUM_V2, size_gb, "", speed.iops, speed.mbps)


def slower_v2(spec: DiskSpec, need: Speed) -> Optional[Offer]:
    """Give the same Premium SSD v2 with the fewest IOPS and MB/s that do what is needed."""
    speed = V2_SETTABLE.speed(spec.size_gb, need)
    if speed is None:
        return None
    after = v2(spec.size_gb, speed)
    return Offer(V2.label, after, f"{V2.label}, {settings(spec)} to {settings(after)}")


def to_v2(disk: AccountDisk, need: Speed) -> Optional[Offer]:
    """Give the Premium SSD v2 that does what is needed of a disk of another type, where Azure lets it become one."""
    size_gb, shared = disk.spec.size_gb, DiskTrait.SHARED in disk.has
    speed = V2_SETTABLE.speed(size_gb, need)
    if speed is None or not takes_v2(disk):
        return None
    change = f"{named(disk)} to {V2.label}, {settings(v2(size_gb, speed))}"
    if not shared:
        return Offer(V2.label, v2(size_gb, speed), change + steps(disk), cached=False)
    # The VMs that only read a shared one have IOPS and MB/s of their own, which are charged for too.
    both = Speed(speed.iops + need.iops, speed.mbps + need.mbps)
    change = f"{change}, and {settings(v2(size_gb, need))} read-only"
    return Offer(V2.label, v2(size_gb, both), change + steps(disk), cached=False)


def takes_v2(disk: AccountDisk) -> bool:
    """Tell whether Azure lets a disk become a Premium SSD v2, which is locally redundant.

    What the VMs that only read a shared Ultra Disk can do isn't read, so that one stays.
    """
    kind = kind_of(disk)
    if kind.family == "ULTRA":
        return disk.has >= V2_TAKES and DiskTrait.SHARED not in disk.has
    return kind.redundancy == V2.redundancy and disk.has >= V2_TAKES | {DiskTrait.SECTORS_512}


def lower_tiers(disk: AccountDisk, need: Speed) -> List[Offer]:
    """Give each lower tier that does what a Premium SSD needs without bursts, down to its size's own.

    A Standard SSD is always on its size's own.
    """
    own, now = size_place(disk.spec), tier_place(disk.spec)
    stopped = ", with its VMs stopped" if DiskTrait.SHARED in disk.has else ""
    return [
        Offer(tier, replace(disk.spec, tier=tier), f"P{NUMBERS[now]} to {tier}{stopped}")
        for tier, size in ((f"P{NUMBERS[place]}", SIZES[place]) for place in range(own, now))
        if Speed(*V1_TIER_PERFORMANCE[size]).holds(need)
    ]


def slower_ultra(spec: DiskSpec, need: Speed) -> Offer:
    """Give the same Ultra Disk with the fewest IOPS and MB/s that Azure allows and that do what is needed."""
    least = max(ULTRA_MIN_IOPS, spec.size_gb * ULTRA_MIN_IOPS_PER_GIB)
    iops = max(least, need.iops, math.ceil(need.mbps / ULTRA_MAX_MBPS_PER_IOPS))
    after = replace(spec, iops=iops, mbps=max(need.mbps, math.ceil(iops * ULTRA_MIN_MBPS_PER_IOPS)))
    label = DISK_TYPES[spec.sku.lower()].label
    return Offer(label, after, f"{label}, {settings(spec)} to {settings(after)}")


def named(disk: AccountDisk) -> str:
    """Name what a disk is today: its type, or the tier of one that has tiers, such as P30."""
    kind = kind_of(disk)
    if kind.family == "P":
        return f"P{NUMBERS[tier_place(disk.spec)]}"
    return f"E{NUMBERS[size_place(disk.spec)]}" if kind.family == "E" else kind.label


def operations(average: Average) -> float:
    """Give the most operations a Standard SSD is charged for a month, where its average second is as given.

    Each one is at most OPERATION bytes, so there are no more than the disk does, and one for each OPERATION bytes.
    """
    return (average.operations + average.bytes / OPERATION) * SECONDS_PER_MONTH


def to_standard(disk: AccountDisk, charges: float) -> Offer:
    """Give the Standard SSD that a Premium SSD may become, whose operations cost charges a month.

    A cluster's volume is on no VM while its app is stopped.
    """
    sku = f"StandardSSD_{kind_of(disk).redundancy}"
    label = DISK_TYPES[sku.lower()].label
    change = f"{named(disk)} to {label} E{NUMBERS[size_place(disk.spec)]}"
    detached = ", with its app stopped" if disk.claim else ""
    after = DiskSpec(sku, disk.spec.size_gb, "", None, None)
    return Offer(label, after, f"{change}{detached}{bursting(disk)}", charges)


def steps(disk: AccountDisk) -> str:
    """Say what a change to Premium SSD v2 asks for besides stopping the VM.

    A cluster's volume keeps the host caching it was made with, and Azure changes no Ultra Disk's type, so both are made
    anew from a snapshot.
    """
    if disk.claim or kind_of(disk).family == "ULTRA":
        return ", through a snapshot"
    detached = ", detached from its VMs" if DiskTrait.SHARED in disk.has else ""
    accelerated = ", with Write Accelerator off" if DiskTrait.ACCELERATED in disk.has else ""
    return f"{detached}{', with host caching off' if disk.cached else ''}{accelerated}{bursting(disk)}"


def bursting(disk: AccountDisk) -> str:
    """Say that bursting on demand must be turned off, where it is on."""
    return ", with bursting off" if DiskTrait.BURSTING in disk.has else ""
