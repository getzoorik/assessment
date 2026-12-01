"""The resources that are charged for by the hour though nothing uses them, as one saving: deleting them.

Only what a resource costs by the hour is counted: nothing it costs by its traffic or its data.
"""

from collections import Counter
from dataclasses import dataclass
from typing import Counter as Counts
from typing import Generic, Iterable, Sequence, Tuple

from zoorik.console import Progress
from zoorik.errors import AssessmentError
from zoorik.format import cents, count
from zoorik.pricing.machines import HOURS_PER_MONTH
from zoorik.pricing.unused_prices import Meter, UnusedPrices
from zoorik.savings import Item, Kind, Place, Saving, counted
from zoorik.system.workers import parallel

# How many resources of a kind share a reason.
Reasons = Counts[Tuple[str, str]]

ROW = "Unused resources"
ASSUMPTION = "nobody has kept it for later use"
TODO = "Delete them. Lower a machine reservation that is partly used."


@dataclass(frozen=True)
class Unused(Generic[Meter]):
    """A resource that nothing uses: what it is, its name, where it is, and each price it is charged and how often."""

    # Such as NAT gateway.
    what: str
    name: str
    place: Place
    # Such as NAT gateway with no subnet.
    why: str
    charges: Tuple[Tuple[Meter, float], ...]


@dataclass(frozen=True)
class Found:
    """A cloud's unused resources with what each costs a month, and what couldn't be read or priced, each once."""

    items: Tuple[Item, ...]
    unread: Tuple[str, ...]


def unused_resources(clouds: Iterable[Found]) -> Saving:
    """Give the saving of every cloud's unused resources."""
    found = tuple(clouds)
    items = counted(item for cloud in found for item in cloud.items)
    return Saving(ROW, ASSUMPTION, TODO, items, tuple(reason for cloud in found for reason in cloud.unread))


def priced(things: Sequence[Unused[Meter]], prices: UnusedPrices[Meter], progress: Progress) -> Found:
    """Price each unused resource for a month; those with no price are counted by reason."""

    def month(thing: Unused[Meter]) -> float:
        hourly = sum(prices.hourly(thing.place.region, meter) * units for meter, units in thing.charges)
        return cents(hourly * HOURS_PER_MONTH)

    items = []
    missing: Reasons = Counter()
    for thing, dollars in zip(things, parallel(month, things, progress)):
        if isinstance(dollars, AssessmentError):
            missing[thing.what, str(dollars)] += 1
        else:
            items.append(Item(Kind.RESOURCE, thing.name, thing.place, thing.why, dollars))
    return Found(tuple(items), not_counted(missing))


def part_unused(unused: int, machines: int, machine: str) -> str:
    """Say how many of a reservation's machines are unused."""
    return f"machine reservation, {unused} of {machines} {machine} unused"


def not_counted(reasons: Reasons) -> Tuple[str, ...]:
    """Say how many of each kind of resource aren't counted, and why."""
    return tuple(f"{count(n, what)} not counted: {reason}" for (what, reason), n in sorted(reasons.items()))
