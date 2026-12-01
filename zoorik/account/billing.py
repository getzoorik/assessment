"""What each bill pays for a dollar of regular price, and the saving with the discounts it has today."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple, TypeVar

from zoorik.cloud.cli import Window
from zoorik.cloud.keys import BILLED
from zoorik.errors import AssessmentError
from zoorik.format import count, half_up
from zoorik.pricing.machines import HOURS_PER_MONTH
from zoorik.savings import Place, Saving

# A week of bill has each day of it once, and little of it is from before a commitment that began or ended lately.
BILL_DAYS = 7
# The lines of today and of the two days before it aren't all on the bill yet.
DAYS_BEHIND = 2
HOUR = timedelta(hours=1)

Price = TypeVar("Price")


@dataclass(frozen=True)
class Paid:
    """What lines of a bill cost at regular prices, and what is paid for them, in US dollars."""

    regular: float
    paid: float

    @property
    def ratio(self) -> float:
        """Give what is paid for each dollar of regular price: no more than the dollar, and all of it for no lines."""
        return min(1.0, self.paid / self.regular) if self.regular > 0 else 1.0


@dataclass(frozen=True)
class Billing:
    """What a subscription or account pays today, for its machines and for its disks."""

    machines: Paid
    disks: Paid
    # The regular price, for a month, of the machines today's commitments pay for.
    covered: float

    @property
    def priced(self) -> bool:
        """Tell whether anything on the bill has a list price."""
        return self.machines.regular > 0 or self.disks.regular > 0 or self.covered > 0


# A subscription or account, by its cloud and its id.
Owner = Tuple[str, str]
# What a bill that couldn't be read says is paid.
UNKNOWN = Paid(0.0, 0.0)


def owner(place: Place) -> Owner:
    """Give the subscription or account whose bill a place is on."""
    return place.cloud, place.account


@dataclass(frozen=True)
class BillRegions:
    """The regions whose machines and whose disks are looked for on a bill."""

    machines: Tuple[str, ...]
    disks: Tuple[str, ...]


class BillReader(Protocol):
    """A cloud's bills."""

    def read(self, account: str, regions: BillRegions, days: Window) -> Billing:
        """Read what was paid over the days for what the regions' price lists price; no other line counts."""


@dataclass(frozen=True)
class Gap:
    """What isn't known of a bill of a cloud, and what counts with no discount for it: "" for the whole bill."""

    cloud: str
    why: str
    things: str

    def named(self, bills: int) -> str:
        """Name the gap, which is the same on a number of bills."""
        if self.things:
            they = f"{'its' if bills == 1 else 'their'} {self.things} count"
        else:
            they = "it counts" if bills == 1 else "they count"
        return f"Billing of {count(bills, BILLED[self.cloud])} {self.why}: {they} with no discount"


def named(gaps: Iterable[Gap]) -> Tuple[str, ...]:
    """Name each gap once, with the number of bills that have it."""
    return tuple(gap.named(bills) for gap, bills in Counter(gaps).items())


@dataclass(frozen=True)
class Bills:
    """The bills that were read, the days they cover, and those that weren't."""

    days: Window
    read: Mapping[Owner, Billing]
    unread: Tuple[str, ...]
    # How many of each cloud's bills say nothing of what is paid.
    missing: Mapping[str, int]

    @property
    def last(self) -> datetime:
        """Give the last of the days they cover."""
        return self.days.end - timedelta(days=1)

    def says(self, clouds: Iterable[str]) -> bool:
        """Tell whether a bill of any of the clouds was read."""
        return not {cloud for cloud, _ in self.read}.isdisjoint(clouds)

    def silent(self, clouds: Iterable[str]) -> str:
        """Count the clouds' bills that say nothing, such as 2 subscriptions and 1 AWS account; "" when all do."""
        return " and ".join(count(self.missing[each], BILLED[each]) for each in sorted(clouds) if each in self.missing)

    def covered(self, cloud: str) -> float:
        """Give the regular price, for a month, of the machines that the cloud's commitments pay for today."""
        return sum(bill.covered for (billed, _), bill in self.read.items() if billed == cloud)


