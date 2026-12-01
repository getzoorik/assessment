"""The disks that a cheaper type or a lower speed does the work of, as two savings: changing them.

The first takes a type as good as today's. The second is what a type that keeps its speed less of the time saves more.
"""

import math
from dataclasses import dataclass, replace
from typing import AbstractSet, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from zoorik.account.disk_types import DiskTypes, Offer, Speed
from zoorik.account.disks import Cost, no_price, priced, to_change
from zoorik.account.model import AccountDisk, DiskState
from zoorik.account.reading import Left, said
from zoorik.cloud.cli import Window
from zoorik.console import ConsolePart
from zoorik.errors import AssessmentError, NotMeasured
from zoorik.format import CARRY, cents
from zoorik.metrics.model import DEMAND_FACTOR, MEGABYTE, METRIC_DAYS, Hourly, MetricKey, UseMetrics, peak_of
from zoorik.pricing.disks import DiskPrices
from zoorik.savings import Item, Kind, Saving, counted
from zoorik.system.workers import parallel, spread

ROW = "Cheaper disk types"
ASSUMPTION = f"the next {METRIC_DAYS} days are like the last {METRIC_DAYS}"
TODO = (
    "Change each disk's type or speed. On Azure, deallocate the VM before a new type; a cluster's volume or an Ultra "
    "Disk gets it through a snapshot."
)
SLOWER_ROW = "Cheaper disks with a 99% speed promise"
SLOWER_ASSUMPTION = (
    "a disk may be slower 1% of the time instead of 0.1%; on Azure a VM on its own has a 99.5% uptime promise instead "
    "of 99.9%"
)
SLOWER_TODO = (
    "Change each disk to this type, also where the row above has another one for it. On Azure, deallocate the VM first."
)
WHAT = "attached disk"
NOT_COUNTED = "not counted"
NOT_SLOWER = f"{NOT_COUNTED} with a 99% speed promise"
NOT_MEASURED = "not measured"
CACHE = f"host caching is on, and without {METRIC_DAYS} days of metrics what it answers is not known"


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


@dataclass(frozen=True)
class Choice:
    """What a disk may best become, as none or one item, and what of it isn't counted."""

    items: Tuple[Item, ...]
    left: Tuple[Left, ...]

    @property
    def dollars(self) -> float:
        """Give what it saves a month."""
        return sum(item.dollars for item in self.items)


