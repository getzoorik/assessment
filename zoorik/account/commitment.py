"""The machines that run all day at their regular price, as one saving: committing to them for a year."""

from dataclasses import dataclass, replace
from typing import Dict, Iterable, List, Mapping, Tuple

from zoorik.account.billing import Bills
from zoorik.account.disks import no_price
from zoorik.account.machines import CloudMachines
from zoorik.account.reading import left_out_each
from zoorik.account.running import Running
from zoorik.account.scheduled_machines import may_be_off
from zoorik.console import ConsolePart
from zoorik.errors import AssessmentError
from zoorik.format import TIMES, cents
from zoorik.pricing.machines import HOURS_PER_MONTH, AllDay, Capacity, Committed, System
from zoorik.savings import Item, Kind, Place, Saving, counted
from zoorik.system.workers import parallel

ROW = "A 1-year commitment"
ASSUMPTION = "these machines run all year"
NONE_SHOWN = "have no commitment where the last 7 days on the bill show none"
NOT_READ = "the bill of {} wasn't read, so the machines there are taken to have no commitment today"
TODO = (
    "Buy 1-year reservations (Azure; a savings plan for the sizes that have none) "
    "or a 1-year EC2 Instance Savings Plan (AWS), nothing upfront."
)
WHAT = "machine"
# A VM whose metrics cover this many of the window's 336 hours runs all day.
ALL_DAY_HOURS = 333


@dataclass(frozen=True)
class Line:
    """Machines that run all day, and what a commitment lowers the price of each to."""

    machines: AllDay
    price: Committed

    @property
    def value(self) -> float:
        """Give the part of their regular price, for a month, that a commitment lowers."""
        return self.machines.count * self.price.regular * HOURS_PER_MONTH

    @property
    def share(self) -> float:
        """Give how much of that a commitment saves."""
        return (self.price.regular - self.price.hourly) / self.price.regular


def always_on(running: Iterable[Running]) -> List[AllDay]:
    """Give the VMs that run all day at their regular price and that no schedule turns off."""
    return [
        AllDay(each.machine.place.cloud, each.machine.place.region, each.kind, 1, each.machine.system)
        for each in running
        if each.machine.capacity is Capacity.REGULAR
        and each.hours >= ALL_DAY_HOURS
        and not each.machine.new
        and not may_be_off(each)
    ]


def one_year(
    machines: Iterable[AllDay], clouds: Mapping[str, CloudMachines], bills: Bills, console: ConsolePart
) -> Saving:
    """Give the saving of committing to machines for a year, beyond what today's commitments pay for."""
    added = together(machines)
    lines: Dict[str, List[Line]] = {}
    reasons: List[str] = []

    def price_of(line: AllDay) -> Committed:
        return clouds[line.cloud].prices.committed(line.region, line.kind, line.system)

    for line, price in zip(added, parallel(price_of, added, console.progress("1-year prices"))):
        if isinstance(price, AssessmentError):
            reasons += [no_price(price, line.region)] * line.count
        elif price.hourly < price.regular:
            lines.setdefault(line.cloud, []).append(Line(line, price))
    saved = [each for cloud, found in lines.items() for each in after_cover(found, bills.covered(cloud))]
    unread = (*left_out_each(WHAT, reasons), *(bills.unread if lines else ()))
    return Saving(
        ROW, assumption(bills, lines), TODO, counted(item(line.machines, dollars) for line, dollars in saved), unread
    )


def assumption(bills: Bills, clouds: Iterable[str]) -> str:
    """Say what the saving takes for granted of machines of the clouds: their commitments, where no bill was read."""
    silent = bills.silent(clouds)
    shown = f"{ASSUMPTION}, and {NONE_SHOWN}" if bills.says(clouds) or not silent else ASSUMPTION
    return f"{shown}; {NOT_READ.format(silent)}" if silent else shown


def together(machines: Iterable[AllDay]) -> List[AllDay]:
    """Add up the machines of one type and system in a region; a type is one however its name is written."""
    found: Dict[Tuple[str, str, str, System], AllDay] = {}
    for each in machines:
        key = (each.cloud, each.region, each.kind.lower(), each.system)
        found[key] = replace(found[key], count=found[key].count + each.count) if key in found else each
    return list(found.values())


def after_cover(lines: Iterable[Line], covered: float) -> List[Tuple[Line, float]]:
    """Give what each line saves a month, where commitments pay for covered dollars of them today.

    They are taken to pay for the lines that save the largest share first, which is the most they can take off.
    """
    found: List[Tuple[Line, float]] = []
    for line in sorted(lines, key=lambda each: (-each.share, each.machines.region, each.machines.kind)):
        found.append((line, cents((line.value - covered) * line.share)))
        covered = max(0.0, covered - line.value)
    return found


def item(machines: AllDay, dollars: float) -> Item:
    """Make the item of machines of one type: a commitment is never for one machine by name."""
    place = Place(machines.cloud, "", machines.region)
    system = "with Windows" if machines.system is System.WINDOWS else ""
    return Item(Kind.TYPE, f"{machines.count:,} {TIMES} {machines.kind}", place, system, dollars)