@dataclass(frozen=True)
class Discounts:
    """The saving a month with today's discounts, in whole dollars: None when they change none of them."""

    month: Optional[int]
    # What couldn't be read for it, each once.
    unread: Tuple[str, ...]


def bill_days(now: datetime) -> Window:
    """Give the 7 whole days that end 3 days before now."""
    end = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=DAYS_BEHIND)
    return Window(end - timedelta(days=BILL_DAYS), end)


def added(lines: Iterable[Paid]) -> Paid:
    """Add up lines of a bill."""
    found = list(lines)
    return Paid(sum(line.regular for line in found), sum(line.paid for line in found))


def a_month(dollars: float, days: Window) -> float:
    """Give what dollars over a bill's days are over a month of 730 hours."""
    return dollars * HOURS_PER_MONTH / ((days.end - days.start) / HOUR)


def joined(read: Callable[[str], Mapping[str, Price]], regions: Sequence[str]) -> Dict[str, Price]:
    """Join the regions' prices; a region whose price list can't be read has none."""
    prices: Dict[str, Price] = {}
    for region in regions:
        try:
            prices.update(read(region))
        except AssessmentError:
            continue
    return prices


def read_bills(
    readers: Mapping[str, BillReader], machines: Iterable[Place], disks: Iterable[Place], days: Window
) -> Bills:
    """Read every bill the machines and disks are on with the reader of its cloud, one bill after another.

    A bill with nothing that has a list price says nothing of what is paid, so it counts as one that isn't read.
    """
    regions: Dict[Owner, Tuple[List[str], List[str]]] = {}
    for kind, places in enumerate((machines, disks)):
        for place in places:
            regions.setdefault(owner(place), ([], []))[kind].append(place.region)
    bills: Dict[Owner, Billing] = {}
    gaps: List[Gap] = []
    for (cloud, account), (machine_regions, disk_regions) in sorted(regions.items()):
        wanted = BillRegions(tuple(sorted(set(machine_regions))), tuple(sorted(set(disk_regions))))
        try:
            bill = readers[cloud].read(account, wanted, days)
        except AssessmentError as error:
            gaps.append(Gap(cloud, f"not read ({error})", ""))
            continue
        if bill.priced:
            bills[cloud, account] = bill
        else:
            gaps.append(Gap(cloud, "shows nothing with a list price", ""))
    return Bills(days, bills, named(gaps), Counter(gap.cloud for gap in gaps))


def with_discounts(machines: Sequence[Saving], disks: Sequence[Saving], bills: Bills) -> Discounts:
    """Give the saving on machines and on disks with the discounts each bill has today.

    A dollar at regular prices is worth what the bill pays for it, so the saving is never worth more than it is at
    regular prices.
    """
    regular = sum(saving.month for saving in (*machines, *disks))
    exact = sum(item.dollars for saving in (*machines, *disks) for item in saving.items)
    if exact == 0:
        return Discounts(None, ())
    machine_bills = {key: bill.machines for key, bill in bills.read.items()}
    disk_bills = {key: bill.disks for key, bill in bills.read.items()}
    worth = _worth(machines, machine_bills) + _worth(disks, disk_bills)
    gaps = [
        *_unpriced(machines, machine_bills, "regular machine", "machines"),
        *_unpriced(disks, disk_bills, "disk", "disks"),
    ]
    unread = (*bills.unread, *named(gaps))
    month = half_up(worth)
    # Each row is rounded apart, so what they add up to may pass what their things do, with no discount at all.
    return Discounts(month if month < min(regular, half_up(exact)) else None, unread)


def _worth(savings: Iterable[Saving], paid: Mapping[Owner, Paid]) -> float:
    """Give what savings are worth at what the bills pay."""
    return sum(item.dollars * paid.get(owner(item.place), UNKNOWN).ratio for saving in savings for item in saving.items)


def _unpriced(savings: Iterable[Saving], paid: Mapping[Owner, Paid], thing: str, things: str) -> List[Gap]:
    """Give the bills that were read and price nothing of the kind the savings are on."""
    owners = sorted({owner(item.place) for saving in savings for item in saving.items})
    why = f"shows no {thing} with a list price"
    return [Gap(key[0], why, things) for key in owners if key in paid and paid[key].regular == 0]
