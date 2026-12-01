"""The VMs that run, each with its list price and what it did: what the rows that change them count by."""

from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, Union

from zoorik.account.disks import no_price
from zoorik.account.machines import CloudMachines
from zoorik.account.model import Machine, Power, Stays
from zoorik.account.reading import left_out_each
from zoorik.cloud.cli import Window
from zoorik.console import ConsolePart
from zoorik.errors import AssessmentError
from zoorik.format import cents
from zoorik.metrics.model import METRIC_DAYS, MachineUse, MetricKey
from zoorik.pricing.machines import HOURS_PER_MONTH
from zoorik.system.workers import parallel, spread

WHAT = "VM"
NO_METRICS = f"no CPU metrics in the last {METRIC_DAYS} days"
WINDOW_HOURS = METRIC_DAYS * 24
# A VM of another service, on a dedicated host or of capacity with a price of its own isn't charged its type's price.
APART = frozenset((Stays.SERVICE, Stays.HOST, Stays.OWN_PRICE))
# One that can't be stopped, or may end with it, or whose capacity is charged for all the same.
NEVER_OFF = APART | {Stays.RESERVATION, Stays.OS_ON_HOST, Stays.ENDS}
# What turning a VM off does to one that has a local disk.
LOCAL_DISK = "a local disk is emptied"


@dataclass(frozen=True)
class Running:
    """A VM that runs, with its type, that type's list price an hour, and how long it ran in the metric window."""

    machine: Machine
    kind: str
    hourly: float
    hours: float

    @property
    def month_hours(self) -> float:
        """Give the hours it runs a month, running as much as it did."""
        return HOURS_PER_MONTH * self.hours / WINDOW_HOURS

    def saved(self, hourly: float) -> float:
        """Give what it saves a month at another price an hour, to the cent."""
        return cents((self.hourly - hourly) * self.month_hours)


@dataclass(frozen=True)
class Fleet:
    """The VMs that run, what each did, and what couldn't be read of them.

    Of a group with a VM that runs, what its other VMs did is known too. A VM whose metrics couldn't be read has None,
    and one that didn't run in the window has nothing.
    """

    running: Tuple[Running, ...]
    uses: Mapping[MetricKey, Optional[MachineUse]]
    unread: Tuple[str, ...]


def read_fleet(
    machines: Sequence[Machine], clouds: Mapping[str, CloudMachines], window: Window, console: ConsolePart
) -> Fleet:
    """Read what the VMs did in window and the prices of those that run, showing the reads on console's status line."""
    own = [machine for machine in machines if not machine.stays & APART]
    on = [machine for machine in own if machine.power is Power.ON]
    groups = {machine.group for machine in on if machine.group}

    def use_of(machine: Machine) -> MachineUse:
        return clouds[machine.place.cloud].metrics.machine(machine.key, window)

    asked = spread([machine for machine in own if machine.power is Power.ON or machine.group in groups])
    uses: Dict[MetricKey, Optional[MachineUse]] = {}
    left: Dict[MetricKey, str] = {}
    for machine, use in zip(asked, parallel(use_of, asked, console.progress(f"{WHAT} metrics"))):
        if isinstance(use, AssessmentError):
            uses[machine.key] = None
            left[machine.key] = str(use)
        elif use.cpu is None:
            left[machine.key] = NO_METRICS
        else:
            uses[machine.key] = use
    running: List[Running] = []
    for machine, price in zip(on, prices_of(on, clouds, console)):
        found = uses.get(machine.key)
        if isinstance(price, AssessmentError):
            left[machine.key] = no_price(price, machine.place.region)
        elif found is not None:
            running.append(Running(machine, machine.kind, price, min(found.hours, WINDOW_HOURS)))
    unread = left_out_each(WHAT, (left[machine.key] for machine in on if machine.key in left))
    return Fleet(tuple(running), uses, unread)


def prices_of(
    machines: Sequence[Machine], clouds: Mapping[str, CloudMachines], console: ConsolePart
) -> Sequence[Union[float, AssessmentError]]:
    """Give each VM's list price an hour, as it is bought and with the system it pays for, or why it has none."""

    def hourly(machine: Machine) -> float:
        prices = clouds[machine.place.cloud].prices
        return prices.hourly(machine.place.region, machine.kind, machine.capacity, machine.system)

    return parallel(hourly, machines, console.progress(f"{WHAT} prices"))
