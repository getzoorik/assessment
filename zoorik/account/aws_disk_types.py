"""AWS's disk types: how fast each can be, and what AWS lets a volume become.

The rules are those of the Amazon EBS User Guide, read on 1 Dec 2026: its volume types, changing a volume, and volumes
attached to several instances. AWS changes a volume's type and speed while it is in use.
"""

import math
from dataclasses import replace
from typing import List, Optional

from zoorik.account.disk_types import Offer, Settable, Speed, settings
from zoorik.account.model import AccountDisk, DiskTrait
from zoorik.cloud.cli import Window
from zoorik.pricing.aws_ebs import GP3_BASE_IOPS, GP3_BASE_MBPS
from zoorik.pricing.disk_limits import (
    GP2_IOPS_PER_GIB,
    GP2_MAX_IOPS,
    GP2_MBPS,
    GP2_MIN_IOPS,
    GP2_SMALL_GIB,
    GP2_SMALL_MBPS,
    GP3_IOPS_PER_GIB,
    GP3_MAX_IOPS,
    GP3_MAX_MBPS,
    GP3_MBPS_PER_IOPS,
    HARD_DISK_MIN_GIB,
    IO1_FAST_MBPS_PER_IOPS,
    IO1_MBPS,
    IO2_MAX_MBPS,
    MAGNETIC_MOST,
    PIOPS_MBPS_PER_IOPS,
    PIOPS_MIN_IOPS,
    SC1_MBPS_PER_TIB,
    ST1_MBPS_PER_TIB,
    ST1_MOST,
)
from zoorik.pricing.disks import DiskSpec

GP2, GP3, IO1, IO2, ST1, SC1, MAGNETIC = "gp2", "gp3", "io1", "io2", "st1", "sc1", "standard"
GP3_SETTABLE = Settable(
    Speed(GP3_BASE_IOPS, GP3_BASE_MBPS), Speed(GP3_MAX_IOPS, GP3_MAX_MBPS), GP3_IOPS_PER_GIB, GP3_MBPS_PER_IOPS
)
# The types on hard disks that a volume on hard disks may become, and the MB/s each has for each TiB without bursts.
COLDER = {ST1: ((SC1, SC1_MBPS_PER_TIB),), MAGNETIC: ((ST1, ST1_MBPS_PER_TIB), (SC1, SC1_MBPS_PER_TIB))}
GIB_PER_TIB = 1024


class AwsDiskTypes:
    """AWS's volume types."""

    def most(self, disk: AccountDisk) -> Optional[Speed]:
        """Give the most a priced volume's type can do, its bursts too; None for sc1, the cheapest."""
        kind, size_gb, iops = disk.spec.sku, disk.spec.size_gb, disk.spec.iops or 0
        speeds = {
            GP2: Speed(
                min(GP2_MAX_IOPS, max(GP2_MIN_IOPS, size_gb * GP2_IOPS_PER_GIB)),
                GP2_SMALL_MBPS if size_gb <= GP2_SMALL_GIB else GP2_MBPS,
            ),
            GP3: Speed(iops, disk.spec.mbps or 0),
            IO1: Speed(iops, math.ceil(io1_mbps(iops))),
            IO2: Speed(iops, math.ceil(min(IO2_MAX_MBPS, iops * PIOPS_MBPS_PER_IOPS))),
            ST1: Speed(*ST1_MOST),
            MAGNETIC: Speed(*MAGNETIC_MOST),
        }
        return speeds.get(kind)

    def offers(self, disk: AccountDisk, need: Speed) -> List[Offer]:
        """Give what AWS lets a volume become that is as good and does what is needed."""
        if disk.spec.sku in COLDER:
            return to_hard_disk(disk, need)
        if disk.spec.sku in (IO1, IO2):
            found = [fewer_iops(disk.spec, need), to_io2(disk, need)]
        else:
            found = [to_gp3(disk.spec, need)]
        return [offer for offer in found if offer is not None]

    def slower(self, disk: AccountDisk, need: Speed, window: Window) -> List[Offer]:
        """Give the gp3 volume that an io1 volume may become; AWS refuses that of one that is on several instances."""
        found = to_gp3(disk.spec, need) if disk.spec.sku == IO1 and DiskTrait.SHARED not in disk.has else None
        return [] if found is None else [found]


def io1_mbps(iops: int) -> float:
    """Give the MB/s that io1's IOPS give it."""
    return max(min(IO1_MBPS, iops * PIOPS_MBPS_PER_IOPS), iops * IO1_FAST_MBPS_PER_IOPS)


def to_gp3(spec: DiskSpec, need: Speed) -> Optional[Offer]:
    """Give the gp3 volume with the fewest IOPS and MB/s that do what is needed; None when none does."""
    speed = GP3_SETTABLE.speed(spec.size_gb, need)
    if speed is None:
        return None
    after = DiskSpec(GP3, spec.size_gb, "", speed.iops, speed.mbps)
    if spec.sku == GP3:
        return Offer(GP3, after, f"{GP3}, {settings(spec)} to {settings(after)}")
    return Offer(GP3, after, f"{spec.sku} to {GP3}, {settings(after)}")


def fewer_iops(spec: DiskSpec, need: Speed) -> Offer:
    """Give the same io1 or io2 volume with the fewest IOPS that do what is needed, its MB/s too."""
    after = replace(spec, iops=iops_for(spec.sku, need))
    return Offer(spec.sku, after, f"{spec.sku}, {settings(spec)} to {settings(after)}")


def to_io2(disk: AccountDisk, need: Speed) -> Optional[Offer]:
    """Give the io2 volume that an io1 volume on Nitro instances may become, also while it is on several."""
    if disk.spec.sku == IO2 or DiskTrait.NITRO not in disk.has:
        return None
    after = replace(disk.spec, sku=IO2, iops=iops_for(IO2, need))
    return Offer(IO2, after, f"{IO1} to {IO2}, {settings(after)}")


def iops_for(kind: str, need: Speed) -> int:
    """Give the fewest IOPS that do what is needed on io1 or io2; io1 has more than 500 MB/s above 32,000 IOPS only."""
    per_iops = IO1_FAST_MBPS_PER_IOPS if kind == IO1 and need.mbps > IO1_MBPS else PIOPS_MBPS_PER_IOPS
    return max(PIOPS_MIN_IOPS, need.iops, math.ceil(need.mbps / per_iops))


def to_hard_disk(disk: AccountDisk, need: Speed) -> List[Offer]:
    """Give the volume types on hard disks that a data volume on one may become and that do what is needed.

    Of the MB/s that a type has without bursts, an operation takes at most 1.
    """
    size_gb = disk.spec.size_gb
    if DiskTrait.DATA not in disk.has or size_gb < HARD_DISK_MIN_GIB:
        return []
    return [
        Offer(kind, DiskSpec(kind, size_gb, "", None, None), f"{disk.spec.sku} to {kind}")
        for kind, mbps_per_tib in COLDER[disk.spec.sku]
        if max(need.iops, need.mbps) <= size_gb * mbps_per_tib / GIB_PER_TIB
    ]
