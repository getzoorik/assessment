"""The disks that are attached to nothing, as one saving: deleting them."""

from typing import Iterable, Mapping

from zoorik.account.disks import priced, to_change
from zoorik.account.model import AccountDisk, DiskState
from zoorik.console import Progress
from zoorik.pricing.disks import DiskPrices
from zoorik.savings import Item, Kind, Saving, counted

ROW = "Disks attached to nothing"
ASSUMPTION = "nobody needs what is on them"
WHAT = "unattached disk"
TODO = "Delete them. Take a snapshot of any you are unsure of."


def free_disks(disks: Iterable[AccountDisk], prices: Mapping[str, DiskPrices], progress: Progress) -> Saving:
    """Give the saving of every disk that nothing holds: its whole list price."""
    free, unsure = to_change(disks, DiskState.FREE, WHAT)
    costs, unpriced = priced(free, prices, progress, WHAT)
    items = (Item(Kind.DISK, cost.disk.name, cost.disk.place, made_for(cost.disk), cost.monthly) for cost in costs)
    return Saving(ROW, ASSUMPTION, TODO, counted(items), (*unsure, *unpriced))


def made_for(disk: AccountDisk) -> str:
    """Say which Kubernetes volume claim a disk was made for, so its owner can look there first; "" for none."""
    return f"made for the volume claim {disk.claim}" if disk.claim else ""
