"""What a disk may become: how fast it can be, how fast it must stay, and what its cloud lets it be instead."""

import math
from dataclasses import dataclass
from typing import Optional, Protocol, Sequence

from zoorik.account.model import AccountDisk
from zoorik.cloud.cli import Window
from zoorik.pricing.disks import DiskSpec


@dataclass(frozen=True)
class Speed:
    """How fast a disk is, or must be."""

    iops: int
    mbps: int

    def holds(self, other: "Speed") -> bool:
        """Tell whether a disk this fast is as fast as another speed."""
        return self.iops >= other.iops and self.mbps >= other.mbps


@dataclass(frozen=True)
class Settable:
    """What a disk type can be set to: at least and at most, and the IOPS each GiB and the MB/s each IOPS allows."""

    least: Speed
    most: Speed
    iops_per_gib: int
    mbps_per_iops: float

    def speed(self, size_gb: int, need: Speed) -> Optional[Speed]:
        """Give the slowest setting of a disk of a size that does what is needed; None when none does."""
        mbps = max(self.least.mbps, need.mbps)
        iops = max(self.least.iops, need.iops, math.ceil(mbps / self.mbps_per_iops))
        allowed = min(self.most.iops, max(self.least.iops, size_gb * self.iops_per_gib))
        return Speed(iops, mbps) if iops <= allowed and mbps <= self.most.mbps else None


@dataclass(frozen=True)
class Offer:
    """What a disk may become: its new type's name, the disk as its price sees it, and what changes."""

    name: str
    spec: DiskSpec
    change: str
    # What is charged a month for what it does, besides its price.
    charges: float = 0.0
    # Its host can cache it, as it may cache today's.
    cached: bool = True


class DiskTypes(Protocol):
    """A cloud's disk types."""

    def most(self, disk: AccountDisk) -> Optional[Speed]:
        """Give the most a priced disk's type can do, its bursts too; None for a type that no cheaper one replaces."""

    def offers(self, disk: AccountDisk, need: Speed) -> Sequence[Offer]:
        """Give what the cloud lets a disk become that is as good and does what is needed, in its size and redundancy.

        As good is an answer as soon as today's, as each type's cloud publishes it, and its speed as much of the time.
        """

    def slower(self, disk: AccountDisk, need: Speed, window: Window) -> Sequence[Offer]:
        """Give what it lets a disk become that answers as soon, but keeps its speed 99% of the time and not 99.9%.

        What is charged for what a disk does is worked out from what it did in window.
        """


def settings(spec: DiskSpec) -> str:
    """Write what a disk is set to, such as 3,000 IOPS, 125 MB/s."""
    found = ((spec.iops, "IOPS"), (spec.mbps, "MB/s"))
    return ", ".join(f"{figure:,} {unit}" for figure, unit in found if figure is not None)