class CheaperDisks:
    """The two savings on the attached disks."""

    def __init__(self, clouds: Mapping[str, CloudDisks], window: Window, console: ConsolePart) -> None:
        """Count by what each cloud's disks did in window, showing the reads on console's status line."""
        self._clouds = clouds
        self._window = window
        self._console = console

    def savings(self, disks: Sequence[AccountDisk], elsewhere: AbstractSet[str]) -> Tuple[Saving, Saving]:
        """Give the two savings of the attached disks that are the customer's to change.

        The disks in elsewhere, by their ids in lowercase, are saved on elsewhere: they only ask of their VMs.
        """
        here = (disk for disk in disks if disk.id.lower() not in elsewhere)
        own, unsure = to_change(here, DiskState.ATTACHED, WHAT)
        costs, unpriced = self._priced(own)
        cases, left = self._cases(spread(costs))
        needs = vm_needs([*((case.cost.disk, case.need) for case in cases), *self._beside(cases, disks)])
        as_good = [self._as_good(case, needs[case.cost.disk.vm]) for case in cases]
        slower = self._slower(cases)
        items = [item for choice in as_good for item in choice.items]
        more = [
            replace(item, dollars=cents(item.dollars - good.dollars))
            for good, choice in zip(as_good, slower)
            for item in choice.items
        ]
        unread = (*unsure, *unpriced, *said(WHAT, [*left, *(each for choice in as_good for each in choice.left)]))
        slower_unread = said(WHAT, [each for choice in slower for each in choice.left])
        return (
            Saving(ROW, ASSUMPTION, TODO, counted(items), unread),
            Saving(SLOWER_ROW, SLOWER_ASSUMPTION, SLOWER_TODO, counted(more), slower_unread),
        )

    def _priced(self, disks: Sequence[AccountDisk]) -> Tuple[List[Cost], Tuple[str, ...]]:
        """Price disks, and say how many have no price."""
        prices = {key: cloud.prices for key, cloud in self._clouds.items()}
        return priced(disks, prices, self._console.progress(f"{WHAT} prices"), WHAT)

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

    def _beside(self, cases: Iterable[Case], disks: Iterable[AccountDisk]) -> Iterable[Tuple[AccountDisk, Speed]]:
        """Say how fast the others stay on each VM that may have to do what its host's cache answers one of the cases.

        They are those that another row or nothing changes, such as a pool's, a cluster machine's own and hard disks.
        """
        known = {case.cost.disk.id for case in cases}
        vms = {case.cost.disk.vm for case in cases if case.cost.disk.cached and case.measured}
        costs, _ = self._priced([disk for disk in disks if disk.vm in vms and disk.id not in known])
        read = self._activity([cost.disk for cost in costs])
        for disk in (cost.disk for cost in costs):
            most = self._clouds[disk.place.cloud].types.most(disk) or Speed(disk.spec.iops or 0, disk.spec.mbps or 0)
            found = read.get(disk.id, {})
            yield disk, need(disk, most, {} if isinstance(found, AssessmentError) else found)

    def _activity(self, disks: Sequence[AccountDisk]) -> Dict[str, Union[Hourly, AssessmentError]]:
        """Read what each disk that has been where it is for all of the window did, by its id."""
        asked = [(disk, disk.vm) for disk in disks if disk.vm is not None and not disk.new]
        read = parallel(self._hourly, asked, self._console.progress(f"{WHAT} metrics"))
        return {disk.id: found for (disk, _), found in zip(asked, read)}

    def _hourly(self, asked: Tuple[AccountDisk, MetricKey]) -> Hourly:
        """Read the busiest minute of each hour of a disk on a VM; none for one that its cloud doesn't measure."""
        disk, vm = asked
        try:
            return self._clouds[disk.place.cloud].metrics.disk(disk.id, vm, disk.lun, self._window)
        except NotMeasured:
            return {}

    def _as_good(self, case: Case, together: Speed) -> Choice:
        """Choose among the types that are as good as a disk's own, where its VM's disks must do that much together.

        What its host's cache answers today, its VM must ask of a type that has no cache.
        """
        disk = case.cost.disk
        offers = self._clouds[disk.place.cloud].types.offers(disk, case.need)
        if case.measured and disk.cached and not Speed(disk.vm_iops, disk.vm_mbps).holds(together):
            offers = [offer for offer in offers if offer.cached]
        return self._cheapest(case, offers)

    def _slower(self, cases: Sequence[Case]) -> List[Choice]:
        """Choose for each disk among the types that keep their speed less of the time."""

        def choose(case: Case) -> Choice:
            disk = case.cost.disk
            return self._cheapest(case, self._clouds[disk.place.cloud].types.slower(disk, case.need, self._window))

        found = parallel(choose, cases, self._console.progress(f"{WHAT} types"))
        return [
            Choice((), ((NOT_SLOWER, str(choice)),)) if isinstance(choice, AssessmentError) else choice
            for choice in found
        ]

    def _cheapest(self, case: Case, offers: Iterable[Offer]) -> Choice:
        """Choose the offer that saves most, if one saves anything."""
        disk = case.cost.disk
        found: List[Item] = []
        left: List[Left] = []
        for offer in offers:
            try:
                price = self._clouds[disk.place.cloud].prices.monthly(disk.place.region, offer.spec)
            except AssessmentError as error:
                left.append((f"{NOT_COUNTED} as {offer.name}", no_price(error, disk.place.region)))
            else:
                saved = cents(case.cost.monthly - price - offer.charges)
                found.append(Item(Kind.DISK, disk.name, disk.place, offer.change, saved))
        best = counted(found)[:1]
        if best and disk.cached and not case.measured:
            return Choice((), (*left, (NOT_COUNTED, CACHE)))
        return Choice(best, tuple(left))


def vm_needs(speeds: Iterable[Tuple[AccountDisk, Speed]]) -> Dict[Optional[MetricKey], Speed]:
    """Add up how fast the disks of each VM must stay, and those of no one VM."""
    needs: Dict[Optional[MetricKey], Speed] = {}
    for disk, speed in speeds:
        others = needs.get(disk.vm, Speed(0, 0))
        needs[disk.vm] = Speed(others.iops + speed.iops, others.mbps + speed.mbps)
    return needs


def need(disk: AccountDisk, most: Speed, hourly: Hourly) -> Speed:
    """Say how fast a disk must stay: as its busiest minute was and more, or where that isn't known, all it can be.

    What its type can't do today, a cheaper one need not do, unless its host's cache does it.
    """
    if not hourly:
        return most
    peak = peak_of([hourly], MEGABYTE[disk.place.cloud])
    busy = Speed(math.ceil(peak.iops * DEMAND_FACTOR - CARRY), math.ceil(peak.throughput * DEMAND_FACTOR - CARRY))
    return busy if disk.cached else Speed(min(busy.iops, most.iops), min(busy.mbps, most.mbps))
