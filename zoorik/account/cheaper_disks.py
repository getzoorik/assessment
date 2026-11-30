"""The disks that a cheaper type or a lower speed does the work of, as one saving: changing them."""

import math
from collections import Counter
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple, Union

from zoorik.account.disk_types import DiskTypes, Speed
from zoorik.account.disks import Cost, no_price, priced, to_change
from zoorik.account.model import AccountDisk, DiskState
from zoorik.cloud.cli import Window
from zoorik.console import ConsolePart
from zoorik.errors import AssessmentError, NotMeasured
from zoorik.format import CARRY, cents, count
from zoorik.metrics.model import DEMAND_FACTOR, MEGABYTE, METRIC_DAYS, Hourly, MetricKey, UseMetrics, peak_of
from zoorik.pricing.disks import DiskPrices
from zoorik.savings import Item, Kind, Saving, counted
from zoorik.system.workers import parallel, spread

ROW = "Cheaper disk types"
ASSUMPTION = f"the next {METRIC_DAYS} days are like the last {METRIC_DAYS}"
TODO = (
    "Change each disk's type or speed. On Azure, stop the VM before a new type; a cluster's volume or an Ultra Disk "
    "gets it through a snapshot."
)
WHAT = "attached disk"
NOT_COUNTED = "not counted"
NOT_MEASURED = "not measured"
CACHE = f"host caching is on, and without {METRIC_DAYS} days of metrics what it answers is not known"

# What isn't counted of a disk, or not in full, and why.
Left = Tuple[str, str]


@dataclass(frozen=True)
class CloudDisks:
    """What one cloud's disks are counted by: their list prices, their types, and what they did."""

    prices: DiskPrices
    types: DiskTypes
    metrics: UseMetrics


@dataclass(frozen=True)
class Case:
    """A disk that may become a cheaper one: what it costs, how fast it must stay, and whether that was measured."""

    cost: Cost
    need: Speed
    measured: bool


class CheaperDisks:
    """The saving on the attached disks."""

    def __init__(self, clouds: Mapping[str, CloudDisks], window: Window, console: ConsolePart) -> None:
        """Count by what each cloud's disks did in window, showing the reads on console's status line."""
        self._clouds = clouds
        self._window = window
        self._console = console

    def saving(self, disks: Iterable[AccountDisk]) -> Saving:
        """Give the saving of the attached disks that are the customer's to change."""
        own, unsure = to_change(disks, DiskState.ATTACHED, WHAT)
        prices = {key: cloud.prices for key, cloud in self._clouds.items()}
        costs, unpriced = priced(own, prices, self._console.progress(f"{WHAT} prices"), WHAT)
        cases, left = self._cases(costs)
        items: List[Item] = []
        for case in cases:
            choices, not_counted = self._choices(case)
            items += choices[:1]
            left += not_counted
        return Saving(ROW, ASSUMPTION, TODO, counted(items), (*unsure, *unpriced, *said(left)))

    def _cases(self, costs: Sequence[Cost]) -> Tuple[List[Case], List[Left]]:
        """Say how fast each disk that may become a cheaper one must stay, and which ones' metrics couldn't be read."""
        speeds = {cost.disk.id: self._clouds[cost.disk.place.cloud].types.most(cost.disk) for cost in costs}
        read = self._activity([cost.disk for cost in costs if speeds[cost.disk.id] is not None])
        cases: List[Case] = []
        left: List[Left] = []
        for cost in costs:
            most, found = speeds[cost.disk.id], read.get(cost.disk.id, {})
            if isinstance(found, AssessmentError):
                left.append((NOT_MEASURED, str(found)))
                found = {}
            if most is not None:
                cases.append(Case(cost, need(cost.disk, most, found), bool(found)))
        return cases, left

    def _activity(self, disks: Sequence[AccountDisk]) -> Dict[str, Union[Hourly, AssessmentError]]:
        """Read what each disk that has been where it is for all of the window did, by its id."""
        asked = spread([(disk, disk.vm) for disk in disks if disk.vm is not None and not disk.new])
        read = parallel(self._hourly, asked, self._console.progress(f"{WHAT} metrics"))
        return {disk.id: found for (disk, _), found in zip(asked, read)}

    def _hourly(self, asked: Tuple[AccountDisk, MetricKey]) -> Hourly:
        """Read the busiest minute of each hour of a disk on a VM; none for one that its cloud doesn't measure."""
        disk, vm = asked
        try:
            return self._clouds[disk.place.cloud].metrics.disk(disk.id, vm, disk.lun, self._window)
        except NotMeasured:
            return {}

    def _choices(self, case: Case) -> Tuple[List[Item], List[Left]]:
        """Give what a disk may become that costs less, the cheapest first, and what of it isn't counted."""
        disk = case.cost.disk
        cloud = self._clouds[disk.place.cloud]
        found: List[Item] = []
        left: List[Left] = []
        for offer in cloud.types.offers(disk, case.need):
            try:
                price = cloud.prices.monthly(disk.place.region, offer.spec)
            except AssessmentError as error:
                left.append((f"{NOT_COUNTED} as {offer.name}", no_price(error, disk.place.region)))
            else:
                saved = cents(case.cost.monthly - price)
                found.append(Item(Kind.DISK, disk.name, disk.place, offer.change, saved))
        choices = list(counted(found))
        if choices and disk.cached and not case.measured:
            return [], [*left, (NOT_COUNTED, CACHE)]
        return choices, left


def need(disk: AccountDisk, most: Speed, hourly: Hourly) -> Speed:
    """Say how fast a disk must stay: as its busiest minute was and more, or where that isn't known, all it can be.

    What its type can't do today, a cheaper one need not do, unless its host's cache does it.
    """
    if not hourly:
        return most
    peak = peak_of([hourly], MEGABYTE[disk.place.cloud])
    busy = Speed(math.ceil(peak.iops * DEMAND_FACTOR - CARRY), math.ceil(peak.throughput * DEMAND_FACTOR - CARRY))
    return busy if disk.cached else Speed(min(busy.iops, most.iops), min(busy.mbps, most.mbps))


def said(left: Iterable[Left]) -> List[str]:
    """Say what isn't counted, or not in full, with how many disks each reason has."""
    return [f"{count(n, WHAT)} {what}: {why}" for (what, why), n in sorted(Counter(left).items())]
