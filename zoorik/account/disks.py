"""The account's disks as its savings count them: those that are the customer's to change, and what each costs."""

from dataclasses import dataclass
from typing import Iterable, List, Mapping, Sequence, Tuple

from zoorik.account.model import AccountDisk, DiskState, Held
from zoorik.account.reading import left_out, left_out_each
from zoorik.console import Progress
from zoorik.errors import AssessmentError, PriceNotFound
from zoorik.pricing.disks import DiskPrices
from zoorik.system.workers import parallel


@dataclass(frozen=True)
class Cost:
    """A disk and its list price a month."""

    disk: AccountDisk
    monthly: float


def to_change(disks: Iterable[AccountDisk], state: DiskState, what: str) -> Tuple[List[AccountDisk], Tuple[str, ...]]:
    """Give the disks in a state that are the customer's to change, and how many of them, called what, may not be."""
    found = [disk for disk in disks if disk.state is state]
    unsure = sum(disk.held is Held.UNKNOWN for disk in found)
    return [disk for disk in found if disk.held is None], left_out(what, unsure, Held.UNKNOWN.value)


def priced(
    disks: Sequence[AccountDisk], prices: Mapping[str, DiskPrices], progress: Progress, what: str
) -> Tuple[List[Cost], Tuple[str, ...]]:
    """Price each disk on its cloud's price list, and say how many, called what, have no price, by the reason."""

    def monthly(disk: AccountDisk) -> float:
        return prices[disk.place.cloud].monthly(disk.place.region, disk.spec)

    costs: List[Cost] = []
    reasons: List[str] = []
    for disk, price in zip(disks, parallel(monthly, disks, progress)):
        if isinstance(price, AssessmentError):
            reasons.append(no_price(price, disk.place.region))
        else:
            costs.append(Cost(disk, price))
    return costs, left_out_each(what, reasons)


def no_price(error: AssessmentError, region: str) -> str:
    """Say why a price isn't known: the region's price list has none, or can't be read."""
    return str(error) if isinstance(error, PriceNotFound) else f"price list not readable for {region}: {error}"
