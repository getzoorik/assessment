"""The VMs that a cheaper type does the work of, as two savings: changing them.

The first takes a type of the same architecture. The second is what an ARM type saves more, on a VM rebuilt for it.
"""

from dataclasses import dataclass, replace
from typing import AbstractSet, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from zoorik.account.disk_loads import DiskLoads
from zoorik.account.machines import CloudMachines, DiskLoad, VmNeed, VmType, need_of, rebuilt_on_arm, together
from zoorik.account.model import Machine
from zoorik.account.reading import Left, left_out_each, lowercase, said
from zoorik.account.running import WHAT, Fleet, Running
from zoorik.console import ConsolePart
from zoorik.errors import AssessmentError, PriceNotFound
from zoorik.format import cents
from zoorik.metrics.model import METRIC_DAYS, MetricKey
from zoorik.pricing.machines import Capacity, System
from zoorik.savings import Item, Kind, Place, Saving, counted
from zoorik.system.memo import Memo
from zoorik.system.workers import parallel, spread

ROW = "Cheaper VM types"
ASSUMPTION = (
    f"the next {METRIC_DAYS} days are like the last {METRIC_DAYS}; 30% is kept on top of the busiest minute (AWS "
    "without detailed monitoring: the busiest 5 minutes)"
)
TODO = "Resize each VM (one restart; a scale set or group: change its size, then replace its machines)."
ARM_ROW = "ARM VM types"
ARM_ASSUMPTION = "everything on the VM has an arm64 build"
ARM_TODO = "Rebuild each VM from an arm64 image on this type, also where the row above has another one for it."
NEW: Left = ("kept at all of today's figures", f"made or resized in the last {METRIC_DAYS} days")
MEMORY_KEPT = "kept at today's memory"
NO_MEMORY = "no memory metrics"
DISKS_KEPT = "kept at today's disk speed"

# An account's region, and the operating system in the price: what the types of a VM there depend on.
Shelf = Tuple[Place, System]


@dataclass(frozen=True)
class Offered:
    """A type that is sold somewhere, and its list price an hour."""

    kind: VmType
    hourly: float


@dataclass(frozen=True)
class Group:
    """VMs that take another type together, all of one today: those of a group, or one VM in none."""

    running: Tuple[Running, ...]
    # Those that run, and those that are off and ran in the window.
    members: Tuple[Machine, ...]


@dataclass(frozen=True)
class Move:
    """A group's VMs, and the cheapest types they may take: as they are, and rebuilt for ARM; None for none."""

    running: Tuple[Running, ...]
    resized: Optional[Offered]
    rebuilt: Optional[Offered]

    @property
    def final(self) -> Optional[Offered]:
        """Give the type that both leave the VMs at; None for today's."""
        return self.rebuilt or self.resized


class CheaperMachines:
    """The two savings on the VMs that run."""

    def __init__(
        self, clouds: Mapping[str, CloudMachines], loads: DiskLoads, pooled: AbstractSet[str], console: ConsolePart
    ) -> None:
        """Count by what VMs' disks did; the disks of those in pooled, by id, are saved on elsewhere."""
        self._clouds = clouds
        self._loads = loads
        self._pooled = lowercase(pooled)
        self._console = console
        self._offered: Memo[Shelf, List[Offered]] = Memo(self._read_offered)

    def savings(self, machines: Sequence[Machine], fleet: Fleet) -> Tuple[Saving, Saving, Tuple[Running, ...]]:
        """Give the two savings, and the VMs that run as they leave them."""
        groups = groups_of(machines, fleet)
        loads, left = self._disk_loads([machine for group in groups for machine in group.members])

        def choose(group: Group) -> Move:
            return self._move(group, fleet, loads)

        found = parallel(choose, spread(groups), self._console.progress(f"{WHAT} types"))
        moves = [move for move in found if isinstance(move, Move)]
        reasons = (
            str(move)
            for group, move in zip(spread(groups), found)
            if isinstance(move, AssessmentError)
            for _ in group.running
        )
        kept = [each for group in groups for running in group.running for each in not_known(running.machine, fleet)]
        unread = (*fleet.unread, *left_out_each(WHAT, reasons), *said(WHAT, [*kept, *left]))
        items = [item for move in moves for item in resized(move)]
        more = [item for move in moves for item in rebuilt(move)]
        after = {running.machine.key: moved(running, move.final) for move in moves for running in move.running}
        return (
            Saving(ROW, ASSUMPTION, TODO, counted(items), unread),
            Saving(ARM_ROW, ARM_ASSUMPTION, ARM_TODO, counted(more)),
            tuple(after.get(running.machine.key, running) for running in fleet.running),
        )

    def _disk_loads(self, machines: Iterable[Machine]) -> Tuple[Dict[MetricKey, Optional[DiskLoad]], List[Left]]:
        """Read what the disks did of the VMs that need only that of their type, and of which it couldn't be read."""
        asked = spread([each for each in machines if each.fixed and not each.new and not self._in_pool(each)])
        loads: Dict[MetricKey, Optional[DiskLoad]] = {}
        left: List[Left] = []
        for machine, load in zip(asked, parallel(self._loads.load, asked, self._console.progress("VM disk metrics"))):
            if isinstance(load, AssessmentError):
                left.append((DISKS_KEPT, str(load)))
            else:
                loads[machine.key] = load
        return loads, left

    def _in_pool(self, machine: Machine) -> bool:
        """Tell whether a VM's disks are saved on elsewhere."""
        return machine.id.lower() in self._pooled

    def _move(self, group: Group, fleet: Fleet, loads: Mapping[MetricKey, Optional[DiskLoad]]) -> Move:
        """Choose the cheapest types a group's VMs may take."""
        first = group.running[0]
        place, types = first.machine.place, self._clouds[first.machine.place.cloud].types
        today = types.today(first.machine)
        need = together(
            [
                need_of(machine, today, fleet.uses[machine.key], loads.get(machine.key), self._in_pool(machine))
                for machine in group.members
            ]
        )
        offered = self._offered.get((place, first.machine.system))
        same = cheapest(offered, need, first.hourly)
        on_arm = rebuilt_on_arm(need, today) if first.machine.linux else None
        return Move(
            group.running,
            same,
            None if on_arm is None else cheapest(offered, on_arm, first.hourly if same is None else same.hourly),
        )

    def _read_offered(self, shelf: Shelf) -> List[Offered]:
        """Give the types a VM may take somewhere that have a price there, the cheapest first, then by name."""
        place, system = shelf
        cloud = self._clouds[place.cloud]
        found: List[Offered] = []
        for kind in cloud.types.offered(place):
            try:
                hourly = cloud.prices.hourly(place.region, kind.name, Capacity.REGULAR, system)
            except PriceNotFound:
                continue
            found.append(Offered(kind, hourly))
        return sorted(found, key=lambda each: (each.hourly, each.kind.name))


def groups_of(machines: Iterable[Machine], fleet: Fleet) -> List[Group]:
    """Give the groups whose VMs may all take another type, and are of one type today, and each such VM in none."""
    members: Dict[str, List[Machine]] = {}
    for machine in machines:
        if machine.group and machine.key in fleet.uses:
            members.setdefault(machine.group, []).append(machine)
    running: Dict[str, List[Running]] = {}
    groups: List[Group] = []
    for each in fleet.running:
        if each.machine.group:
            running.setdefault(each.machine.group, []).append(each)
        else:
            groups.append(Group((each,), (each.machine,)))
    groups.extend(Group(tuple(found), tuple(members[name])) for name, found in running.items())
    return [
        group
        for group in groups
        if not any(machine.stays for machine in group.members)
        and len({(each.kind.lower(), each.linux, each.windows) for each in group.members}) == 1
    ]


def not_known(machine: Machine, fleet: Fleet) -> Iterable[Left]:
    """Say what isn't known of what a VM needs, so that all of it is kept."""
    use = fleet.uses[machine.key]
    if machine.new:
        yield NEW
    elif machine.fixed and use is not None and use.memory_left is None:
        yield MEMORY_KEPT, use.memory_note or NO_MEMORY


def cheapest(offered: Sequence[Offered], need: VmNeed, hourly: float) -> Optional[Offered]:
    """Give the cheapest type that holds what is needed, of those below a price an hour; None when none does."""
    return next((each for each in offered if each.hourly < hourly and need.met_by(each.kind)), None)


def moved(running: Running, to: Optional[Offered]) -> Running:
    """Give a VM as it is on another type; itself where there is none."""
    return running if to is None else replace(running, kind=to.kind.name, hourly=to.hourly)


def resized(move: Move) -> Iterable[Item]:
    """Give what each VM saves on another type of its architecture."""
    if move.resized is not None:
        for running in move.running:
            yield item(running, move.resized, running.saved(move.resized.hourly))


def rebuilt(move: Move) -> Iterable[Item]:
    """Give what each VM saves on an ARM type, beyond what it saves on another type of its architecture."""
    if move.rebuilt is not None:
        for running in move.running:
            before = 0.0 if move.resized is None else running.saved(move.resized.hourly)
            yield item(running, move.rebuilt, cents(running.saved(move.rebuilt.hourly) - before))


def item(running: Running, to: Offered, dollars: float) -> Item:
    """Make the item of a VM that takes another type."""
    return Item(Kind.VM, running.machine.name, running.machine.place, f"{running.kind} to {to.kind.name}", dollars)
